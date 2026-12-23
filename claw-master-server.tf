# claw-master-server.tf
#
# The shared claw-master server: ONE small box that holds the Claude subscription logins and
# routes inference for every other box, so no client box holds a login at all. Clients prove who
# they are with a client certificate this box issued (no password anywhere); the dev boxes reach it
# on a private address, a Mac with AWS access reaches it through an SSM port forward, and anything
# else can later come in over a Cloudflare tunnel. claw-master itself knows nothing of AWS: it is
# a generic binary driven by flags and files (github.com/ejc3/CLIProxyAPI, docs/claude-master.md).
# Everything cloud-specific -- this file, the IAM, the bootstrap, scripts/claw-master-enroll.sh --
# lives here.
#
# WHY A BOX AT ALL. A subscription login rotates on every refresh and the old access token dies at
# once, so copies of it on several boxes destroy each other within hours. One process owns each
# login; the rest talk to it.
#
# SIZE. t4g.micro (1GB). The Go proxy itself is small, but t4g.nano (0.5GB) was tried first and
# did not survive its own first boot: apt's post-install hooks (appstreamcli) were OOM-killed,
# cloud-final failed, and the SSM agent starved so no command was delivered. The swapfile is also
# created at the very top of the inline bootstrap, before any apt run, for the same reason.
#
# NETWORK. A fixed private address, because client certificates name it. The security group admits
# the proxy port from the dev fleet subnets alone and SSH from the two admin boxes alone. The box
# gets a public IPv4 only for OUTBOUND (api.anthropic.com, GitHub release downloads); nothing can
# connect in. It is reached for administration over SSM, or SSH from the jumpboxes.
#
# LOGINS ARE INTERACTIVE and belong to this box: `scripts/claw-master-login.sh --server` walks
# the six paste-a-code logins here. They are never copied from another box (a rotating login
# cannot be shared). The service stays idle until every profile below has a login, then
# `sudo claw-master-rollout` starts it (scripts/claw-master-login.sh --server does that).
#
# CERTIFICATES. The CA key never leaves /var/lib/claude-master/state. A client box makes its own
# key and a certificate request; scripts/claw-master-enroll.sh gets the request signed over SSM
# (an admin action) and installs the certificate. Certificates last 30 days.
#
# ROLLING RESTARTS. Envoy listens on the client address (and the tunnel's loopback port) and passes TCP
# through, unchanged, to one of two claw-master servers on this box, blue or green, each on its own
# port of the same address (the server certificate names the address clients dial; the ports are not
# in the security group). `sudo claw-master-rollout` starts the idle color, points Envoy's NEW
# connections at it (an endpoint file Envoy watches, replaced atomically), and stops the old color,
# which drains: it serves the connections it already has, each response closing its connection, so
# every client moves over on its next request without an error, and running requests get up to
# local.claw_master_drain_seconds. Nothing on the box restarts Envoy or a server on its own.
#
# TO ROLL THE BINARY FORWARD: publish a release of ejc3/CLIProxyAPI, change the tag and the sha256,
# apply (terraform_data.claw_master_server_converge installs the binary atomically), then
# `sudo claw-master-rollout`.

variable "enable_claw_master_server" {
  description = "Enable the shared claude-master server box"
  type        = bool
  default     = true
}

locals {
  claw_master_tag            = "claw-master-448fd28"
  claw_master_sha256_aarch64 = "9bce42731affe80299997b2a195e0a350c0008e31b56af4d2368ea651deda7d9"

  # CloudWatch agent: receives the proxy's OTLP metrics on loopback and ships them (and the log file) to
  # CloudWatch. Pinned by version and sha256 like cloudflared; the versioned S3 path is the same file as
  # `latest` at the time of pinning (verified byte for byte).
  claw_master_cwagent_version      = "1.300073.2b1889"
  claw_master_cwagent_sha256_arm64 = "0d04b62f688f257aa35604f89b48f259cea5ed412985831d8d56838f43332169"
  # ClawMaster since the rename (2026-10-11): the binary's metrics became claw_master.*, and the history before the switch
  # was copied from ClaudeMaster with scripts/claw-master-migrate-metrics.py (ejc3/CLIProxyAPI), so nothing was lost.
  claw_master_metrics_namespace = "ClawMaster"
  claw_master_log_group         = "/claude-master/server"

  claw_master_server_ip   = "10.0.1.50" # in subnet_a; client certificates name this address
  claw_master_server_port = 8443        # Envoy; the servers behind it use the color ports below

  # Envoy in front of the servers. Pinned by version and sha256 (the official linux-aarch_64 binary).
  claw_master_envoy_version        = "1.39.1"
  claw_master_envoy_sha256_aarch64 = "8565ad0af4b1d1d3c986e5165c027add3073579182f398dd7f4d728d25e9ec62"
  # The two servers' ports: the client-facing one on the server address, the open one and the apps' API one on loopback.
  claw_master_colors = {
    blue  = { port = 18443, open_port = 18444, api_port = 18445 }
    green = { port = 28443, open_port = 28444, api_port = 28445 }
  }
  # How long a stopping server lets running requests finish. Its unit's stop timeout is a minute longer.
  claw_master_drain_seconds = 600
  # Where Claude in Amazon Bedrock (bedrock-mantle) is the backup after the API credits. us-east-1 serves Opus 5.5,
  # Opus 5, Sonnet 5, Opus 4.8 and Haiku 4.5 there (checked 2026-12-01); us-west-2 served none of them.
  claw_master_bedrock_region = "us-east-1"

  # The PREFERRED order (fallback order; the first is the one a fresh session prefers when quotas tie). It is not the
  # list of what is served: the server serves every login that exists, these first, then any other in name order, so a
  # new subscription needs no edit here (claw-master-add-start / -finish below, or scripts/claw-master-login.sh --server).
  claw_master_profiles = ["claude-connor", "claude-colton", "claude-colin", "claude-thao", "claude-colby", "claude-ejc3"]

  # Held-back subscriptions (claw-master --profile-reserve-file, ejc3/CLIProxyAPI#38; owner, 2026-11-22). A reserve of N
  # keeps the last N% of that subscription's weekly allowance: once its weekly usage reaches (100 - N)%, the pool treats
  # it as out, as if Anthropic had refused it (100: the pool never uses it). With last_resort = true it is instead ranked
  # after every other subscription past that point, used only when all the others are out, still before the paid
  # API-key backup. Below the point the normal draining rules apply. An apply rewrites /etc/claude-master/profile-reserve
  # and the running server picks it up within about two minutes, with no restart.
  # first_days = D holds the reserve only for the first D days after each weekly reset; in the rest of the week the
  # pool may use what is left (ejc3/CLIProxyAPI#54). owner = NAME lets requests from the Claude account labelled NAME
  # (the account-label file) use the subscription first, through its reserve. Connor has his main subscription to
  # himself for the first five days of each week. Move its entry when a renewal changes the profile name.
  # Until the banked limit resets expire (2026-12-24 11:59 pm PT), the subscriptions with no reset left are held as
  # last resort from 0% so the pool drains the ones that still have a reset to claim (claw-master ranks those first
  # within a band since ejc3/CLIProxyAPI#56; a last-resort one also moves its conversations off as soon as another is
  # usable). After the expiry, drop the three 100 entries below and put Colton's back to reserve = 30.
  claw_master_profile_reserve = {
    "claude-colton-renewed-20261213"   = { reserve = 100, last_resort = true }
    "claude-connor-2-renewed-20261219" = { reserve = 100, last_resort = true }
    "claude-extra-20261126c"           = { reserve = 100, last_resort = true }
    "claude-thao-apple"                = { reserve = 100, last_resort = true }
    "claude-connor-renewed-20261211"   = { reserve = 100, first_days = 5, owner = "connor" }
  }
  claw_master_profile_reserve_file = join("", concat(
    ["# PROFILE=N[ last-resort][ first-days D][ owner NAME], written by Terraform from local.claw_master_profile_reserve (claw-master-server.tf)\n"],
    [for p in sort(keys(local.claw_master_profile_reserve)) : format("%s=%d%s%s%s\n", p,
      local.claw_master_profile_reserve[p].reserve,
      try(local.claw_master_profile_reserve[p].last_resort, false) ? " last-resort" : "",
      try(local.claw_master_profile_reserve[p].first_days, 0) > 0 ? " first-days ${local.claw_master_profile_reserve[p].first_days}" : "",
    try(local.claw_master_profile_reserve[p].owner, "") != "" ? " owner ${local.claw_master_profile_reserve[p].owner}" : "")],
  ))

  claw_master_admin_cidrs = concat(
    var.enable_jumpbox ? ["${aws_instance.jumpbox[0].private_ip}/32"] : [],
    var.enable_jumpbox_2 ? ["${aws_instance.jumpbox_2[0].private_ip}/32"] : [],
  )
}

