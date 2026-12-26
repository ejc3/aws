#!/usr/bin/env python3
"""family-practice-trial.tf and its script: it has no right to anything of Family's, and scripts/family-practice-trial.sh, run here for real against
stand-ins, says what was seen, shows no name, and stops the task however it ends. scripts/family-practice-trial.mjs runs against made-up addresses."""
import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-practice-trial.tf").read_text()
SCRIPT, PROGRAM = ROOT / "scripts/family-practice-trial.sh", ROOT / "scripts/family-practice-trial.mjs"
TASK = "arn:aws:ecs:us-west-1:000000000000:task/family-practice-trial/0123abcd"
HOW = {"account": "000000000000", "task_definition": "arn:aws:ecs:us-west-1:000000000000:task-definition/family-practice-trial:1", "subnets": ["example-subnet"], "security_group": "example-group"}
YES = {"trial": "family-practice", "answered": True, "sessionIsTheTask": True, "roleIsTheTrials": True, "form": "arn:aws:sts::<account>:assumed-role/family-practice-trial-task/<the task's id>"}
AWS = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
here, a = Path(os.environ["HERE"]), sys.argv[1:]
open(here / "log", "a").write(os.environ.get("AWS_ACCESS_KEY_ID", "-") + " " + " ".join(a) + "\n")
does = " ".join(a[:2])
if os.environ.get("ERROR_AT") == does: sys.exit("An error occurred (Example) for 000000000000: " + os.environ["ERROR"])
if does == "sts assume-role": print(os.environ.get("SESSION", "ASIAEXAMPLE\texample-key\texample-session"))
elif does == "ecs run-task":
    if os.environ.get("NONE"): print("None")
    else: print(os.environ["TASK_ARN"])
elif does == "ecs wait": sys.exit(255 if os.environ.get("DOWN") else 0)
elif does == "logs get-log-events": print(os.environ["LINE"])
elif does == "ecs describe-tasks": print(os.environ.get("AGENT", "RUNNING"))
elif does == "ecs execute-command":
    if not (os.isatty(0) and os.isatty(1)): sys.exit("Cannot perform start session: EOF")  # as AWS's plugin does
    said = a[a.index("--command") + 1]
    if said.endswith("--version"): print("\x1b[1mStarting session\x1b[0m with SessionId: ecs-execute-command-0abc1def of 000000000000 at 10.0.0.1 for " + "0123abcd" * 4 + "-7\r\n" + os.environ.get("NODE", "v24.1.0"))
    else: print({"shell": "there-is-a-shell-42", "lost": "TargetNotConnected: " + said}.get(os.environ.get("SHELL_IS"), "Unable to start command: fork/exec /bin/sh: no such file or directory"))
