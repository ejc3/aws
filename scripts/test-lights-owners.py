#!/usr/bin/env python3
"""lights-owners.tf and scripts/lights-owners.py: the site's user adds, reads and lists records and the job removes one name's, each
in its own site's bucket; the key is made once, never destroyed by a plan, and written to its second copy before the Worker can get
it; production waits for its switch; a loader gives no Worker a key that isn't in the second copy; and the check on a jumpbox, run
here against a stand-in for AWS, tells every right that is missing or too wide, shows no value and leaves nothing behind."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = {p.name: "\n".join(l for l in p.read_text().splitlines() if not l.lstrip().startswith("#")) for p in ROOT.glob("*.tf")}
TF = FILES["lights-owners.tf"]


def block(kind, name="lights_owners"):
    return re.search(r'^resource "%s" "%s" \{\n.*?^\}' % (kind, name), TF, re.M | re.S).group()


def statements(text):
    """[(actions, resource, prefix)] of a jsonencode'd policy."""
    got = []
    for s in re.split(r"\n      \{\n", text)[1:]:
        prefix = re.search(r'StringLike = \{ "s3:prefix" = "([^"]+)" \}', s)
        got.append((re.findall(r'"(s3:\w+)"', re.search(r"Action\s+= (.*)", s).group(1)),
                    re.search(r'Resource\s+= "([^"]+)"', s).group(1), prefix and prefix.group(1)))
        assert re.search(r'Effect\s+= "Allow"', s)
    return got


class TerraformTests(unittest.TestCase):
    def test_the_site_adds_reads_and_lists_and_the_job_removes_one_names_records(self):
        self.assertEqual(statements(block("aws_iam_user_policy", "lights_owners_worker")), [
            (["s3:PutObject", "s3:GetObject"], "arn:aws:s3:::${each.value}/owners/*", None),
            (["s3:ListBucket"], "arn:aws:s3:::${each.value}", "owners/*"),
        ])
        self.assertEqual(statements(block("aws_iam_role_policy", "lights_owners_job")), [
            (["s3:ListBucketVersions"], "arn:aws:s3:::${each.value}", "owners/?*/"),
            (["s3:DeleteObjectVersion"], "arn:aws:s3:::${each.value}/owners/*", None),
        ])
        self.assertRegex(block("aws_iam_user_policy", "lights_owners_worker"), r"user\s+= local\.lights_erasure_sites\[each\.key\]\.user\n")
        self.assertRegex(block("aws_iam_role_policy", "lights_owners_job"), r"role\s+= aws_iam_role\.lights_erasure\[each\.key\]\.id\n")
        self.assertIn('site => "dolphin-lights-claims-${site}-${local.dolphin_account_id}" if on', TF)

    def test_production_waits_for_its_switch_and_everything_goes_by_site(self):
        self.assertRegex(TF, r"(?m)^  lights_owners_prod = false$")
        self.assertIn("for site, on in { stage = true, prod = local.lights_owners_prod } :", TF)
        for body in re.findall(r'^resource "\w+" "\w+" \{\n(.*?)^\}', TF, re.M | re.S):
            self.assertRegex(body, r"(?m)^  for_each\s+= local\.lights_owners_sites$")

    def test_the_key_is_made_once_and_nothing_of_it_is_destroyed(self):
        self.assertIn("length   = 32", block("random_bytes", "lights_owners_key"))
        self.assertNotIn("keepers", TF)
        for kind, name in (("random_bytes", "lights_owners_key"), ("aws_secretsmanager_secret", "lights_owners"), ("aws_secretsmanager_secret_version", "lights_owners")):
            self.assertIn("prevent_destroy = true", block(kind, name))

    def test_the_second_copy_is_administrations_alone_in_two_regions_and_written_first(self):
        self.assertIn("region = local.backup_recovery_region", block("aws_secretsmanager_secret"))
        self.assertIn('backup_recovery_region          = "us-east-1"', FILES["backup-security.tf"])
        self.assertNotIn("aws.dolphin", TF)
        policy = block("aws_secretsmanager_secret_policy")
        self.assertEqual(policy.count('Effect    = "Deny"'), 2)
        self.assertEqual(policy.count('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }'), 2)
        for action in ("GetSecretValue", "BatchGetSecretValue", "PutSecretValue", "DeleteSecret", "RemoveRegionsFromReplication", "PutResourcePolicy"):
            self.assertIn('"secretsmanager:%s"' % action, policy)
        self.assertIn("depends_on    = [aws_secretsmanager_secret_policy.lights_owners]", block("aws_secretsmanager_secret_version"))
        for name, version in (("lights-vision.tf", "lights_vision_worker"), ("lights-prod.tf", "lights_prod")):
            v = re.search(r'^resource "aws_secretsmanager_secret_version" "%s" \{\n.*?^\}' % version, FILES[name], re.M | re.S).group()
            self.assertIn("aws_secretsmanager_secret_version.lights_owners", v.split("depends_on", 1)[1])

    def test_each_key_goes_to_its_own_sites_container_and_nowhere_else(self):
        self.assertEqual(sorted((n, r) for n, t in FILES.items() for r in re.findall(r"local\.lights_owners_secrets.*", t)),
                         [("lights-prod.tf", 'local.lights_owners_secrets, "prod", {}),'), ("lights-vision.tf", 'local.lights_owners_secrets["stage"]))')])
        self.assertEqual([n for n, t in FILES.items() if "random_bytes.lights_owners_key" in t], ["lights-owners.tf"])
        self.assertNotRegex(re.search(r'^output .*', TF, re.M | re.S).group(), r"\.hex|secret_string|lights_owners_secrets")