locals {
  # The root volume holds the six subscription logins and the CA key that signs every client
  # certificate: the two things that are painful to recreate (three interactive logins; reissuing
  # every client). It joins the backup pool, and the DR copy, with the other persistent roots.
  claw_master_server_volume_arn = var.enable_claw_master_server ? "arn:aws:ec2:${var.aws_region}:${data.aws_caller_identity.current.account_id}:volume/${aws_instance.claw_master_server[0].root_block_device[0].volume_id}" : ""
}

resource "aws_security_group" "claw_master_server" {
  count       = var.enable_claw_master_server ? 1 : 0
  name_prefix = "claude-master-server-"
  description = "claude-master server: the proxy port from the dev fleet subnets, SSH from the admin boxes"
  vpc_id      = local.vpc_id

  ingress {
    description = "claude-master proxy (TLS, client certificate required)"
    from_port   = local.claw_master_server_port
    to_port     = local.claw_master_server_port
    protocol    = "tcp"
    cidr_blocks = [for s in local.dev_fleet_subnets : s.cidr_block]
  }

  ingress {
    description = "SSH from the admin boxes"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = local.claw_master_admin_cidrs
  }

  # IPv6 egress matters: see jumpbox2.tf. Nothing inbound is open to the internet.
  egress {
    description      = "all outbound"
    from_port        = 0
    to_port          = 0
    protocol         = "-1"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }

  tags = { Name = "claude-master-server" }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_iam_role" "claw_master_server" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "claude-master-server-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "claude-master-server-role" }
}

resource "aws_iam_role_policy_attachment" "claw_master_server_ssm" {
  count      = var.enable_claw_master_server ? 1 : 0
  role       = aws_iam_role.claw_master_server[0].name
  policy_arn = aws_iam_policy.ssm_managed_instance.arn
}

# Its bootstrap script and nothing else in the scripts bucket; the backup API key comes through
# aws_iam_policy.claw_master_backup_key_read (dev-ai-services.tf).
resource "aws_iam_role_policy" "claw_master_server_bootstrap" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "bootstrap-script"
  role  = aws_iam_role.claw_master_server[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadItsOwnBootstrapScript"
      Effect   = "Allow"
      Action   = "s3:GetObject"
      Resource = "${aws_s3_bucket.dev_scripts.arn}/user-data/claude-master-server.sh"
    }]
  })
}

# What the CloudWatch agent on the box may do, and nothing else: publish metrics in ONE namespace, and write
# to ONE log group that Terraform owns (so it needs no CreateLogGroup). No read access to anything.
resource "aws_iam_role_policy" "claw_master_server_telemetry" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "telemetry"
  role  = aws_iam_role.claw_master_server[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "PublishMetricsInOneNamespace"
        Effect   = "Allow"
        Action   = "cloudwatch:PutMetricData"
        Resource = "*"
        Condition = {
          StringEquals = { "cloudwatch:namespace" = local.claw_master_metrics_namespace }
        }
      },
      {
        Sid    = "WriteItsOwnLogGroup"
        Effect = "Allow"
        Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
        Resource = [
          aws_cloudwatch_log_group.claw_master_server.arn,
          "${aws_cloudwatch_log_group.claw_master_server.arn}:*",
        ]
      },
    ]
  })
}

# The proxy's own log (info level: what changed, plus a quota snapshot every five minutes). Redacted at the
# source; kept 90 days.
resource "aws_cloudwatch_log_group" "claw_master_server" {
  name              = local.claw_master_log_group
  retention_in_days = 90
  tags              = { Name = "claude-master-server" }
}

# The metal boxes may READ this one log group (owner, 2026-10-10: "give fcvm access to logs for the claude master"),
# so an agent there can see what the pool did (moves, rate limits, upstream errors, reloads) without a person. The log
# never holds tokens, bodies, URLs, account ids or upstream text (see the Logs bullet in AGENTS.md). The owner's nextjs-ct
# container may read it too (nextjs-dev-fcvm-parity.tf); member containers are denied it.
resource "aws_iam_role_policy" "dev_server_claw_master_logs_read" {
  name = "claude-master-logs-read"
  role = aws_iam_role.dev_server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadTheClaudeMasterLogGroup"
        Effect = "Allow"
        Action = ["logs:FilterLogEvents", "logs:GetLogEvents", "logs:DescribeLogStreams", "logs:StartQuery", "logs:StopQuery"]
        Resource = [
          aws_cloudwatch_log_group.claw_master_server.arn,
          "${trimsuffix(aws_cloudwatch_log_group.claw_master_server.arn, ":*")}:*",
        ]
      },
      {
        # Logs Insights results are fetched by query id; the action has no resource to scope to.
        Sid      = "ReadInsightsResults"
        Effect   = "Allow"
        Action   = ["logs:GetQueryResults"]
        Resource = "*"
      },
    ]
  })
}

# Names for the incoming users' Anthropic accounts in the metrics (the `client_account` dimension), so the
# dashboards say who instead of acct-<8 hex>. claw-master reads them from /etc/claude-master/account-labels,
# which the server writes from this secret before every start (claude-master-account-labels below). Terraform
# creates only the container; the owner sets the value out of band, one `ACCOUNT_UUID=NAME` per line (UUID =
# oauthAccount.accountUuid in that user's ~/.claude.json; `claw-master account-key UUID` prints the
# acct-<8 hex> key an account shows as until it has a name). From a file, never on a command line:
#
#   aws secretsmanager put-secret-value --region us-west-1 --secret-id claude-master/account-labels \
#     --secret-string file://labels.txt && shred -u labels.txt
#
# and nothing else: a timer on the box (claude-master-account-labels.timer, every 10 minutes) rewrites the file
# when the secret changed, and the running server reloads it within a minute, with no restart. A value with any
# other kind of line is refused and the old file kept, because claw-master refuses to start on a bad line.
# Terraform also reads it to write the dashboard Worker's account aliases (claw-master-dashboard-site.tf).
# Never write a UUID or a name into this repository.
resource "aws_secretsmanager_secret" "claw_master_account_labels" {
  count                   = var.enable_claw_master_server ? 1 : 0
  name                    = "claude-master/account-labels"
  description             = "ACCOUNT_UUID=NAME lines naming claude-master's incoming accounts in its metrics. Value set out of band; see claw-master-server.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "claude-master/account-labels", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "claw_master_account_labels" {
  count      = var.enable_claw_master_server ? 1 : 0
  secret_arn = aws_secretsmanager_secret.claw_master_account_labels[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheServerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_account_labels[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.claw_master_server[0].arn]) } }
    }]
  })
}

resource "aws_iam_role_policy" "claw_master_server_account_labels" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "account-labels"
  role  = aws_iam_role.claw_master_server[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadTheAccountLabels"
      Effect   = "Allow"
      Action   = "secretsmanager:GetSecretValue"
      Resource = aws_secretsmanager_secret.claw_master_account_labels[0].arn
    }]
  })
}

# The API keys of the organizations that hold the subscriptions' monthly API credits (claude.ai Settings > Billing >
# API credits links a Console organization to a Max or Ultra plan), as JSON for claw-master's --credit-api-keys:
# [{"name":"<plan>","key":"sk-ant-...","renews_day":<day of the month its credits renew>}]. Once every subscription is
# out, the server spends these first, soonest renewal first, then Bedrock, then claude-master/backup-api-key.
# Value set out of band (put-secret-value from stdin); until it has one, the server runs without credit keys.
resource "aws_secretsmanager_secret" "claw_master_credit_api_keys" {
  count                   = var.enable_claw_master_server ? 1 : 0
  name                    = "claude-master/credit-api-keys"
  description             = "JSON list of API keys with monthly API credits, for claw-master --credit-api-keys. Value set out of band; see claw-master-server.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "claude-master/credit-api-keys", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "claw_master_credit_api_keys" {
  count      = var.enable_claw_master_server ? 1 : 0
  secret_arn = aws_secretsmanager_secret.claw_master_credit_api_keys[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheServerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.claw_master_credit_api_keys[0].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.claw_master_server[0].arn]) } }
    }]
  })
}

# The server's backups after the subscriptions: read the credit keys, and call Claude in Amazon Bedrock in one region
# (bedrock-mantle, signed with this role). Nothing else in Bedrock.
resource "aws_iam_role_policy" "claw_master_server_backups" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "backups"
  role  = aws_iam_role.claw_master_server[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTheCreditAPIKeys"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.claw_master_credit_api_keys[0].arn
      },
      {
        # CountTokens too: the binary decides each model is served with a signed count_tokens before routing to it.
        Sid       = "CallClaudeInBedrock"
        Effect    = "Allow"
        Action    = ["bedrock-mantle:CreateInference", "bedrock-mantle:CountTokens"]
        Resource  = "arn:aws:bedrock-mantle:${local.claw_master_bedrock_region}:${data.aws_caller_identity.current.account_id}:project/*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.claw_master_bedrock_region } }
      },
    ]
  })
}

