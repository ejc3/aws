#!/usr/bin/env python3
"""dolphin-labs' objects' Worker's secrets (scripts/dolphin-objects-secrets.sh, dolphin-labs#5877), run here for real
against stub `aws` and `npx`: exactly the named secrets, from each environment's own sources, into that environment's
Worker; a missing name, an empty value, a placeholder or a name in two sources refuses before Cloudflare is called; and
the output names secrets, never a value."""
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "dolphin-objects-secrets.sh"

FAKE_AWS = r'''#!/usr/bin/env python3
import os, sys
a = " ".join(sys.argv[1:])
open(os.environ["AWS_LOG"], "a").write("ARGV %s KEY=%s\n" % (a, os.environ.get("AWS_ACCESS_KEY_ID", "-")))
if a.startswith("sts assume-role"):
    print("ASIAFAKEDOLPHIN\tfake-secret-key-0123\tfake-session-token-4567")
    sys.exit(0)
for secret, var in (("workers-stage/dolphin-labs/terraform", "FAKE_STAGE_TF"), ("workers-stage/dolphin-labs", "FAKE_STAGE"),
                    ("vercel-env/dolphin-labs/production", "FAKE_PROD"), ("therundown/api-key", "FAKE_RUNDOWN"),
                    ("dolphin-labs/sync-touch", "FAKE_SYNCTOUCH")):
    if "--secret-id %s " % secret in a + " ":
        value = os.environ.get(var)
        if value is None:
            sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
        print(value)
        sys.exit(0)
if "cloudflare-workers-deploy-token" in a:
    print(os.environ.get("FAKE_CF_TOKEN", "cfat_fake-deploy-token-value-for-the-test-0000000000"))
'''
FAKE_NPX = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["NPX_LOG"], "a").write("ARGV " + " ".join(sys.argv[1:]) + "\n")
open(os.environ["NPX_STDIN"], "w").write(sys.stdin.read())
open(os.path.join(os.environ["HOME"], "wrangler-cwd"), "w").write(os.getcwd())
if os.environ.get("WRANGLER_WRITE_LOGS") != "false":
    sys.exit(1)
if os.environ.get("FAIL_WRANGLER"):
    print("Error: fake-sensitive-cloudflare-error")
    sys.exit(1)
