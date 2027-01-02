# dev-selfupdate.tf
#
# Keeps the dev boxes converged on the codified setup without recreating them.
#
# THE PROBLEM: user_data only executes when an instance is CREATED. These boxes are
# long-lived (persistent root volumes on spot), so every terraform change to the setup
# script sat unapplied until someone hand-patched the running box -- which is drift by
# another name.
#
# THE FIX: two units.
#   dev-selfupdate  - on every boot, fetch the published script from S3 and re-apply it
#                     if its checksum changed. The login banner reports what happened.
#   et-update       - weekly, install prebuilt binaries built by ejc3 CI instead of
#                     compiling on the box. Driven by a table: Eternal Terminal from
#                     ejc3/EternalTerminal, and tmux from ejc3/tmux (Ubuntu 24.04 ships
#                     3.4, which predates pane-scrollbars).
#
# JUMPBOX IS DELIBERATELY EXCLUDED: it is the machine we manage everything else from, so
# it does not get a service that re-runs a downloaded script as root. Dev boxes only.
#
# ---------------------------------------------------------------------------------
# FORMATTING RULE FOR THIS FILE -- the heredoc bodies below start at COLUMN 0.
#
# Terraform's `<<-EOT` strips the COMMON leading whitespace of the block, so if every
# line were indented the strip would remove it -- but the moment ANY line sits at column
# 0 (such as a heredoc terminator) the common indent becomes 0 and NOTHING is stripped.
# The bodies would then render indented, and a file whose first line is `    #!/bin/bash`
# has no valid shebang: the kernel silently falls back to /bin/sh, and `set -o pipefail`
# dies with "Illegal option". Keeping everything at column 0 makes the render exact.
# ---------------------------------------------------------------------------------

