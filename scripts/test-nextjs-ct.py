#!/usr/bin/env python3
"""Offline checks for the containerized nextjs box (nextjs-ct.tf, nextjs-ct-user-data.tf, scripts/nextjs-ct/)."""

from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
CT_TF = (ROOT / "nextjs-ct.tf").read_text()
CT_USER_DATA = (ROOT / "nextjs-ct-user-data.tf").read_text()
NEXTJS_DEV_TF = (ROOT / "nextjs-dev.tf").read_text()
SCRIPTS = ROOT / "scripts" / "nextjs-ct"


def block(text, header):
    """The body of the first top-level block whose header line starts with `header`."""
    start = text.index(header)
    depth = 0
    for i in range(text.index("{", start), len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError(f"unterminated block {header}")


class BoxTests(unittest.TestCase):
    def setUp(self):
        self.instance = block(CT_TF, 'resource "aws_instance" "nextjs_ct"')

    def test_box_serves_nothing_before_the_cutover(self):
        # No Elastic IP of its own, and a Name tag that nothing keys on (auto-reboot, alarms, hop aliases and
        # claw-master renewal all look for "nextjs-dev").
        self.assertNotIn('resource "aws_eip"', CT_TF)
        self.assertNotIn('resource "aws_eip_association"', CT_TF)
        self.assertRegex(self.instance, r'Name\s+=\s+local\.nextjs_ct_serving \? "nextjs-dev" : "nextjs-ct"')

    def test_box_shares_the_role_and_security_group(self):
        self.assertIn("aws_iam_instance_profile.nextjs_dev.name", self.instance)
        self.assertIn("aws_security_group.nextjs_dev.id", self.instance)

    def test_containers_cannot_reach_the_real_metadata_service(self):
        self.assertRegex(self.instance, r'http_tokens\s+=\s+"required"')
        self.assertRegex(self.instance, r"http_put_response_hop_limit\s+=\s+1\b")

    def test_root_volume_survives_termination(self):
        self.assertRegex(self.instance, r"delete_on_termination\s+=\s+false")
        self.assertRegex(self.instance, r"encrypted\s+=\s+true")

    def test_online_storage_converges_without_disabling_existing_swap(self):
        subprocess.run(["bash", str(ROOT / "scripts/test-nextjs-root-and-swap.sh")], check=True)

    def test_bootstrap_fetches_its_own_script(self):
        self.assertIn("--bucket ejc3-dev-scripts --key user-data/nextjs-ct.sh", self.instance)
        self.assertIn('key          = "user-data/nextjs-ct.sh"', CT_USER_DATA)
        read = block(NEXTJS_DEV_TF, 'resource "aws_iam_role_policy" "nextjs_dev"')
        self.assertIn("/user-data/nextjs-ct.sh", read)
        self.assertIn("/user-data/nextjs.sh", read)


class CutoverSwitchTests(unittest.TestCase):
    """One value, local.nextjs_ct_serving, moves everything keyed to the nextjs box; on since the cutover (2026-10-20)."""

    def test_switch_is_on(self):
        self.assertIn("nextjs_ct_serving = true", (ROOT / "nextjs-ct-user-data.tf").read_text())

    def test_the_retired_box_is_terminated_and_the_switch_cannot_roll_back(self):
        # Owner, 2026-10-22: "you can terminate retired nextjs". Its root volume is kept (never delete_on_termination).
        self.assertIn("nextjs_dev_retired_box = false", CT_USER_DATA)
        inst = block(NEXTJS_DEV_TF, 'resource "aws_instance" "nextjs_dev"')
        self.assertIn("count = var.enable_nextjs_dev && local.nextjs_dev_retired_box ? 1 : 0", inst)
        self.assertIn("delete_on_termination = false", inst)
        self.assertIn("local.nextjs_dev_retired_box ? 1 : 0", block(CT_TF, 'resource "aws_ec2_instance_state" "nextjs_dev"'))
        assoc = block(NEXTJS_DEV_TF, 'resource "aws_eip_association" "nextjs_dev"')
        self.assertIn("condition     = local.nextjs_ct_serving || local.nextjs_dev_retired_box", assoc)

    def test_everything_keyed_to_the_box_reads_the_live_instance(self):
        self.assertIn("nextjs_live_instance = local.nextjs_ct_serving ? one(aws_instance.nextjs_ct) : one(aws_instance.nextjs_dev)", CT_TF)
        assoc = block(NEXTJS_DEV_TF, 'resource "aws_eip_association" "nextjs_dev"')
        self.assertIn("instance_id   = local.nextjs_live_instance.id", assoc)
        self.assertIn("volume/${local.nextjs_live_instance.root_block_device[0].volume_id}", NEXTJS_DEV_TF)
        alarms = (ROOT / "nextjs-alarms.tf").read_text()
        self.assertNotIn("aws_instance.nextjs_dev", alarms)
        self.assertEqual(alarms.count("local.nextjs_live_instance"), 5)  # no CPU-credit alarm since m7g (2026-11-25)
        self.assertIn("[local.nextjs_live_instance.id]", (ROOT / "agents-md.tf").read_text())
        self.assertIn('Name    = local.nextjs_ct_serving ? "nextjs-dev-retired" : "nextjs-dev"', NEXTJS_DEV_TF)

    def test_address_and_old_box_move_only_after_the_new_box_applied_the_switch(self):
        # Review of #490 (Codex P1): otherwise the EIP moves to a box whose tunnels are still off (cutover), or the
        # old box starts while the new one still holds the tunnels (rollback).
        conv = block(CT_TF, 'resource "terraform_data" "nextjs_ct_converge"')
        self.assertIn("serving  = local.nextjs_ct_serving", conv)
        self.assertIn("scripts/ssm-nextjs-ct-converge.sh", conv)
        self.assertIn("depends_on = [aws_s3_object.nextjs_ct_user_data]", conv)
        self.assertIn("depends_on = [terraform_data.nextjs_ct_converge]", block(CT_TF, 'resource "aws_ec2_instance_state" "nextjs_dev"'))
        self.assertIn("depends_on = [terraform_data.nextjs_ct_converge]", block(NEXTJS_DEV_TF, 'resource "aws_eip_association" "nextjs_dev"'))
        helper = (ROOT / "scripts" / "ssm-nextjs-ct-converge.sh").read_text()
        self.assertIn("flock -w 3600 /run/nextjs-ct-setup.lock true", helper)
        self.assertIn("systemctl start setup-sync.service", helper)
        self.assertIn('jq -r .serving /etc/nextjs-ct/config.json', helper)
        self.assertIn("/usr/local/sbin/nextjs-ct-health || exit 1", helper)
        self.assertIn('cloudflared@$z.service', helper)
        subprocess.run(["bash", "-n", str(ROOT / "scripts" / "ssm-nextjs-ct-converge.sh")], check=True)

    def test_old_box_is_stopped_never_terminated(self):
        state = block(CT_TF, 'resource "aws_ec2_instance_state" "nextjs_dev"')
        self.assertIn('state       = local.nextjs_ct_serving ? "stopped" : "running"', state)
        self.assertRegex(block(NEXTJS_DEV_TF, 'resource "aws_instance" "nextjs_dev"'), r"delete_on_termination\s+=\s+false")


class SelfAssumeTests(unittest.TestCase):
    def test_role_trusts_itself_and_nothing_new(self):
        role = block(NEXTJS_DEV_TF, 'resource "aws_iam_role" "nextjs_dev"')
        self.assertIn('Principal = { Service = "ec2.amazonaws.com" }', role)
        self.assertIn("Principal = { AWS = local.nextjs_dev_role_arn }", role)
        self.assertEqual(role.count("Principal"), 2)
        self.assertIn('role/nextjs-dev-role"', CT_TF)

    def test_identity_grant_is_this_role_only(self):
        grant = block(CT_TF, 'resource "aws_iam_role_policy" "nextjs_ct_self_assume"')
        self.assertIn('Action   = "sts:AssumeRole"', grant)
        self.assertIn("Resource = local.nextjs_dev_role_arn", grant)
        self.assertNotIn('"*"', grant)


class EmbeddedFilesTests(unittest.TestCase):
    def test_every_embedded_file_exists_and_parses(self):
        files = re.findall(r'"(/[^"]+)"\s+=\s+"(scripts/nextjs-ct/[^"]+)"', CT_USER_DATA)
        self.assertTrue(files)
        for dest, src in files:
            path = ROOT / src
            self.assertTrue(path.is_file(), src)
            first = path.read_text().splitlines()[0]
            if "bash" in first:
                subprocess.run(["bash", "-n", str(path)], check=True)
            elif "python3" in first:
                subprocess.run(["python3", "-m", "py_compile", str(path)], check=True)

    def test_files_are_embedded_as_base64_not_templates(self):
        self.assertIn('base64encode(file("${path.module}/${src}"))', CT_USER_DATA)


class FirstBootTests(unittest.TestCase):
    """Review of #487: the first boot must not strand the box, rerun itself, or record a half-done setup."""

    def setUp(self):
        self.instance = block(CT_TF, 'resource "aws_instance" "nextjs_ct"')
        self.script = CT_USER_DATA.split("nextjs_ct_user_data = <<-SCRIPT", 1)[1].split("\nSCRIPT\n", 1)[0]

    def test_bootstrap_retries_the_download_and_passes_its_etag(self):
        self.assertRegex(self.instance, r"for i in \$\(seq 1 120\); do\n\s+if META=\$\(aws s3api get-object")
        self.assertIn('export NEXTJS_CT_ETAG=', self.instance)
        self.assertNotIn("aws s3 cp s3://ejc3-dev-scripts/user-data/nextjs-ct.sh", self.instance)

    def test_setup_sync_is_installed_before_anything_that_can_fail(self):
        timer = self.script.index("systemctl enable --now setup-sync.timer")
        self.assertLess(timer, self.script.index("apt-get"))
        self.assertLess(self.script.index("${local.nextjs_ct_install_files}"), timer)

    def test_aws_cli_install_failure_stops_setup(self):
        self.assertIn('ERROR: the AWS CLI did not install"; exit 1', self.script)

    def run_package_setup(self, missing="", apt_status=0, failed_move=False):
        section = self.script.split("# ---------------------------------------------------------------- base packages\n", 1)[1]
        section = section.split("${local.linux_ip_options_setup}", 1)[0].replace("$${", "${")
        section = section.replace('${join("|", local.nextjs_users)}', 'colin|new-user')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "conf.d"
            section = section.replace("/etc/needrestart/conf.d", str(conf))
            scripts = {
                "dpkg-query": 'case "$3" in "$MISSING") echo unpacked ;; *) echo installed ;; esac',
                "apt-get": 'echo "$*" >> "$LOG"\ntest -s "$CONF" || exit 99\nexit "$APT_STATUS"',
            }
            if failed_move:
                scripts["mv"] = "exit 1"
            for name, code in scripts.items():
                path = root / name
                path.write_text("#!/bin/sh\n" + code + "\n")
                path.chmod(0o755)
            log = root / "apt.log"
            config = conf / "nextjs-containers.conf"
            env = dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", MISSING=missing,
                       APT_STATUS=str(apt_status), LOG=str(log), CONF=str(config))
            result = subprocess.run(["bash", "-uo", "pipefail", "-c", section], env=env, capture_output=True, text=True)
            return result, log.read_text().splitlines() if log.exists() else [], config.read_text() if config.exists() else ""

    def test_config_refresh_with_installed_packages_leaves_apt_idle(self):
        result, calls, guard = self.run_package_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        # Exercise the Perl regex as needrestart does against real unit names.
        check = guard + """
my ($pattern) = keys %{$nrconf{override_rc}};
exit 1 unless defined($pattern) && $nrconf{override_rc}{$pattern} == 0;
for my $unit (qw(systemd-nspawn@colin.service systemd-nspawn@new-user.service systemd-machined.service)) {
    exit 2 unless $unit =~ /$pattern/;
}
exit 3 if 'ssh.service' =~ /$pattern/;
my ($guest) = keys %{$nrconf{override_cont}};
exit 4 unless defined($guest) && $nrconf{override_cont}{$guest} == 0;
exit 5 unless 'new-user' =~ /$guest/ && 'colin' =~ /$guest/ && 'unmanaged' !~ /$guest/;
"""
        subprocess.run(["perl", "-e", check], check=True)

    def test_only_unconfigured_packages_go_to_apt_and_failure_stops_setup(self):
        for apt_status in (0, 12):
            with self.subTest(apt_status=apt_status):
                result, calls, _ = self.run_package_setup("nftables", apt_status)
                self.assertEqual(calls, ["-o DPkg::Lock::Timeout=600 update",
                                         "-o DPkg::Lock::Timeout=600 install -y nftables"])
                self.assertEqual(result.returncode, 1 if apt_status else 0, result.stderr)

    def test_failed_guard_install_stops_setup_before_apt(self):
        result, calls, _ = self.run_package_setup("nftables", failed_move=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])

    def test_etag_is_recorded_only_after_health(self):
        health = self.script.index("/usr/local/sbin/nextjs-ct-health || {")
        self.assertLess(health, self.script.index("/var/lib/nextjs-setup/applied-etag"))
        self.assertRegex(CT_USER_DATA, r'"/usr/local/sbin/nextjs-ct-health"\s+=\s+"scripts/nextjs-ct/nextjs-ct-health"')

    def test_a_run_outside_setup_sync_waits_for_the_lock(self):
        self.assertIn('if [ -z "$${NEXTJS_CT_SETUP_LOCK_HELD:-}" ]; then\n  exec 9>/run/nextjs-ct-setup.lock', self.script)