print("Successfully created secret for key: X")
'''

STAGE = {"BALLDONTLIE_API_KEY": "stage-bdl-0123", "CRON_SECRET": "stage-cron-0123", "KV_REST_API_TOKEN": "stage-kv-token-0123",
         "KV_REST_API_URL": "https://stage-kv.example.invalid", "NEXT_PUBLIC_COMEBACK_ALERTS_CFB_ENABLED": "true",
         "NEXT_PUBLIC_COMEBACK_ALERTS_NFL_ENABLED": "true", "SYNC_TOUCH_SECRET": "stage-touch-0123",
         "VERCEL_ENV": "preview", "AUTH_SECRET": "stage-not-for-the-objects-0123"}
STAGE_TF = {"FANTASY_ACCESS_AUD": "stage-aud-0123"}
PROD = {"BALLDONTLIE_API_KEY": "prod-bdl-0123", "CRON_SECRET": "prod-cron-0123", "KV_REST_API_TOKEN": "prod-kv-token-0123",
        "KV_REST_API_URL": "https://prod-kv.example.invalid", "NEXT_PUBLIC_COMEBACK_ALERTS_CFB_ENABLED": "false",
        "NEXT_PUBLIC_COMEBACK_ALERTS_NFL_ENABLED": "true", "AUTH_SECRET": "prod-not-for-the-objects-0123"}
RUNDOWN = {"THERUNDOWN_API_KEY": "prod-rundown-0123", "OTHER": "not-for-the-objects"}
SYNCTOUCH = {"SYNC_TOUCH_SECRET": "prod-touch-0123"}


class LoaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            p = self.tmp / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.npx_log, self.stdin, self.aws_log = self.tmp / "npx.log", self.tmp / "npx.stdin", self.tmp / "aws.log"

    def run_loader(self, environment, **sources):
        env = dict(os.environ, PATH="%s:%s" % (self.tmp, os.environ["PATH"]), NPX_LOG=str(self.npx_log),
                   NPX_STDIN=str(self.stdin), AWS_LOG=str(self.aws_log), AWS_PROFILE="example-profile", HOME=str(self.tmp))
        for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_DEFAULT_PROFILE"):
            env.pop(k, None)
        defaults = {"FAKE_STAGE": STAGE, "FAKE_STAGE_TF": STAGE_TF, "FAKE_PROD": PROD, "FAKE_RUNDOWN": RUNDOWN,
                    "FAKE_SYNCTOUCH": SYNCTOUCH}
        for var, value in {**defaults, **sources}.items():
            if value is None:
                env.pop(var, None)
            else:
                env[var] = value if isinstance(value, str) else json.dumps(value)
        r = subprocess.run(["bash", str(SCRIPT), environment], capture_output=True, text=True, env=env, timeout=60)
        return r, r.stdout + r.stderr

    def test_staging_loads_exactly_the_objects_names_from_staging_containers(self):
        r, out = self.run_loader("staging")
        self.assertEqual(r.returncode, 0, out)
        want = {k: v for k, v in STAGE.items() if k != "AUTH_SECRET"}
        self.assertEqual(json.loads(self.stdin.read_text()), want)
        self.assertIn("secret bulk --name dolphin-objects-stage", self.npx_log.read_text())
        log = self.aws_log.read_text()
        self.assertNotIn("vercel-env/", log)
        self.assertNotIn("therundown/", log)
        self.assertNotIn("sync-touch", log)
        # The Dolphin containers are read with the Dolphin session, never the caller's own credentials.
        for line in log.splitlines():
            if "workers-stage/dolphin-labs" in line:
                self.assertIn("KEY=ASIAFAKEDOLPHIN", line)

    def test_production_loads_the_production_values_therundowns_key_and_the_syncs_bearer(self):
        r, out = self.run_loader("production")
        self.assertEqual(r.returncode, 0, out)
        want = {k: v for k, v in PROD.items() if k != "AUTH_SECRET"}
        want["THERUNDOWN_API_KEY"] = "prod-rundown-0123"
        want["SYNC_TOUCH_SECRET"] = "prod-touch-0123"
        self.assertEqual(json.loads(self.stdin.read_text()), want)
        self.assertIn("secret bulk --name dolphin-objects\n", self.npx_log.read_text())
        log = self.aws_log.read_text()
        self.assertNotIn("workers-stage/", log)
        for line in log.splitlines():
            if "vercel-env/dolphin-labs/production" in line:
                self.assertIn("KEY=-", line)
            if "therundown/api-key" in line or "dolphin-labs/sync-touch" in line:
                self.assertIn("KEY=ASIAFAKEDOLPHIN", line)

    def test_it_prints_names_and_never_a_value_or_the_token(self):
        for environment, values in (("staging", STAGE), ("production", {**PROD, **RUNDOWN, **SYNCTOUCH})):
            r, out = self.run_loader(environment)
            self.assertEqual(r.returncode, 0, out)
            self.assertIn("BALLDONTLIE_API_KEY", out)
            for value in list(values.values()) + ["cfat_fake-deploy-token"]:
                if len(value) > 6:
                    self.assertNotIn(value, out)

    def refused(self, environment, needle, **sources):
        r, out = self.run_loader(environment, **sources)
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn(needle, out)
        self.assertFalse(self.npx_log.exists(), "Cloudflare was called")

    def test_a_missing_name_refuses(self):
        self.refused("production", "no source holds: CRON_SECRET", FAKE_PROD={k: v for k, v in PROD.items() if k != "CRON_SECRET"})
        self.refused("production", "no source holds: SYNC_TOUCH_SECRET", FAKE_SYNCTOUCH={})
        for name in ("CRON_SECRET", "VERCEL_ENV"):
            self.refused("staging", "no source holds: " + name, FAKE_STAGE={k: v for k, v in STAGE.items() if k != name})

    def test_an_empty_value_a_placeholder_or_a_name_in_both_refuses(self):
        self.refused("staging", "empty value for KV_REST_API_URL", FAKE_STAGE={**STAGE, "KV_REST_API_URL": " "})
        self.refused("production", "CRON_SECRET is a placeholder", FAKE_PROD={**PROD, "CRON_SECRET": "[hidden]"})
        self.refused("production", "THERUNDOWN_API_KEY is in more than one source", FAKE_PROD={**PROD, "THERUNDOWN_API_KEY": "x-0123456"})

    def test_production_names_must_come_from_their_own_sources(self):
        self.refused("production", "THERUNDOWN_API_KEY", FAKE_PROD={**PROD, "THERUNDOWN_API_KEY": "stale"},
                     FAKE_RUNDOWN={"OTHER": "unrelated"})
        self.refused("production", "CRON_SECRET", FAKE_PROD={k: v for k, v in PROD.items() if k != "CRON_SECRET"},
                     FAKE_RUNDOWN={**RUNDOWN, "CRON_SECRET": "stale"})
        # Production's bearer is the one the Dolphin functions send, never a copy left in another container.
        self.refused("production", "SYNC_TOUCH_SECRET is in the wrong production source",
                     FAKE_PROD={**PROD, "SYNC_TOUCH_SECRET": "stale-0123"}, FAKE_SYNCTOUCH={})
        self.refused("production", "SYNC_TOUCH_SECRET is in more than one source", FAKE_PROD={**PROD, "SYNC_TOUCH_SECRET": "stale-0123"})

    def test_wrangler_runs_from_a_private_config_directory_and_hides_raw_errors(self):
        r, out = self.run_loader("staging", FAIL_WRANGLER="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("fake-sensitive-cloudflare-error", out)
        self.assertIn("dolphin-objects-stage", out)
        cwd = Path((self.tmp / "wrangler-cwd").read_text())
        self.assertEqual(cwd.parent, self.tmp)
        self.assertFalse(cwd.exists())

    def test_an_empty_deploy_token_refuses_before_wrangler(self):
        self.refused("staging", "cloudflare-workers-deploy-token", FAKE_CF_TOKEN="")

    def test_an_unreadable_source_refuses(self):
        self.refused("production", "could not read therundown/api-key", FAKE_RUNDOWN=None)
        self.refused("production", "could not read dolphin-labs/sync-touch", FAKE_SYNCTOUCH=None)
        self.refused("staging", "could not read workers-stage/dolphin-labs/terraform", FAKE_STAGE_TF=None)

    def test_only_two_environments(self):
        r, out = self.run_loader("preview")
        self.assertEqual(r.returncode, 2, out)


if __name__ == "__main__":
    unittest.main(buffer=True)