resource "aws_iam_instance_profile" "claw_master_server" {
  count = var.enable_claw_master_server ? 1 : 0
  name  = "claude-master-server-profile"
  role  = aws_iam_role.claw_master_server[0].name
}

locals {
  claw_master_server_user_data = <<SCRIPT
#!/bin/bash
set -uxo pipefail
export DEBIAN_FRONTEND=noninteractive
/usr/local/sbin/cve-2026-98432-mitigation --apply || exit 1

TAG='${local.claw_master_tag}'
SHA='${local.claw_master_sha256_aarch64}'
IP='${local.claw_master_server_ip}'
PORT='${local.claw_master_server_port}'
REGION='${var.aws_region}'
HOME_DIR=/var/lib/claude-master

# ---------------------------------------------------------------- needrestart
# The servers, Envoy and the tunnel change only through claw-master-rollout. On 2026-11-24 unattended-upgrades' needrestart
# restarted claude-master-server@blue because an applied pin had replaced the binary it ran: a restart in place, a
# 10-minute drain with no second color, and no rollout. List them as deferred instead; every other service still restarts.
install -d -m 0755 /etc/needrestart/conf.d
cat > /etc/needrestart/conf.d/claw-master.conf.new <<'NEEDRESTART'
$nrconf{override_rc}{qr(^(?:claude-master-server(?:@[a-z]+)?|envoy|cloudflared-claude-master)\.service$)} = 0;
NEEDRESTART
mv -f /etc/needrestart/conf.d/claw-master.conf.new /etc/needrestart/conf.d/claw-master.conf

# ---------------------------------------------------------------- base packages
apt-get update -y || true
apt-get install -y curl jq unzip || echo "WARNING: some base packages failed"

# ---------------------------------------------------------------- swap (also made earlier, inline)
if ! swapon --show=NAME --noheadings | grep -q .; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ---------------------------------------------------------------- the service account
# Its own unix user: the logins and the CA key are readable by this account and root, not by the
# ubuntu account that people SSH in as.
id claude-master >/dev/null 2>&1 || useradd --system --create-home --home-dir "$HOME_DIR" --shell /usr/sbin/nologin claude-master
install -d -m 0700 -o claude-master -g claude-master "$HOME_DIR" "$HOME_DIR/state"

# ---------------------------------------------------------------- the pinned binary
# claw-master (renamed from claw-master on 2026-10-11). The release asset is named for the tag's prefix.
current=$(sha256sum /usr/local/bin/claw-master 2>/dev/null | cut -d' ' -f1)
if [ "$current" != "$SHA" ]; then
  if curl -fsSL "https://github.com/ejc3/CLIProxyAPI/releases/download/$TAG/claw-master-linux-arm64" -o /tmp/claw-master.new \
     && echo "$SHA  /tmp/claw-master.new" | sha256sum -c - ; then
    install -m 0755 /tmp/claw-master.new /usr/local/bin/claw-master.new && mv -f /usr/local/bin/claw-master.new /usr/local/bin/claw-master
    echo "claw-master $TAG installed; a running server keeps its old binary until it is restarted"
  else
    echo "ERROR: claw-master $TAG did not download or did not match its sha256; leaving the installed binary alone" >&2
  fi
  rm -f /tmp/claw-master.new
fi
# The name before the rename stays as a link to the same binary, swapped in by a rename (a running server keeps the file
# it started from).
if [ -x /usr/local/bin/claw-master ] && [ "$(readlink /usr/local/bin/claude-master)" != claw-master ]; then
  ln -sfn claw-master /usr/local/bin/claude-master.new && mv -Tf /usr/local/bin/claude-master.new /usr/local/bin/claude-master
fi

# ---------------------------------------------------------------- how the server starts
# The final paid backup (claude-master/backup-api-key) is read from Secrets Manager at start and
# handed over in the environment: never on a command line, never written to disk.
cat > /usr/local/bin/claw-master-serve <<'EOF'
#!/bin/bash
set -u
{ set +x; } 2>/dev/null   # the value below must never reach a trace
# The renamed binary; or, when a convergence could not install it, the one from before the rename (then still a file at
# the old name), with the backup key under the name that binary reads.
bin=/usr/local/bin/claw-master; keyvar=CLAW_MASTER_BACKUP_API_KEY
if [ ! -x "$bin" ]; then bin=/usr/local/bin/claude-master; keyvar=CLAUDE_MASTER_BACKUP_API_KEY; fi
key=$(aws secretsmanager get-secret-value --region ${var.aws_region} --secret-id claude-master/backup-api-key --query SecretString --output text 2>/dev/null) || key=""
if [ -n "$key" ] && [ "$key" != "None" ]; then export "$keyvar=$key"; else echo "claw-master-serve: no backup API key; subscriptions only" >&2; fi
unset key
# The backups before that key, when the installed binary has their flags (it is searched, as for the reserve below): the
# API keys with monthly credits (claude-master/credit-api-keys, in the environment like the key above), then Bedrock.
backups=()
if grep -qa -- --credit-api-keys "$bin"; then
  credit=$(aws secretsmanager get-secret-value --region ${var.aws_region} --secret-id claude-master/credit-api-keys --query SecretString --output text 2>/dev/null) || credit=""
  # Checked here first: claw-master refuses to start on a value it cannot parse (exit 2), so a typo in the
  # out-of-band put would take the whole pool down at the next rollout or restart. A bad value is ignored, loudly.
  if [ -n "$credit" ] && [ "$credit" != "None" ]; then
    if [ "$${#credit}" -le 16384 ] && printf '%s' "$credit" | jq -e 'type == "array" and length > 0 and all(.[]; type == "object" and (keys == ["key", "name", "renews_day"]) and (.name | type == "string" and length > 0) and (.key | type == "string" and test("^[A-Za-z0-9_-]+$")) and (.renews_day | type == "number" and . >= 1 and . <= 31 and . == floor))' >/dev/null 2>&1; then
      export CLAW_MASTER_CREDIT_API_KEYS="$credit"
      backups+=(--credit-api-keys env:CLAW_MASTER_CREDIT_API_KEYS)
    else
      echo "claw-master-serve: claude-master/credit-api-keys is not a list of {name, key, renews_day}; credit keys ignored" >&2
    fi
  fi
  unset credit
fi
if grep -qa -- --bedrock-region "$bin"; then backups+=(--bedrock-region ${local.claw_master_bedrock_region}); fi
# One of the two servers behind Envoy, by color: its own ports, log file and metrics instance. With no
# color it is the server from before Envoy (claude-master-server.service, until the first rollout moves
# it behind Envoy): the client port itself, and no balancer.
color=$${1:-legacy}
balancer="--balanced --drain-timeout ${local.claw_master_drain_seconds}s"
case "$color" in
${join("\n", [for c, v in local.claw_master_colors : "  ${c}) port=${v.port}; open=${v.open_port}; api=${v.api_port} ;;"])}
  legacy) port=${local.claw_master_server_port}; open=${local.claw_master_open_port}; api=${local.claw_master_api_port}; balancer="" ;;
  *) echo "usage: claw-master-serve blue|green" >&2; exit 2 ;;