class HealthTests(unittest.TestCase):
    def run_health(self, missing=(), timer=True, active=True):
        with tempfile.TemporaryDirectory() as d:
            bin_ = Path(d)
            for cmd in ("aws", "jq", "nft", "systemd-nspawn", "machinectl", "debootstrap", "rsync"):
                if cmd not in missing:
                    (bin_ / cmd).write_text("#!/bin/sh\nexit 0\n")
                    (bin_ / cmd).chmod(0o755)
            (bin_ / "systemctl").write_text(f"#!/bin/sh\ncase \"$1 $3\" in 'is-enabled setup-sync.timer') exit {0 if timer else 1} ;; 'is-active setup-sync.timer') exit {0 if active else 1} ;; esac\nexit 0\n")
            (bin_ / "systemctl").chmod(0o755)
            sync = bin_ / "setup-sync"
            sync.write_text("#!/bin/sh\n")
            sync.chmod(0o755)
            text = (SCRIPTS / "nextjs-ct-health").read_text().replace("/usr/local/bin/setup-sync", str(sync))
            (bin_ / "health").write_text(text)
            (bin_ / "health").chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_}:/usr/bin:/bin")
            # The real tools in /usr/bin must not stand in for a missing fake.
            env["PATH"] = str(bin_)
            return subprocess.run(["/bin/bash", str(bin_ / "health")], env=env, capture_output=True, text=True)

    def test_healthy(self):
        r = self.run_health()
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_missing_tool_is_unhealthy(self):
        r = self.run_health(missing=("nft",))
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing:nft", r.stdout)

    def test_disabled_timer_is_unhealthy(self):
        r = self.run_health(timer=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("disabled:setup-sync.timer", r.stdout)


    def test_enabled_but_stopped_timer_is_unhealthy(self):
        r = self.run_health(active=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("inactive:setup-sync.timer", r.stdout)


class SetupSyncTests(unittest.TestCase):
    """The real setup-sync, against a fake aws CLI serving a published script."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="test-nextjs-ct.")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "aws").write_text(f"""#!/bin/bash
case "$1 $2" in
  "s3api head-object") echo '"etag-1"' ;;
  "s3 cp") cp {self.root}/published.sh "$4" ;;
