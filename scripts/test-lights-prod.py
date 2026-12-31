#!/usr/bin/env python3
"""lights-prod.tf: the Lights production site at lights.dolphin-labs.dev. The custom domain, the host's Access application
and the paths that skip Access come in the ORDER's steps, each only after the one before; the paths that skip Access are
exactly the four the Worker gates itself; production's session key, Bedrock user and buckets are its own; the bundle id
reaches both Workers for Sign in with Apple; and scripts/workers-prod-secrets.sh lights loads Terraform's container with
only the two Browserbase names, run here for real against stub `aws` and `npx`."""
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
TF = (ROOT / "lights-prod.tf").read_text()
VISION = (ROOT / "lights-vision.tf").read_text()
SECRETS = (ROOT / "workers-prod-secrets.tf").read_text()
SCRIPT = ROOT / "scripts" / "workers-prod-secrets.sh"
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), code(text), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class SwitchTests(unittest.TestCase):
    def test_the_host_and_worker_are_named_once(self):
        self.assertIn('lights_prod_hostname = "lights.dolphin-labs.dev"', TF)
        self.assertIn('lights_prod_worker   = "lights-prod"', TF)
        self.assertIn('lights_bundle_id = "dev.dolphinlabs.lights"', TF)

    def test_it_is_at_step_three_and_the_launch_is_off(self):
        # Steps 2 and 3 are their own one-line changes, each after the apply before it; the launch is the owner's.
        for switch in ("lights_prod_domain", "lights_prod_bypass"):
            self.assertRegex(TF, r"(?m)^  %s = true$" % switch)
        self.assertRegex(TF, r"(?m)^  lights_prod_public = false$")

    def test_the_domain_and_the_host_application_wait_for_step_two(self):
        self.assertIn("count      = local.lights_prod_domain ? 1 : 0", block("cloudflare_workers_custom_domain", "lights_prod"))
        self.assertIn("count            = local.lights_prod_domain ? 1 : 0",
                      block("cloudflare_zero_trust_access_application", "lights_prod"))
        sub = block("cloudflare_workers_script_subdomain", "lights_prod")
        self.assertIn("enabled          = false", sub)
        self.assertIn("previews_enabled = false", sub)
        # The custom domain only after the Worker's own URLs are off; the host's application after the domain.
        self.assertIn("depends_on = [cloudflare_workers_script_subdomain.lights_prod]",
                      block("cloudflare_workers_custom_domain", "lights_prod"))
        self.assertIn("depends_on = [cloudflare_workers_custom_domain.lights_prod]",
                      block("cloudflare_zero_trust_access_application", "lights_prod"))

    def test_nothing_skips_access_before_step_three_and_the_host_is_the_workers(self):
        for kind in ("cloudflare_zero_trust_access_policy", "cloudflare_zero_trust_access_application"):
            self.assertRegex(block(kind, "lights_prod_open_paths"), r"count\s+= local\.lights_prod_bypass \? 1 : 0")
        app = block("cloudflare_zero_trust_access_application", "lights_prod_open_paths")
        self.assertIn("depends_on = [cloudflare_workers_custom_domain.lights_prod, cloudflare_zero_trust_access_application.lights_prod]", app)
        self.assertIn("condition     = local.lights_prod_domain", app)
        self.assertRegex(block("github_actions_environment_variable", "lights_prod_url"),
                         r"count\s+= local\.lights_prod_bypass \? 1 : 0")


class AccessTests(unittest.TestCase):
    def test_exactly_the_four_paths_the_worker_gates_skip_access(self):
        m = re.search(r"lights_prod_open_paths = \[\n(.*?)\n  \]", TF, re.S)
        paths = re.findall(r'"\$\{local\.lights_prod_hostname\}(/[^"]*)"', m.group(1))
        self.assertEqual(paths, ["/api/v1/*", "/privacy", "/support", "/v/*"])
        policy = block("cloudflare_zero_trust_access_policy", "lights_prod_open_paths")
        self.assertIn('decision   = "bypass"', policy)
        self.assertEqual(code(EVERYTHING).count("cloudflare_zero_trust_access_policy.lights_prod_open_paths[0].id"), 1)
        # /native/login (the email sign-in) and the web page stay behind the host's application.
        self.assertNotIn("native", m.group(1))

    def test_the_host_admits_the_family_the_agents_the_smoke_and_the_erasure_job_and_everyone_only_at_launch(self):
        app = block("cloudflare_zero_trust_access_application", "lights_prod")
        self.assertIn("domain           = local.lights_prod_hostname", app)
        ids = re.findall(r'id = (cloudflare_zero_trust_access_policy\.[\w\[\]"]+)\.id', app)
        self.assertEqual(ids, ["cloudflare_zero_trust_access_policy.cc_games_allowed",
                               "cloudflare_zero_trust_access_policy.workers_stage_agents",
                               "cloudflare_zero_trust_access_policy.lights_prod_smoke",
                               'cloudflare_zero_trust_access_policy.lights_erasure["prod"]'])
        self.assertEqual(re.findall(r"precedence = (\d+)", app), ["1", "2", "3", "4", "5"])
        self.assertIn("[for p in cloudflare_zero_trust_access_policy.lights_prod_public : { id = p.id, precedence = 5 }]", app)
        public = block("cloudflare_zero_trust_access_policy", "lights_prod_public")
        self.assertIn("count      = local.lights_prod_public ? 1 : 0", public)
        self.assertIn('decision   = "allow"', public)

    def test_the_wildcard_previews_application_is_unchanged(self):
        zone = (ROOT / "dolphin-labs-zone.tf").read_text()
        self.assertIn('domain           = "*.dolphin-labs.dev"', zone)
        self.assertNotIn("lights", zone)