esac
# Every login that exists: the preferred order first, then any other in name order. A missing preferred login is skipped
# and a new one is served without a code change; with no login at all there is nothing to serve.
profdir=$${CLAW_MASTER_PROFILE_DIR:-/var/lib/claude-master/.local/share/claude-master/profiles}
found=()
for p in ${join(" ", local.claw_master_profiles)}; do [ -d "$profdir/$p/current" ] && found+=("$p"); done
for d in "$profdir"/*/current; do
  [ -d "$d" ] || continue
  p=$(basename "$(dirname "$d")")
  case " $${found[*]} " in *" $p "*) ;; *) found+=("$p") ;; esac
done
[ $${#found[@]} -gt 0 ] || { echo "claw-master-serve: no subscription login under $profdir" >&2; exit 1; }
args=("$${found[0]}")
for p in "$${found[@]:1}"; do args+=(--next-profile "$p"); done
# Held-back subscriptions, when the installed binary has the flag. Its help lists no flags (`serve --help` only says
# --listen and --state-dir are required), so the binary itself is searched; a convergence that could not install the
# pinned release leaves an older binary without it, which must still start.
reserve=()
if grep -qa -- --profile-reserve-file "$bin"; then reserve=(--profile-reserve-file /etc/claude-master/profile-reserve); fi
# The apps' Messages API (claw-master-tunnel.tf), on loopback only, when the binary has it: the only requests the credit
# keys and Bedrock serve.
apps=()
if grep -qa -- --api-loopback "$bin"; then apps=(--api-loopback 127.0.0.1:$api); fi
exec "$bin" serve "$${args[@]}" \
  --listen ${local.claw_master_server_ip}:$port \
  --open-loopback 127.0.0.1:$open --state-dir /var/lib/claude-master/state \
  --log-level info --log-file /var/log/claude-master/server-$color.log --log-max-mb 20 --log-keep 5 --quota-log-interval 5m \
  --otlp-endpoint http://127.0.0.1:4318 --otlp-interval 60s --account-labels-file /etc/claude-master/account-labels \
  --instance claw-master-$color $balancer "$${reserve[@]}" "$${backups[@]}" "$${apps[@]}"
EOF
chmod 0755 /usr/local/bin/claw-master-serve

# Names for the incoming users' Anthropic accounts in the dashboards, one `ACCOUNT_UUID=NAME` per line
# (`claw-master account-key UUID` shows the key an unnamed account gets). The file is written from the
# secret claude-master/account-labels before every start (below); until the secret has a value it holds
# only this explanation, and an existing file is kept.
mkdir -p /etc/claude-master
if [ ! -e /etc/claude-master/account-labels ]; then
  printf '%s\n' '# ACCOUNT_UUID=NAME, one per line, from the secret claude-master/account-labels at each start.' '# Without a line an account shows as acct-<8 hex of a hash>; the id itself is never exported.' > /etc/claude-master/account-labels
fi
chown root:claude-master /etc/claude-master/account-labels
chmod 0640 /etc/claude-master/account-labels

# Held-back subscriptions (local.claw_master_profile_reserve), rewritten by every convergence with one rename, so the
# server never reads a half-written file.
tmp=$(mktemp /etc/claude-master/.profile-reserve.XXXXXX)
printf '%s' '${base64encode(local.claw_master_profile_reserve_file)}' | base64 -d > "$tmp"
chown root:claude-master "$tmp" && chmod 0640 "$tmp" && mv -f "$tmp" /etc/claude-master/profile-reserve

# Run by systemd as root before each start (ExecStartPre=-+ in the unit) and every 10 minutes by its timer;
# the running server reloads the file when it changes. It never stops a start: without a value, when the
# secret cannot be read, or when a line is not `ACCOUNT_UUID=NAME` (on which claw-master would refuse to
# start), the file is kept. An unchanged value leaves the file alone, so the server does not reload for nothing.
cat > /usr/local/bin/claw-master-account-labels <<'EOF'
#!/bin/bash
set -u
{ set +x; } 2>/dev/null   # the names below stay out of traces
file=/etc/claude-master/account-labels
value=$(HOME=/root timeout 20 aws secretsmanager get-secret-value --region ${var.aws_region} --secret-id claude-master/account-labels --query SecretString --output text 2>/dev/null) || value=""
if [ -z "$value" ] || [ "$value" = "None" ]; then
  echo "claw-master-account-labels: claude-master/account-labels has no value or could not be read; keeping $file" >&2
  exit 0
fi
# claw-master's own rule: a blank line, a # comment, or ACCOUNT_UUID=NAME (8 to 64 hex digits and dashes).
if printf '%s\n' "$value" | grep -qvE '^[[:space:]]*(#.*)?$|^[[:space:]]*[0-9A-Fa-f-]{8,64}[[:space:]]*=[[:space:]]*[^[:space:]]'; then
  echo "claw-master-account-labels: claude-master/account-labels has a line that is not ACCOUNT_UUID=NAME; keeping $file" >&2
  exit 0
fi
tmp=$(mktemp /etc/claude-master/.account-labels.XXXXXX) || { echo "claw-master-account-labels: cannot write in /etc/claude-master; keeping $file" >&2; exit 0; }
if ! printf '%s\n' "$value" > "$tmp"; then rm -f "$tmp"; echo "claw-master-account-labels: could not write; keeping $file" >&2; exit 0; fi
if cmp -s "$tmp" "$file"; then rm -f "$tmp"; exit 0; fi
if chown root:claude-master "$tmp" && chmod 0640 "$tmp" && mv -f "$tmp" "$file"; then
  echo "claw-master-account-labels: $file written with $(grep -cvE '^[[:space:]]*(#.*)?$' "$file") names" >&2
else
  rm -f "$tmp"
  echo "claw-master-account-labels: could not replace $file; keeping it" >&2
fi
exit 0
EOF
chmod 0755 /usr/local/bin/claw-master-account-labels

# The journal is small on this box: cap it, and trim what is there now. (No service is restarted: the cap
# applies the next time journald starts.)
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\nMaxRetentionSec=30day\n' > /etc/systemd/journald.conf.d/claude-master.conf
journalctl --vacuum-size=200M >/dev/null 2>&1 || true

# One unit per color (claude-master-server@blue, @green). The unit of the active color is enabled at boot;
# claw-master-rollout moves that. A pre-Envoy box still runs claude-master-server.service until the
# first rollout moves it behind Envoy.
cat > /etc/systemd/system/claude-master-server@.service <<'EOF'
[Unit]
Description=claude-master server %i (shared Claude subscription pool, behind Envoy)
After=network-online.target
Wants=network-online.target
# Idle until at least one login exists; it serves every login there is (claw-master-serve).
ConditionPathExistsGlob=/var/lib/claude-master/.local/share/claude-master/profiles/*/current

[Service]
User=claude-master
Group=claude-master
Environment=HOME=/var/lib/claude-master
# /var/log/claude-master, owned by the service account; the program rotates the file itself.
LogsDirectory=claude-master
LogsDirectoryMode=0750
# As root and outside the sandbox (+), and never fatal (-): the names from Secrets Manager.
ExecStartPre=-+/usr/local/bin/claw-master-account-labels
ExecStart=/usr/local/bin/claw-master-serve %i
Restart=on-failure
RestartSec=10
# A stop drains for up to the drain timeout; systemd must not cut it short.
TimeoutStopSec=${local.claw_master_drain_seconds + 60}
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/claude-master
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes

[Install]
WantedBy=multi-user.target
EOF
# The names follow the secret on their own: the timer rewrites the file when the secret changed, and the
# running server reloads it. Nothing is restarted.
cat > /etc/systemd/system/claude-master-account-labels.service <<'EOF'
[Unit]
Description=Refresh claude-master's account labels from Secrets Manager (the running server reloads the file)

[Service]
Type=oneshot
ExecStart=/usr/local/bin/claw-master-account-labels
EOF
cat > /etc/systemd/system/claude-master-account-labels.timer <<'EOF'
[Unit]
Description=Refresh claude-master's account labels every 10 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now claude-master-account-labels.timer >/dev/null 2>&1 || echo "WARNING: claude-master-account-labels.timer not enabled"

# ---------------------------------------------------------------- Envoy (rolling restarts)
ENVOY_VERSION='${local.claw_master_envoy_version}'
ENVOY_SHA='${local.claw_master_envoy_sha256_aarch64}'
current=$(sha256sum /usr/local/bin/envoy 2>/dev/null | cut -d' ' -f1)
if [ "$current" != "$ENVOY_SHA" ]; then
  if curl -fsSL "https://github.com/envoyproxy/envoy/releases/download/v$ENVOY_VERSION/envoy-$ENVOY_VERSION-linux-aarch_64" -o /tmp/envoy.new \
     && echo "$ENVOY_SHA  /tmp/envoy.new" | sha256sum -c - ; then
    install -m 0755 /tmp/envoy.new /usr/local/bin/envoy.new && mv -f /usr/local/bin/envoy.new /usr/local/bin/envoy
    echo "envoy $ENVOY_VERSION installed; a running envoy keeps its old binary until it is restarted"
  else
    echo "ERROR: envoy $ENVOY_VERSION did not download or did not match its sha256; leaving the installed binary alone" >&2
  fi
  rm -f /tmp/envoy.new
fi
id envoy >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin envoy
install -d -m 0755 /etc/envoy /etc/envoy/eds

# TCP passthrough: Envoy never sees inside the TLS; client certificates are still checked by claude-master.
# The endpoints are files Envoy watches; claw-master-rollout replaces them (a rename, so atomically).
cat > /etc/envoy/envoy.yaml <<'EOF'
node: { id: claude-master, cluster: claude-master }
admin: { address: { socket_address: { address: 127.0.0.1, port_value: 9901 } } }
overload_manager:
  resource_monitors:
  - name: envoy.resource_monitors.global_downstream_max_connections
    typed_config:
      "@type": type.googleapis.com/envoy.extensions.resource_monitors.downstream_connections.v3.DownstreamConnectionsConfig
      max_active_downstream_connections: 10000
