#!/usr/bin/env python3
"""Offline tests of the disk measurement: what it counts, what it never prints, and that it only reads."""
import base64
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts" / "nextjs-disk-measure.py"
TF = (ROOT / "nextjs-disk-measure.tf").read_text()
SPEC = importlib.util.spec_from_file_location("nextjs_disk_measure", SOURCE)
measure = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = measure
SPEC.loader.exec_module(measure)


def put(root, path, size=8192, age=0):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(os.urandom(size))
    if age:
        os.utime(target, (time.time() - age, time.time() - age))
    return target


class Measure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        old = 30 * 86400
        for path in (
            "home/alice/app/node_modules/pkg/secret-client-name.js",
            "home/alice/app/.git/objects/ab",
            "home/alice/app/.next/cache.bin",
            "home/alice/app/buck-out/v2/art",
            "home/alice/.cache/x/y",
            "home/alice/.claude/projects/p/private-project.jsonl",
            "home/alice/rs/target/debug/lib.rlib",
            "home/alice/docs/target/notes.txt",
            "var/lib/machines/bob/usr/bin/tool",
            "var/lib/nextjs-ct/tmp/bob/scratch",
            "var/lib/nextjs-ct/ndev/bob/instances/i",
            "var/lib/nextjs-ct/base/rootfs",
            "var/log/journal/j",
            "var/log/syslog",
            "swapfile",
            "usr/lib/big",
        ):
            put(self.root, path)
        put(self.root, "home/alice/rs/target/CACHEDIR.TAG", 10)
        for tree, age in (("idle", old), ("busy", 0)):
            put(self.root, f"home/alice/wt/{tree}/.git", 20, old)
            (self.root / f"home/alice/wt/{tree}/.git").write_text(f"gitdir: /home/alice/app/.git/worktrees/{tree}\n")
            put(self.root, f"home/alice/wt/{tree}/main.rs", 8192, age)
            put(self.root, f"home/alice/wt/{tree}/node_modules/new-install.js", 8192)

    def report(self):
        return measure.measure(str(self.root), time.time())

    def test_each_account_is_counted_by_kind_and_place(self):
        rows = self.report()["rows"]
        for kind in ("node_modules", "git", "next-build", "buck-out", "cache", "ai-transcripts", "rust-target", "other",
                     "worktrees-idle-7d", "in:home"):
            self.assertIn(("alice", kind), rows, kind)
        for kind in ("in:container-root", "in:tmp", "in:ndev"):
            self.assertIn(("bob", kind), rows, kind)
        for kind in ("swap", "journal", "var-log", "nextjs-ct", "system"):
            self.assertIn(("host", kind), rows, kind)

    def test_a_target_folder_that_is_not_rusts_is_not_counted_as_rusts(self):
        rows = self.report()["rows"]
        self.assertLess(rows[("alice", "rust-target")], 3 * 8192 + 4096 * 4)

    def test_only_the_worktree_with_no_source_change_in_a_week_is_idle(self):
        rows = self.report()["rows"]
        idle = rows[("alice", "worktrees-idle-7d")]
        self.assertGreaterEqual(idle, 2 * 8192)
        self.assertLess(idle, 2 * 2 * 8192 + 5 * 4096)

    def test_a_work_tree_under_a_cache_keeps_its_kinds(self):
        put(self.root, "home/carol/.cache/trees/t/node_modules/p/i.js", 40000)
        put(self.root, "home/carol/.cache/trees/t/plain", 8192)
        rows = self.report()["rows"]
        self.assertGreaterEqual(rows[("carol", "node_modules")], 40000)
        self.assertLess(rows[("carol", "cache")], 40000)

    def test_only_opencode_under_local_share_is_a_transcript(self):
        put(self.root, "home/carol/.local/share/opencode/storage/s")
        put(self.root, "home/carol/.local/share/pnpm/store/big", 200000)
        rows = self.report()["rows"]
        self.assertLess(rows[("carol", "ai-transcripts")], 100000)
        self.assertGreaterEqual(rows[("carol", "other")], 200000)

    def test_a_busy_worktree_under_a_cache_is_not_idle(self):
        put(self.root, "home/carol/.cache/trees/t/.git", 20, 30 * 86400)
        (self.root / "home/carol/.cache/trees/t/.git").write_text("gitdir: /x/.git/worktrees/t\n")
        put(self.root, "home/carol/.cache/trees/t/main.rs")
        self.assertNotIn(("carol", "worktrees-idle-7d"), self.report()["rows"])

    def test_a_submodule_is_part_of_its_checkout_not_a_worktree(self):
        for path, gitdir in (("home/carol/repo/vendor/lib", "../../.git/modules/lib"),):
            put(self.root, f"{path}/code.c", 8192, 30 * 86400)
            (self.root / path / ".git").write_text(f"gitdir: {gitdir}\n")
        self.assertNotIn(("carol", "worktrees-idle-7d"), self.report()["rows"])

    def test_no_name_below_an_account_is_reported(self):
        report = self.report()
        report["big"] = {}
        said = measure.table(report) + json.dumps(measure.metric_data(report, "i-example"))
        for name in ("secret-client-name", "private-project", "app", "wt", "idle", "main.rs", "docs"):
            self.assertNotRegex(said, rf"(?<![\w-]){re.escape(name)}(?![\w-])")

    def test_host_folders_are_two_deep_and_opaque_places_one(self):
        put(self.root, "srv/somebodys-folder/f")
        put(self.root, "var/lib/some-service/f")
        old, measure.BIG = measure.BIG, 1
        self.addCleanup(setattr, measure, "BIG", old)
        big = self.report()["big"]
        self.assertIn("/srv", big)
        self.assertIn("/var/lib", big)
        self.assertNotIn("somebodys-folder", json.dumps(big))
        self.assertNotIn("some-service", json.dumps(big))

    def test_links_are_not_followed_and_a_hard_link_is_counted_once(self):
        before = self.report()["total"]
        os.symlink(self.root, self.root / "home/alice/loop")
        os.link(self.root / "usr/lib/big", self.root / "usr/lib/big2")
        self.assertLess(self.report()["total"] - before, 4 * 4096)

    def test_a_deleted_file_still_open_is_counted_for_its_process(self):
        path = put(self.root, "held")
        with open(path, "rb") as handle:
            os.unlink(path)
            sizes = measure.deleted_open(os.fstat(handle.fileno()).st_dev)
        self.assertGreaterEqual(sum(sizes.values()), 8192)

    def test_a_run_writes_its_report_and_nothing_else(self):
        def everything():
            return sorted((str(p), p.lstat().st_mtime_ns) for p in self.root.rglob("*") if not p.is_dir())

        before = everything()
        with tempfile.TemporaryDirectory() as out:
            path = os.path.join(out, "state", "last.json")
            subprocess.run([sys.executable, "-I", str(SOURCE), "--root", str(self.root), "--report", path, "--no-publish"],
                           check=True, capture_output=True)
            self.assertIn(["bob", "in:tmp"], [row[:2] for row in json.loads(Path(path).read_text())["rows"]])
        self.assertEqual(everything(), before)

    def test_the_script_has_no_way_to_remove_or_move(self):
        text = SOURCE.read_text()
        self.assertNotRegex(text, r"\b(rmtree|os\.remove|os\.unlink|os\.rmdir|os\.rename|shutil|truncate)\b")
        self.assertEqual(text.count("os.replace("), 1)  # its own report