KEY, OTHER = "cd" * 32, "ef" * 32
# Secrets by name and Region, and a bucket whose policy is dolphin-aws' lights-claims.tf. FAKE_OFF names what is set up wrongly.
FAKE_AWS = r'''#!/usr/bin/env python3
import json, os, sys
a, off, disk = sys.argv[1:], os.environ.get("FAKE_OFF", ""), os.environ["FAKE_DISK"]
who = {"USERKEY": "user", "ADMINKEY": "admin"}.get(os.environ.get("AWS_ACCESS_KEY_ID"), "caller")
open(os.environ["FAKE_LOG"], "a").write("%s %s\n" % (who, " ".join(a)))
arg = lambda n: a[a.index(n) + 1] if n in a else None
def no(code): sys.stderr.write("\nAn error occurred (%s) when calling it\n" % code); sys.exit(254)
def yes(d=None): print(json.dumps(d) if d is not None else ""); sys.exit(0)
if a[0] == "secretsmanager":
    if who != "caller": no("AccessDeniedException")
    v = json.loads(os.environ["FAKE_SECRETS"]).get(arg("--region") + " " + arg("--secret-id"))
    if v is None: no("ResourceNotFoundException")
    if arg("--output") == "text": print(json.dumps(v)); sys.exit(0)
    yes(json.dumps(v))
if a[0] == "sts":
    if off == "no-admin": no("AccessDenied")
    yes({"Credentials": {"AccessKeyId": "ADMINKEY", "SecretAccessKey": "admin-secret", "SessionToken": "admin-token"}})
assert a[0] == "s3api" and arg("--bucket") == "dolphin-lights-claims-stage-111122223333" and arg("--expected-bucket-owner") == "111122223333", a
there = json.load(open(disk)) if os.path.exists(disk) else {}
def keep(): json.dump(there, open(disk, "w"))
op, key = a[1], arg("--key")
if op == "put-object":
    if off == "closed" or (not arg("--if-none-match") and off != "replaces"): no("AccessDenied")
    if arg("--if-none-match") and key in there: no("PreconditionFailed")
    there[key] = open(arg("--body")).read(); keep(); yes({} if off == "no-version" else {"VersionId": "null" if off == "suspended-version" else "v1"})
if op == "get-object":
    if off == "no-read": no("AccessDenied")
    if key not in there: no("AccessDenied" if off == "403-for-none" else "NoSuchKey")
    open(a[a.index("--key") + 2], "w").write(there[key]); yes({})
if op == "list-objects-v2":
    if off == "no-list": no("AccessDenied")
    yes({"Contents": [{"Key": k} for k in there]})
if op == "delete-object":
    if who == "user" and off != ("deletes-version" if arg("--version-id") else "deletes"): no("AccessDenied")
    if arg("--version-id") and who == "admin": there.pop(key); keep()
    sys.exit(0)
if op == "list-object-versions":
    if who != "admin": no("AccessDenied")
    yes({"Versions": [{"Key": k, "VersionId": "v1"} for k in there if k.startswith(arg("--prefix"))]})
sys.exit(3)
'''
FAKE_NPX = '''#!/usr/bin/env python3
import os, sys
open(os.environ["NPX_STDIN"], "w").write(sys.stdin.read())
print("Successfully created secret for key: X")
'''