static_resources:
  listeners:
%{for name, addr in { cert = "${local.claw_master_server_ip}:${local.claw_master_server_port}", open = "127.0.0.1:${local.claw_master_open_port}", api = "127.0.0.1:${local.claw_master_api_port}" } ~}
  - name: ${name}
    address: { socket_address: { address: ${split(":", addr)[0]}, port_value: ${split(":", addr)[1]} } }
    filter_chains:
    - filters:
      - name: envoy.filters.network.tcp_proxy
        typed_config:
          "@type": type.googleapis.com/envoy.extensions.filters.network.tcp_proxy.v3.TcpProxy
          stat_prefix: ${name}
          cluster: ${name}
          idle_timeout: 3600s
%{endfor~}
  clusters:
%{for name in ["cert", "open", "api"]~}
  - name: ${name}
    type: EDS
    connect_timeout: 2s
    eds_cluster_config:
      eds_config:
        resource_api_version: V3
        path_config_source:
          path: /etc/envoy/eds/${name}.yaml
          watched_directory: { path: /etc/envoy/eds }
%{endfor~}
EOF

cat > /usr/local/bin/claw-master-envoy-endpoints <<'EOF'
#!/bin/bash
# claw-master-envoy-endpoints COLOR [api]: point Envoy's new connections at that color's ports (with `api`, only the
# apps' API port: what a box from before that port needs, without touching the other two).
set -euo pipefail
case "$1" in
${join("\n", [for c, v in local.claw_master_colors : "  ${c}) port=${v.port}; open=${v.open_port}; api=${v.api_port} ;;"])}
  *) echo "usage: claw-master-envoy-endpoints blue|green [api]" >&2; exit 2 ;;
esac
write() { # cluster address port
  tmp=$(mktemp /etc/envoy/eds/.$1.XXXXXX)
  printf '%s\n' 'resources:' '- "@type": type.googleapis.com/envoy.config.endpoint.v3.ClusterLoadAssignment' "  cluster_name: $1" \
    '  endpoints:' '  - lb_endpoints:' "    - endpoint: { address: { socket_address: { address: $2, port_value: $3 } } }" > "$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "/etc/envoy/eds/$1.yaml"
}
if [ "$${2:-}" != api ]; then
  write cert ${local.claw_master_server_ip} "$port"
  write open 127.0.0.1 "$open"
fi
write api 127.0.0.1 "$api"
EOF
chmod 0755 /usr/local/bin/claw-master-envoy-endpoints

mkdir -p /etc/claude-master
[ -s /etc/claude-master/active-color ] || echo blue > /etc/claude-master/active-color
if [ -e /etc/envoy/eds/cert.yaml ] && [ -e /etc/envoy/eds/open.yaml ]; then
  # A box from before the apps' API port gets only that endpoint; the two in use are left alone.
  [ -e /etc/envoy/eds/api.yaml ] || /usr/local/bin/claw-master-envoy-endpoints "$(cat /etc/claude-master/active-color)" api
else
  /usr/local/bin/claw-master-envoy-endpoints "$(cat /etc/claude-master/active-color)"
fi

cat > /etc/systemd/system/envoy.service <<'EOF'
[Unit]
Description=Envoy in front of the claude-master servers (TCP passthrough, rolling restarts)
After=network-online.target
Wants=network-online.target

[Service]
User=envoy
Group=envoy
ExecStart=/usr/local/bin/envoy -c /etc/envoy/envoy.yaml --log-level warn --disable-hot-restart
Restart=always
RestartSec=2
LimitNOFILE=65536
NoNewPrivileges=yes
ProtectSystem=strict
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
# A box still running the pre-Envoy server keeps it (it holds the client port) until claw-master-rollout
# moves it behind Envoy. Otherwise Envoy runs; the bootstrap starts it if it is stopped and never restarts it.
if systemctl is-active --quiet claude-master-server.service; then
  echo "claude-master-server.service (before Envoy) is running; run claw-master-rollout to move it behind Envoy"
else
  systemctl enable envoy.service >/dev/null 2>&1 || true
  systemctl is-active --quiet envoy.service || systemctl start envoy.service || true
fi

# Moves the pool to a fresh server process without a session noticing (see ROLLING RESTARTS above).
cat > /usr/local/bin/claw-master-rollout <<'EOF'
#!/bin/bash
set -uo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root: sudo claw-master-rollout" >&2; exit 2; }
IP=${local.claw_master_server_ip}
port_of() { case "$1" in ${join(" ", [for c, v in local.claw_master_colors : "${c}) echo ${v.port} ;;"])} esac; }
open_of() { case "$1" in ${join(" ", [for c, v in local.claw_master_colors : "${c}) echo ${v.open_port} ;;"])} esac; }
other() { [ "$1" = blue ] && echo green || echo blue; }
listening() { ss -ltnH | awk '{print $4}' | grep -qx "$1"; }

active=$(cat /etc/claude-master/active-color 2>/dev/null || echo blue)
legacy=0
systemctl is-active --quiet claude-master-server.service && legacy=1
if [ "$legacy" = 0 ] && systemctl is-active --quiet "claude-master-server@$active"; then
  next=$(other "$active")
else
  next=$active; active=none   # nothing behind Envoy is running yet: start the recorded color
fi

echo "starting claude-master-server@$next"
systemctl restart "claude-master-server@$next"
ready=0
for _ in $(seq 1 90); do
  if listening "$IP:$(port_of "$next")" && listening "127.0.0.1:$(open_of "$next")"; then ready=1; break; fi
  systemctl is-active --quiet "claude-master-server@$next" || break
  sleep 1
done
if [ "$ready" != 1 ]; then
  echo "claude-master-server@$next did not start listening; nothing was switched" >&2
  journalctl -u "claude-master-server@$next" -n 20 --no-pager >&2
  systemctl stop "claude-master-server@$next"
  exit 1
fi

/usr/local/bin/claw-master-envoy-endpoints "$next"
if [ "$legacy" = 1 ]; then
  # The pre-Envoy server holds the client port: it drains and exits, then Envoy takes the port over. If Envoy
  # does not come up, the pre-Envoy server is started again, so clients are never left with nothing.
  if ! /usr/local/bin/envoy --mode validate -c /etc/envoy/envoy.yaml >/dev/null 2>&1; then
    echo "Envoy's configuration does not validate; the pre-Envoy server keeps running" >&2
    systemctl stop "claude-master-server@$next"
    exit 1
  fi
  echo "stopping the pre-Envoy claude-master-server.service (it drains), then starting Envoy"
  systemctl stop claude-master-server.service
  systemctl start envoy.service
  up=0
  for _ in $(seq 1 20); do listening "$IP:${local.claw_master_server_port}" && listening "127.0.0.1:${local.claw_master_open_port}" && { up=1; break; }; sleep 0.5; done
  if [ "$up" != 1 ]; then
    echo "Envoy did not start listening; starting the pre-Envoy server again" >&2
    systemctl stop envoy.service
    systemctl start claude-master-server.service
    systemctl stop "claude-master-server@$next"
    exit 1
  fi
  systemctl disable claude-master-server.service >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/claude-master-server.service
  systemctl daemon-reload
  systemctl enable envoy.service >/dev/null 2>&1 || true
fi
systemctl is-active --quiet envoy.service || systemctl start envoy.service