class Install(unittest.TestCase):
    def rendered(self):
        text = textwrap.dedent(TF.split("disk_measure_install = <<-SH\n", 1)[1].split("\n  SH\n", 1)[0] + "\n")
        data = SOURCE.read_bytes()
        text = re.sub(r'\$\{base64gzip\(file\("[^"]+"\)\)\}', lambda m: base64.b64encode(gzip.compress(data)).decode(), text)
        text = re.sub(r'\$\{filesha256\("[^"]+"\)\}', hashlib.sha256(data).hexdigest(), text)
        text = text.replace("${var.aws_region}", "us-west-1").replace("${local.disk_measure_agent_config}", "{}")
        self.assertNotIn("${", text)
        return text

    def test_the_installer_is_valid_shell_at_idle_priority_and_starts_a_first_run(self):
        text = self.rendered()
        subprocess.run(["sh", "-n"], input=text, text=True, check=True)
        for line in ("Nice=19", "IOSchedulingClass=idle", "nice -n 19 /usr/bin/ionice -c 3",
                     "systemctl start --no-block nextjs-disk-measure.service"):
            self.assertIn(line, text)
        self.assertNotRegex(text, r"apt-get|systemctl (stop|restart|disable|mask)|machinectl")
        self.assertLess(len(text), 60000)

    def test_the_fragment_is_judged_by_what_the_agent_accepted_and_a_busy_hand_run_says_so(self):
        text = self.rendered()
        self.assertIn('accepted=/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.d/file_nextjs-disk.json', text)
        self.assertIn('! cmp -s "$d/agent.json" "$accepted"', text)
        self.assertIn("a measurement is already running", text)
        self.assertIn("--conflict-exit-code 75", text)

    def test_the_alarm_is_at_ten_percent_free_on_the_shared_topic_and_no_data_is_not_healthy(self):
        alarm = TF.split('resource "aws_cloudwatch_metric_alarm" "nextjs_disk_full" {', 1)[1]
        for pattern in (r'metric_name\s+= "disk_used_percent"', r"threshold\s+= 90\n", r'treat_missing_data\s+= "missing"',
                        r"alarm_actions\s+= \[aws_sns_topic\.cost_alerts\.arn\]"):
            self.assertRegex(alarm, pattern)


if __name__ == "__main__":
    unittest.main(buffer=True)