class Harness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            (self.tmp / name).write_text(body)
            (self.tmp / name).chmod(0o700)

    def container(self, site, **more):
        return {"LIGHTS_CLAIMS_BUCKET": "dolphin-lights-claims-%s-111122223333" % site, "LIGHTS_OWNERS_KEY": KEY, "LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID": "USERKEY",
                "LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY": "user-secret", "LIGHTS_AWS_ACCESS_KEY_ID": "x", "LIGHTS_AWS_SECRET_ACCESS_KEY": "x", "LIGHTS_BEDROCK_REGION": "x",
                "LIGHTS_BEDROCK_MODEL": "x", "LIGHTS_ADMIN_SECRET": "x", "APPLE_BUNDLE_ID": "x", "ACCESS_TEAM_DOMAIN": "x", "ACCESS_AUD": "x",
                **({"DOLPHIN_ACCOUNTS_KEY": "lights-stage-site-2026-01-02:" + "ef" * 32} if site == "stage" else {}), **more}

    def run_it(self, command, site, container, copy=KEY, replica=KEY, off=""):
        for f in ("aws.log", "stdin"):
            (self.tmp / f).unlink(missing_ok=True)
        secrets = {"us-west-1 workers-%s/lights/terraform" % site: container, "us-west-1 cloudflare-workers-deploy-token": "x",
                   "us-west-1 browserbase/credentials": {"BROWSERBASE_API_KEY": "x", "BROWSERBASE_PROJECT_ID": "x"},
                   **{"%s lights/%s/owners" % (r, site): {"LIGHTS_OWNERS_KEY": k} for r, k in (("us-west-1", copy), ("us-east-1", replica)) if k}}
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("AWS_")}, "PATH": "%s:%s" % (self.tmp, os.environ["PATH"]), "FAKE_SECRETS": json.dumps(secrets),
               "FAKE_OFF": off, "FAKE_DISK": str(self.tmp / "disk"), "FAKE_LOG": str(self.tmp / "aws.log"), "NPX_STDIN": str(self.tmp / "stdin")}
        r = subprocess.run(command, capture_output=True, text=True, env=env, timeout=60)
        self.calls = (self.tmp / "aws.log").read_text().splitlines()
        for value in (KEY, OTHER, "user-secret", "admin-secret", "admin-token"):
            self.assertNotIn(value, r.stdout + r.stderr + "\n".join(self.calls))
        return r.returncode, r.stdout + r.stderr


