#!/usr/bin/env python3
"""The keys dolphin-labs' two sync switch workflows send (dolphin-labs#9601): production's from Terraform
(dolphin-sync-touch.tf), staging's from scripts/dolphin-sync-stage-key.sh, run here for real against stub `aws`, `gh` and
App token script. Each goes to the main-only `cloudflare-deploy` environment under its own name, from its own container,
and the output names the secret, never its value."""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "dolphin-sync-stage-key.sh"
TF = (ROOT / "dolphin-sync-touch.tf").read_text()

FAKE_AWS = r'''#!/usr/bin/env python3
import os, sys
a = " ".join(sys.argv[1:])
open(os.environ["AWS_LOG"], "a").write("ARGV %s KEY=%s PROFILE=%s\n" % (
    a, os.environ.get("AWS_ACCESS_KEY_ID", "-"), os.environ.get("AWS_PROFILE", "-")))
if a.startswith("sts assume-role"):
    if os.environ.get("FAIL_STS"):
        sys.stderr.write("An error occurred (AccessDenied)\n"); sys.exit(254)
    print("ASIAFAKEDOLPHIN\tfake-secret-key-0123\tfake-session-token-4567")
elif "--secret-id workers-stage/dolphin-labs " in a + " ":
    value = os.environ.get("FAKE_STAGE")
    if value is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    print(value)
else:
    sys.exit("unexpected call")
'''
FAKE_GH = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["GH_LOG"], "a").write("ARGV %s TOKEN=%s\n" % (" ".join(sys.argv[1:]), os.environ.get("GH_TOKEN", "-")))
open(os.environ["GH_STDIN"], "w").write(sys.stdin.read())
if os.environ.get("FAIL_GH"):
    sys.stderr.write("HTTP 403: Resource not accessible by integration\n"); sys.exit(1)
'''
FAKE_APP_TOKEN = r'''#!/usr/bin/env python3
import os, sys
if os.environ.get("FAIL_APP"):
    sys.exit("no App credentials")
