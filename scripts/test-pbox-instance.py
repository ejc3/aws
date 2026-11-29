#!/usr/bin/env python3
"""pbox acts on the instance a caller launched, not on whatever holds the slot now (ejc3/aws#621).

`up`'s machine-readable last line carries `id=i-...`, also when the box was launched but did not come up (`failed=...`).
`ip`, `ssh` and `down` take `--instance i-...` and refuse when the slot holds another instance. #1077: `down` requires
the id (alone it only reports what the slot holds), refuses a box with a lease still running unless `--force`, and the
owner's launches tag the box `PboxOwner`: `ip`, `ssh`, `down` and an attaching `up` refuse another owner's box unless
`--force-other-owner`. Offline: the real scripts/parallel-box.sh against a fake `aws`, `ssh` and `sleep`."""
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(os.environ.get("PBOX_SCRIPT", ROOT / "scripts" / "parallel-box.sh"))
POINTER = {"region": "us-east-2", "x86_image": "ami-x86-home", "fallback": {"template": "parallel-box-fallback", "regions": {}}}

# The slot's current instance is $FAKE_STATE ("<instance id>"), launched by $FAKE_BY at $FAKE_LT, owned by $FAKE_OWNER,
# leased until $FAKE_LEASE_UNTIL (epoch). A launch writes i-0new there. Every call is appended to $FAKE_LOG.
FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
a = " ".join(args)
open(os.environ["FAKE_LOG"], "a").write(json.dumps(args) + "\n")
def opt(name):
    return args[args.index(name) + 1] if name in args else ""
sp = os.environ["FAKE_STATE"]
cur = open(sp).read().strip() if os.path.exists(sp) else ""
here = bool(cur) and opt("--region") == "us-east-2"
if "get-parameter" in a:
    print(os.environ["FAKE_POINTER"])
elif "describe-launch-template-versions" in a:
    print("spot")
elif "describe-instances" in a and "--instance-ids" in a and "PboxOwner" in a:
    if os.environ.get("FAKE_TAGS_FAIL"):
        sys.exit(255)
    print("\t".join(os.environ.get(k) or "None" for k in ("FAKE_OWNER", "FAKE_LEASE_UNTIL", "FAKE_BY", "FAKE_LT")))
elif "describe-instances" in a and "PboxOwner" in a:
    print(os.environ.get("FAKE_OWNER") or "None")  # status, by the slot's name
elif "describe-instances" in a and "--instance-ids" in a and "PboxLaunchedBy" in a:
    if os.environ.get("FAKE_BY_FAIL"):
        sys.exit(255)
    print(os.environ.get("FAKE_BY", "None") + "\t" + os.environ.get("FAKE_LT", "2020-01-01T00:00:00+00:00"))
elif "describe-instances" in a and "--instance-ids" in a and "PublicIpAddress" in a:
    print("203.0.113.9" if opt("--instance-ids") == cur and here else "None")
elif "describe-instances" in a and "PublicIpAddress" in a:
    print("203.0.113.9" if here else "None")
elif "describe-instances" in a and "InstanceId" in a:
    print(cur if here else "None")
elif "describe-instances" in a and "AvailabilityZone" in a:
    print("us-east-2c" if here else "None")
elif "describe-instances" in a and "InstanceType" in a:
    print("c8g.48xlarge" if here else "None")
elif "describe-instances" in a:
    print("None")
elif "describe-volumes" in a and "Attachments[0].InstanceId]" in a and "[VolumeId" in a:
    print("vol-1\tin-use\tus-east-2c\t" + cur if here else "vol-1\tavailable\tus-east-2c\tNone")
elif "describe-volumes" in a and "[State," in a:
    print("available\tNone")
elif "describe-volumes" in a and "AvailabilityZone" in a:
    print("us-east-2c")
elif "describe-volumes" in a:
    print("vol-1\t100\tavailable")
elif "describe-instance-types" in a:
    print("192")
elif "describe-spot-price-history" in a:
    print("1.2")
elif "run-instances" in a:
    open(sp, "w").write("i-0new")
    print("i-0new")
elif "terminate-instances" in a:
    print("{}")
else:
    print("None")