elif does != "ecs stop-task": sys.exit("not expected: " + does)
"""


class Setup(unittest.TestCase):
    def test_it_has_no_right_to_anything_and_goes_with_its_switch(self):
        self.assertIn('  family_practice_trial_enabled = !fileexists("${path.root}/family-practice-trial.over")\n', TF)
        for kind, name in re.findall(r'^(?:resource|data) "(\w+)" "(\w+)" \{', TF, re.M):
            body = re.search(r'"%s" "%s" \{\n(.*?)^\}' % (kind, name), TF, re.M | re.S)[1]
            self.assertRegex(body, r"(count|for_each)\s+= .*local\.family_practice_trial_enabled", (kind, name))
            self.assertRegex(body, r"provider\s+= aws\.family\n", (kind, name))
        rights = re.search(r'^resource "aws_iam_role_policy" .*?\{\n(.*?)^\}', TF, re.M | re.S)[1]
        self.assertEqual(set(re.findall(r'"(\w+):\w+"', rights)), {"ssmmessages", "logs"})
        self.assertRegex(TF, r'image\s+= "gcr\.io/distroless/[a-z0-9/-]+@sha256:[0-9a-f]{64}"')
        self.assertNotRegex(TF, r"ingress|secrets?\b.*=|valueFrom")


class Script(unittest.TestCase):
    def run_it(self, line=YES, how=HOW, plugin=True, **more):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            tools = {"aws": AWS, "terraform": "#!/bin/sh\necho '%s'\n" % json.dumps(how), "sleep": "#!/bin/sh\n"} | ({"session-manager-plugin": "#!/bin/sh\n"} if plugin else {})
            for name, body in tools.items():
                (here / name).write_text(body)
                (here / name).chmod(0o700)
            for name in ("bash", "jq", "python3", "env", "tr", "sed"):
                (here / name).symlink_to(shutil.which(name))
            r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60,
                               env={"HERE": tmp, "PATH": tmp, "TASK_ARN": TASK, "LINE": json.dumps(line) if line else "None", **more})
            log = (here / "log").read_text() if (here / "log").exists() else ""
        r.stdout, r.stderr = r.stdout + r.stderr, ""
        self.shown = r.stdout
        for hidden in (*(more["ERROR"].split()[-1:] if "ERROR" in more else ()), "0123abcd", "000000000000", "example-", "0abc1def", "10.0.0.1", "\x1b"):
            self.assertNotIn(hidden, r.stdout + r.stderr)
        started = "ecs run-task" in log and not more.get("NONE") and more.get("ERROR_AT") != "ecs run-task"
        self.assertEqual(log.count("ecs stop-task"), int(started), log)  # however it ends
        if log:
            self.assertTrue(all(l.startswith("ASIAEXAMPLE ") for l in log.splitlines()[1:]), log)
        self.said = re.findall(r"^   AWS said: (.*)$", r.stdout, re.M)
        return r.returncode, re.findall(r"^(\d)\. .*: (YES|NO)$", r.stdout, re.M), r.stderr

    def test_it_says_what_it_saw(self):
        self.assertEqual(self.run_it()[:2], (0, [("1", "YES"), ("2", "YES"), ("3", "YES")]))
        self.assertEqual(self.said, [YES["form"], "Starting session with SessionId: <session> of <account> at <address> for <id>", "v24.1.0",
                                     "Unable to start command: fork/exec /bin/sh: no such file or directory"])
        self.assertEqual(self.run_it({**YES, "sessionIsTheTask": False})[1][0], ("1", "NO"))
        self.assertEqual(self.run_it({**YES, "roleIsTheTrials": False})[1][0], ("1", "NO"))
        self.assertEqual(self.run_it(NODE="fork/exec: no such file or directory")[1], [("1", "YES"), ("2", "NO")])  # and nothing about a shell
        self.assertEqual(self.run_it(SHELL_IS="shell")[1][2], ("3", "NO"))

    def test_no_error_of_aws_s_shows_an_id(self):
        for error, shown in (("subnet-0a1b2c3d4e5f60718", "<subnet>"), ("sg-0a1b2c3d4e5f60718", "<sg>"), ("vpc-0a1b2c3d4e5f60718", "<vpc>"), ("eni-0a1b2c3d4e5f60718", "<eni>"), ("ASIAEXAMPLEEXAMPLE12", "<key>"),
                             ("AKIAEXAMPLEEXAMPLE12", "<key>"), ("AROAEXAMPLEEXAMPLE12", "<key>"), ("AIDAEXAMPLEEXAMPLE12", "<key>"), ("acct_111122223333_x", "acct_<account>_x"), ("1b2c3d4e-0a1b-4c2d-8e3f-0a1b2c3d4e5f", "<request>"), ("198.51.100.7", "<address>"), ("2001:db8:1:2:3:4:5:6", "<address>"), ("2001:db8::7", "<address>")):
            for at in ("sts assume-role", "ecs run-task", "ecs wait", "ecs describe-tasks"):
                code, _, _ = self.run_it(ERROR_AT=at, ERROR=error)
                self.assertNotEqual(code, 0)
                self.assertIn(f"An error occurred (Example) for <account>: {shown}", self.shown, at)
        self.run_it(ERROR_AT="ecs run-task", ERROR="Encoded authorization failure message: example-words_and-more")
        self.assertIn("Encoded authorization failure message: <left out>\n", self.shown)
        self.assertNotEqual(self.run_it({"answered": False, "why": "sts said 403 to 198.51.100.7"})[0], 0)
        self.assertIn("sts said 403 to <address>", self.shown)

    def test_what_it_could_not_see_is_no_answer(self):
        for more, answers in ((dict(line={"answered": False, "why": "sts said 403"}), 0), (dict(line=None), 0), (dict(DOWN="1"), 0), (dict(NONE="1"), 0), (dict(AGENT="PENDING"), 1), (dict(NODE="a dropped line"), 1), (dict(SHELL_IS="lost"), 2),
                              (dict(SESSION="None\tNone\tNone"), 0), (dict(how=None), 0), (dict(plugin=False), 0)):
            code, seen, _ = self.run_it(**more)
            self.assertNotEqual(code, 0, more)
            self.assertEqual(len(seen), answers, more)


class Program(unittest.TestCase):
    """Up to the question itself, which goes to AWS alone. That one was tried once against AWS, when this was written."""

    def test_without_an_answer_it_says_so_and_nothing_else(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(200 if self.path == "/task" else 500)
                self.end_headers()
                self.wfile.write(json.dumps({"TaskARN": TASK}).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        at = f"http://127.0.0.1:{server.server_port}"
        r = subprocess.run(["node", "--input-type=module", "-e", PROGRAM.read_text()], capture_output=True, text=True, timeout=60,
                           env={"PATH": os.environ["PATH"], "ECS_CONTAINER_METADATA_URI_V4": at, "AWS_CONTAINER_CREDENTIALS_FULL_URI": at + "/keys", "TRIAL_WAIT_MS": "0"})
        self.assertEqual(json.loads(r.stdout), {"trial": "family-practice", "answered": False, "why": "keys said 500"}, r.stderr)

    def test_it_fits_into_a_task(self):
        self.assertLess(len(json.dumps(PROGRAM.read_text())), 30_000)  # a task definition may have 64 KB


if __name__ == "__main__":
    unittest.main(buffer=True)