esac
""")
        (self.bin / "aws").chmod(0o755)
        # The log's group is adm on the box; the test user cannot chgrp to it.
        for tool in ("chgrp",):
            (self.bin / tool).write_text("#!/bin/sh\nexit 0\n")
            (self.bin / tool).chmod(0o755)
        sync = (SCRIPTS / "setup-sync").read_text()
        for original, replacement in (("/tmp/", f"{self.root}/"),
                                      ("/var/lib/nextjs-setup", str(self.root / "state")),
                                      ("/var/log/setup-sync.log", str(self.root / "setup.log")),
                                      ("/usr/local/sbin/nextjs-ct-health", str(self.root / "health")),
                                      ("/run/nextjs-ct-setup.lock", str(self.root / "setup.lock"))):
            sync = sync.replace(original, replacement)
        sync = sync.replace("install -m 0640 -o root -g adm", "install -m 0640")
        self.sync = self.root / "setup-sync"
        self.sync.write_text(sync)
        self.sync.chmod(0o755)
        self.etag = self.root / "state" / "applied-etag"

    def run_sync(self, published, health=None):
        (self.root / "published.sh").write_text(published)
        if health is not None:
            (self.root / "health").write_text(f"#!/bin/sh\nexit {health}\n")
            (self.root / "health").chmod(0o755)
        env = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin")
        return subprocess.run([str(self.sync)], env=env, capture_output=True, text=True, timeout=30)

    def test_records_a_healthy_run(self):
        r = self.run_sync("#!/bin/bash\nexit 0\n", health=0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.etag.read_text(), '"etag-1"')

    def test_failed_setup_is_retried(self):
        r = self.run_sync("#!/bin/bash\nexit 3\n")
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.etag.exists())

    def test_failed_health_is_retried(self):
        r = self.run_sync("#!/bin/bash\nexit 0\n", health=1)
        self.assertEqual(r.returncode, 1)
        self.assertIn("health check failed", r.stdout)
        self.assertFalse(self.etag.exists())

    def test_hands_the_script_its_etag_and_the_held_lock(self):
        r = self.run_sync('#!/bin/bash\necho "etag=$NEXTJS_CT_ETAG held=$NEXTJS_CT_SETUP_LOCK_HELD"\n', health=0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('etag="etag-1" held=1', (self.root / "setup.log").read_text())

    def test_a_running_setup_makes_the_tick_wait_for_the_next(self):
        import fcntl
        with open(self.root / "setup.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            r = self.run_sync("#!/bin/bash\nexit 0\n", health=0)
        self.assertEqual(r.returncode, 0)
        self.assertIn("already running", r.stdout)
        self.assertFalse(self.etag.exists())

    def test_refuses_a_script_that_does_not_parse(self):
        r = self.run_sync("#!/bin/bash\nif then\n")
        self.assertEqual(r.returncode, 0)
        self.assertIn("REFUSING", r.stdout)
        self.assertFalse(self.etag.exists())


class AdminKeyTests(unittest.TestCase):
    """Reprovisioning keeps the exact instance public key only for the four accounts the owner uses."""

    def test_owner_key_is_declared_only_for_ejc3_colton_connor_and_colin(self):
        user_data = (ROOT / "nextjs-user-data.tf").read_text()
        key = re.search(r'echo "(ssh-ed25519 \S+ fcvm-ec2)" >> /home/ubuntu/.ssh/authorized_keys',
                        (ROOT / "runner-autoscale.tf").read_text()).group(1)
        self.assertRegex(user_data, rf'(?m)^  nextjs_owner_phone_ssh_key\s*=\s*"{re.escape(key)}"$')
        keys = block(user_data, "nextjs_user_keys = {")
        reference = "local.nextjs_owner_phone_ssh_key"
        users = dict(re.findall(r'(?ms)^    (\w+) = \[(.*?)^    \]', keys))
        self.assertEqual({user for user, entries in users.items() if reference in entries},
                         {"ejc3", "colton", "connor", "colin"})
        self.assertEqual(keys.count(reference), 4)
        restricted = '"no-agent-forwarding ${' + reference + '}"'
        self.assertIn(restricted, users["colton"])
        self.assertIn(restricted, users["connor"])
        self.assertIn(restricted, users["colin"])
        self.assertNotIn(restricted, users["ejc3"])
        self.assertRegex(users["colton"], r'"ssh-ed25519 \S+ colton"')
        machine = (SCRIPTS / "host" / "nextjs-ct-machine").read_text()
        self.assertIn("removed the admin key", machine)


class ProvisionMetadataTimeoutTests(unittest.TestCase):
    """setup restarts nextjs-ct-imds right before provision runs; the CLI's default one-second, one-try metadata
    timeout then misses the first credentials, so provision raises it before its first AWS call."""

    def test_timeout_is_raised_before_the_first_aws_call(self):
        provision = (SCRIPTS / "ct" / "provision").read_text()
        export = provision.index("export AWS_METADATA_SERVICE_TIMEOUT=5 AWS_METADATA_SERVICE_NUM_ATTEMPTS=3")
        first_call = re.search(r"\$\(aws |^\s*aws ", provision, re.M).start()
        self.assertLess(export, first_call)


class BoxAgentNotesTests(unittest.TestCase):
    """Every account's Claude Code gets the box-wide notes (/etc/claude-code/CLAUDE.md): the claw-master proxy is not a
    firewall, the host-side limits are, and a cause is named only once seen. A member's agent once unset HTTPS_PROXY and
    blamed it for a failure it never showed."""

    def test_provision_installs_the_notes_for_claude_code(self):
        provision = (SCRIPTS / "ct" / "provision").read_text()
        self.assertIn('install -m 644 "$SHARED/ct/box-agents.md" /etc/claude-code/CLAUDE.md', provision)
        # Not also installed as an executable helper by the loop over ct/*.
        self.assertIn('case "$f" in *.rules|*.md) continue ;; esac', provision)

    def test_the_notes_say_what_the_proxy_is_and_what_limits_you(self):
        notes = (SCRIPTS / "ct" / "box-agents.md").read_text()
        for phrase in ("`HTTPS_PROXY` is not a firewall", "127.0.0.1", "Do not unset it",
                       "nothing you run inside can change them", "Name a cause only after you have seen it"):
            self.assertIn(phrase, notes)

    def test_the_notes_say_how_to_use_run_cloud_without_leaking_or_overspending(self):
        notes = (SCRIPTS / "ct" / "box-agents.md").read_text()
        for phrase in ("`run-cloud/api-key`", "--inactivity-timeout", "--hard-timeout", "runcloud ios delete",
                       "never touch a session you did not", "never onto a command line"):
            self.assertIn(phrase, notes)


    def test_the_notes_say_the_github_api_is_a_shared_budget(self):
        notes = (SCRIPTS / "ct" / "box-agents.md").read_text()
        for phrase in ("The GitHub API is a shared budget", "gh event listen", "at most once every 10 minutes",
                       "gh api rate_limit", "never a person's token"):
            self.assertIn(phrase, notes)


    def test_the_notes_prefer_a_pooled_merge_queue(self):
        notes = (SCRIPTS / "ct" / "box-agents.md").read_text()
        for phrase in ("Merge through a pooled queue", "split the batch in halves", "a native stack is one unit"):
            self.assertIn(phrase, notes)


class EternalTerminalTests(unittest.TestCase):
    """The phone connects with Eternal Terminal: nextjs-dev ran etserver on 2022, the containers did not, and the phone's
    `etterminal` over ssh exited 127. Each listed account (the owner's, and Connor's since 2026-12-12) gets the pinned
    build and a host port of its own, forwarded to its container alone."""

    def test_the_build_is_pinned_and_checked_and_each_listed_account_gets_its_own_port(self):
        self.assertRegex(CT_USER_DATA, r'eternal_terminal = \{ url = "https://github.com/ejc3/EternalTerminal/releases/download/binaries-7\.x/et-aarch64\.tar\.gz", sha256 = local\.et_release\.sha256\.aarch64, ports = local\.nextjs_ct_et_ports \}')
        self.assertRegex((ROOT / "jumpbox2-user-data.tf").read_text(), r'aarch64 = "[0-9a-f]{64}"\n\s+x86_64  = "[0-9a-f]{64}"')
        self.assertIn("nextjs_ct_et_ports = { ejc3 = 2022, connor = 2023, colin = 2024, colton = 2025 }", CT_USER_DATA)
        provision = (SCRIPTS / "ct" / "provision").read_text()
        self.assertIn('echo "$ET_SHA  $ET_TMP/et.tgz" | sha256sum -c -', provision)
        self.assertIn(".eternal_terminal.ports[$u]", provision)

    def run_provision_et(self, installed_sha=None, missing_pkgs=(), apt_install_exit=0):
        """Run provision's Eternal Terminal block with fake cfg, dpkg-query, apt-get, curl and systemctl in a temp root."""
        import subprocess, tempfile, hashlib
        provision = (SCRIPTS / "ct" / "provision").read_text()
        block = "ET_PORT=" + provision.split("ET_PORT=", 1)[1].split("\n\n# Network", 1)[0]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            root, stubs, dist = tmp / "root", tmp / "stubs", tmp / "dist"
            for d in (root / "usr/bin", root / "usr/local/lib", root / "etc/systemd/system", stubs, dist):
                d.mkdir(parents=True)
            for name in ("et", "etserver", "etterminal"):
                (dist / name).write_text("#!/bin/sh\n")
            subprocess.run(["tar", "czf", str(tmp / "et.tgz"), "-C", str(dist), "et", "etserver", "etterminal"], check=True)
            sha = hashlib.sha256((tmp / "et.tgz").read_bytes()).hexdigest()
            if installed_sha:
                (root / "usr/local/lib/et-installed").write_text(installed_sha.replace("SAME", sha) + "\n")
            missing_case = "|".join(missing_pkgs)
            dpkg_body = (
                f'case "$3" in {missing_case}) exit 1 ;; *) echo "install ok installed" ;; esac\n'
                if missing_case else 'echo "install ok installed"\n'
            )
            apt_body = (
                f'echo "$*" >> {tmp}/apt.log\n'
                f'case "$1" in install) exit {apt_install_exit} ;; *) exit 0 ;; esac\n'
            )
            for name, body in (("curl", f'while [ $# -gt 0 ]; do [ "$1" = -o ] && cp {tmp}/et.tgz "$2"; shift; done\n'),
                               ("dpkg-query", dpkg_body),
                               ("apt-get", apt_body),
                               ("systemctl", f'echo "$*" >> {tmp}/systemctl.log\n')):
                (stubs / name).write_text("#!/bin/bash\n" + body)
                (stubs / name).chmod(0o755)
            for path in ("/usr/bin/", "/usr/local/lib/", "/etc/systemd/system/"):
                block = block.replace(path, f"{root}{path}")
            prelude = (f'U=connor\nwarn() {{ echo "WARN $*"; }}\n'
                       f'cfg() {{ case "$*" in *ports*) echo 2023;; *.url*) echo https://example.org/et.tgz;; '
                       f'*sha256*) echo {sha};; esac; }}\n')
            r = subprocess.run(["bash", "-c", prelude + block], env={"PATH": f"{stubs}:/usr/bin:/bin"},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            log = tmp / "systemctl.log"
            apt_log = tmp / "apt.log"
            return (
                (root / "usr/bin/etserver").exists(),
                log.read_text() if log.exists() else "",
                apt_log.read_text().splitlines() if apt_log.exists() else [],
                r.stdout,
            )

    def test_a_new_build_is_installed_and_the_running_etserver_restarted(self):
        installed, systemctl, apt_calls, out = self.run_provision_et(installed_sha="0" * 64)
        self.assertTrue(installed)
        self.assertEqual(apt_calls, [])
        self.assertIn("enable --now etserver.service", systemctl)
        self.assertEqual(systemctl.count("restart etserver.service"), 1, out)

    def test_the_installed_build_is_not_restarted(self):
        installed, systemctl, apt_calls, _ = self.run_provision_et(installed_sha="SAME")
        self.assertFalse(installed)
        self.assertEqual(apt_calls, [])
        self.assertNotIn("restart", systemctl)

    def test_missing_runtime_libs_refresh_apt_before_install_and_restart_etserver(self):
        installed, systemctl, apt_calls, out = self.run_provision_et(
            installed_sha="SAME", missing_pkgs=("libprotobuf32t64",)
        )
        self.assertFalse(installed)
        self.assertEqual(apt_calls, [
            "update -q",
            "install -y -q --no-install-recommends libprotobuf32t64",
        ])
        self.assertEqual(systemctl.count("restart etserver.service"), 1, out)
        self.assertNotIn("WARN", out)

    def test_failed_runtime_lib_install_warns_without_restarting(self):
        _, systemctl, apt_calls, out = self.run_provision_et(
            installed_sha="SAME", missing_pkgs=("libprotobuf32t64",), apt_install_exit=100
        )
        self.assertEqual(apt_calls, [
            "update -q",
            "install -y -q --no-install-recommends libprotobuf32t64",
        ])
        self.assertIn("WARN Eternal Terminal runtime libraries failed", out)
        self.assertNotIn("restart", systemctl)

    def test_the_ports_cannot_take_ssh_or_the_credential_server(self):
        self.assertIn("length(distinct(values(local.nextjs_ct_et_ports))) == length(local.nextjs_ct_et_ports)", CT_USER_DATA)
        self.assertIn("p >= 1024 && p <= 65535 && !contains([8169], p)", CT_USER_DATA)

    def test_each_port_is_open_in_the_security_group(self):
        sg = (ROOT / "nextjs-dev.tf").read_text()
        for port in (2022, 2023, 2024, 2025):
            self.assertRegex(sg, r"from_port\s+= %d\n\s+to_port\s+= %d\n\s+protocol\s+= \"tcp\"" % (port, port))

    def test_the_firewall_forwards_the_port_from_outside_to_that_container_only(self):
        fw = (SCRIPTS / "host" / "nextjs-ct-firewall").read_text()
        self.assertIn(".eternal_terminal.ports[$u]", fw)
        self.assertIn('iifname != \\"ve-*\\" fib daddr type local tcp dport $ET_PORT dnat to 10.88.$N.2:$ET_PORT', fw)
        self.assertIn('iifname != \\"ve-*\\" oifname \\"$IF\\" ip daddr 10.88.$N.2 tcp dport $ET_PORT ct status dnat accept', fw)

    def test_per_app_admin_vpn_allows_extra_et_ports_to_nextjs_dev_only(self):
        vpn = (ROOT / "per-app-admin-vpn.tf").read_text()
        self.assertIn("distinct(values(local.nextjs_ct_et_ports))", vpn)
        self.assertIn('net.dst.ip in {${aws_eip.nextjs_dev[0].public_ip}} and net.protocol == \\"tcp\\" and net.dst.port in {${join(" ", local.admin_per_app_nextjs_extra_et_ports)}}', vpn)
        allow = block(vpn, 'resource "cloudflare_zero_trust_gateway_policy" "admin_per_app_allow"')
        self.assertIn("traffic     = local.admin_per_app_allow_traffic", allow)
        self.assertIn("identity.email == ${jsonencode(local.browser_manager_owner)}", allow)


if __name__ == "__main__":
    unittest.main(buffer=True)
