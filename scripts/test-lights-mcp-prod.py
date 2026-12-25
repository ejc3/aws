#!/usr/bin/env python3
"""lights-mcp-prod.tf: Lights' production MCP Worker has a sign-in application, OAuth storage, container and shared secret of
its own, nothing of staging's. Its sign-in admits whom the production site's page admits: the family allowlist, and anyone
only at the public launch. Its hostname, its public bypass and the site's LIGHTS_MCP_URL wait behind a second switch, off
until the Worker exists. scripts/workers-prod-secrets.sh lights-mcp loads Terraform's container alone, into lights-mcp-prod,
run here for real against stub `aws` and `npx`. No address or secret value is in a file."""
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-mcp-prod.tf").read_text()
PROD = (ROOT / "lights-prod.tf").read_text()
SECRETS = (ROOT / "workers-prod-secrets.tf").read_text()
README = (ROOT / "README.md").read_text()
SCRIPT = ROOT / "scripts" / "workers-prod-secrets.sh"
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), code(text), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


def section(text, heading):
    m = re.search(r"^(#+) %s\n(.*?)(?=^#{1,3} )" % re.escape(heading), text, re.M | re.S)
    assert m, heading
    return m.group(2)


class SwitchTests(unittest.TestCase):
    ROUTED = {("cloudflare_workers_custom_domain", "lights_mcp_prod"),
              ("cloudflare_zero_trust_access_policy", "lights_mcp_prod_public"),
              ("cloudflare_zero_trust_access_application", "lights_mcp_prod_public"),
              ("github_actions_environment_variable", "lights_mcp_prod_url")}

    def test_it_is_at_step_one_and_nothing_is_routed(self):
        # Step 2 is its own one-line change, once the Worker is deployed and has its secrets.
        self.assertRegex(TF, r"(?m)^  lights_mcp_prod_enabled = true$")
        self.assertRegex(TF, r"(?m)^  lights_mcp_prod_routed  = false$")
        self.assertRegex(TF, r"(?m)^  lights_mcp_prod_route\s+= local\.lights_mcp_prod_enabled && local\.lights_mcp_prod_routed$")
        for switch in ("enabled", "routed"):  # no other file may switch it
            self.assertEqual(len(re.findall(r"(?m)^\s*lights_mcp_prod_%s\s*=" % switch, EVERYTHING)), 1)

    def test_every_resource_is_behind_a_switch_and_only_the_routing_behind_the_second(self):
        found = {(k, n): b for k, n, b in re.findall(r'^resource "(\w+)" "(\w+)" \{\n(.*?)^\}', code(TF), re.M | re.S)}
        self.assertTrue(self.ROUTED < set(found))
        for key, body in found.items():
            gates = re.findall(r"(?m)^  count\s+= local\.(lights_mcp_prod_enabled|lights_mcp_prod_route) \? 1 : 0$", body)
            self.assertEqual(gates, ["lights_mcp_prod_route" if key in self.ROUTED else "lights_mcp_prod_enabled"], key)
        self.assertNotRegex(code(TF), r'resource "cloudflare_workers_route"|resource "cloudflare_dns_record"')

    def test_routing_needs_the_first_switch_and_the_sites_open_paths(self):
        out = re.search(r'^output "lights_mcp_prod" \{\n(.*?)^\}', code(TF), re.M | re.S).group(1)
        self.assertIn("condition     = local.lights_mcp_prod_enabled || !local.lights_mcp_prod_routed", out)
        self.assertIn("condition     = !local.lights_mcp_prod_routed || local.lights_prod_bypass", out)

    def test_the_public_bypass_is_for_the_one_host_and_after_it(self):
        self.assertRegex(TF, r'(?m)^  lights_mcp_prod_hostname = "lights-mcp\.dolphin-labs\.dev"$')
        self.assertIn('decision   = "bypass"', block("cloudflare_zero_trust_access_policy", "lights_mcp_prod_public"))
        self.assertEqual(len(re.findall(r'decision\s*=\s*"bypass"', code(TF))), 1)
        for kind in ("cloudflare_zero_trust_access_policy", "cloudflare_zero_trust_access_application"):
            self.assertIn("depends_on = [cloudflare_workers_custom_domain.lights_mcp_prod]", block(kind, "lights_mcp_prod_public"))
        self.assertIn("domain     = local.lights_mcp_prod_hostname", block("cloudflare_zero_trust_access_application", "lights_mcp_prod_public"))
        domain = block("cloudflare_workers_custom_domain", "lights_mcp_prod")
        self.assertIn("service    = local.lights_mcp_prod_worker", domain)
        self.assertRegex(TF, r'(?m)^  lights_mcp_prod_worker\s+= "lights-mcp-prod"')

    def test_the_kv_namespace_is_kept_and_the_deploy_hears_of_it_in_the_main_only_environment(self):
        kv = block("cloudflare_workers_kv_namespace", "lights_mcp_prod_oauth")
        self.assertIn('title      = "lights-mcp-prod-oauth"', kv)
        self.assertIn("prevent_destroy = true", kv)
        for name, variable, value in (
                ("lights_mcp_prod_kv", "LIGHTS_MCP_PROD_KV_ID", "cloudflare_workers_kv_namespace.lights_mcp_prod_oauth[0].id"),
                ("lights_mcp_prod_url", "LIGHTS_MCP_PROD_URL", '"https://${local.lights_mcp_prod_hostname}"')):
            var = block("github_actions_environment_variable", name)
            self.assertIn("provider      = github.dolphin_labs_ci", var)
            self.assertIn("environment   = github_repository_environment.dolphin_labs_cloudflare_deploy.environment", var)
            self.assertIn('variable_name = "%s"' % variable, var)
            self.assertIn("value         = %s" % value, var)
            self.assertEqual(EVERYTHING.count('"%s"' % variable), 1)
        self.assertNotIn("github_actions_environment_secret", TF)