class LoaderTests(Harness):
    def load(self, site, container, **how):
        code, out = self.run_it(["bash", str(ROOT / ("scripts/workers-%s-secrets.sh" % site)), "lights"], site, container, **how)
        sent = self.tmp / "stdin"
        return code, out, json.loads(sent.read_text()) if sent.exists() else None

    def test_a_worker_gets_the_key_that_is_in_the_second_copy_and_no_other(self):
        for site, another in (("stage", "prod"), ("prod", "stage")):
            whole = self.container(site)
            code, out, sent = self.load(site, whole)
            self.assertEqual(code, 0, out)
            self.assertEqual({k: sent[k] for k in whole}, whole)
            for container, how, why in (
                (whole, {"copy": OTHER}, "is not the one in lights/%s/owners" % site),
                (whole, {"copy": None}, "could not read lights/%s/owners in us-west-1: ResourceNotFoundException" % site),
                ({**whole, "LIGHTS_OWNERS_KEY": KEY.upper()}, {"copy": KEY.upper()}, "not 32 bytes as lowercase hex"),
                ({**whole, "LIGHTS_CLAIMS_BUCKET": self.container(another)["LIGHTS_CLAIMS_BUCKET"]}, {}, "not this site's bucket"),
                ({**whole, "LIGHTS_OWNERS_KEY": 123}, {"copy": KEY}, "not 32 bytes as lowercase hex"),
                ({**whole, "LIGHTS_CLAIMS_BUCKET": 123}, {}, "not this site's bucket"),
                ({k: v for k, v in whole.items() if k != "LIGHTS_OWNERS_KEY"}, {}, "one of LIGHTS_CLAIMS_BUCKET and LIGHTS_OWNERS_KEY without the other"),
            ):
                code, out, sent = self.load(site, container, **how)
                self.assertNotEqual(code, 0, why)
                self.assertIn(why, out)
                self.assertIsNone(sent, "wrangler must not run")

    def test_production_loads_without_them_until_its_switch_and_staging_does_not(self):
        without = lambda site: {k: v for k, v in self.container(site).items() if k not in ("LIGHTS_OWNERS_KEY", "LIGHTS_CLAIMS_BUCKET")}
        code, out, sent = self.load("prod", without("prod"))
        self.assertEqual(code, 0, out)
        self.assertNotIn("LIGHTS_OWNERS_KEY", sent)
        self.assertFalse([c for c in self.calls if "/owners" in c])
        code, out, sent = self.load("stage", without("stage"))
        self.assertIn("missing required names: LIGHTS_CLAIMS_BUCKET, LIGHTS_OWNERS_KEY", out)
        self.assertIsNone(sent)

    def test_loaded_refuses_missing_or_non_object_managed(self):
        script = str(ROOT / "scripts/lights-owners.py")
        base_env = {k: v for k, v in os.environ.items() if k != "MANAGED" and not k.startswith("AWS_")}
        r = subprocess.run(["python3", script, "loaded", "stage"], capture_output=True, text=True, env=base_env, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("MANAGED is not set", r.stderr)
        for bad, why in (("[]", "not a JSON object"), ("null", "not a JSON object"), ("{bad", "not JSON")):
            r = subprocess.run(["python3", script, "loaded", "stage"], capture_output=True, text=True, env={**base_env, "MANAGED": bad}, timeout=30)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn(why, r.stderr)


class CheckTests(Harness):
    def check(self, **how):
        code, out = self.run_it(["python3", str(ROOT / "scripts/lights-owners.py"), "check", "stage"], "stage", self.container("stage"), **how)
        disk = self.tmp / "disk"
        self.assertEqual(json.loads(disk.read_text()) if disk.exists() else {}, {}, "something is left in the bucket")
        return code, out

    def test_all_is_well(self):
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertEqual((out.count("ok   "), out.count("NO  ")), (11, 0), out)
        self.assertEqual({c.split()[0] for c in self.calls if " put-object " in c}, {"user"})

    def test_each_thing_that_is_wrong_is_told(self):
        for off, told in (("closed", "adds a record: AccessDenied"), ("no-read", "it reads it: AccessDenied"), ("no-list", "it lists it: AccessDenied"),
                          ("replaces", "writing over it is refused: S3 answered yes"), ("deletes", "deleting it is refused: S3 answered yes"),
                          ("no-version", "the bucket is versioned: put-object returned no VersionId"),
                          ("suspended-version", "the bucket is versioned: put-object returned 'null'"),
                          ("deletes-version", "deleting its version is refused: S3 answered yes"), ("403-for-none", "is NoSuchKey (dolphin-labs' owner-rebuild counts on it): S3 answered AccessDenied")):
            code, out = self.check(off=off)
            self.assertNotEqual(code, 0, off)
            self.assertIn(told, out)

    def test_nothing_is_written_with_a_key_that_differs_or_without_administration(self):
        for how, told in (({"copy": OTHER}, "is not the one in"), ({"replica": OTHER}, "the replica in us-east-1 does not hold the same key"),
                          ({"replica": None}, "could not read lights/stage/owners in us-east-1"), ({"off": "no-admin"}, "nothing was written")):
            code, out = self.check(**how)
            self.assertNotEqual(code, 0)
            self.assertIn(told, out)
            self.assertFalse([c for c in self.calls if "s3api" in c])


if __name__ == "__main__":
    unittest.main(buffer=True)