locals {
  # ---------------------------------------------------------------------------
  # Prebuilt-binary refresh, driven by a table so ET and tmux share one code path
  # rather than duplicating an updater per tool.
  #
  # Every failure path must leave a WORKING binary in place: the download is executed
  # once to prove it runs BEFORE the current one is replaced, and a service that fails
  # to restart is rolled back. ET is how we log in, so this matters; SSH on :22 is
  # unaffected regardless.
  # ---------------------------------------------------------------------------
  bin_update = <<-EOT
cat > /usr/local/bin/dev-bin-update.sh <<'BINUPD'
#!/bin/bash
set -uo pipefail
ARCH=$(uname -m)

# repo|release-tag|asset-prefix|binaries|install-dir|service-to-restart|version-cmd|marker|pins
#
# PINS is optional: space-separated <arch>:<sha256> of the release tarball. When a row has pins,
# only a tarball matching this box's arch pin is extracted, and an arch without a pin keeps its
# current copy. Without it, a changed asset under the same tag would install with no Terraform
# change at all. tmux-scroll's pin is the one in tmux-scroll.tf.
#
# MARKER is optional: a string the downloaded binary must contain. `-V` only proves that a
# tmux runs, and the only reason tmux-scroll exists is its `scroll-replay` option -- a stock
# build republished under that tag would pass every other check, install cleanly, and then be
# rejected by t-claude, leaving scrollback broken with nothing in the log to say why.
# tmux installs to /usr/local/bin so it shadows the distro package in PATH without
# fighting dpkg -- removing the tarball reverts cleanly to Ubuntu's 3.4.
TABLE='ejc3/EternalTerminal|binaries-7.x|et|et etserver etterminal|/usr/bin|etserver.service|/usr/bin/etserver --version
ejc3/tmux|binaries-3.x|tmux|tmux|/usr/local/bin||/usr/local/bin/tmux -V
ejc3/tmux|${local.tmux_scroll_tag}|tmux-scroll|tmux-scroll|/usr/local/bin||/usr/local/bin/tmux-scroll -V|scroll-replay|aarch64:${local.tmux_scroll_sha256_aarch64}'

# Read the table on fd 3, NOT stdin. A command inside the loop (etserver -V, which
# aborts on this build) consumed the remaining stdin and silently ate every entry after
# the first -- tmux was never processed at all. Everything inside also gets </dev/null.
while IFS='|' read -r repo tag prefix bins dir svc vercmd marker pins <&3; do
  [ -n "$repo" ] || continue
  want=""
  if [ -n "$${pins:-}" ]; then
    for p in $pins; do [ "$${p%%:*}" = "$ARCH" ] && want="$${p#*:}"; done
    if [ -z "$want" ]; then
      echo "bin-update[$prefix]: no pinned build for $ARCH (keeping current)"; continue
    fi
  fi
  url="https://github.com/$repo/releases/download/$tag/$prefix-$ARCH.tar.gz"
  state="/var/lib/dev-bin-update/$prefix"
  mkdir -p "$state"
  tmp=$(mktemp -d)

  if ! curl -fsSL --retry 3 -o "$tmp/a.tar.gz" "$url"; then
    echo "bin-update[$prefix]: no asset at $url (keeping current)"; rm -rf "$tmp"; continue
  fi

  sum=$(sha256sum "$tmp/a.tar.gz" | awk '{print $1}')
  if [ -n "$want" ] && [ "$sum" != "$want" ]; then
    echo "bin-update[$prefix]: $url does not match its pinned sha256 -- refusing it and keeping"
    echo "                     the current binary"
    rm -rf "$tmp"; continue
  fi
  if [ "$sum" = "$(cat "$state/sha256" 2>/dev/null)" ] && $vercmd >/dev/null 2>&1 </dev/null; then
    echo "bin-update[$prefix]: already current"; rm -rf "$tmp"; continue
  fi

  if ! tar xzf "$tmp/a.tar.gz" -C "$tmp"; then
    echo "bin-update[$prefix]: bad tarball"; rm -rf "$tmp"; continue
  fi

  # Prove the downloaded binary executes on THIS box before touching the live one.
  for b in $bins; do chmod +x "$tmp/$b" 2>/dev/null; done

  # Verify exactly the binary the version-check names, using its known-good flag.
  probe_bin=$(basename "$(echo "$vercmd" | awk '{print $1}')")
  probe_flag=$(echo "$vercmd" | awk '{print $2}')
  if ! "$tmp/$probe_bin" $probe_flag >/dev/null 2>&1 </dev/null; then
    echo "bin-update[$prefix]: downloaded $probe_bin will not execute; keeping current"
    rm -rf "$tmp"; continue
  fi

  # A row may pin a string the binary has to contain (see MARKER above).
  if [ -n "$${marker:-}" ]; then
    for b in $bins; do
      if ! grep -qa "$marker" "$tmp/$b"; then
        echo "bin-update[$prefix]: asset does not contain '$marker' -- refusing it and"
        echo "                     keeping the current binary"
        rm -rf "$tmp"; continue 2
      fi
    done
  fi

  # tmux keeps LONG-LIVED detached servers holding the user's Claude sessions. Swapping
  # the binary under a running server bumps the client-server protocol, so a later
  # `tmux attach` fails with "protocol version mismatch" and the phone user loses access
  # to their sessions. Defer while any server is up. NOTE: this updater runs as ROOT,
  # so probe each real user's socket dir explicitly as that user -- scanning both the
  # legacy /tmp/tmux-* location and the per-user ~/.local/state/tmux/tmux-* location.
  case "$prefix" in tmux|tmux-scroll)
    deferred=0
    client="$dir/$${bins%% *}"
    for sockdir in /tmp/tmux-* /home/*/.local/state/tmux/tmux-*; do
      [ -d "$sockdir" ] && [ ! -L "$sockdir" ] || continue
      uid=$(basename "$sockdir" | sed "s/^tmux-//")
      case "$uid" in ""|*[!0-9]*) continue ;; esac
      owner_uid=$(stat -c %u "$sockdir" 2>/dev/null) || continue
      [ "$owner_uid" = "$uid" ] || continue
      owner=$(stat -c %U "$sockdir" 2>/dev/null) || continue
      tdir=$(dirname "$sockdir")
      if sudo -u "$owner" env TMUX_TMPDIR="$tdir" "$client" list-sessions >/dev/null 2>&1 </dev/null; then
        echo "bin-update[$prefix]: user $owner has live sessions; deferring to avoid a"
        echo "                     protocol-mismatch lockout (retries next run)"
        deferred=1; break
      fi
    done
    if [ "$deferred" -eq 1 ]; then rm -rf "$tmp"; continue; fi
    ;;
  esac

  [ -n "$svc" ] && systemctl stop "$svc" 2>/dev/null </dev/null
  mkdir -p "$dir"

  # Keep a rollback copy that PERSISTS across runs (never overwrite a good .prev with a
  # bad one): only refresh .prev from a binary we have already blessed via sha256.
  installed_ok=1
  for b in $bins; do
    if [ -f "$state/blessed" ] && [ -f "$dir/$b" ]; then
      cp -f "$dir/$b" "$dir/$b.prev" 2>/dev/null || true
    fi
    # rename-then-install: overwriting a RUNNING binary in place fails "Text file busy"
    mv "$dir/$b" "$dir/$b.prev.tmp" 2>/dev/null || true
    if ! install -m 755 "$tmp/$b" "$dir/$b"; then
      # install failed (e.g. ENOSPC): restore so PATH does not fall back to a
      # protocol-mismatched distro tmux.
      mv "$dir/$b.prev.tmp" "$dir/$b" 2>/dev/null || true
      installed_ok=0; break
    fi
    rm -f "$dir/$b.prev.tmp"
  done

  if [ "$installed_ok" -eq 1 ] && { [ -z "$svc" ] || systemctl start "$svc" </dev/null; }; then
    echo "$sum" > "$state/sha256"
    touch "$state/blessed"
    echo "bin-update[$prefix]: installed $($vercmd 2>&1 | head -1)"
  else
    echo "bin-update[$prefix]: install/start failed -- rolling back"
    for b in $bins; do mv "$dir/$b.prev" "$dir/$b" 2>/dev/null || true; done
    [ -n "$svc" ] && systemctl start "$svc" 2>/dev/null
  fi
  rm -rf "$tmp"
done 3<<TABLE_EOF
$TABLE
TABLE_EOF
BINUPD
chmod +x /usr/local/bin/dev-bin-update.sh

# Keep the old path working; it is referenced by existing units and muscle memory.
ln -sf /usr/local/bin/dev-bin-update.sh /usr/local/bin/et-update.sh

cat > /etc/systemd/system/et-update.service <<'SVC'
[Unit]
Description=Install prebuilt dev binaries (Eternal Terminal, tmux) from ejc3 releases
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/dev-bin-update.sh
SVC

cat > /etc/systemd/system/et-update.timer <<'TMR'
[Unit]
Description=Weekly prebuilt dev-binary refresh

[Timer]
OnCalendar=Mon 07:00
Persistent=true
RandomizedDelaySec=30m

[Install]
WantedBy=timers.target
TMR

systemctl daemon-reload
systemctl enable et-update.timer >/dev/null 2>&1 || true
systemctl start et-update.timer >/dev/null 2>&1 || true
  EOT

  # ---------------------------------------------------------------------------
  # `pbox` -- "I want it" / "I don't" for the on-demand 192-core Graviton boxes.
  #
  # This installs scripts/parallel-box.sh ITSELF rather than a wrapper around it. There
  # used to be two implementations: the repo script (run on the jumpbox) and a thin
  # `pbox` that SSHed to the jumpbox to invoke it. Now that a dev box launches the boxes
  # directly, a wrapper would just be a second copy of the same logic, drifting from the
  # first. base64 is what keeps this honest -- the script is embedded verbatim, so
  # terraform cannot interpolate or mangle the shell it contains.
  # ---------------------------------------------------------------------------
  pbox_setup = <<-EOT
base64 -d > /usr/local/bin/pbox <<'PBOXB64'
${base64encode(file("${path.module}/scripts/parallel-box.sh"))}
PBOXB64
chmod 755 /usr/local/bin/pbox
  EOT

  # `gbox` -- up/down for the on-demand GPU test box (gpu-box.tf). Same embedding as pbox,
  # for the same reason: one script, installed verbatim, never a wrapper that drifts.
  gbox_setup = <<-EOT
base64 -d > /usr/local/bin/gbox <<'GBOXB64'
${base64encode(file("${path.module}/scripts/gpu-box.sh"))}
GBOXB64
chmod 755 /usr/local/bin/gbox
  EOT

  # `codex-restart` -- see and deliberately apply a Codex update (scripts/codex-restart.sh). Same
  # embedding as pbox. The jumpboxes get the same file from codex-update.tf.
  codex_restart_setup = <<-EOT
base64 -d > /usr/local/bin/codex-restart <<'CODEXRESTARTB64'
${base64encode(file("${path.module}/scripts/codex-restart.sh"))}
CODEXRESTARTB64
chmod 755 /usr/local/bin/codex-restart
  EOT

  # `wbox` -- start/stop for the Windows playtest box (wbox.tf). Same embedding as pbox.
  wbox_setup = <<-EOT
base64 -d > /usr/local/bin/wbox <<'WBOXB64'
${base64encode(file("${path.module}/scripts/wbox.sh"))}
WBOXB64
chmod 755 /usr/local/bin/wbox
  EOT

  # A member's `wbox` (member-wbox.tf): scripts/wbox.sh hands a member's commands to this file.
  # Installed where members work (nextjs-dev). Same embedding as pbox.
  wbox_member_setup = <<-EOT
install -d -m 755 /usr/local/libexec
base64 -d > /usr/local/libexec/wbox-member <<'WBOXMEMBERB64'
${base64encode(file("${path.module}/scripts/wbox-member.sh"))}
WBOXMEMBERB64
chmod 755 /usr/local/libexec/wbox-member
  EOT

  # ---------------------------------------------------------------------------
  # Boot-time convergence on the published setup script.
  # ---------------------------------------------------------------------------
  selfupdate_setup = <<-EOT
# Written beside the target and renamed into place, never rewritten in place: this block
# normally runs INSIDE the updater it replaces, and bash reads a running script from its
# byte offset, so an in-place rewrite makes the old updater resume mid-line in the new text.
cat > /usr/local/bin/dev-selfupdate.sh.new <<'SELFUPD'
#!/bin/bash
set -uo pipefail
case "$(uname -m)" in
  aarch64) KEY=arm.sh ;;
  x86_64)  KEY=x86.sh ;;
  *) exit 0 ;;
esac
STATE=/var/lib/dev-selfupdate
LOG=/var/log/dev-selfupdate.log
mkdir -p "$STATE"
TMP=$(mktemp); trap 'rm -f "$TMP"' EXIT

# Every apply appends a whole setup run, so only root and adm may read the log. Asserted
# before the first write of every run, which also corrects a file an earlier version left
# 0644 -- in place, without truncating it. logrotate recreates it the same way.
[ -e "$LOG" ] || install -m 0640 -o root -g adm /dev/null "$LOG"
chmod 0640 "$LOG"
chgrp adm "$LOG"

if ! aws s3 cp "s3://ejc3-dev-scripts/user-data/$KEY" "$TMP" --region us-west-1 >/dev/null 2>&1; then
  echo "$(date -Is) fetch failed" >> "$LOG"
  exit 0
fi

NEW=$(sha256sum "$TMP" | awk '{print $1}')
OLD=$(cat "$STATE/sha256" 2>/dev/null || echo none)

if [ "$NEW" = "$OLD" ]; then
  printf 'current %s\n' "$${NEW:0:12}" > "$STATE/status"
  exit 0
fi

echo "$(date -Is) applying $NEW (was $OLD)" >> "$LOG"
if bash "$TMP" >> "$LOG" 2>&1; then
  echo "$NEW" > "$STATE/sha256"
  printf 'UPDATED %s -> %s on %s\n' "$${OLD:0:12}" "$${NEW:0:12}" "$(date -Is)" > "$STATE/status"
else
  printf 'FAILED applying %s on %s -- see /var/log/dev-selfupdate.log\n' "$${NEW:0:12}" "$(date -Is)" > "$STATE/status"
fi
SELFUPD
chmod +x /usr/local/bin/dev-selfupdate.sh.new
mv -f /usr/local/bin/dev-selfupdate.sh.new /usr/local/bin/dev-selfupdate.sh

# The updater's log is rotated like the other system logs and recreated 0640 root:adm.
# Ubuntu's /etc/logrotate.conf supplies the `su root adm` that /var/log's permissions need.
cat > /etc/logrotate.d/dev-selfupdate <<'LOGROTATE'
/var/log/dev-selfupdate.log {
    monthly
    rotate 6
    compress
    delaycompress
    missingok
    notifempty
    create 0640 root adm
}
LOGROTATE
chmod 644 /etc/logrotate.d/dev-selfupdate

# Tighten a log an earlier updater created 0644 now, not at the next boot: this block
# usually runs inside that updater, which is appending to the file as it goes.
if [ -e /var/log/dev-selfupdate.log ]; then
  chmod 0640 /var/log/dev-selfupdate.log
  chgrp adm /var/log/dev-selfupdate.log || echo "WARNING: could not give /var/log/dev-selfupdate.log to group adm"
fi

cat > /etc/systemd/system/dev-selfupdate.service <<'SVC'
[Unit]
Description=Re-apply the codified dev-server setup published to S3
After=network-online.target cloud-init.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=3600
ExecStart=/usr/local/bin/dev-selfupdate.sh

[Install]
WantedBy=multi-user.target
SVC

# Report the result at login. Stays silent on an ordinary no-change boot so the
# banner only speaks up when something actually happened.
cat > /etc/update-motd.d/99-dev-selfupdate <<'MOTD'
#!/bin/sh
S=/var/lib/dev-selfupdate/status
[ -r "$S" ] || exit 0
case "$(cat "$S")" in
  UPDATED*) printf '\n  \033[1;32m*\033[0m dev config %s\n' "$(cat "$S")" ;;
  FAILED*)  printf '\n  \033[1;31m!\033[0m dev config %s\n' "$(cat "$S")" ;;
esac
MOTD
chmod +x /etc/update-motd.d/99-dev-selfupdate

systemctl daemon-reload
systemctl enable dev-selfupdate.service >/dev/null 2>&1 || true

# Seed the checksum with what we are running RIGHT NOW, so the next boot does not
# pointlessly re-apply the very script that just ran.
mkdir -p /var/lib/dev-selfupdate
aws s3 cp "s3://ejc3-dev-scripts/user-data/$(uname -m | sed 's/aarch64/arm/;s/x86_64/x86/').sh" - \
  --region us-west-1 2>/dev/null | sha256sum | awk '{print $1}' \
  > /var/lib/dev-selfupdate/sha256 || true
  EOT
}