'''


class InstanceScoped(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.make("aws", FAKE_AWS)
        self.make("ssh", "#!/bin/sh\nexit 0\n")
        self.make("sleep", "#!/bin/sh\nexit 0\n")
        self.log = self.tmp / "calls"

    def make(self, name, body):
        p = self.tmp / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IXUSR)

    def pbox(self, *args, current=None, **extra):
        if current is not None:
            (self.tmp / "state").write_text(current)
        env = dict(os.environ, PATH=f"{self.tmp}:{os.environ['PATH']}", HOME=str(self.tmp), FAKE_LOG=str(self.log),
                   FAKE_STATE=str(self.tmp / "state"), FAKE_POINTER=json.dumps(POINTER), PBOX_CALLER="job-a",
                   PBOX_OWNER="job-a")
        env.update(extra)
        env.pop("PARALLEL_BOX_REGION", None)
        env.setdefault("MEMBER_BOX_USER", "example-owner")
        r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=120)
        return r.returncode, r.stdout, r.stderr

    def calls(self, word):
        if not self.log.exists():
            return []
        return [c for c in map(json.loads, self.log.read_text().splitlines()) if word in c]

    # ---------------------------------------------------------------------------------------------- up's last line
    def test_up_reports_the_instance_id(self):
        rc, out, err = self.pbox("up", "3", "compute-192")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip().splitlines()[-1],
                         "launched box=3 region=us-east-2 az=us-east-2c type=c8g.48xlarge ip=203.0.113.9 id=i-0new work=persistent")

    def test_a_box_that_never_answers_ssh_still_reports_its_id(self):
        self.make("ssh", "#!/bin/sh\nexit 255\n")
        rc, out, err = self.pbox("up", "3", "compute-192")
        self.assertEqual(rc, 1, err)
        self.assertIn("SSH did not come up", err)
        self.assertIn("--instance i-0new", err)
        self.assertEqual(out.strip().splitlines()[-1],
                         "launched box=3 region=us-east-2 az=us-east-2c type=c8g.48xlarge ip=203.0.113.9 id=i-0new "
                         "work=persistent failed=ssh-timeout")

    def test_a_second_up_of_a_slot_waits_for_the_first_and_reports_the_box_as_running_not_launched(self):
        # #1153: hold the slot's up lock as a concurrent `up` would, then release it once this one is waiting.
        lock = self.tmp / ".cache" / "pbox" / "up-parallel-box-3.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(["flock", str(lock), "sh", "-c", "echo held; read _"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        (self.tmp / "state").write_text("i-0first")   # the first `up` launched this box while holding the lock
        env = dict(os.environ, PATH=f"{self.tmp}:{os.environ['PATH']}", HOME=str(self.tmp), FAKE_LOG=str(self.log),
                   FAKE_STATE=str(self.tmp / "state"), FAKE_POINTER=json.dumps(POINTER), PBOX_CALLER="job-a",
                   PBOX_OWNER="job-a", FAKE_OWNER="job-a", MEMBER_BOX_USER="example-owner")
        env.pop("PARALLEL_BOX_REGION", None)
        second = subprocess.Popen(["bash", str(SCRIPT), "up", "3", "compute-192"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=env)
        self.assertIn("Another 'pbox up' of parallel-box-3 is running on this host; waiting", second.stderr.readline())
        holder.communicate("\n", timeout=120)       # the first `up` finishes
        out, err = second.communicate(timeout=120)
        self.assertEqual(second.returncode, 0, err)
        self.assertIn("launched i-0first while this one waited: it is shared", err)
        self.assertTrue(out.strip().splitlines()[-1].startswith("running box=3 "), out)
        self.assertIn("id=i-0first", out.strip().splitlines()[-1])
        self.assertFalse(self.calls("run-instances"), "the second up launched nothing")

    def test_an_up_that_cannot_open_its_lock_file_still_runs(self):
        lock_dir = self.tmp / ".cache" / "pbox"
        lock_dir.mkdir(parents=True, exist_ok=True)
        (lock_dir / "up-parallel-box-3.lock").mkdir()   # cannot be opened for writing, as a root-owned file could not
        rc, out, err = self.pbox("up", "3", "compute-192")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.strip().splitlines()[-1].startswith("launched box=3 "), out)

    def test_a_re_up_of_ones_own_box_is_not_called_shared(self):
        rc, out, err = self.pbox("up", "3", "compute-192", current="i-0mine", FAKE_OWNER="job-a")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("it is shared", err)
        self.assertTrue(out.strip().splitlines()[-1].startswith("running box=3 "), out)

    def test_up_waits_on_the_instance_it_launched_not_the_slot(self):
        rc, _, err = self.pbox("up", "3", "compute-192")
        self.assertEqual(rc, 0, err)
        by_id = [c for c in self.calls("describe-instances") if "--instance-ids" in c and "i-0new" in c]
        self.assertTrue(by_id, "wait_ready looks the address up by instance id")

    # ---------------------------------------------------------------------------------------------- --instance
    def test_ip_ssh_and_down_refuse_another_instance_in_the_slot(self):
        for cmd in ("ip", "ssh", "down"):
            with self.subTest(cmd=cmd):
                rc, out, err = self.pbox(cmd, "3", "--instance", "i-0aaaaaaaaaaaaaaaa", current="i-0bbbbbbbbbbbbbbbb")
                self.assertEqual(rc, 1, err)
                self.assertIn("refusing: parallel-box-3 holds i-0bbbbbbbbbbbbbbbb now, not i-0aaaaaaaaaaaaaaaa", err)
                self.assertEqual(out, "")
        self.assertEqual(self.calls("terminate-instances"), [])

    def test_a_matching_instance_is_acted_on(self):
        rc, out, err = self.pbox("ip", "3", "--instance=i-0bbbbbbbbbbbbbbbb", current="i-0bbbbbbbbbbbbbbbb")
        self.assertEqual((rc, out.strip()), (0, "203.0.113.9"), err)
        rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", current="i-0bbbbbbbbbbbbbbbb",
                               FAKE_BY="job-b", FAKE_LT="2099-01-01T00:00:00+00:00")
        self.assertEqual(rc, 0, err)
        term = self.calls("terminate-instances")
        self.assertEqual(len(term), 1)
        self.assertEqual(term[0][term[0].index("--instance-ids") + 1], "i-0bbbbbbbbbbbbbbbb")

    def test_a_slot_with_nothing_running_is_refused_too(self):
        rc, _, err = self.pbox("down", "3", "--instance", "i-0aaaaaaaaaaaaaaaa", current="")
        self.assertEqual(rc, 1, err)
        self.assertIn("holds no running instance now", err)

    def test_instance_is_refused_elsewhere_and_malformed(self):
        for args in (("status", "3", "--instance", "i-0aaaaaaaaaaaaaaaa"), ("up", "3", "compute-192", "--instance=i-0aaaaaaaaaaaaaaaa")):
            with self.subTest(args=args):
                rc, _, err = self.pbox(*args)
                self.assertEqual(rc, 1, err)
                self.assertIn("--instance only applies to ip, ssh and down", err)
        rc, _, err = self.pbox("ip", "3", "--instance=")
        self.assertEqual(rc, 1, err)
        self.assertIn("--instance needs an instance id", err)
        rc, _, err = self.pbox("ip", "3", "--instance", "box3")
        self.assertEqual(rc, 1, err)
        self.assertIn("--instance takes an instance id", err)
        rc, _, err = self.pbox("up", "3", "compute-192", "--force")
        self.assertEqual(rc, 1, err)
        self.assertIn("--force only applies to 'down'", err)
        self.assertEqual(self.calls("run-instances"), [])

    # ---------------------------------------------------------------------------------------------- who launched it
    def test_launches_tag_the_launcher_and_the_owner(self):
        self.pbox("up", "3", "compute-192")
        run = self.calls("run-instances")[0]
        spec = [s for s in run if s.startswith("ResourceType=instance,")][0]
        self.assertIn("{Key=PboxLaunchedBy,Value=job-a},{Key=PboxOwner,Value=job-a}", spec)
        src = SCRIPT.read_text()
        self.assertIn('{Key=PboxLaunchedBy,Value=$PBOX_CALLER},{Key=PboxOwner,Value=$PBOX_OWNER}$LEASE_TAG]', src)  # fallback
        self.assertIn('if [ -z "$MEMBER" ]; then\n        EXTRA_TAGS="{Key=PboxLaunchedBy,Value=$PBOX_CALLER},'
                      '{Key=PboxOwner,Value=$PBOX_OWNER}"', src)  # not members: their grant pins the tag keys

    def test_the_owner_defaults_to_the_host_and_the_claude_session_and_takes_overrides(self):
        for env, args, want in (({"PBOX_OWNER": "", "CLAUDE_CODE_SESSION_ID": "abcdef0123456789"}, (), "job-a/abcdef01"),
                                ({"PBOX_OWNER": "", "CLAUDE_CODE_SESSION_ID": ""}, (), "job-a"),
                                ({"PBOX_OWNER": "team x"}, (), "team_x"),
                                ({"PBOX_OWNER": "team-x"}, ("--owner", "mine"), "mine")):
            with self.subTest(env=env, args=args):
                if self.log.exists():
                    self.log.unlink()
                (self.tmp / "state").write_text("")
                self.pbox("up", "3", "compute-192", *args, **env)
                spec = [s for s in self.calls("run-instances")[0] if s.startswith("ResourceType=instance,")][0]
                self.assertIn("{Key=PboxOwner,Value=%s}" % want, spec)

    # ---------------------------------------------------------------------------------------------- down needs the id
    def test_down_without_the_id_reports_the_slot_and_terminates_nothing(self):
        rc, _, err = self.pbox("down", "3", current="i-0bbbbbbbbbbbbbbbb", FAKE_BY="fcvm-arm", FAKE_OWNER="job-b",
                               FAKE_LT="2026-11-25T20:39:19+00:00", FAKE_LEASE_UNTIL="4102444800")
        self.assertEqual(rc, 1, err)
        self.assertIn("needs the instance id; nothing was terminated", err)
        self.assertIn("instance: i-0bbbbbbbbbbbbbbbb   launched: 2026-11-25T20:39:19+00:00   by: fcvm-arm   owner: job-b", err)
        self.assertIn("UTC (", err)  # the lease end
        self.assertIn("--instance i-0bbbbbbbbbbbbbbbb", err)
        for extra in (("--force",), ("--force-other-owner",), ("--force", "--force-other-owner")):
            with self.subTest(extra=extra):
                rc, _, err = self.pbox("down", "3", *extra, current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-a")
                self.assertEqual(rc, 1, err)  # neither force stands in for the id
        self.assertEqual(self.calls("terminate-instances"), [])

    def test_down_of_an_empty_slot_is_already_down(self):
        rc, _, err = self.pbox("down", "3", current="")
        self.assertEqual(rc, 0, err)
        self.assertIn("already down", err)

    # ---------------------------------------------------------------------------------------------- whose box
    def test_ip_ssh_down_and_up_refuse_another_owners_box(self):
        for args in (("ip", "3", "--instance", "i-0bbbbbbbbbbbbbbbb"), ("ssh", "3", "--instance", "i-0bbbbbbbbbbbbbbbb"),
                     ("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb"), ("ip", "3"), ("up", "3", "compute-192")):
            with self.subTest(args=args):
                rc, out, err = self.pbox(*args, current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-b")
                self.assertEqual(rc, 1, err)
                self.assertIn("belongs to job-b, not to job-a", err)
                self.assertEqual(out, "")
        self.assertEqual(self.calls("terminate-instances"), [])
        self.assertEqual([c for c in self.calls("attach-volume")], [])

    def test_force_other_owner_and_an_untagged_box_go_ahead(self):
        for env, extra in (({"FAKE_OWNER": "job-b"}, ("--force-other-owner",)), ({"FAKE_OWNER": "job-a"}, ()), ({}, ())):
            with self.subTest(env=env, extra=extra):
                if self.log.exists():
                    self.log.unlink()
                rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", *extra,
                                       current="i-0bbbbbbbbbbbbbbbb", **env)
                self.assertEqual(rc, 0, err)
                self.assertEqual(len(self.calls("terminate-instances")), 1)
        rc, out, err = self.pbox("ip", "3", "--force-other-owner", current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-b")
        self.assertEqual((rc, out.strip()), (0, "203.0.113.9"), err)

    def test_an_unreadable_owner_refuses(self):
        rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", current="i-0bbbbbbbbbbbbbbbb",
                               FAKE_TAGS_FAIL="1")
        self.assertEqual(rc, 1, err)
        self.assertIn("could not read who owns", err)
        self.assertEqual(self.calls("terminate-instances"), [])
        rc, _, err = self.pbox("status", "3", "--force-other-owner")
        self.assertEqual(rc, 1, err)
        self.assertIn("--force-other-owner only applies to up, ip, ssh and down", err)

    # ---------------------------------------------------------------------------------------------- leases
    def test_its_own_owner_ends_a_leased_box_early_others_need_force(self):
        # A session's own cleanup (`down --instance $ID`) must not leave a leased box billing (#1080 review).
        rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", current="i-0bbbbbbbbbbbbbbbb",
                               FAKE_OWNER="job-a", FAKE_LEASE_UNTIL="4102444800")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.calls("terminate-instances")), 1)
        for env, extra in (({}, ()),  # an untagged box from before the owner tag
                           ({"FAKE_OWNER": "job-b"}, ("--force-other-owner",))):  # taking over another owner's box
            with self.subTest(env=env, extra=extra):
                if self.log.exists():
                    self.log.unlink()
                rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", *extra,
                                       current="i-0bbbbbbbbbbbbbbbb", FAKE_LEASE_UNTIL="4102444800", **env)
                self.assertEqual(rc, 1, err)
                self.assertIn("is leased until", err)
                self.assertIn("add --force", err)
                self.assertEqual(self.calls("terminate-instances"), [])
                rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", "--force", *extra,
                                       current="i-0bbbbbbbbbbbbbbbb", FAKE_LEASE_UNTIL="4102444800", **env)
                self.assertEqual(rc, 0, err)
                self.assertEqual(len(self.calls("terminate-instances")), 1)
        # An ended lease is no lease.
        if self.log.exists():
            self.log.unlink()
        rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", current="i-0bbbbbbbbbbbbbbbb",
                               FAKE_LEASE_UNTIL="1600000000")
        self.assertEqual(rc, 0, err)

    def test_the_no_id_hint_prints_the_command_that_works(self):
        _, _, err = self.pbox("down", "3", current="i-0bbbbbbbbbbbbbbbb", FAKE_LEASE_UNTIL="4102444800")
        self.assertIn("down 3 --instance i-0bbbbbbbbbbbbbbbb --force", err)  # untagged and leased: --force is needed
        _, _, err = self.pbox("down", "3", current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-a", FAKE_LEASE_UNTIL="4102444800")
        self.assertIn("down 3 --instance i-0bbbbbbbbbbbbbbbb\n", err)  # its own owner's lease does not need it

    def test_an_inherited_force_other_owner_does_nothing(self):
        rc, _, err = self.pbox("down", "3", "--instance", "i-0bbbbbbbbbbbbbbbb", current="i-0bbbbbbbbbbbbbbbb",
                               FAKE_OWNER="job-b", FORCE_OTHER_OWNER="1")
        self.assertEqual(rc, 1, err)
        self.assertIn("belongs to job-b", err)
        self.assertEqual(self.calls("terminate-instances"), [])
        rc, out, err = self.pbox("status", "3", current="i-0bbbbbbbbbbbbbbbb", FORCE_OTHER_OWNER="1", OWNER_ARG="x")
        self.assertEqual(rc, 0, err)
        self.assertIn("parallel-box 3:", out)

    def test_refusals_point_to_status_first_and_attach_failure_names_the_id(self):
        _, _, err = self.pbox("up", "3", "compute-192", current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-b")
        self.assertLess(err.index("status"), err.index("--force-other-owner"))
        self.assertIn("Only if you are taking over that box on purpose", err)
        self.assertIn('say "Could not terminate $id either: run $SELF down ${BOX:-} --instance $id"', SCRIPT.read_text())

    def test_status_shows_the_owner(self):
        rc, out, _ = self.pbox("status", "3", current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-a")
        self.assertIn("  owner:  job-a (you)", out)
        rc, out, _ = self.pbox("status", "3", current="i-0bbbbbbbbbbbbbbbb", FAKE_OWNER="job-b")
        self.assertIn("  owner:  job-b\n", out)

    def test_a_members_down_needs_no_id(self):
        # A member's box carries no owner tag (their grant pins the tag keys) and is only ever theirs.
        src = SCRIPT.read_text()
        self.assertIn('if [ -z "$MEMBER" ] && [ -z "$INSTANCE" ]; then', src)
        self.assertIn('[ -n "${1:-}" ] && [ -z "$MEMBER" ] && [ -z "${FORCE_OTHER_OWNER:-}" ] || return 0', src)

    def test_a_caller_name_with_a_space_is_one_field(self):
        # The tag is read back tab-separated, so a space in it must not split the launcher from the launch time.
        self.pbox("up", "3", "compute-192", PBOX_CALLER="job a")
        spec = [s for s in self.calls("run-instances")[0] if s.startswith("ResourceType=instance,")][0]
        self.assertIn("{Key=PboxLaunchedBy,Value=job_a}", spec)
        self.assertIn("IFS=$'\\t' read -r OWN LEASE_AT BY LT_AT", SCRIPT.read_text())

    def test_docs_say_to_carry_the_id(self):
        for f in ("AGENTS.md", "README.md"):
            with self.subTest(f=f):
                text = (ROOT / f).read_text()
                self.assertIn("--instance", text)
                self.assertIn("never re-resolve a slot by name", text)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
