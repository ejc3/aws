#!/usr/bin/env python3
"""Lights' Apple key (lights-apple-key.tf): who may put it and who may read it, and how both loaders use it."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
def code(name):
    return "\n".join(l for l in (ROOT / name).read_text().splitlines() if not l.lstrip().startswith("#"))


TF = code("lights-apple-key.tf")

FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
a = " ".join(sys.argv[1:]) + " "
def give(name):
    p = os.environ.get(name)
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    if p == "DENIED":
        sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
    print(p)
open(os.environ["AWS_LOG"], "a").write(a + "\n")
if "--secret-id lights/apple-key " in a: give("FAKE_APPLE")
elif "/lights/terraform " in a: give("FAKE_MANAGED")
elif "--secret-id browserbase/credentials " in a: give("FAKE_BROWSERBASE")
elif "/owners " in a: print(json.dumps(json.dumps({"LIGHTS_OWNERS_KEY": "cd" * 32})))
elif "cloudflare-workers-deploy-token" in a: print("fake-deploy-token")
else: sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
'''
FAKE_NPX = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["NPX_LOG"], "a").write(" ".join(sys.argv[1:]) + "\n")
open(os.environ["NPX_STDIN"], "w").write(sys.stdin.read())
print("Successfully created secret for key: X")
'''
PEM = "-----BEGIN PRIVATE KEY-----\nZmFrZS1hcHBsZS1rZXktMDEyMw==\n-----END PRIVATE KEY-----\n"
KEY = {"APPLE_KEY_ID": "ABCDE12345", "APPLE_TEAM_ID": "TEAM123456", "APPLE_PRIVATE_KEY": PEM}
APNS = {"APNS_KEY": PEM, "APNS_KEY_ID": "ABCDE12345", "APNS_TEAM_ID": "TEAM123456", "APNS_TOPIC": "dev.example.lights"}
MANAGED = {"LIGHTS_AWS_ACCESS_KEY_ID": "fake-key-id-0123", "LIGHTS_AWS_SECRET_ACCESS_KEY": "fake-secret-4567",
           "LIGHTS_BEDROCK_REGION": "us-west-2", "LIGHTS_BEDROCK_MODEL": "example-model", "LIGHTS_ADMIN_SECRET": "fake-admin-0123",
           "APPLE_BUNDLE_ID": "dev.example.lights", "ACCESS_TEAM_DOMAIN": "https://example.invalid", "ACCESS_AUD": "fake-aud-0123"}
BROWSERBASE = {"BROWSERBASE_API_KEY": "fake-browser-key", "BROWSERBASE_PROJECT_ID": "fake-project"}


class PolicyTests(unittest.TestCase):
    def statement(self, sid):
        m = re.search(r'Sid\s*=\s*"%s"(.*?)(?=\n      \},)' % sid, TF, re.S)
        self.assertIsNotNone(m, sid)
        return m.group(1)

    def test_the_owners_container_may_put_it_and_never_read_it(self):
        s = self.statement("OwnerContainerPutsItAndNeverReadsIt")
        self.assertIn('Action    = ["secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"]', s)
        self.assertIn('{ StringEquals = { "aws:userid" = local.lights_apple_key_owner_session } }', s)
        self.assertIn('lights_apple_key_owner_session = "${aws_iam_role.nextjs_dev.unique_id}:ct-ejc3"', TF)
        self.assertEqual(len(re.findall(r'Effect\s*=\s*"Allow"', TF)), 1)

    def test_only_administration_reads_it(self):
        s = self.statement("OnlyAdministrationCanRead")
        self.assertRegex(s, r'Effect\s*=\s*"Deny"')
        self.assertIn('"secretsmanager:GetSecretValue"', s)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }', s)

    def test_costume_partys_is_reached_by_the_same_people(self):
        """costume-apple-key.tf: the same policies, of its own container."""
        def policy(tf):
            return tf[tf.index("locals {"):]
        self.assertEqual(policy(code("costume-apple-key.tf")), policy(TF).replace("lights_apple_key", "costume_apple_key"))
        self.assertIn('name                    = "costume/apple-key"', code("costume-apple-key.tf"))
        self.assertNotIn("aws_secretsmanager_secret_version", code("costume-apple-key.tf"))

    def test_terraform_holds_no_value(self):
        self.assertNotIn("aws_secretsmanager_secret_version", TF)


class LoaderTests(unittest.TestCase):
    SITES = (("workers-stage-secrets.sh", "lights-stage"), ("workers-prod-secrets.sh", "lights-prod"))

    def managed(self, script, **more):
        """Each site's container, with its own bucket of records (lights-owners.tf)."""
        site = "stage" if "stage" in script else "prod"
        return {**MANAGED, "LIGHTS_CLAIMS_BUCKET": "dolphin-lights-claims-%s-111122223333" % site, "LIGHTS_OWNERS_KEY": "cd" * 32,
                **({"DOLPHIN_ACCOUNTS_KEY": "lights-stage-site-2026-01-02:" + "ef" * 32} if site == "stage" else {}), **more}

    def load(self, script, apple=None, managed=None):
        managed = managed or self.managed(script)
        tmp = Path(tempfile.mkdtemp())
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            (tmp / name).write_text(body)
            (tmp / name).chmod(0o700)
        env = dict(os.environ, PATH="%s:%s" % (tmp, os.environ["PATH"]), AWS_LOG=str(tmp / "aws.log"), NPX_LOG=str(tmp / "npx.log"),
                   NPX_STDIN=str(tmp / "stdin"), FAKE_MANAGED=json.dumps(managed), FAKE_BROWSERBASE=json.dumps(BROWSERBASE))
        env.pop("FAKE_APPLE", None)
        if apple is not None:
            env["FAKE_APPLE"] = apple
        r = subprocess.run(["bash", str(ROOT / "scripts" / script), "lights"], capture_output=True, text=True, env=env, timeout=60)
        sent = json.loads((tmp / "stdin").read_text()) if (tmp / "stdin").exists() else None
        calls = (tmp / "npx.log").read_text() if (tmp / "npx.log").exists() else ""
        return r.returncode, r.stdout + r.stderr, sent, calls

    def test_both_sites_get_the_four_names_and_no_other_from_it(self):
        for script, worker in self.SITES:
            with self.subTest(worker):
                managed = self.managed(script)
                rc, out, sent, calls = self.load(script, json.dumps(KEY))
                self.assertEqual(rc, 0, out)
                self.assertEqual(sent, {**managed, **BROWSERBASE, **APNS})
                self.assertIn("--name " + worker, calls)
                self.assertNotIn("ZmFrZS1hcHBsZS1rZXk", out + calls)

    def test_with_no_value_yet_the_site_loads_without_it(self):
        for script, _ in self.SITES:
            with self.subTest(script):
                rc, out, sent, _ = self.load(script)
                self.assertEqual(rc, 0, out)
                self.assertEqual(sent, {**self.managed(script), **BROWSERBASE})
                self.assertIn("lights/apple-key has no value yet", out)

    def test_anything_else_refuses_the_whole_load(self):
        bad = {"denied": "DENIED", "not json": "x", "extra": json.dumps({**KEY, "MORE": "x"}),
               "short id": json.dumps({**KEY, "APPLE_KEY_ID": "short"}), "not a key": json.dumps({**KEY, "APPLE_PRIVATE_KEY": "secretish"}),
               "missing": json.dumps({k: v for k, v in KEY.items() if k != "APPLE_TEAM_ID"})}
        for script, _ in self.SITES:
            for name, value in bad.items():
                with self.subTest(script=script, case=name):
                    rc, out, sent, _ = self.load(script, value)
                    self.assertNotEqual(rc, 0)
                    self.assertIsNone(sent)
                    self.assertNotIn("secretish", out)
            rc, out, sent, _ = self.load(script, json.dumps(KEY), self.managed(script, APNS_KEY_ID="ABCDE12345"))
            self.assertNotEqual(rc, 0)
            self.assertIsNone(sent)
            self.assertIn("APNS_KEY_ID is in two containers", out)


if __name__ == "__main__":
    unittest.main(buffer=True)
