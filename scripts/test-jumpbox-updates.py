#!/usr/bin/env python3
"""jumpbox-updates.tf: both admin boxes take all Ubuntu updates, and each restarts itself on alternate days, only when
an update needs it, no Terraform run is going, and the other admin box is up and healthy (owner, 2026-12-12)."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "jumpbox-updates.tf").read_text()


def reboot_script(parity):
    body = re.search(r'commands\s+= <<-CMD\n(.*?)\n\s+CMD\n', TF, re.S).group(1)
    body = "\n".join(line[6:] if line.startswith("      ") else line for line in body.splitlines())
    body = body.replace("${local.jumpbox_reboot_parity[each.key]}", str(parity))
    body = body.replace('${join(" ", [for name, id in local.jumpbox_update_ids : id if name != each.key])}', "i-other")
    body = body.replace("${var.aws_region}", "us-west-1").replace("$${", "${")
    return body


class RebootTests(unittest.TestCase):
    def run_script(self, parity=0, day=20434, required=True, lock_free=True, tf_running=False, other="running\tok\tok",
                   healthy_from_attempt=1):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            bin_ = d / "bin"
            bin_.mkdir()

            def fake(name, text):
                (bin_ / name).write_text("#!/bin/bash\n" + text)
                (bin_ / name).chmod(0o755)
            fake("date", f'echo {day * 86400 + 3600}\n')
            fake("pgrep", "exit 0\n" if tf_running else "exit 1\n")
            fake("flock", "exit 0\n" if lock_free else "exit 1\n")
            # The other box reports `other` from attempt healthy_from_attempt on, and is down before it.
            fake("aws", f'n=$(( $(cat {d}/aws.n 2>/dev/null || echo 0) + 1 )); echo $n > {d}/aws.n\n'
                        f'if [ $n -ge {healthy_from_attempt} ]; then printf "%s\\n" "{other}"; else echo stopped; fi\n')
            fake("sleep", f'echo "$*" >> {d}/sleeps\n')
            fake("systemd-run", f'echo "REBOOT $*" >> {d}/calls\n')
            run = d / "run"
            run.mkdir()
            if required:
                (run / "reboot-required").write_text("*** System restart required ***\n")
                (run / "reboot-required.pkgs").write_text("linux-image\n")
            script = reboot_script(parity).replace("/var/run/", f"{run}/")
            r = subprocess.run(["bash", "-c", script], env={"PATH": f"{bin_}:/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            rebooted = (d / "calls").exists()
            self.sleeps = (d / "sleeps").read_text().split() if (d / "sleeps").exists() else []
            if rebooted:
                call = (d / "calls").read_text()
                # The reboot runs under the run lock, held until the box goes down.
                self.assertIn("flock -n /var/lib/terraform-run-lock/lock sh -c sleep 30; systemctl reboot", call)
            return r.stdout, rebooted

    def test_reboots_on_its_day_when_required_and_the_other_is_healthy(self):
        out, rebooted = self.run_script(parity=0, day=20434)
        self.assertTrue(rebooted, out)

    def test_never_on_the_other_boxs_day(self):
        out, rebooted = self.run_script(parity=0, day=20435)
        self.assertFalse(rebooted)
        self.assertIn("not this box's day", out)
        out, rebooted = self.run_script(parity=1, day=20435)
        self.assertTrue(rebooted, out)

    def test_not_without_a_required_reboot(self):
        self.assertFalse(self.run_script(required=False)[1])

    def test_not_during_a_terraform_run(self):
        self.assertFalse(self.run_script(lock_free=False)[1])
        self.assertFalse(self.run_script(tf_running=True)[1])

    def test_not_unless_the_other_box_is_running_with_both_checks_ok(self):
        for other in ("stopped\tNone\tNone", "running\timpaired\tok", "running\tok\timpaired", "", "pending\tinitializing\tok"):
            out, rebooted = self.run_script(other=other)
            self.assertFalse(rebooted, other)
            self.assertIn("other admin box is not up", out)
            # 13 attempts 15 minutes apart (10:00 to 13:00 UTC), then it gives up for the day.
            self.assertEqual(self.sleeps, ["900"] * 12)
            self.assertIn("not rebooting today", out)

    def test_a_failed_check_is_retried_and_reboots_once_the_other_box_is_back(self):
        out, rebooted = self.run_script(healthy_from_attempt=3)
        self.assertTrue(rebooted, out)
        self.assertEqual(self.sleeps, ["900", "900"])
        self.assertIn("attempt 2: the other admin box is not up", out)

    def test_it_stops_retrying_once_no_reboot_is_required(self):
        out, rebooted = self.run_script(required=False)
        self.assertFalse(rebooted)
        self.assertEqual(self.sleeps, [])


class TerraformTests(unittest.TestCase):
    def test_the_two_boxes_never_share_a_day(self):
        parity = re.search(r"jumpbox_reboot_parity = \{ jumpbox = (\d), \"jumpbox-2\" = (\d) \}", TF)
        self.assertIsNotNone(parity)
        self.assertNotEqual(parity.group(1), parity.group(2))
        # State Manager refuses an hour range (cron(0 10-13 ...)): one daily start, the retries are in the command.
        self.assertIn('schedule_expression = "cron(0 10 * * ? *)"', TF)
        self.assertNotRegex(TF, r'schedule_expression\s*=\s*"cron\(\S+ \d+-\d+')
        self.assertIn('executionTimeout = "11400"', TF)
        reboot = TF.split('resource "aws_ssm_association" "jumpbox_reboot"', 1)[1]
        self.assertRegex(reboot, r"apply_only_at_cron_interval\s+= true")

    def test_all_updates_are_taken_and_unattended_upgrades_never_reboots(self):
        self.assertIn('Unattended-Upgrade::Allowed-Origins { "$${distro_id}:$${distro_codename}-updates"; };', TF)
        self.assertIn('Unattended-Upgrade::Automatic-Reboot "false";', TF)
        self.assertIn("values = values(local.jumpbox_update_ids)", TF)

    def test_each_box_checks_the_other_not_itself(self):
        self.assertIn("[for name, id in local.jumpbox_update_ids : id if name != each.key]", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