class AccessTests(unittest.TestCase):
    def test_the_sign_in_admits_whom_the_production_page_admits_and_no_service_token(self):
        app = block("cloudflare_zero_trust_access_application", "lights_mcp_prod_oidc")
        for line in ('type       = "saas"', 'auth_type = "oidc"', "app_launcher_visible = false",
                     'redirect_uris = ["https://${local.lights_mcp_prod_hostname}/callback"]',
                     'grant_types   = ["authorization_code_with_pkce"]'):
            self.assertIn(line, app)
        policies = re.search(r"policies = concat\(\n(.*?)\n  \)", app, re.S).group(1)
        self.assertEqual([l.strip() for l in policies.splitlines()], [
            "[{ id = cloudflare_zero_trust_access_policy.cc_games_allowed.id, precedence = 1 }],",
            "[for p in cloudflare_zero_trust_access_policy.lights_prod_public : { id = p.id, precedence = 2 }],",
        ])
        # The page's own two, and the second exists only at the owner's launch.
        page = block("cloudflare_zero_trust_access_application", "lights_prod", PROD)
        self.assertIn("cloudflare_zero_trust_access_policy.cc_games_allowed.id", page)
        self.assertIn("for p in cloudflare_zero_trust_access_policy.lights_prod_public :", page)
        self.assertIn("count      = local.lights_prod_public ? 1 : 0", block("cloudflare_zero_trust_access_policy", "lights_prod_public", PROD))
        self.assertNotRegex(code(TF), r'decision\s*=\s*"allow"|\bemail\s*=')


class SecretTests(unittest.TestCase):
    NAMES = {"ACCESS_CLIENT_ID", "ACCESS_CLIENT_SECRET", "ACCESS_AUTHORIZATION_URL", "ACCESS_TOKEN_URL", "ACCESS_JWKS_URL",
             "ACCESS_ISSUER", "LIGHTS_SITE", "LIGHTS_SERVICE_SECRET"}

    def test_nothing_of_stagings_is_here(self):
        self.assertNotRegex(code(TF), r"lights_mcp_stage|constellation_lights_service|lights_stage|workers-stage")
        stage = (ROOT / "lights-mcp-stage.tf").read_text() + (ROOT / "lights-vision.tf").read_text()
        self.assertNotIn("lights_mcp_prod", stage)

    def test_the_shared_secret_is_productions_own_and_only_in_the_two_production_containers(self):
        secret = block("random_password", "lights_mcp_prod_service")
        self.assertIn("length  = 48", secret)
        self.assertEqual(code(EVERYTHING).count("random_password.lights_mcp_prod_service[0].result"), 2)
        env = re.search(r"lights_prod_worker_env = merge\((.*?)\n  \)", PROD, re.S).group(1)
        self.assertIn("local.lights_mcp_prod_site_secrets,", env)
        self.assertEqual(code(EVERYTHING).count("local.lights_mcp_prod_site_secrets"), 1)

    def test_the_site_takes_tokens_from_step_one_and_hears_the_address_only_once_routed(self):
        site = re.search(r"lights_mcp_prod_site_secrets = merge\((.*?)\n  \)", TF, re.S).group(1)
        self.assertIn("local.lights_mcp_prod_enabled ? { LIGHTS_SERVICE_SECRET = random_password.lights_mcp_prod_service[0].result } : {},", site)
        self.assertIn('local.lights_mcp_prod_route ? { LIGHTS_MCP_URL = "https://${cloudflare_zero_trust_access_application.lights_mcp_prod_public[0].domain}/mcp" } : {},', site)

    def test_the_container_is_the_production_ones_and_holds_the_eight_names(self):
        self.assertIn('"lights-mcp/terraform"   = "Runtime secrets of the lights-mcp-prod Worker', SECRETS)
        pol = block("aws_secretsmanager_secret_policy", "workers_prod", SECRETS)
        self.assertIn("block_public_policy = true", pol)
        self.assertIn('Effect    = "Deny"', pol)
        self.assertIn('"secretsmanager:GetSecretValue"', pol)
        self.assertIn('"secretsmanager:BatchGetSecretValue"', pol)
        self.assertIn('"aws:PrincipalArn" = local.games_mp_admin_principals', pol)
        version = block("aws_secretsmanager_secret_version", "lights_mcp_prod")
        self.assertIn('secret_id = aws_secretsmanager_secret.workers_prod["lights-mcp/terraform"].id', version)
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.workers_prod]", version)
        values = dict(re.findall(r"(?m)^    ([A-Z_]+)\s+= (.+)$", version))
        self.assertEqual(set(values), self.NAMES)
        for name, value in values.items():  # a reference, or a string built only from references
            self.assertRegex(value, r'^(local|cloudflare_|random_password)\S*$|^"\$\{local\.lights_mcp_prod_oidc_base\}/\w+"$|^"https://\$\{local\.lights_prod_hostname\}"$', name)

    def test_no_address_secret_or_id_in_a_file(self):
        mailbox = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
        for name, text in (("lights-mcp-prod.tf", TF), ("README.md", section(README, "Lights production MCP"))):
            self.assertIsNone(mailbox.search(text), name)
            self.assertNotRegex(text, r"cfat_|cfut_|AKIA[0-9A-Z]{16}|-----BEGIN", name)
            self.assertNotRegex(text, r"(?<![\w-])[0-9a-f]{32,}(?![\w-])", name)
            self.assertNotRegex(text, r"(?<![\w.-])\d{12}(?![\w-])", name)