class SecretsTests(unittest.TestCase):
    def test_production_has_its_own_key_user_and_buckets(self):
        self.assertIn("length = 32", block("random_bytes", "lights_prod_token_key"))
        # Its own key, written only into production's container; staging's never reaches this file.
        self.assertEqual(code(EVERYTHING).count("random_bytes.lights_prod_token_key.hex"), 1)
        self.assertNotIn("random_bytes.lights_token_key", code(TF))
        self.assertIn('name = "lights-vision-worker-prod"', block("aws_iam_user", "lights_vision_worker_prod"))
        self.assertIn("Statement = local.bedrock_haiku_statements", block("aws_iam_user_policy", "lights_vision_worker_prod"))
        self.assertIn('lights_prod_buckets = ["lights-gear-photos-prod", "lights-receipts-prod", "lights-own-shows-prod", "lights-backups-prod"]', TF)
        bucket = block("cloudflare_r2_bucket", "lights_prod")
        self.assertIn("prevent_destroy = true", bucket)
        self.assertIn("enabled     = false", block("cloudflare_r2_managed_domain", "lights_prod"))

    def test_the_container_holds_what_the_worker_reads_and_only_production_reads_it(self):
        version = block("aws_secretsmanager_secret_version", "lights_prod")
        self.assertIn('secret_id     = aws_secretsmanager_secret.workers_prod["lights/terraform"].id', version)
        self.assertIn('"lights/terraform"       = "Runtime secrets of the lights-prod Worker', SECRETS)
        env = re.search(r"lights_prod_worker_env = merge\((.*?)\n  \)", TF, re.S).group(1)
        for name in ("LIGHTS_TOKEN_KEY", "ACCESS_TEAM_DOMAIN", "APPLE_BUNDLE_ID", "LIGHTS_AWS_ACCESS_KEY_ID",
                     "LIGHTS_AWS_SECRET_ACCESS_KEY", "LIGHTS_BEDROCK_REGION", "LIGHTS_BEDROCK_MODEL", "ACCESS_AUD"):
            self.assertRegex(env, r"\b%s\s+= " % name)
        # The audience is the production host's application, and only once it exists.
        self.assertIn("local.lights_prod_domain ? { ACCESS_AUD = cloudflare_zero_trust_access_application.lights_prod[0].aud } : {}", env)
        # Staging's key never: no staging resource is named in production's container.
        self.assertNotRegex(env, r"lights_vision_worker\.|lights_token_key\.|lights_stage")

    def test_staging_gets_the_same_bundle_id(self):
        version = block("aws_secretsmanager_secret_version", "lights_vision_worker", VISION)
        self.assertRegex(version, r"APPLE_BUNDLE_ID = local\.lights_bundle_id")

    def test_constellation_deploys_production_only_once_its_buckets_and_container_exist(self):
        b = block("github_actions_environment_variable", "lights_prod_enabled")
        self.assertIn('variable_name = "LIGHTS_PROD_ENABLED"', b)
        self.assertIn('value         = "true"', b)
        self.assertNotIn("count", b)
        self.assertIn('environment   = github_repository_environment.workers_deploy_ejc3["constellation"].environment', b)
        self.assertIn("depends_on = [cloudflare_r2_bucket.lights_prod, cloudflare_r2_bucket_lifecycle.lights_prod_backups, aws_secretsmanager_secret_version.lights_prod]", b)

    def test_every_bucket_productions_wrangler_binds_is_made_here(self):
        # constellation apps/lights-web/wrangler.jsonc env.production binds these; a missing one fails its deploy once
        # LIGHTS_PROD_ENABLED is set. The hub's releases and the songs are staging's own buckets, shared.
        buckets = re.search(r"lights_prod_buckets = \[(.*?)\]", TF).group(1)
        for name in ("lights-gear-photos-prod", "lights-receipts-prod", "lights-own-shows-prod", "lights-backups-prod"):
            self.assertIn('"%s"' % name, buckets)

    def test_the_smoke_token_goes_to_constellations_main_only_environment(self):
        for name, secret in (("lights_prod_smoke_id", "PROD_ACCESS_CLIENT_ID"), ("lights_prod_smoke_secret", "PROD_ACCESS_CLIENT_SECRET")):
            b = block("github_actions_environment_secret", name)
            self.assertIn('repository      = "constellation"', b)
            self.assertIn('environment     = github_repository_environment.workers_deploy_ejc3["constellation"].environment', b)
            self.assertIn('secret_name     = "%s"' % secret, b)
        # The output names things, never a value: no key, secret or token in it.
        output = re.search(r'^output "lights_prod" \{\n(.*?)^\}', code(TF), re.M | re.S).group(1)
        value = output.split("value = ", 1)[1]
        self.assertNotRegex(value, r"\.secret\b|client_(id|secret)|\.hex\b|aws_iam_access_key")