switched=0
for _ in $(seq 1 20); do
  clusters=$(curl -fsS http://127.0.0.1:9901/clusters 2>/dev/null) || clusters=""
  if grep -q "^cert::$IP:$(port_of "$next")::" <<<"$clusters" && grep -q "^open::127.0.0.1:$(open_of "$next")::" <<<"$clusters"; then switched=1; break; fi
  sleep 0.5
done
if [ "$switched" != 1 ]; then
  # Envoy may already be sending some new connections to $next. Point it back at the color that is recorded as
  # active, so the record and Envoy agree and a retry does not restart the server that is taking traffic.
  if [ "$active" != none ]; then
    /usr/local/bin/claw-master-envoy-endpoints "$active"
    back=0
    for _ in $(seq 1 20); do
      clusters=$(curl -fsS http://127.0.0.1:9901/clusters 2>/dev/null) || clusters=""
      if grep -q "^cert::$IP:$(port_of "$active")::" <<<"$clusters" && grep -q "^open::127.0.0.1:$(open_of "$active")::" <<<"$clusters"; then back=1; break; fi
      sleep 0.5
    done
    if [ "$back" = 1 ]; then
      systemctl stop "claude-master-server@$next"
      echo "Envoy did not report $next's endpoints; pointed it back at $active and stopped $next" >&2
    else
      echo "Envoy reports neither $next nor $active; both are left running. Check: curl -s 127.0.0.1:9901/clusters" >&2
    fi
  else
    echo "Envoy did not report $next's endpoints; $next keeps running (nothing else is serving)" >&2
  fi
  exit 1
fi

echo "$next" > /etc/claude-master/active-color
systemctl enable "claude-master-server@$next" >/dev/null 2>&1 || true
echo "new connections go to $next"
if [ "$active" != none ]; then
  systemctl disable "claude-master-server@$active" >/dev/null 2>&1 || true
  systemctl stop --no-block "claude-master-server@$active"
  echo "claude-master-server@$active is draining (up to ${local.claw_master_drain_seconds}s); claw-master-status shows when it is done"
fi
EOF
chmod 0755 /usr/local/bin/claw-master-rollout

# ---------------------------------------------------------------- cloudflared (the tunnel for the Macs)
# Pinned by version and sha256. It dials OUT to Cloudflare and forwards to claw-master's open
# listener on loopback (claw-master-tunnel.tf); no inbound port is opened for it.
CFD_VERSION='${local.cloudflared_version}'
CFD_SHA='${local.cloudflared_sha256_linux_arm}'
current=$(sha256sum /usr/local/bin/cloudflared 2>/dev/null | cut -d' ' -f1)
if [ "$current" != "$CFD_SHA" ]; then
  if curl -fsSL "https://github.com/cloudflare/cloudflared/releases/download/$CFD_VERSION/cloudflared-linux-arm64" -o /tmp/cloudflared.new \
     && echo "$CFD_SHA  /tmp/cloudflared.new" | sha256sum -c - ; then
    install -m 0755 /tmp/cloudflared.new /usr/local/bin/cloudflared.new && mv -f /usr/local/bin/cloudflared.new /usr/local/bin/cloudflared
  else
    echo "ERROR: cloudflared $CFD_VERSION did not download or did not match its sha256; leaving the installed binary alone" >&2
  fi
  rm -f /tmp/cloudflared.new
fi

# The connector token comes from Secrets Manager into the environment (TUNNEL_TOKEN), never argv.
cat > /usr/local/bin/cloudflared-claude-master <<'EOF'
#!/bin/bash
set -u
{ set +x; } 2>/dev/null   # the token below must never reach a trace
TUNNEL_TOKEN=$(aws secretsmanager get-secret-value --region ${var.aws_region} --secret-id claude-master/tunnel-token --query SecretString --output text 2>/dev/null) || TUNNEL_TOKEN=""
[ -n "$TUNNEL_TOKEN" ] && [ "$TUNNEL_TOKEN" != "None" ] || { echo "cloudflared-claude-master: no tunnel token yet" >&2; exit 1; }
export TUNNEL_TOKEN
exec /usr/local/bin/cloudflared tunnel --no-autoupdate run
EOF
chmod 0755 /usr/local/bin/cloudflared-claude-master

cat > /etc/systemd/system/cloudflared-claude-master.service <<'EOF'
[Unit]
Description=Cloudflare tunnel for the claude-master open listener (Macs)
After=network-online.target
Wants=network-online.target

[Service]
User=claude-master
Group=claude-master
Environment=HOME=/var/lib/claude-master
ExecStart=/usr/local/bin/cloudflared-claude-master
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/claude-master
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable cloudflared-claude-master.service >/dev/null 2>&1 || true
# The tunnel is harmless to run before the server is: it leads to a loopback port nothing listens on
# yet. Starting it (not restarting a running one) is therefore safe on every convergence.
systemctl is-active --quiet cloudflared-claude-master.service || systemctl start cloudflared-claude-master.service || true

# ---------------------------------------------------------------- cloudwatch agent
# Receives the proxy's OTLP metrics on 127.0.0.1:4318 (the agent turns cumulative counters into deltas),
# publishes them in the ${local.claw_master_metrics_namespace} namespace, adds memory and swap (this box ran out of memory
# at its first size), and ships the proxy's log file to ${local.claw_master_log_group}.
CWA_VERSION='${local.claw_master_cwagent_version}'
CWA_SHA='${local.claw_master_cwagent_sha256_arm64}'
if ! dpkg-query -W -f='$${Version}' amazon-cloudwatch-agent 2>/dev/null | grep -q "^$CWA_VERSION"; then
  if curl -fsSL --retry 3 "https://amazoncloudwatch-agent.s3.amazonaws.com/ubuntu/arm64/$CWA_VERSION/amazon-cloudwatch-agent.deb" -o /tmp/cwagent.deb \
     && echo "$CWA_SHA  /tmp/cwagent.deb" | sha256sum -c - >/dev/null; then
    dpkg -i /tmp/cwagent.deb >/dev/null 2>&1 || apt-get install -y -f >/dev/null 2>&1
  else
    echo "ERROR: cloudwatch agent $CWA_VERSION did not download or did not match its sha256; metrics and logs will not ship" >&2
  fi
  rm -f /tmp/cwagent.deb
fi
if [ -d /opt/aws/amazon-cloudwatch-agent/etc ]; then
  cat > /tmp/cwagent.json <<'CWACONF'
{
  "agent": { "metrics_collection_interval": 60, "run_as_user": "root", "omit_hostname": true },
  "metrics": {
    "namespace": "${local.claw_master_metrics_namespace}",
    "metrics_collected": {
      "otlp": { "http_endpoint": "127.0.0.1:4318" },
      "mem": { "measurement": ["mem_used_percent"] },
      "swap": { "measurement": ["swap_used_percent"] }
    }
  },
  "logs": { "logs_collected": { "files": { "collect_list": [
    { "file_path": "/var/log/claude-master/server*.log", "log_group_name": "${local.claw_master_log_group}", "log_stream_name": "{instance_id}" }
  ] } } }
}
CWACONF
  # Reload only when the configuration changed (or the agent is not running): a no-op convergence touches nothing.
  # Compared with OUR copy: the agent moves the file it is given into its own amazon-cloudwatch-agent.d/, so
  # its original path never holds the config again.
  # The copy is recorded only AFTER the agent accepted the new config: if translation or start fails, the next
  # convergence still sees a difference and tries again, instead of believing the old config is the new one.
  if ! cmp -s /tmp/cwagent.json /etc/claude-master/cwagent.json || ! systemctl is-active --quiet amazon-cloudwatch-agent; then
    cp /tmp/cwagent.json /tmp/cwagent.apply.json
    if /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 \
         -c file:/tmp/cwagent.apply.json -s >/dev/null 2>&1; then
      install -m 0644 /tmp/cwagent.json /etc/claude-master/cwagent.json
    else
      echo "WARNING: cloudwatch agent did not accept its configuration; it will be tried again at the next convergence" >&2
    fi
    rm -f /tmp/cwagent.apply.json
  fi
  rm -f /tmp/cwagent.json
fi

# ---------------------------------------------------------------- operator helpers
# A login is interactive (paste a code); run it as the service account so the profile is its own.
cat > /usr/local/bin/claw-master-login <<'EOF'
#!/bin/bash
[ $# -eq 1 ] || { echo "usage: claw-master-login PROFILE" >&2; exit 2; }
exec runuser -u claude-master -- env HOME=/var/lib/claude-master /usr/local/bin/claude-master login "$1"
EOF
chmod 0755 /usr/local/bin/claw-master-login

# Reads, or with --claim spends, a subscription's banked limit reset (claude.ai's "Reset for free") with the
# server's own login, as the service account: claw-master-reset PROFILE [fable|weekly] [--claim].
cat > /usr/local/bin/claw-master-reset <<'EOF'
#!/bin/bash
usage() { echo "usage: claw-master-reset PROFILE [fable|weekly] [--claim]  (without --claim it only reads)" >&2; exit 2; }
[ $# -ge 1 ] && [ $# -le 3 ] || usage
profile=$1; shift
[[ $profile =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || usage  # the add-start rule: a name, never a flag
kind=fable; claim=()
for a in "$@"; do
  case $a in
    fable|weekly) kind=$a ;;
    --claim) claim=(--claim) ;;
    *) usage ;;
  esac
done
exec runuser -u claude-master -- env HOME=/var/lib/claude-master /usr/local/bin/claude-master reset "$profile" --kind "$kind" "$${claim[@]}"
EOF
chmod 0755 /usr/local/bin/claw-master-reset

# Signs a client's certificate request (base64 on stdin) and prints the client certificate and then
# the CA certificate. scripts/claw-master-enroll.sh calls this over SSM; it is an admin action.
cat > /usr/local/bin/claw-master-sign <<'EOF'
#!/bin/bash
set -euo pipefail
days=$${1:-30}
tmp=$(mktemp -d); chmod 755 "$tmp"; trap 'rm -rf "$tmp"' EXIT
base64 -d > "$tmp/request.csr"; chmod 644 "$tmp/request.csr"
runuser -u claude-master -- env HOME=/var/lib/claude-master /usr/local/bin/claude-master issue --state-dir /var/lib/claude-master/state --request "$tmp/request.csr" --days "$days"
cat /var/lib/claude-master/state/ca.pem
EOF
chmod 0755 /usr/local/bin/claw-master-sign

# Adding a subscription without a terminal (an agent over SSM, or anyone): two steps, no Terraform change.
#   sudo claw-master-add-start NAME      starts `claw-master login NAME` as the service account, waiting up to two hours,
#                                        and prints the claude.ai link to open signed in to THAT subscription's account
#   sudo claw-master-add-finish NAME     reads the CODE#STATE string on stdin, hands it to the waiting login, and when
#                                        the login is installed runs claw-master-rollout so the new color serves it
# The code is read from stdin only (never an argument) and is single use. NAME is new: an existing login is refused, as
# `claw-master login` refuses one (a revoked login is replaced under a new name).
cat > /usr/local/bin/claw-master-add-start <<'EOF'
#!/bin/bash
set -u
name=$${1:-}
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { echo "usage: claw-master-add-start NAME (letters, digits, - and _)" >&2; exit 2; }
profdir=/var/lib/claude-master/.local/share/claude-master/profiles
[ -d "$profdir/$name/current" ] && { echo "$name already has a login; use a new name" >&2; exit 1; }
run=/run/claw-master-add; install -d -m 0700 -o claude-master -g claude-master "$run"
pkill -u claude-master -f "^claw-master-add-feed $name -f " 2>/dev/null || true
rm -f "$run/$name.in" "$run/$name.out"
runuser -u claude-master -- mkfifo -m 0600 "$run/$name.in"
runuser -u claude-master -- bash -c "exec -a 'claw-master-add-feed $name' tail -f '$run/$name.in' | HOME=/var/lib/claude-master timeout 7200 /usr/local/bin/claw-master login '$name' > '$run/$name.out' 2>&1" </dev/null >/dev/null 2>&1 &
disown
for _ in $(seq 1 30); do grep -q 'https://claude.ai/' "$run/$name.out" 2>/dev/null && break; sleep 1; done
link=$(grep -oE 'https://claude\.ai/[^[:space:]]+' "$run/$name.out" | head -1)
[ -n "$link" ] || { echo "no sign-in link from claw-master login:" >&2; cat "$run/$name.out" >&2; exit 1; }
echo "$link"
EOF
chmod 0755 /usr/local/bin/claw-master-add-start

cat > /usr/local/bin/claw-master-add-finish <<'EOF'
#!/bin/bash
set -u
name=$${1:-}
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || { echo "usage: claw-master-add-finish NAME < code" >&2; exit 2; }
run=/run/claw-master-add; profdir=/var/lib/claude-master/.local/share/claude-master/profiles
[ -p "$run/$name.in" ] || { echo "no login waiting for $name: run claw-master-add-start $name first" >&2; exit 1; }
IFS= read -r code || true
[[ $code =~ ^[A-Za-z0-9_-]+#[A-Za-z0-9_-]+$ ]] || { echo "that is not a CODE#STATE string" >&2; exit 2; }
printf '%s\n' "$code" > "$run/$name.in"; unset code
for _ in $(seq 1 60); do [ -d "$profdir/$name/current" ] && break; grep -q 'failed' "$run/$name.out" 2>/dev/null && break; sleep 1; done
pkill -u claude-master -f "^claw-master-add-feed $name -f " 2>/dev/null || true
if [ ! -d "$profdir/$name/current" ]; then echo "the login did not complete:" >&2; tail -c 400 "$run/$name.out" >&2; rm -f "$run/$name.in"; exit 1; fi
rm -f "$run/$name.in" "$run/$name.out"
echo "$name: login installed"
# The new color starts with every login, this one included; the old color drains its running requests.
/usr/local/bin/claw-master-rollout && /usr/local/bin/claw-master-status | grep -E "^login $name|^server:|installed"
EOF
chmod 0755 /usr/local/bin/claw-master-add-finish

# Which logins exist, whether the server is up, and the version it runs versus the one installed.
cat > /usr/local/bin/claw-master-status <<'EOF'
#!/bin/bash
profdir=/var/lib/claude-master/.local/share/claude-master/profiles
for p in ${join(" ", local.claw_master_profiles)}; do
  if [ -d "$profdir/$p/current" ]; then echo "login $p: present"; else echo "login $p: MISSING (preferred, skipped by the server)"; fi
done
for d in "$profdir"/*/current; do
  [ -d "$d" ] || continue
  p=$(basename "$(dirname "$d")")
  case " ${join(" ", local.claw_master_profiles)} " in *" $p "*) ;; *) echo "login $p: present (served after the preferred ones)" ;; esac
done
active=$(cat /etc/claude-master/active-color 2>/dev/null || echo none)
if systemctl is-active --quiet claude-master-server.service; then
  echo "server: active (before Envoy; sudo claw-master-rollout moves it behind Envoy)"
else
  echo "server: $(systemctl is-active "claude-master-server@$active") ($active)"
fi
clusters=$(curl -fsS http://127.0.0.1:9901/clusters 2>/dev/null)
for c in ${join(" ", keys(local.claw_master_colors))}; do
  pid=$(systemctl show -p MainPID --value "claude-master-server@$c")
  running=""; [ "$pid" != 0 ] && running=$(sha256sum "/proc/$pid/exe" 2>/dev/null | cut -c1-16)
  port=$(case $c in ${join(" ", [for c, v in local.claw_master_colors : "${c}) echo ${v.port} ;;"])} esac)
  conns=$(grep -E "^cert::${local.claw_master_server_ip}:$port::cx_active::" <<<"$clusters" | sed 's/.*:://')
  echo "  $c: $(systemctl is-active "claude-master-server@$c")$${running:+  running $running}$${conns:+  envoy connections $conns}"
done
echo "envoy: $(systemctl is-active envoy)   new connections go to: $(grep -o 'port_value: [0-9]*' /etc/envoy/eds/cert.yaml 2>/dev/null | grep -o '[0-9]*$')"
echo "cloudwatch agent: $(systemctl is-active amazon-cloudwatch-agent)   logs: $(ls -1 /var/log/claude-master 2>/dev/null | grep -E '^server.*log$' | tr '\n' ' ')"
if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${local.claw_master_open_port} "; then
  echo "open listener: listening"
else
  echo "open listener: NOT listening (Envoy is stopped, or no server is running yet: sudo claw-master-rollout)"
fi
# The apps' API: Envoy takes its port only once restarted with the configuration that has it (the bootstrap never
# restarts Envoy), and serves it only from a server whose binary has --api-loopback.
if ! ss -ltn 2>/dev/null | grep -q "127.0.0.1:${local.claw_master_api_port} "; then
  echo "apps' API: NOT listening (Envoy started before its API listener was added; restart Envoy once at a quiet moment, AGENTS.md)"
elif ss -ltn 2>/dev/null | grep -qE "127.0.0.1:(${join("|", [for c, v in local.claw_master_colors : v.api_port])}) "; then
  echo "apps' API: listening"
else
  echo "apps' API: Envoy listening, no server behind it (the binary has no --api-loopback yet)"
fi
echo "installed: $(sha256sum /usr/local/bin/claw-master | cut -c1-16)  pinned: ${substr(local.claw_master_sha256_aarch64, 0, 16)}  ($TAG)"
EOF
sed -i "s/\$TAG/$TAG/" /usr/local/bin/claw-master-status
chmod 0755 /usr/local/bin/claw-master-status

# The helpers' names before the rename (claude-master-*) stay as links, for anything that still calls them.
for h in serve account-labels envoy-endpoints rollout login reset sign status add-start add-finish; do
  [ "$(readlink /usr/local/bin/claude-master-$h)" = "claw-master-$h" ] && continue
  ln -sfn "claw-master-$h" "/usr/local/bin/claude-master-$h.new" && mv -Tf "/usr/local/bin/claude-master-$h.new" "/usr/local/bin/claude-master-$h"
done
SCRIPT
}

resource "aws_s3_object" "claw_master_server_user_data" {
  count        = var.enable_claw_master_server ? 1 : 0
  bucket       = aws_s3_bucket.dev_scripts.id
  key          = "user-data/claude-master-server.sh"
  content      = local.claw_master_server_user_data
  content_type = "text/x-shellscript"
  tags         = { Name = "claude-master-server-user-data" }
}

resource "aws_instance" "claw_master_server" {
  count                       = var.enable_claw_master_server ? 1 : 0
  ami                         = var.firecracker_ami # the same Ubuntu 24.04 ARM64 image as the fleet
  instance_type               = "t4g.micro"
  key_name                    = var.firecracker_key_name
  subnet_id                   = aws_subnet.subnet_a.id
  private_ip                  = local.claw_master_server_ip
  associate_public_ip_address = true # outbound only: the security group admits no one from outside
  vpc_security_group_ids      = [aws_security_group.claw_master_server[0].id]
  iam_instance_profile        = aws_iam_instance_profile.claw_master_server[0].name

  root_block_device {
    volume_size           = 20
    volume_type           = "gp3"
    delete_on_termination = false
    encrypted             = true
  }

  metadata_options {
    http_tokens = "required"
  }

  # Thin bootstrap, like every other box: the real script is the S3 object above, re-fetched and
  # re-run by hand to converge a running box. The AWS CLI has to be installed inline first.
  user_data = base64encode(<<-BOOTSTRAP
    #!/bin/bash
    export DEBIAN_FRONTEND=noninteractive
    # Swap BEFORE any apt run: a small box's first boot is the memory peak.
    if ! swapon --show=NAME --noheadings | grep -q .; then
      fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
      grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi
    apt-get update -y || true
    apt-get install -y unzip curl || true
    if ! command -v aws >/dev/null 2>&1; then
      curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o /tmp/awscliv2.zip
      cd /tmp && unzip -qo awscliv2.zip && ./aws/install && rm -rf /tmp/aws /tmp/awscliv2.zip
    fi
    # First boot must guard IPv4 TCP before the fetched script can start Envoy.
    # Live convergence uses the narrow SSM association, so this leaves its hash alone.
    ${local.linux_ip_options_bootstrap}
    aws s3 cp s3://ejc3-dev-scripts/user-data/claude-master-server.sh /tmp/user_data.sh --region us-west-1
    chmod +x /tmp/user_data.sh && /tmp/user_data.sh
  BOOTSTRAP
  )

  # The bootstrap names the S3 object by a literal path, so Terraform needs the edge said aloud.
  depends_on = [aws_s3_object.claw_master_server_user_data]

  lifecycle {
    prevent_destroy = true
    ignore_changes = [
      ami,
      user_data,
      user_data_base64,
    ]
  }

  tags = {
    Name    = "claude-master-server"
    Purpose = "Shared Claude subscription pool; clients authenticate with certificates"
  }
}

# CONVERGENCE. The instance ignores user_data changes, and cloud-init does not run per-instance
# user data again after a resize or a stop/start, so a script edit, a pin bump or a box whose first
# boot failed would change nothing on the running machine. This re-runs the bootstrap through SSM
# whenever the script, the helper or the instance changes. The bootstrap is idempotent and never
# restarts a running server or Envoy: a new binary is installed atomically and the running server keeps
# the old one until `sudo claw-master-rollout` (`claw-master-status` shows running versus pinned).
resource "terraform_data" "claw_master_server_converge" {
  count = var.enable_claw_master_server ? 1 : 0

  triggers_replace = {
    instance = aws_instance.claw_master_server[0].id
    type     = aws_instance.claw_master_server[0].instance_type
    script   = sha256(local.claw_master_server_user_data)
    helper   = filesha256("${path.module}/scripts/ssm-claw-master-server.sh")
  }

  lifecycle {
    precondition {
      condition = alltrue([for p, r in local.claw_master_profile_reserve :
        can(regex("^[a-z0-9][a-z0-9-]*$", p)) && floor(r.reserve) == r.reserve && r.reserve >= 0 && r.reserve <= 100 &&
        contains([0, 1, 2, 3, 4, 5, 6], try(r.first_days, 0)) &&
      (try(r.owner, "") == "" || can(regex("^[A-Za-z0-9._-]{1,48}$", try(r.owner, ""))))])
      error_message = "local.claw_master_profile_reserve: each key is a profile name ([a-z0-9-]), each reserve a whole number 0..100, first_days (optional) 1..6 and owner (optional) [A-Za-z0-9._-], at most 48; claw-master would refuse the file and keep the old reserves."
    }
  }

  provisioner "local-exec" {
    command = "bash ${path.module}/scripts/ssm-claw-master-server.sh ${aws_instance.claw_master_server[0].id} ${var.aws_region}"
  }

  # The bootstrap starts cloudflared, which reads the connector token with the server's role: both
  # must exist first (claw-master-tunnel.tf), or its first start fails and waits for a retry.
  depends_on = [
    aws_s3_object.claw_master_server_user_data,
    aws_secretsmanager_secret_version.claw_master_tunnel_token,
    aws_iam_role_policy.claw_master_server_tunnel_token,
  ]
}

output "claw_master_server_address" {
  description = "Where client boxes point `claude-master connect --server`"
  value       = "${local.claw_master_server_ip}:${local.claw_master_server_port}"
}

# Alarms to the shared alert topic, like every other box: the instance itself, and the two signals that
# took nextjs-dev down (memory and swap; the CloudWatch agent publishes them, see below).
resource "aws_cloudwatch_metric_alarm" "claw_master_server_status" {
  count               = var.enable_claw_master_server ? 1 : 0
  alarm_name          = "claude-master-server-status-check"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "StatusCheckFailed"
  namespace           = "AWS/EC2"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "The claude-master server's instance status check failed: every box that uses the shared Claude subscriptions loses inference until it is back."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  treat_missing_data  = "notBreaching"

  dimensions = { InstanceId = aws_instance.claw_master_server[0].id }
}

# Memory and swap (the CloudWatch agent publishes them). The box ran out of memory at its first size.
# The agent adds a `host` dimension to host metrics unless told not to; the config sets omit_hostname so these
# two series have NO dimensions, which is what the alarms select. An alarm that selects dimensions the series
# does not have sees no data and, with notBreaching, stays green forever.
resource "aws_cloudwatch_metric_alarm" "claw_master_server_memory" {
  count               = var.enable_claw_master_server ? 1 : 0
  alarm_name          = "claude-master-server-memory-pressure"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "mem_used_percent"
  namespace           = local.claw_master_metrics_namespace
  period              = 300
  statistic           = "Average"
  threshold           = 85
  alarm_description   = "claude-master server memory above 85% on 1 GB. The proxy, cloudflared and the CloudWatch agent share it; the next step is swapping."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  # No data is not healthy: a dead agent must say so rather than leave the alarm green.
  treat_missing_data        = "missing"
  insufficient_data_actions = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "claw_master_server_swap" {
  count               = var.enable_claw_master_server ? 1 : 0
  alarm_name          = "claude-master-server-swapping"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "swap_used_percent"
  namespace           = local.claw_master_metrics_namespace
  period              = 300
  statistic           = "Average"
  threshold           = 50
  alarm_description   = "claude-master server is paging heavily; swap lives on the root volume."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  # No data is not healthy: a dead agent must say so rather than leave the alarm green.
  treat_missing_data        = "missing"
  insufficient_data_actions = [aws_sns_topic.cost_alerts.arn]
}

# Things only a person can fix, found in the proxy's own log. The wording is the program's fixed text.
locals {
  claw_master_log_alarms = {
    CredentialRejected = {
      pattern     = "\"profile credential rejected by Anthropic\""
      description = "Anthropic rejected a subscription's login (401/403): it expired or was revoked. Redo it: scripts/claw-master-login.sh --server (the other subscriptions keep serving)."
    }
    NoAccountAvailable = {
      pattern     = "\"no inference account could be chosen\""
      description = "No subscription (and no API-key backup) could take a request: every one is rate limited, exhausted or its login failed. Clients are being refused."
    }
    # A route claw-master does not list was relayed to Anthropic on the session's own login (it works; nothing is
    # refused any more). The first request of each route shape is logged once per server process.
    UnlistedRoute = {
      pattern     = "\"relayed an unlisted Anthropic route\""
      description = "A session used an Anthropic route claude-master does not list (usually a new Claude Code release). It was relayed on the session's own login and works. Review the log line's method and route, then list it in claude-master's proxyControlPath."
    }
  }
}

resource "aws_cloudwatch_log_metric_filter" "claw_master_server" {
  for_each       = var.enable_claw_master_server ? local.claw_master_log_alarms : {}
  name           = "claude-master-${each.key}"
  log_group_name = aws_cloudwatch_log_group.claw_master_server.name
  pattern        = each.value.pattern
  metric_transformation {
    name          = each.key
    namespace     = "${local.claw_master_metrics_namespace}/Logs"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "claw_master_server_log" {
  for_each            = var.enable_claw_master_server ? local.claw_master_log_alarms : {}
  alarm_name          = "claude-master-${each.key}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = each.key
  namespace           = "${local.claw_master_metrics_namespace}/Logs"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = each.value.description
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  treat_missing_data  = "notBreaching"
  depends_on          = [aws_cloudwatch_log_metric_filter.claw_master_server]
}
