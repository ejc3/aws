# What fills the Next.js box's root volume, and an alarm before it is full. The volume was grown twice in two months,
# the containers cannot see each other, and the host published no disk figure at all.
#
# The association installs two things and changes nothing else:
#   - a CloudWatch agent config fragment: disk_used_percent and disk_free for "/" (added to the running agent's config);
#   - nextjs-disk-measure: a root job, daily and once at install, at idle CPU and disk priority, that walks the root
#     filesystem and reports sizes by account and kind (scripts/nextjs-disk-measure.py). It deletes and moves nothing.
# By hand on the host, for the answer now:  sudo /usr/local/sbin/nextjs-disk-measure
# From any box that reads CloudWatch:       CWAgent, disk_bytes, dimensions InstanceId, account, kind.
# No IAM change: the box's role may already publish to CWAgent, and containers are denied PutMetricData.
locals {
  disk_measure_agent_config = jsonencode({
    metrics = {
      metrics_collected = {
        disk = { measurement = ["used_percent", "free"], resources = ["/"], drop_device = true, metrics_collection_interval = 300 }
      }
    }
  })

  disk_measure_install = <<-SH
    set -eu
    export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
    d=$(mktemp -d)
    trap 'rm -rf "$d"' EXIT
    printf '%s' '${base64gzip(file("${path.module}/scripts/nextjs-disk-measure.py"))}' | base64 -d | gzip -d > "$d/measure.py"
    printf '%s  %s\n' '${filesha256("${path.module}/scripts/nextjs-disk-measure.py")}' "$d/measure.py" | sha256sum --check --quiet
    cat > "$d/entry" <<'ENTRY'
    #!/bin/sh
    # One at a time, whoever starts it, and behind everything else on the box.
    /usr/bin/flock --nonblock --conflict-exit-code 75 /run/nextjs-disk-measure.lock \
      /usr/bin/nice -n 19 /usr/bin/ionice -c 3 /usr/bin/python3 -I /usr/local/lib/nextjs-disk-measure/measure.py --region ${var.aws_region} "$@"
    rc=$?
    [ "$rc" != 75 ] || echo "a measurement is already running: journalctl -fu nextjs-disk-measure, then /var/lib/nextjs-disk-measure/last.json" >&2
    exit "$rc"
    ENTRY
    cat > "$d/service" <<'UNIT'
    [Unit]
    Description=Measure what fills the root volume, by account and kind (read-only)

    [Service]
    Type=oneshot
    ExecStart=/usr/local/sbin/nextjs-disk-measure
    Nice=19
    CPUSchedulingPolicy=idle
    IOSchedulingClass=idle
    NoNewPrivileges=yes
    SuccessExitStatus=75
    TimeoutStartSec=6h
    UNIT
    cat > "$d/timer" <<'UNIT'
    [Unit]
    Description=Daily disk measurement

    [Timer]
    OnCalendar=*-*-* 09:10:00 UTC
    Persistent=true

    [Install]
    WantedBy=timers.target
    UNIT
    changed=no
    cmp -s "$d/measure.py" /usr/local/lib/nextjs-disk-measure/measure.py || changed=yes
    install -d -m 755 /usr/local/lib/nextjs-disk-measure
    install -o root -g root -m 644 "$d/measure.py" /usr/local/lib/nextjs-disk-measure/measure.py
    install -o root -g root -m 644 "$d/service" /etc/systemd/system/nextjs-disk-measure.service
    install -o root -g root -m 644 "$d/timer" /etc/systemd/system/nextjs-disk-measure.timer
    install -o root -g root -m 755 "$d/entry" /usr/local/sbin/nextjs-disk-measure
    systemctl daemon-reload
    systemctl enable --now nextjs-disk-measure.timer
    systemctl is-active --quiet nextjs-disk-measure.timer
    if [ "$changed" = yes ] || [ ! -e /var/lib/nextjs-disk-measure/last.json ]; then
      systemctl start --no-block nextjs-disk-measure.service
    fi

    ctl=/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl
    fragment=/opt/aws/amazon-cloudwatch-agent/etc/nextjs-disk.json
    # The agent's own copy of a fragment it accepted; a fetch-config, as at setup, removes it.
    accepted=/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.d/file_nextjs-disk.json
    [ -x "$ctl" ] || { echo "nextjs-disk-measure: no CloudWatch agent; no disk_used_percent" >&2; exit 1; }
    printf '%s\n' '${local.disk_measure_agent_config}' > "$d/agent.json"
    if ! cmp -s "$d/agent.json" "$accepted"; then
      install -o root -g root -m 644 "$d/agent.json" "$fragment"
      # A fragment the agent refuses must not stay: the next restart would read it.
      "$ctl" -a append-config -m ec2 -c "file:$fragment" -s || {
        "$ctl" -a remove-config -m ec2 -c "file:$fragment" -s || true
        rm -f "$fragment"
        exit 1
      }
    fi
    systemctl is-active --quiet amazon-cloudwatch-agent
  SH
}

resource "aws_ssm_association" "nextjs_disk_measure" {
  count = var.enable_nextjs_ct && local.nextjs_ct_serving ? 1 : 0

  name                             = "AWS-RunShellScript"
  association_name                 = "nextjs-disk-measure-install"
  schedule_expression              = "rate(1 day)"
  wait_for_success_timeout_seconds = 300
  max_concurrency                  = "1"
  max_errors                       = "1"

  targets {
    key    = "InstanceIds"
    values = [local.nextjs_live_instance.id]
  }

  parameters = {
    commands         = local.disk_measure_install
    executionTimeout = "300"
  }

  lifecycle {
    precondition {
      condition     = length(local.disk_measure_install) < 60000
      error_message = "The disk measurement installer exceeds the SSM payload budget."
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "nextjs_disk_full" {
  count               = local.nextjs_alarm_enabled
  alarm_name          = "nextjs-dev-disk-full"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "disk_used_percent"
  namespace           = "CWAgent"
  period              = 300
  statistic           = "Maximum"
  threshold           = 90
  alarm_description   = "nextjs-dev root volume has less than 10% free. CWAgent disk_bytes{account, kind} says what fills it (nextjs-disk-measure.tf)."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  # No data is not healthy, as for the memory alarm (nextjs-alarms.tf).
  treat_missing_data        = "missing"
  insufficient_data_actions = [aws_sns_topic.cost_alerts.arn]

  dimensions = {
    InstanceId = local.nextjs_live_instance.id
  }
}