FAKE_AWS = r'''#!/usr/bin/env python3
import os, sys
a = " ".join(sys.argv[1:])
open(os.environ["AWS_LOG"], "a").write("ARGV %s KEY=%s\n" % (a, os.environ.get("AWS_ACCESS_KEY_ID", "-")))
if "--secret-id workers-prod/lights/terraform " in a + " ":
    p = os.environ.get("FAKE_MANAGED")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    print(p)
elif "--secret-id browserbase/credentials " in a:
    p = os.environ.get("FAKE_BROWSERBASE")
    if p is None:
        sys.exit(254)
    print(p)
elif "--secret-id lights/tracking-api-key " in a + " ":
    p = os.environ.get("FAKE_TRACKING")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    if p == "DENIED":
        sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
    print(p)
elif "--secret-id lights/apple-key" in a:
    sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
elif "cloudflare-workers-deploy-token" in a:
    print("cfat_fake-deploy-token-value-for-the-test-0000000000")
else:
    sys.exit(3)
'''
FAKE_NPX = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["NPX_LOG"], "a").write("ARGV " + " ".join(sys.argv[1:]) + "\n")
open(os.environ["NPX_STDIN"], "w").write(sys.stdin.read())
print("Successfully created secret for key: X")
'''


class LoaderTests(unittest.TestCase):
    MANAGED = {"LIGHTS_TOKEN_KEY": "ab" * 32, "ACCESS_TEAM_DOMAIN": "https://team.example.com", "ACCESS_AUD": "aud-0123",
               "APPLE_BUNDLE_ID": "dev.example.lights", "LIGHTS_AWS_ACCESS_KEY_ID": "fake-key-id-0123",
               "LIGHTS_AWS_SECRET_ACCESS_KEY": "fake-secret-4567", "LIGHTS_BEDROCK_REGION": "us-west-2",
               "LIGHTS_BEDROCK_MODEL": "example-model"}
    BROWSERBASE = {"BROWSERBASE_API_KEY": "fake-browser-key-938", "BROWSERBASE_PROJECT_ID": "fake-project-938",
                   "SOMEONE_ELSES": "unused-private-938"}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            p = self.tmp / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.log, self.stdin, self.aws_log = self.tmp / "npx.log", self.tmp / "npx.stdin", self.tmp / "aws.log"
        # The loader reads the site file beside itself: run a copy, so these tests say which site holds tracking.
        scripts = self.tmp / "scripts"
        scripts.mkdir()
        for name in (SCRIPT.name, "lights-apple-key.py", "lights-owners.py"):
            shutil.copy(SCRIPT.parent / name, scripts / name)
        self.script, self.site_file = scripts / SCRIPT.name, scripts / "lights-tracking-site.txt"
        self.site_file.write_text("staging\n")

    def run_loader(self, managed=MANAGED, browserbase=BROWSERBASE, tracking=None):
        env = dict(os.environ, PATH="%s:%s" % (self.tmp, os.environ["PATH"]), NPX_LOG=str(self.log),
                   NPX_STDIN=str(self.stdin), AWS_LOG=str(self.aws_log))
        for f in (self.log, self.aws_log):
            f.unlink(missing_ok=True)
        for name, value in (("FAKE_MANAGED", managed), ("FAKE_BROWSERBASE", browserbase), ("FAKE_TRACKING", tracking)):
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value if isinstance(value, str) else json.dumps(value)
        r = subprocess.run(["bash", str(self.script), "lights"], capture_output=True, text=True, env=env, timeout=60)
        return r, r.stdout + r.stderr

    def test_it_loads_terraforms_container_and_two_browserbase_names_into_lights_prod(self):
        r, out = self.run_loader()
        self.assertEqual(r.returncode, 0, out)
        sent = json.loads(self.stdin.read_text())
        self.assertEqual(sent, {**self.MANAGED, "BROWSERBASE_API_KEY": "fake-browser-key-938",
                                "BROWSERBASE_PROJECT_ID": "fake-project-938"})
        self.assertIn("secret bulk --name lights-prod", self.log.read_text())
        self.assertNotIn("-stage", self.log.read_text())
        calls = self.aws_log.read_text()
        self.assertNotIn("workers-stage/", calls)
        self.assertNotIn("sts assume-role", calls, "this account's containers, read with the caller's own credentials")
        for value in (*self.MANAGED.values(), "fake-browser-key-938", "unused-private-938"):
            self.assertNotIn(value, out)

    def test_a_missing_container_or_credential_loads_nothing(self):
        for managed, browserbase in ((None, BROWSERBASE), (MANAGED, None), (MANAGED, "{broken"),
                                     (MANAGED, {"BROWSERBASE_API_KEY": "x"}),
                                     ({**MANAGED, "BROWSERBASE_API_KEY": "twice"}, BROWSERBASE),
                                     # Before step 2 the container has no ACCESS_AUD: the Worker could not verify Access.
                                     ({k: v for k, v in MANAGED.items() if k != "ACCESS_AUD"}, BROWSERBASE),
                                     ({k: v for k, v in MANAGED.items() if k != "ACCESS_TEAM_DOMAIN"}, BROWSERBASE)):
            with self.subTest(managed=managed is not None, browserbase=browserbase):
                if self.log.exists():
                    self.log.unlink()
                r, out = self.run_loader(managed, browserbase)
                self.assertNotEqual(r.returncode, 0, out)
                self.assertFalse(self.log.exists(), "no partial update of the production Worker")

    KEY = "test-tracking-key-0123456789"
    LOADED = {**MANAGED, "BROWSERBASE_API_KEY": "fake-browser-key-938", "BROWSERBASE_PROJECT_ID": "fake-project-938"}

    def tracking_reads(self):
        return [c for c in self.aws_log.read_text().splitlines() if "tracking" in c]

    def test_a_site_file_that_names_neither_site_refuses_the_load(self):
        for text in ("", "both\n", "Production\n", " production\n", "staging production\n", "production\r\n", None):
            with self.subTest(text=text):
                if text is None:
                    self.site_file.unlink()
                else:
                    self.site_file.write_bytes(text.encode())
                r, out = self.run_loader(tracking=self.KEY)
                self.assertEqual(r.returncode, 2, out)
                self.assertIn("must say exactly staging or production", out)
                self.assertFalse(self.aws_log.exists(), "nothing is read")
                self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_when_production_holds_tracking_it_gets_the_key(self):
        self.site_file.write_text("production\n")
        r, out = self.run_loader(tracking=self.KEY)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.LOADED, "LIGHTS_TRACKING_API_KEY": self.KEY})
        self.assertEqual(len(self.tracking_reads()), 1)
        self.assertNotIn(self.KEY, out + self.log.read_text())
        self.assertNotIn("secret delete", out)

    def test_production_loads_without_a_tracking_value_and_refuses_a_denied_read(self):
        self.site_file.write_text("production\n")
        r, out = self.run_loader()
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("lights/tracking-api-key has no value yet", out)
        self.assertEqual(json.loads(self.stdin.read_text()), self.LOADED)
        r, out = self.run_loader(tracking="DENIED")
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("AccessDeniedException", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_when_staging_holds_tracking_production_never_reads_the_key_and_says_how_to_delete_it(self):
        r, out = self.run_loader(tracking=self.KEY)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(self.tracking_reads(), [])
        self.assertEqual(json.loads(self.stdin.read_text()), self.LOADED)
        line = "wrangler secret delete LIGHTS_TRACKING_API_KEY --name lights-prod"
        self.assertEqual(len([l for l in out.splitlines() if line in l]), 1, out)
        self.assertNotIn("delete", self.log.read_text(), "the loader never deletes a name itself")

    def test_the_tracking_name_cannot_come_from_terraform_on_either_setting(self):
        for site in ("staging", "production"):
            with self.subTest(site=site):
                self.site_file.write_text(site + "\n")
                r, out = self.run_loader(managed={**self.MANAGED, "LIGHTS_TRACKING_API_KEY": "from-terraform-0123"}, tracking=self.KEY)
                self.assertNotEqual(r.returncode, 0, out)
                self.assertIn("LIGHTS_TRACKING_API_KEY is in a container", out)
                self.assertFalse(self.log.exists(), "wrangler must not run")


BROWSERBASE = LoaderTests.BROWSERBASE
MANAGED = LoaderTests.MANAGED

if __name__ == "__main__":
    unittest.main(buffer=True)