FAKE_AWS = r'''#!/usr/bin/env python3
import os, sys
a = " ".join(sys.argv[1:]) + " "
open(os.environ["AWS_LOG"], "a").write(a + "\n")
if "--secret-id workers-prod/lights-mcp/terraform " in a:
    p = os.environ.get("FAKE_MANAGED")
    if p is None:
        sys.exit(254)
    print(p)
elif "--secret-id cloudflare-workers-deploy-token " in a:
    print("fake-deploy-token-for-the-test")
else:
    sys.exit(3)
'''
FAKE_NPX = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["NPX_LOG"], "a").write(" ".join(sys.argv[1:]) + "\n")
open(os.environ["NPX_STDIN"], "w").write(sys.stdin.read())
print("Successfully created secret for key: X")
'''


class LoaderTests(unittest.TestCase):
    MANAGED = {name: "fake-%s-value-731" % name.lower() for name in SecretTests.NAMES}

    def run_loader(self, managed):
        tmp = Path(tempfile.mkdtemp())
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            p = tmp / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.npx, self.stdin, self.aws = tmp / "npx.log", tmp / "npx.stdin", tmp / "aws.log"
        env = dict(os.environ, PATH="%s:%s" % (tmp, os.environ["PATH"]), NPX_LOG=str(self.npx), NPX_STDIN=str(self.stdin),
                   AWS_LOG=str(self.aws))
        env.pop("FAKE_MANAGED", None)
        if managed is not None:
            env["FAKE_MANAGED"] = managed if isinstance(managed, str) else json.dumps(managed)
        r = subprocess.run(["bash", str(SCRIPT), "lights-mcp"], capture_output=True, text=True, env=env, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def test_it_loads_terraforms_container_alone_into_the_production_worker(self):
        status, out = self.run_loader(self.MANAGED)
        self.assertEqual(status, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), self.MANAGED)
        self.assertIn("secret bulk --name lights-mcp-prod", self.npx.read_text())
        read = re.findall(r"--secret-id (\S+)", self.aws.read_text())
        self.assertEqual(read, ["workers-prod/lights-mcp/terraform", "cloudflare-workers-deploy-token"])
        for value in self.MANAGED.values():
            self.assertNotIn(value, out)

    def test_a_missing_empty_or_foreign_name_loads_nothing(self):
        cases = [None, "{broken", {}, {**self.MANAGED, "SOMEONE_ELSES": "x"}, {**self.MANAGED, "LIGHTS_SITE": " "}]
        cases += [{k: v for k, v in self.MANAGED.items() if k != name} for name in sorted(self.MANAGED)]
        for managed in cases:
            with self.subTest(managed=managed if isinstance(managed, (str, type(None))) else sorted(managed)):
                status, out = self.run_loader(managed)
                self.assertNotEqual(status, 0, out)
                self.assertFalse(self.npx.exists(), "no partial update of the production Worker")


if __name__ == "__main__":
    unittest.main(buffer=True)