open(os.environ["APP_LOG"], "a").write(" ".join(sys.argv[1:]) + "\n")
print("ghs_fake-installation-token-0123")
'''

VALUE = "stage-touch-value-0123456789"
STAGE = {"SYNC_TOUCH_SECRET": VALUE, "AUTH_SECRET": "stage-not-for-github-0123"}


def code(text):
    """Without comment lines."""
    return re.sub(r"(?m)^\s*#.*$", "", text)


class StagingScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin, scripts = self.tmp / "bin", self.tmp / "scripts"
        self.bin.mkdir()
        scripts.mkdir()
        # The script runs the App token script that sits beside it.
        self.script = scripts / SCRIPT.name
        shutil.copy(SCRIPT, self.script)
        for path, body in ((self.bin / "aws", FAKE_AWS), (self.bin / "gh", FAKE_GH),
                           (scripts / "github-app-token.py", FAKE_APP_TOKEN)):
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        self.gh_log, self.gh_stdin = self.tmp / "gh.log", self.tmp / "gh.stdin"
        self.aws_log, self.app_log = self.tmp / "aws.log", self.tmp / "app.log"

    def run_script(self, *args, stage=STAGE, **extra):
        env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]), HOME=str(self.tmp), AWS_LOG=str(self.aws_log),
                   GH_LOG=str(self.gh_log), GH_STDIN=str(self.gh_stdin), APP_LOG=str(self.app_log),
                   AWS_PROFILE="example-profile", GH_TOKEN="a-persons-own-token")
        for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_DEFAULT_PROFILE"):
            env.pop(k, None)
        if stage is not None:
            env["FAKE_STAGE"] = stage if isinstance(stage, str) else json.dumps(stage)
        env.update(extra)
        r = subprocess.run(["bash", str(self.script), *args], capture_output=True, text=True, env=env, timeout=60)
        return r, r.stdout + r.stderr

    def test_the_one_value_goes_to_the_main_only_environment_as_the_app(self):
        r, out = self.run_script()
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(self.gh_stdin.read_text(), VALUE)
        self.assertEqual(self.gh_log.read_text(),
                         "ARGV secret set SYNC_TOUCH_SECRET --repo dolphin-labs-hq/dolphin-labs --env cloudflare-deploy"
                         " TOKEN=ghs_fake-installation-token-0123\n")
        # The App's token reaches that one repository.
        self.assertEqual(self.app_log.read_text(), "dolphin-labs-hq --repos dolphin-labs\n")
        self.assertIn("SYNC_TOUCH_SECRET", out)
        for value in list(STAGE.values()) + ["ghs_fake", "fake-secret-key", "fake-session-token"]:
            self.assertNotIn(value, out)

    def test_it_reads_stagings_container_only_with_the_dolphin_session(self):
        self.run_script()
        reads = [line for line in self.aws_log.read_text().splitlines() if "get-secret-value" in line]
        self.assertEqual(len(reads), 1)
        self.assertIn("--secret-id workers-stage/dolphin-labs ", reads[0])
        self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=-", reads[0])

    def refused(self, needle, **kwargs):
        r, out = self.run_script(**kwargs)
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn(needle, out)
        self.assertFalse(self.gh_log.exists(), "GitHub was called")
        self.assertNotIn(VALUE, out)

    def test_nothing_is_set_without_a_whole_value(self):
        self.refused("could not read workers-stage/dolphin-labs", stage=None)
        self.refused("holds no SYNC_TOUCH_SECRET", stage={"AUTH_SECRET": "x-0123456"})
        self.refused("holds no SYNC_TOUCH_SECRET", stage={"SYNC_TOUCH_SECRET": " "})
        self.refused("is a placeholder", stage={"SYNC_TOUCH_SECRET": "[hidden]"})
        self.refused("not a JSON object", stage=VALUE)
        self.refused("not a JSON object", stage='["%s"]' % VALUE)

    def test_no_session_or_no_app_token_sets_nothing(self):
        self.refused("no session in account", FAIL_STS="1")
        self.assertNotIn("get-secret-value", self.aws_log.read_text())
        self.refused("no App credentials", FAIL_APP="1")

    def test_a_refusal_from_github_fails_the_run_and_shows_it(self):
        r, out = self.run_script(FAIL_GH="1")
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("HTTP 403", out)
        self.assertNotIn("Set SYNC_TOUCH_SECRET", out)

    def test_it_takes_no_argument(self):
        r, out = self.run_script("production")
        self.assertEqual(r.returncode, 2, out)
        self.assertFalse(self.aws_log.exists())


class ProductionTests(unittest.TestCase):
    def test_terraform_sets_productions_own_value_in_the_main_only_environment(self):
        found = re.findall(r'^resource "github_[a-z_]+" "([^"]+)" \{\n(.*?)^\}', TF, re.M | re.S)
        self.assertEqual([name for name, _ in found], ["dolphin_sync_touch_prod"])
        self.assertIn('resource "github_actions_environment_secret" "dolphin_sync_touch_prod"', TF)
        body = found[0][1]
        for line in ("provider        = github.dolphin_labs_ci",
                     "repository      = local.dolphin_labs_ci_repository",
                     "environment     = github_repository_environment.dolphin_labs_cloudflare_deploy.environment",
                     'secret_name     = "PROD_SYNC_TOUCH_SECRET"',
                     "plaintext_value = random_password.dolphin_sync_touch_prod.result",
                     "depends_on = [github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main]"):
            self.assertIn(line, body)

    def test_neither_side_can_send_the_others_value(self):
        self.assertNotIn("workers-stage/", code(TF))
        script = code(SCRIPT.read_text())
        self.assertNotIn("PROD_SYNC_TOUCH_SECRET", script)
        self.assertNotIn("dolphin-labs/sync-touch", script)

    def test_terraform_never_reads_stagings_container(self):
        # Reading it would put every staging secret of the site in state (workers-stage-secrets.tf).
        for path in ROOT.glob("*.tf"):
            for kind, body in re.findall(r'^(data|ephemeral) "aws_secretsmanager_secret_version" "[^"]+" \{\n(.*?)^\}',
                                         path.read_text(), re.M | re.S):
                self.assertNotIn('"workers-stage/dolphin-labs"', body, "%s: %s" % (path.name, kind))


if __name__ == "__main__":
    unittest.main(buffer=True)
