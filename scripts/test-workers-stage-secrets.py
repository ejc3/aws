#!/usr/bin/env python3
"""The staging Workers' secrets kept in AWS (workers-stage-secrets.tf and scripts/workers-stage-secrets.sh): one
administrators-only container per site, Terraform never holding a value of one (dolphin-maps' second container,
workers-stage/dolphin-maps/terraform, is Terraform's own: dolphin-maps-moderation.tf), and a loader that is run here for real
against stub `aws` and `npx` so it passes the JSON through untouched (merging the two containers where a site has both),
refuses a placeholder or a name in both before calling Cloudflare, and prints names, never values. dolphin-labs' second
container, workers-stage/dolphin-labs/terraform (dolphin-labs-stage-fantasy.tf), holds FANTASY_ACCESS_AUD, written from the
hostname-level Access application's aud."""
import json
import os
import shutil
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "workers-stage-secrets.tf").read_text()
SCRIPT = ROOT / "scripts" / "workers-stage-secrets.sh"
SITES = ["colton-games", "costume-accounts", "family-identity", "imagine", "nest-step", "remote-claw"]
# Kept in the Dolphin account (dolphin-labs-hq/dolphin-aws) and read there through OrganizationAccountAccessRole.
DOLPHIN_SITES = ["dolphin-films", "dolphin-labs", "dolphin-maps"]
DOLPHIN_ROLE = "arn:aws:iam::484888470752:role/OrganizationAccountAccessRole"
ALL_TF = "\n".join(p.read_text() for p in ROOT.glob("*.tf"))
FANTASY_TF = (ROOT / "dolphin-labs-stage-fantasy.tf").read_text()


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


class ContainerTests(unittest.TestCase):
    def test_there_is_one_container_per_staging_site_and_no_other(self):
        sites = re.search(r'workers_stage_secret_sites = toset\(\[(.*?)\]\)', TF, re.S).group(1)
        self.assertEqual(sorted(re.findall(r'"([a-z-]+)"', sites)), SITES)
        self.assertIn('name                    = "workers-stage/${each.key}"', TF)

    def test_every_site_has_a_staging_worker_somewhere_in_the_stack(self):
        for site in SITES:
            self.assertRegex(ALL_TF, r'"%s-stage"|name\s*=\s*"%s-stage"|%s-stage' % (site, site, site), site)

    def test_only_administration_may_read_a_container(self):
        c = code(TF)
        self.assertIn('Effect    = "Deny"', c)
        self.assertIn('Action    = "secretsmanager:GetSecretValue"', c)
        self.assertIn('"aws:PrincipalArn" = local.games_mp_admin_principals', c)
        self.assertNotRegex(c, r"dev_server|nextjs_dev")

    def test_terraform_never_holds_a_value(self):
        self.assertNotRegex(ALL_TF, r'(data|ephemeral)\s+"aws_secretsmanager_secret_version"\s+"[^"]*workers_stage')
        self.assertNotRegex(ALL_TF, r'resource\s+"aws_secretsmanager_secret_version"\s+"workers_stage')
        self.assertNotIn("secret_string", code(TF))


def block(text, kind, name):
    m = re.search(r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)), code(text) + "\n", re.M | re.S)
    assert m, (kind, name)
    return m.group()


class FantasyAudTests(unittest.TestCase):
    """workers-stage/dolphin-labs/terraform: FANTASY_ACCESS_AUD for the fantasy draft room, from Terraform."""

    def test_every_resource_is_in_the_dolphin_account(self):
        found = re.findall(r'^resource "(aws_\w+)" "(\w+)" \{\n(.*?)^\}', code(FANTASY_TF), re.M | re.S)
        self.assertEqual(sorted(k for k, _, _ in found), ["aws_secretsmanager_secret", "aws_secretsmanager_secret_policy",
                                                          "aws_secretsmanager_secret_version"])
        for kind, name, body in found:
            self.assertRegex(body, r"(?m)^  provider\s+= aws\.dolphin$", "%s.%s" % (kind, name))
        self.assertIn('dolphin_labs_stage_fantasy_container = "workers-stage/dolphin-labs/terraform"', FANTASY_TF)
        self.assertIn("name                    = local.dolphin_labs_stage_fantasy_container", FANTASY_TF)

    def test_the_container_is_administration_only(self):
        pol = block(FANTASY_TF, 'resource "aws_secretsmanager_secret_policy"', "dolphin_labs_stage_terraform")
        self.assertIn('Effect    = "Deny"', pol)
        self.assertIn('Principal = "*"', pol)
        self.assertIn('Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]', pol)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.dolphin_maps_moderation_admins } }', pol)
        self.assertIn("block_public_policy = true", pol)
        self.assertNotRegex(code(FANTASY_TF), r"dev_server|nextjs_dev|sts:AssumeRole")

    def test_the_values_are_the_hostname_applications_aud_and_the_sync_switches_key(self):
        ver = block(FANTASY_TF, 'resource "aws_secretsmanager_secret_version"', "dolphin_labs_stage_terraform")
        self.assertIn("secret_id = aws_secretsmanager_secret.dolphin_labs_stage_terraform.id", ver)
        names = re.findall(r"^\s+([A-Z][A-Z0-9_]*)\s+=\s+(.+)$", ver, re.M)
        self.assertEqual(names, [("FANTASY_ACCESS_AUD", "cloudflare_zero_trust_access_application.dolphin_labs_stage_check.aud"),
                                 # The key of the sync's switches (dolphin-sync-config.tf).
                                 ("SYNC_CONFIG_SECRET", 'random_password.dolphin_sync_config["staging"].result')])
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.dolphin_labs_stage_terraform]", ver)
        # Not the shared Worker-native application: hostname-level Access wins on the Worker's own hostname.
        self.assertNotIn("cloudflare_zero_trust_access_application.workers_stage.aud", code(FANTASY_TF))
        # The precondition ties it to the application on the Worker's own hostname.
        self.assertIn('cloudflare_zero_trust_access_application.dolphin_labs_stage_check.domain == "${local.dolphin_labs_stage_fantasy_worker}.cc-games.workers.dev"', ver)
        check = (ROOT / "dolphin-labs-stage-check.tf").read_text()
        self.assertIn('domain           = "dolphin-labs-stage.cc-games.workers.dev"', check)
        self.assertIn('dolphin_labs_stage_fantasy_worker    = "dolphin-labs-stage"', FANTASY_TF)

    def test_no_aud_literal_is_committed(self):
        for name in ("dolphin-labs-stage-fantasy.tf", "scripts/workers-stage-secrets.sh"):
            self.assertNotRegex((ROOT / name).read_text(), r"\b[0-9a-f]{64}\b", name)
        self.assertNotRegex(ALL_TF, r'FANTASY_ACCESS_AUD\s*=\s*"')

    def test_dolphin_aws_keeps_the_out_of_band_container_and_this_repo_only_the_terraform_one(self):
        self.assertNotRegex(ALL_TF, r'"workers-stage/dolphin-labs"')
        self.assertEqual(ALL_TF.count('"workers-stage/dolphin-labs/terraform"'), 1)


FAKE_AWS = r'''#!/usr/bin/env python3
import os, sys
a = " ".join(sys.argv[1:])
log = os.environ.get("AWS_LOG")
if log:
    open(log, "a").write("ARGV %s KEY=%s PROFILE=%s DEFAULT=%s\n" % (a, os.environ.get("AWS_ACCESS_KEY_ID", "-"), os.environ.get("AWS_PROFILE", "-"), os.environ.get("AWS_DEFAULT_PROFILE", "-")))
if a.startswith("sts assume-role"):
    if os.environ.get("FAKE_ASSUME_FAILS"):
        sys.stderr.write("An error occurred (AccessDenied)\n"); sys.exit(254)
    if os.environ.get("FAKE_ASSUME_MALFORMED"):
        print("None\tNone\tNone"); sys.exit(0)
    print("ASIAFAKEDOLPHIN\tfake-secret-key-0123\tfake-session-token-4567")
elif "--secret-id workers-stage-agents/lights-test-people " in a:
    p = os.environ.get("FAKE_PEOPLE")
    if p is None or p == "DENIED":
        sys.stderr.write("An error occurred (%s)\n" % ("ResourceNotFoundException" if p is None else "AccessDeniedException")); sys.exit(254)
    print(p)
elif "workers-stage/" in a:
    p = os.environ.get("FAKE_MANAGED_JSON" if "/terraform " in a + " " else "FAKE_STAGE_JSON")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    print(p)
elif "--secret-id browserbase/credentials " in a:
    p = os.environ.get("FAKE_BROWSERBASE")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    print(p)
elif "dolphin-maps/musickit" in a or "dolphin-maps/apple-key" in a or "lights/apple-key" in a or "costume/apple-key" in a:
    p = os.environ.get("FAKE_MUSICKIT" if "musickit" in a else "FAKE_APPLE")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    if p == "DENIED":
        sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
    print(p)
elif "--secret-id lights/stage/owners " in a:
    import json; print(json.dumps(json.dumps({"LIGHTS_OWNERS_KEY": "cd" * 32})))
elif "lights/tracking-api-key" in a:
    p = os.environ.get("FAKE_TRACKING")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    if p == "DENIED":
        sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
    print(p)
elif "dolphin-flags-stop/sports/staging" in a:
    p = os.environ.get("FAKE_FLAGS_STOP")
    if os.environ.get("AWS_ACCESS_KEY_ID") == "ASIAFAKEDOLPHIN" or p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    if p == "DENIED":
        sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
    print(p)
elif "cloudflare-workers-deploy-token" in a:
    print("cfat_fake-deploy-token-value-for-the-test-0000000000")
else:
    sys.exit(0)
'''
FAKE_NPX = r'''#!/usr/bin/env python3
import os, sys
open(os.environ["NPX_LOG"], "a").write("ARGV " + " ".join(sys.argv[1:]) + "\n")
open(os.environ["NPX_STDIN"], "w").write(sys.stdin.read())
open(os.environ["NPX_ENV"], "w").write(os.environ.get("CLOUDFLARE_ACCOUNT_ID", "") + "|" + ("token-present" if os.environ.get("CLOUDFLARE_API_TOKEN") else "no-token"))
print("Successfully created secret for key: X")
'''


class LoaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            p = self.tmp / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.log, self.stdin, self.env = self.tmp / "npx.log", self.tmp / "npx.stdin", self.tmp / "npx.env"
        self.aws_log = self.tmp / "aws.log"
        # The loader reads the site file beside itself: run a copy, so these tests say which site holds tracking.
        scripts = self.tmp / "scripts"
        scripts.mkdir()
        for name in (SCRIPT.name, "lights-apple-key.py", "lights-owners.py"):
            shutil.copy(SCRIPT.parent / name, scripts / name)
        self.script, self.site_file = scripts / SCRIPT.name, scripts / "lights-tracking-site.txt"
        self.site_file.write_text("staging\n")

    MANAGED = {"MODERATION_AWS_ACCESS_KEY_ID": "AKIAFAKEMODERATION01", "MODERATION_AWS_SECRET_ACCESS_KEY": "moderation-secret-0123",
               "MODERATION_AWS_REGION": "us-west-1", "MODERATION_TEXT_REGION": "us-west-2"}

    FANTASY = {"FANTASY_ACCESS_AUD": "test-fantasy-audience", "SYNC_CONFIG_SECRET": "test-sync-config-key"}
    FLAGS_STOP = {"FLAGS_STOP_SECRET": "test-flags-stop-key"}
    DEFAULT = object()

    def run_loader(self, *args, stage_json=None, managed_json=DEFAULT, flags_stop_json=DEFAULT, **extra_env):
        if managed_json is self.DEFAULT:
            managed_json = json.dumps(self.FANTASY if args[:1] == ("dolphin-labs",) else self.MANAGED)
        if flags_stop_json is self.DEFAULT:
            flags_stop_json = json.dumps(self.FLAGS_STOP) if args[:1] == ("dolphin-labs",) else None
        env = dict(os.environ, PATH="%s:%s" % (self.tmp, os.environ["PATH"]), NPX_LOG=str(self.log),
                   NPX_STDIN=str(self.stdin), NPX_ENV=str(self.env), AWS_LOG=str(self.aws_log), AWS_PROFILE="example-profile")
        for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "FAKE_ASSUME_FAILS", "FAKE_ASSUME_MALFORMED", "AWS_DEFAULT_PROFILE", "FAKE_BROWSERBASE", "FAKE_TRACKING", "FAKE_FLAGS_STOP", "FAKE_APPLE", "FAKE_PEOPLE"):
            env.pop(k, None)
        env.update(extra_env)
        for name, value in (("FAKE_STAGE_JSON", stage_json), ("FAKE_MANAGED_JSON", managed_json), ("FAKE_FLAGS_STOP", flags_stop_json)):
            if value is not None:
                env[name] = value
            else:
                env.pop(name, None)
        r = subprocess.run(["bash", str(self.script), *args], capture_output=True, text=True, env=env, timeout=60)
        return r, r.stdout + r.stderr

    def test_it_loads_exactly_the_container_into_the_matching_worker(self):
        payload = {"AUTH_SECRET": "value-one-0123456789", "IMAGINE_DB_URL": "libsql://example.invalid"}
        r, out = self.run_loader("imagine", stage_json=json.dumps(payload))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), payload)
        self.assertIn("secret bulk --name imagine-stage", self.log.read_text())
        self.assertEqual(self.env.read_text(), "12ea67fb7ced068de03f35c22688e436|token-present")

    def test_it_prints_names_and_never_a_value_or_the_token(self):
        payload = {"AUTH_SECRET": "super-secret-value-ABC123", "TURSO_AUTH_TOKEN": "tok-DEF456-xyz"}
        r, out = self.run_loader("dolphin-films", stage_json=json.dumps(payload))
        self.assertIn("AUTH_SECRET", out)
        for secret in ("super-secret-value-ABC123", "tok-DEF456-xyz", "cfat_fake-deploy-token"):
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, self.log.read_text())  # nothing secret on the wrangler command line either

    def test_a_placeholder_is_refused_before_cloudflare_is_called(self):
        r, out = self.run_loader("colton-games", stage_json=json.dumps({"AUTH_SECRET": "[SENSITIVE]"}))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("placeholder", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_empty_values_bad_names_and_non_objects_are_refused(self):
        for bad in ({"AUTH_SECRET": ""}, {"auth_secret": "x"}, {"A B": "x"}, {}, ["x"]):
            r, out = self.run_loader("nest-step", stage_json=json.dumps(bad))
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertFalse(self.log.exists())

    def test_a_missing_container_value_says_so_and_does_nothing(self):
        r, out = self.run_loader("remote-claw")
        self.assertEqual(r.returncode, 1)
        self.assertIn("has no value yet", out)
        self.assertIn("ResourceNotFoundException", out)  # AWS's own reason is shown
        self.assertFalse(self.log.exists())

    def test_family_identity_takes_its_signing_key_and_nothing_else(self):
        key = {"kid": "example", "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-0123456789"}}
        whole = {"AWS_FEDERATION_SIGNING_KEYS": json.dumps([key])}
        account = "parent-" + "a1" * 16 + "@family-smoke.invalid SAMPTE23SAMPTE23"
        accounts = account + "\n" + account.replace("parent", "other").replace("a1", "b2")
        drawn = "ab" * 16
        one, two = (f"check+{drawn}{more}@family-test.dolphin-labs.dev" for more in ("", "-second"))
        for bad, why in (
            ({**whole, "SERVICE": "on"}, "nothing else"),
            ({**whole, "KEY_WRAP_KEY": "example:00"}, "nothing else"),
            ({"SERVICE": "on"}, "nothing else"),
            ({"APP_TOKEN_KEY": "example:" + "0" * 64}, "nothing else"),
            ({**whole, "APP_TOKEN_KEY": "example:" + "0" * 63}, "not a name and an Ed25519 seed"),
            ({**whole, "APP_TOKEN_KEY": "0" * 64}, "not a name and an Ed25519 seed"),
            ({**whole, "COPIES_SIGNING_KEY": "0" * 64}, "not a name and an Ed25519 seed"),
            ({**whole, "APP_TOKEN_KEY": "example:" + "0" * 64 + ":" + "0" * 64}, "not a name and an Ed25519 seed"),
            ({**whole, "CHECK_ACCOUNTS": account}, "not two addresses at family-smoke.invalid"),
            ({**whole, "CHECK_ACCOUNTS": f"{account}\n{account}\n{account}"}, "not two addresses at family-smoke.invalid"),
            ({**whole, "CHECK_ACCOUNTS": accounts.replace("family-smoke.invalid", "example.com")}, "not two addresses at family-smoke.invalid"),
            ({**whole, "CHECK_ACCOUNTS": accounts.replace("SAMPTE23", "SAMPLE01")}, "not two addresses at family-smoke.invalid"),
            ({**whole, "REVIEW_ADDRESS": "example"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": "a@example.com a+second@example.com"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": one}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {one}"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{two} {one}"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one}  {two}"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one}, {two}"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {two} {two}"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {two}\n"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {two}".replace("family-test", "example")}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {two.replace(drawn, 'cd' * 16)}"}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {two}".replace(drawn, drawn[1:])}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": f"{one} {two}".replace(drawn, "example")}, "not two addresses drawn by the script"),
            ({**whole, "REVIEW_ADDRESS": account.split()[0]}, "not two addresses drawn by the script"),
            ({"AWS_FEDERATION_SIGNING_KEYS": "not json"}, "not a list of P-256"),
            ({"AWS_FEDERATION_SIGNING_KEYS": "[]"}, "not a list of P-256"),
            ({"AWS_FEDERATION_SIGNING_KEYS": json.dumps([{"kid": "example"}])}, "not a list of P-256"),
            ({"AWS_FEDERATION_SIGNING_KEYS": json.dumps([{**key, "kid": "costume-stage-2026-01-02"}])}, "not a list of P-256"),
            ({**whole, "APP_TOKEN_KEY": "costume-stage-2026-01-02:" + "0" * 64}, "not a name and an Ed25519 seed"),
            ({**whole, "COPIES_SIGNING_KEY": "costume-stage-2026-01-02:" + "0" * 64}, "not a name and an Ed25519 seed"),
            ({"AWS_FEDERATION_SIGNING_KEYS": json.dumps([{**key, "kid": "lights-stage-2026-01-02"}])}, "not a list of P-256"),
            ({**whole, "APP_TOKEN_KEY": "lights-stage-2026-01-02:" + "0" * 64}, "not a name and an Ed25519 seed"),
        ):
            r, out = self.run_loader("family-identity", stage_json=json.dumps(bad))
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn(why, out)
            self.assertNotIn("a1a1", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")
        seed = "example:" + "ab" * 32
        checks = {"CHECK_ACCOUNTS": accounts, "REVIEW_ADDRESS": f"{one} {two}"}
        ten = " ".join(f"check+{chr(97 + n) * 32}@family-test.dolphin-labs.dev" for n in range(10))
        for bad in (ten.replace("family-test", "example"), " ".join(ten.split()[1:]), ten + " " + one):
            r, out = self.run_loader("family-identity", stage_json=json.dumps({**whole, "TEST_ADDRESSES": bad}))
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn("TEST_ADDRESSES is not ten addresses drawn by the script", out)
        for more in (
            {"APP_TOKEN_KEY": seed}, {"COPIES_SIGNING_KEY": seed}, {"APP_TOKEN_KEY": seed, "COPIES_SIGNING_KEY": seed},
            {"TEST_ADDRESSES": ten}, checks, {"APP_TOKEN_KEY": seed, **checks}, {"REVIEW_ADDRESS": f"{one} {two}"},
        ):
            r, out = self.run_loader("family-identity", stage_json=json.dumps({**whole, **more}))
            self.assertEqual(r.returncode, 0, out)
            self.assertEqual(json.loads(self.stdin.read_text()), {**whole, **more})
            for shown in ("abab", "a1a1", "SAMPTE23"):
                self.assertNotIn(shown, out)
        r, out = self.run_loader("family-identity", stage_json=json.dumps(whole))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), whole)
        self.assertIn("secret bulk --name family-identity-stage", self.log.read_text())
        self.assertNotIn("private-part-0123456789", out)

    def test_costume_accounts_takes_its_own_two_keys_and_nothing_else(self):
        def signing(kid, d="private-part-0123456789"):
            return json.dumps([{"kid": kid, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": d}}])
        sign_in, secret = "costume-stage-sign-in-2026-01-02", "cd" * 32
        signs = signing(sign_in, "other-private-part")
        ours, familys, seed = "costume-stage-2026-01-02", "family-stage-2026-01-02", ":" + "ab" * 32
        whole = {"AWS_FEDERATION_SIGNING_KEYS": signing(ours), "APP_TOKEN_KEY": ours + seed}
        google = "GOCSPX-" + "ab" * 14
        relay = "abab@" + "privaterelay.appleid.com"
        for bad, why in (
            ({**whole, "SERVICE": "on"}, "nothing else"),
            ({**whole, "KEY_WRAP_KEY": ours + seed}, "nothing else"),
            ({"AWS_FEDERATION_SIGNING_KEYS": signing(ours)}, "nothing else"),
            ({"APP_TOKEN_KEY": ours + seed}, "nothing else"),
            ({**whole, "AWS_FEDERATION_SIGNING_KEYS": signing(familys)}, "does not hold the two keys of Costume"),
            ({**whole, "AWS_FEDERATION_SIGNING_KEYS": "[]"}, "does not hold the two keys of Costume"),
            ({**whole, "AWS_FEDERATION_SIGNING_KEYS": "not json"}, "does not hold the two keys of Costume"),
            ({**whole, "APP_TOKEN_KEY": familys + seed}, "does not hold the two keys of Costume"),
            ({**whole, "APP_TOKEN_KEY": ours + seed[:-1]}, "does not hold the two keys of Costume"),
            ({**whole, "GOOGLE_CLIENT_SECRET": ""}, "empty value for GOOGLE_CLIENT_SECRET"),
            ({**whole, "GOOGLE_CLIENT_SECRET": "abab.apps.googleusercontent.com"}, "not the secret of a Google web client"),
            ({**whole, "GOOGLE_CLIENT_SECRET": google, "GOOGLE_AUDIENCES": "x"}, "nothing else"),
            ({**whole, "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
            ({**whole, "OIDC_SIGNING_KEYS": signs}, "both secrets of the sign-in in the app"),
            ({**whole, "OIDC_SIGNING_KEYS": signs, "OIDC_SECRET": secret[:-1]}, "both secrets of the sign-in in the app"),
            ({**whole, "OIDC_SIGNING_KEYS": signing(ours, "other-private-part"), "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
            # the key for AWS under another name (exact or base64url-padded)
            ({**whole, "OIDC_SIGNING_KEYS": signing(sign_in), "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
            ({**whole, "OIDC_SIGNING_KEYS": signing(sign_in, "private-part-0123456789="), "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
            # APP_TOKEN_KEY seed reused as OIDC_SECRET
            ({**whole, "OIDC_SIGNING_KEYS": signs, "OIDC_SECRET": "ab" * 32}, "both secrets of the sign-in in the app"),
            # only what the script draws may have its code shown
            ({**whole, "REVIEW_ADDRESS": "abab@example.com"}, "not a made-up address"),
            ({**whole, "REVIEW_ADDRESS": "success+abab@" + "simulator.amazonses.com"}, "not a made-up address"),
            # only Apple's relay addresses, each once, twelve at most
            *(({**whole, "TEST_ADDRESSES": people}, "not one to twelve relay addresses") for people in (
                "abab@example.com", f"{relay} {relay}", f"{relay},b{relay}", f"{relay}  b{relay}", f"{relay}\n", " ".join(f"a{i}{relay}" for i in range(13)))),
            # one real person, on no other list
            *(({**whole, "TEST_ADDRESSES": relay, "PERSON_ADDRESS": one}, "not the one address of the owner") for one in (
                "abab", "*@example.com", "abab@example.com b@example.com", "abab@example.com\n", relay)),
            # malformed JWK fields or duplicate kid
            ({**whole, "OIDC_SIGNING_KEYS": json.dumps([{"kid": sign_in, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": True}}]), "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
            ({**whole, "OIDC_SIGNING_KEYS": json.dumps([{"kid": sign_in, "jwk": {"kty": "RSA", "crv": "P-256", "x": "x", "y": "y", "d": "other-private-part"}}]), "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
            ({**whole, "OIDC_SIGNING_KEYS": json.dumps([{"kid": sign_in, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "other-1"}}, {"kid": sign_in, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "other-2"}}]), "OIDC_SECRET": secret}, "both secrets of the sign-in in the app"),
        ):
            r, out = self.run_loader("costume-accounts", stage_json=json.dumps(bad))
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn(why, out)
            for shown in ("abab", "private-part"):
                self.assertNotIn(shown, out)
        self.assertFalse(self.log.exists(), "wrangler must not run")
        app = {"OIDC_SIGNING_KEYS": signs, "OIDC_SECRET": secret}
        for good in (whole, {**whole, "GOOGLE_CLIENT_SECRET": google}, {**whole, **app}, {**whole, **app, "GOOGLE_CLIENT_SECRET": google},
                     {**whole, **app, "REVIEW_ADDRESS": "success+" + "ab" * 16 + "@simulator.amazonses.com"},
                     {**whole, **app, "TEST_ADDRESSES": f"{relay} b{relay}"},
                     {**whole, **app, "TEST_ADDRESSES": relay, "PERSON_ADDRESS": "abab@example.com"}):
            r, out = self.run_loader("costume-accounts", stage_json=json.dumps(good))
            self.assertEqual(r.returncode, 0, out)
            self.assertEqual(json.loads(self.stdin.read_text()), good)
            self.assertIn("secret bulk --name costume-accounts-stage", self.log.read_text())
            for shown in ("abab", "private-part"):
                self.assertNotIn(shown, out)

    def test_costume_accounts_gets_its_own_apple_key_alone_and_loads_without_one(self):
        ours = "costume-stage-2026-01-02"
        whole = {"AWS_FEDERATION_SIGNING_KEYS": json.dumps([{"kid": ours, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-0123456789"}}]),
                 "APP_TOKEN_KEY": ours + ":" + "ab" * 32}
        r, out = self.run_loader("costume-accounts", stage_json=json.dumps(whole), FAKE_APPLE=json.dumps(self.APPLE))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**whole, "APPLE_SIGN_IN_KEY": self.APPLE["APPLE_PRIVATE_KEY"]})
        self.assertNotIn("ZmFrZS1hcHBsZS1rZXk", out + self.log.read_text())
        # Costume's, read as the caller, and never Lights'
        calls = [c for c in self.aws_calls() if "apple-key" in c]
        self.assertEqual(len(calls), 1)
        self.assertIn("--secret-id costume/apple-key ", calls[0])
        self.assertIn("KEY=- PROFILE=example-profile", calls[0])
        r, out = self.run_loader("costume-accounts", stage_json=json.dumps(whole))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), whole)
        self.assertIn("costume/apple-key has no value yet", out)
        self.log.unlink()
        # one that can't be read or isn't a key, and one in the other container, refuse the load
        for stage, apple in ((whole, "DENIED"), (whole, json.dumps({**self.APPLE, "APPLE_PRIVATE_KEY": "secretish"})),
                             ({**whole, "APPLE_SIGN_IN_KEY": self.APPLE["APPLE_PRIVATE_KEY"]}, json.dumps(self.APPLE))):
            r, out = self.run_loader("costume-accounts", stage_json=json.dumps(stage), FAKE_APPLE=apple)
            self.assertNotEqual(r.returncode, 0, out)
            self.assertNotIn("secretish", out)
            self.assertNotIn("ZmFrZS1hcHBsZS1rZXk", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_the_site_argument_is_validated(self):
        for bad in ("../x", "Imagine", "a b", "x;rm", ""):
            r, out = self.run_loader(bad, stage_json=json.dumps({"A": "b"}))
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertFalse(self.log.exists())


    def aws_calls(self):
        return self.aws_log.read_text().splitlines() if self.aws_log.exists() else []

    def test_dolphin_sites_are_read_in_the_dolphin_account_with_an_assumed_session(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        for site in DOLPHIN_SITES:
            self.aws_log.unlink(missing_ok=True)
            r, out = self.run_loader(site, stage_json=json.dumps(payload))
            self.assertEqual(r.returncode, 0, out)
            calls = self.aws_calls()
            self.assertIn("sts assume-role --role-arn %s" % DOLPHIN_ROLE, calls[0])
            read = [c for c in calls if "workers-stage/%s" % site in c]
            self.assertEqual(len(read), 1 if site == "dolphin-films" else 2, calls)
            for each in read:
                self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=- DEFAULT=-", each)  # the assumed session, no profile
            token = [c for c in calls if "cloudflare-workers-deploy-token" in c]
            self.assertIn("KEY=- PROFILE=example-profile", token[0])  # the deploy token stays in this account
            self.assertIn("secret bulk --name %s-stage" % site, self.log.read_text())
            for secret in ("fake-secret-key-0123", "fake-session-token-4567", "dolphin-value-0123456789"):
                self.assertNotIn(secret, out)
                self.assertNotIn(secret, "\n".join(calls))  # never on a command line

    def test_dolphin_maps_merges_terraforms_container_and_no_other_site_reads_one(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**payload, **self.MANAGED})
        self.assertIn("--secret-id workers-stage/dolphin-maps/terraform ", "\n".join(self.aws_calls()) + " ")
        for secret in ("moderation-secret-0123", "AKIAFAKEMODERATION01"):
            self.assertNotIn(secret, out)
        for site in ("dolphin-films", "imagine"):
            self.aws_log.unlink(missing_ok=True)
            r, out = self.run_loader(site, stage_json=json.dumps(payload))
            self.assertEqual(r.returncode, 0, out)
            self.assertEqual(json.loads(self.stdin.read_text()), payload)
            self.assertFalse([c for c in self.aws_calls() if "/terraform" in c], site)

    def test_dolphin_labs_merges_the_fantasy_audience_from_terraforms_container(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps(payload))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**payload, **self.FANTASY, **self.FLAGS_STOP})
        reads = [c for c in self.aws_calls() if "--secret-id workers-stage/dolphin-labs/terraform " in c + " "]
        self.assertEqual(len(reads), 1, self.aws_calls())
        self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=- DEFAULT=-", reads[0])  # read in the Dolphin account
        stop_reads = [c for c in self.aws_calls() if "--secret-id dolphin-flags-stop/sports/staging " in c + " "]
        self.assertEqual(len(stop_reads), 1, self.aws_calls())
        self.assertIn("KEY=- PROFILE=example-profile", stop_reads[0])  # read in this (management) account, not Dolphin's
        self.assertIn("secret bulk --name dolphin-labs-stage", self.log.read_text())
        for value in (*self.FANTASY.values(), *self.FLAGS_STOP.values()):
            self.assertNotIn(value, out)
        stage = SCRIPT.read_text()
        self.assertIn("dolphin-labs | dolphin-maps) SOURCE_ACCOUNT=$DOLPHIN_ACCOUNT_ID MANAGED_CONTAINER=1 ;;", stage)

    def test_dolphin_labs_refuses_the_audience_out_of_band_or_missing(self):
        both = {"AUTH_SECRET": "x-0123456789", "FANTASY_ACCESS_AUD": "out-of-band-audience"}
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps(both))
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("FANTASY_ACCESS_AUD is in both containers", out)
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps({"AUTH_SECRET": "x-0123456789"}),
                                 managed_json=json.dumps({"OTHER_NAME": "x-0123456789"}))
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("missing required names: FANTASY_ACCESS_AUD, SYNC_CONFIG_SECRET", out)
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps({"AUTH_SECRET": "x-0123456789"}), managed_json=None)
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("workers-stage/dolphin-labs/terraform", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_dolphin_labs_refuses_missing_invalid_or_duplicate_flags_stop_secret(self):
        payload = {"AUTH_SECRET": "x-0123456789"}
        for bad in (None, "DENIED", "{broken", "{}", '{"FLAGS_STOP_SECRET":""}', '{"FLAGS_STOP_SECRET":"[SENSITIVE]"}',
                    '{"FLAGS_STOP_SECRET":"ok","EXTRA":"no"}'):
            with self.subTest(bad=bad):
                r, out = self.run_loader("dolphin-labs", stage_json=json.dumps(payload), flags_stop_json=bad)
                self.assertNotEqual(r.returncode, 0, out)
                self.assertFalse(self.log.exists(), "wrangler must not run")
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps({**payload, "FLAGS_STOP_SECRET": "dup"}))
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("FLAGS_STOP_SECRET is in both containers", out)
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps(payload),
                                 managed_json=json.dumps({**self.FANTASY, "FLAGS_STOP_SECRET": "dup"}))
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("FLAGS_STOP_SECRET is in both containers", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_dolphin_maps_refuses_a_name_in_both_and_a_missing_terraform_container(self):
        both = {"AUTH_SECRET": "x-0123456789", "MODERATION_AWS_REGION": "us-west-1"}
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(both))
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("in both containers", out)
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps({"AUTH_SECRET": "x-0123456789"}), managed_json=None)
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("workers-stage/dolphin-maps/terraform", out)
        self.assertIn("ResourceNotFoundException", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_all_moderation_names_are_required_and_other_managed_names_are_preserved(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        for name in self.MANAGED:
            with self.subTest(name=name):
                partial = {k: v for k, v in self.MANAGED.items() if k != name}
                r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload), managed_json=json.dumps(partial))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(name, out)
                self.assertFalse(self.log.exists(), "a missing moderation binding must not reach Wrangler")
        extra = {**self.MANAGED, "EXTRA_MANAGED": "extra-managed-value-0123"}
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload), managed_json=json.dumps(extra))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**payload, **extra})

    LIGHTS = {"LIGHTS_AWS_ACCESS_KEY_ID": "AKIAFAKELIGHTS000001", "LIGHTS_AWS_SECRET_ACCESS_KEY": "lights-secret-0123",
              "LIGHTS_BEDROCK_REGION": "us-west-2", "LIGHTS_BEDROCK_MODEL": "us.anthropic.claude-haiku-5-5",
              "LIGHTS_ADMIN_SECRET": "test-admin-secret-0123", "APPLE_BUNDLE_ID": "dev.example.lights",
              "LIGHTS_CLAIMS_BUCKET": "dolphin-lights-claims-stage-111122223333", "LIGHTS_OWNERS_KEY": "cd" * 32,
              "DOLPHIN_ACCOUNTS_KEY": "lights-stage-site-2026-01-02:" + "ef" * 32}

    BROWSERBASE = {"BROWSERBASE_API_KEY": "test-browserbase-key", "BROWSERBASE_PROJECT_ID": "test-browserbase-project"}

    def test_lights_loads_managed_settings_and_only_the_two_browserbase_bindings(self):
        shared = {**self.BROWSERBASE, "PRIVATE_OTHER_SERVICE": "private-test-value"}
        r, out = self.run_loader("lights", managed_json=json.dumps(self.LIGHTS), FAKE_BROWSERBASE=json.dumps(shared))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.LIGHTS, **self.BROWSERBASE})
        calls = "\n".join(self.aws_calls()) + " "
        self.assertIn("--region us-west-1 --secret-id browserbase/credentials ", calls)
        self.assertIn("--secret-id workers-stage/lights/terraform ", calls)
        self.assertNotIn("--secret-id workers-stage/lights ", calls)
        self.assertIn("--name lights-stage", self.log.read_text())
        self.assertFalse([c for c in self.aws_calls() if "assume-role" in c])
        for secret in ("lights-secret-0123", "AKIAFAKELIGHTS000001", *shared.values()):
            self.assertNotIn(secret, out + calls + self.log.read_text())

    def test_lights_rejects_an_unavailable_or_invalid_shared_credential(self):
        inputs = [None, "{", "null", "[]"]
        for name in self.BROWSERBASE:
            inputs.append(json.dumps({k: v for k, v in self.BROWSERBASE.items() if k != name}))
            for invalid in (False, " ", "[SENSITIVE]"):
                inputs.append(json.dumps({**self.BROWSERBASE, name: invalid}))
        for payload in inputs:
            with self.subTest(payload=payload):
                env = {} if payload is None else {"FAKE_BROWSERBASE": payload}
                r, out = self.run_loader("lights", managed_json=json.dumps(self.LIGHTS), **env)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("browserbase/credentials" if payload is None else "BROWSERBASE_", out)
                self.assertFalse(self.log.exists())
                for secret in self.BROWSERBASE.values():
                    self.assertNotIn(secret, out)

    def test_lights_rejects_duplicated_browserbase_ownership(self):
        for name, value in self.BROWSERBASE.items():
            with self.subTest(name=name):
                managed = {**self.LIGHTS, name: value}
                r, out = self.run_loader("lights", managed_json=json.dumps(managed), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(name + " is in both containers", out)
                self.assertNotIn(value, out)
                self.assertFalse(self.log.exists())

    def test_lights_refuses_a_key_for_its_accounts_that_is_not_the_staging_sites_own(self):
        seed = ":" + "ef" * 32
        for key in ("lights-stage-2026-01-02" + seed, "lights-prod-site-2026-01-02" + seed, "costume-stage-2026-01-02" + seed,
                    "lights-stage-site-2026-01-02" + seed[:-1], "lights-stage-site-2026-01-02" + seed + seed, seed[1:]):
            r, out = self.run_loader("lights", managed_json=json.dumps({**self.LIGHTS, "DOLPHIN_ACCOUNTS_KEY": key}), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE))
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn("DOLPHIN_ACCOUNTS_KEY is not the own key of the staging site of Lights", out)
            self.assertNotIn("efef", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_lights_refuses_a_missing_name_or_container_before_cloudflare(self):
        for name in self.LIGHTS:
            with self.subTest(name=name):
                partial = {k: v for k, v in self.LIGHTS.items() if k != name}
                r, out = self.run_loader("lights", managed_json=json.dumps(partial), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(name, out)
                self.assertFalse(self.log.exists(), "a missing name must not reach Wrangler")
        r, out = self.run_loader("lights", managed_json=None, FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE))
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("workers-stage/lights/terraform", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    FAMILY_MCP = {"ACCESS_CLIENT_ID": "test-client-id", "ACCESS_CLIENT_SECRET": "test-client-secret-0123",
                  "ACCESS_AUTHORIZATION_URL": "https://team.example/authorization", "ACCESS_TOKEN_URL": "https://team.example/token",
                  "ACCESS_JWKS_URL": "https://team.example/jwks", "ACCESS_ISSUER": "https://team.example",
                  "ORBIT_API": "https://api.example", "FAMILY_SERVICE_SECRET": "test-family-service-0123"}

    def test_family_mcp_loads_terraforms_container_into_its_worker_in_this_account(self):
        r, out = self.run_loader("family-mcp", stage_json=json.dumps(self.FAMILY_MCP), managed_json=None)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), self.FAMILY_MCP)
        self.assertIn("secret bulk --name family-mcp-stage", self.log.read_text())
        calls = self.aws_calls()
        self.assertFalse([c for c in calls if "assume-role" in c or "/terraform" in c])
        self.assertTrue([c for c in calls if "--secret-id workers-stage/family-mcp " in c])
        for secret in ("test-client-secret-0123", "test-family-service-0123"):
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, self.log.read_text())

    def test_family_mcp_refuses_a_missing_name_or_the_site_var_before_cloudflare(self):
        for name in sorted(self.FAMILY_MCP):
            partial = {k: v for k, v in self.FAMILY_MCP.items() if k != name}
            r, out = self.run_loader("family-mcp", stage_json=json.dumps(partial), managed_json=None)
            self.assertNotEqual(r.returncode, 0, name)
            self.assertIn("missing required names: " + name, out)
        r, out = self.run_loader("family-mcp", stage_json=json.dumps(dict(self.FAMILY_MCP, FAMILY_SITE_URL="https://site.example")),
                                 managed_json=None)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("FAMILY_SITE_URL is a var", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    LIGHTS_MCP = {**{k: v for k, v in FAMILY_MCP.items() if k.startswith("ACCESS_")},
                  "LIGHTS_SITE": "https://site.example", "LIGHTS_SERVICE_SECRET": "test-lights-service-0123",
                  "APPLE_SERVICES_ID": "app.example.web"}

    def test_lights_mcp_loads_its_own_container_alone_and_refuses_a_missing_name(self):
        r, out = self.run_loader("lights-mcp", stage_json=json.dumps(self.LIGHTS_MCP), managed_json=None)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), self.LIGHTS_MCP)
        self.assertIn("secret bulk --name lights-mcp-stage", self.log.read_text())
        # Not the site's: no shared credential, no second container, no other account.
        self.assertFalse([c for c in self.aws_calls() if "assume-role" in c or "/terraform" in c or "browserbase" in c])
        for secret in ("test-client-secret-0123", "test-lights-service-0123"):
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, self.log.read_text())
        self.log.unlink()
        self.assertEqual(len(self.LIGHTS_MCP), 9)
        for name in sorted(self.LIGHTS_MCP):
            partial = {k: v for k, v in self.LIGHTS_MCP.items() if k != name}
            r, out = self.run_loader("lights-mcp", stage_json=json.dumps(partial), managed_json=None)
            self.assertNotEqual(r.returncode, 0, name)
            self.assertIn("missing required names: " + name, out)
        r, out = self.run_loader("lights-mcp", stage_json=json.dumps({**self.LIGHTS_MCP, "APPLE_TEST_ISSUER": "http://127.0.0.1:1"}), managed_json=None)
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("must not hold APPLE_TEST_ISSUER", out)
        # The sign-in by a Dolphin account: both names as Terraform makes them, or neither.
        pem = "-----BEGIN " + "PRIVATE KEY-----\nZmFrZQ==\n-----END " + "PRIVATE KEY-----\n"
        account = {"LIGHTS_ACCOUNTS_ISSUER": "https://accounts.example", "LIGHTS_ACCOUNTS_KEY": "lights-stage-agents-2026-01-02:" + pem}
        for bad in ({"LIGHTS_ACCOUNTS_KEY": account["LIGHTS_ACCOUNTS_KEY"]}, {"LIGHTS_ACCOUNTS_ISSUER": account["LIGHTS_ACCOUNTS_ISSUER"]},
                    {**account, "LIGHTS_ACCOUNTS_KEY": pem}, {**account, "LIGHTS_ACCOUNTS_ISSUER": "http://accounts.example"}):
            r, out = self.run_loader("lights-mcp", stage_json=json.dumps({**self.LIGHTS_MCP, **bad}), managed_json=None)
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn("does not hold both of", out)
            self.assertNotIn("ZmFrZQ", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")
        r, out = self.run_loader("lights-mcp", stage_json=json.dumps({**self.LIGHTS_MCP, **account}), managed_json=None)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.LIGHTS_MCP, **account})
        self.assertNotIn("ZmFrZQ", out + self.log.read_text())

    def test_lights_accounts_takes_its_own_two_keys_from_the_dolphin_account_and_only_what_staging_may_hold(self):
        def signing(kid):
            return json.dumps([{"kid": kid, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-0123456789"}}])
        ours, seed = "lights-stage-2026-01-02", ":" + "ab" * 32
        whole = {"AWS_FEDERATION_SIGNING_KEYS": signing(ours), "APP_TOKEN_KEY": ours + seed}
        page = {"OIDC_SIGNING_KEYS": signing("lights-stage-sign-in-2026-01-02").replace("private-part-0123456789", "private-part-of-the-page"), "OIDC_SECRET": "cd" * 32}
        one = "lights-stage-one-" + "a1" * 16 + "@family-smoke.invalid SAMPTE23SAMPTE23"
        people = one + "\n" + one.replace("one", "other").replace("a1", "b2")
        shown = "success+" + "a1" * 16 + "@" + "simulator.amazonses.com"
        relay = "a1a1a1" + "@" + "privaterelay.appleid.com"
        for bad, why in (
            ({**whole, "SERVICE": "on"}, "nothing else"),
            ({**whole, "GOOGLE_CLIENT_SECRET": "GOCSPX-" + "ab" * 14}, "nothing else"),
            # lights/apple-key is where it is kept, and each name has one owner
            ({**whole, "APPLE_SIGN_IN_KEY": self.APPLE["APPLE_PRIVATE_KEY"]}, "nothing else"),
            ({"AWS_FEDERATION_SIGNING_KEYS": signing(ours)}, "nothing else"),
            ({"APP_TOKEN_KEY": ours + seed, "CHECK_ACCOUNTS": people}, "nothing else"),
            *(({**whole, "AWS_FEDERATION_SIGNING_KEYS": keys}, "does not hold the two keys of Lights")
              for keys in (
                  signing("family-stage-2026-01-02"), signing("costume-stage-2026-01-02"), "[]", "not json",
                  json.dumps([{"kid": ours, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": True}}]),
                  json.dumps([{"kid": ours, "jwk": {"kty": "RSA", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-0123456789"}}]),
                  json.dumps([
                      {"kid": ours, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-1"}},
                      {"kid": ours, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-2"}},
                  ]),
              )),
            *(({**whole, "APP_TOKEN_KEY": key}, "does not hold the two keys of Lights")
              for key in ("family-stage-2026-01-02" + seed, "costume-stage-2026-01-02" + seed, "lights-stage-site-2026-01-02" + seed, ours + seed[:-1])),
            *(({**whole, "CHECK_ACCOUNTS": accounts}, "CHECK_ACCOUNTS is not the two people")
              for accounts in (one, people.replace("lights-stage-one", "parent"), people.replace("family-smoke.invalid", "example.com"))),
            *(({**whole, "REVIEW_ADDRESS": review}, "REVIEW_ADDRESS is not one or two made-up addresses")
              for review in (relay, "a1a1@example.com", f"{shown} {shown}", f"{shown} {shown} {shown}", shown.replace("a1" * 16, "a1a1"))),
            *(({**whole, "TEST_ADDRESSES": tests}, "TEST_ADDRESSES is not one to twelve relay addresses")
              for tests in ("a1a1@example.com", f"{relay},{relay}", f"{relay} {relay}", " ".join([relay] * 13))),
            *(({**whole, **half}, "does not hold both secrets of the sign-in page")
              for half in ({"OIDC_SECRET": page["OIDC_SECRET"]}, {"OIDC_SIGNING_KEYS": page["OIDC_SIGNING_KEYS"]}, {**page, "OIDC_SECRET": "ab" * 32},
                           {**page, "OIDC_SIGNING_KEYS": signing("costume-stage-sign-in-2026-01-02")},
                           # the key for AWS under the page's name
                           {**page, "OIDC_SIGNING_KEYS": signing("lights-stage-sign-in-2026-01-02")})),
        ):
            r, out = self.run_loader("lights-accounts", stage_json=json.dumps(bad), FAKE_APPLE=json.dumps(self.APPLE))
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn(why, out)
            for value in ("abab", "a1a1", "private-part", "SAMPTE23", "ZmFrZS1hcHBsZS1rZXk"):
                self.assertNotIn(value, out)
        self.assertFalse(self.log.exists(), "wrangler must not run")
        for more in ({}, page, {"CHECK_ACCOUNTS": people}, {"CHECK_ACCOUNTS": people, "REVIEW_ADDRESS": shown, "TEST_ADDRESSES": f"{relay} b{relay}"}):
            self.aws_log.unlink(missing_ok=True)
            r, out = self.run_loader("lights-accounts", stage_json=json.dumps({**whole, **more}), FAKE_APPLE=json.dumps(self.APPLE))
            self.assertEqual(r.returncode, 0, out)
            self.assertEqual(json.loads(self.stdin.read_text()), {**whole, **more, "APPLE_SIGN_IN_KEY": self.APPLE["APPLE_PRIVATE_KEY"]})
            self.assertIn("secret bulk --name lights-accounts-stage", self.log.read_text())
            for value in ("abab", "a1a1", "private-part", "SAMPTE23", "ZmFrZS1hcHBsZS1rZXk"):
                self.assertNotIn(value, out + self.log.read_text())
            calls = self.aws_calls()
            self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=- DEFAULT=-", [c for c in calls if "--secret-id workers-stage/lights-accounts " in c][0])
            self.assertIn("KEY=- PROFILE=example-profile", [c for c in calls if "--secret-id lights/apple-key " in c][0])
            self.assertFalse([c for c in calls if "/terraform" in c or "browserbase" in c or "tracking" in c])
        # Apple's key may come later, but one that can't be read is no such answer
        r, out = self.run_loader("lights-accounts", stage_json=json.dumps(whole))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), whole)
        self.assertIn("lights/apple-key has no value yet", out)
        self.log.unlink()
        for env in ({"FAKE_APPLE": "DENIED"}, {"FAKE_ASSUME_FAILS": "1"}):
            r, out = self.run_loader("lights-accounts", stage_json=json.dumps(whole), **env)
            self.assertNotEqual(r.returncode, 0, out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_lights_accounts_gets_the_made_up_people_of_the_test_site_from_where_terraform_drew_them(self):
        kid = "lights-stage-2026-01-02"
        whole = {"AWS_FEDERATION_SIGNING_KEYS": json.dumps([{"kid": kid, "jwk": {"kty": "EC", "crv": "P-256", "x": "x", "y": "y", "d": "private-part-0123456789"}}]),
                 "APP_TOKEN_KEY": kid + ":" + "ab" * 32}
        drawn = ["lights-test+" + c * 32 + "@" + "dolphin-labs.dev" for c in "cdefghij"]
        relays = [c + "1" + "@" + "privaterelay.appleid.com" for c in "klmno"]
        for theirs in ([], relays[:4]):
            held = {**whole, **({"TEST_ADDRESSES": " ".join(theirs)} if theirs else {})}
            r, out = self.run_loader("lights-accounts", stage_json=json.dumps(held), FAKE_PEOPLE=json.dumps({"addresses": drawn}))
            self.assertEqual(r.returncode, 0, out)
            self.assertEqual(json.loads(self.stdin.read_text()), {**whole, "TEST_ADDRESSES": " ".join(theirs + drawn)})
            for word in ("lights-test+", "privaterelay"):
                self.assertNotIn(word, out + self.log.read_text())
        self.assertIn("KEY=- PROFILE=example-profile", [c for c in self.aws_calls() if "lights-test-people" in c][0])
        # switched off, they are not there
        r, out = self.run_loader("lights-accounts", stage_json=json.dumps(whole))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), whole)
        self.log.unlink()
        # one of them has no place in the container, where somebody would have typed it
        for held, people, why in (
            ({**whole, "TEST_ADDRESSES": drawn[0]}, {"addresses": drawn}, "TEST_ADDRESSES is not one to twelve relay addresses"),
            ({**whole, "TEST_ADDRESSES": " ".join(relays)}, {"addresses": drawn}, "would hold 13"),
            (whole, {"addresses": []}, "does not hold the drawn addresses"),
            (whole, {"addresses": [*drawn[:7], drawn[0]]}, "does not hold the drawn addresses"),
            (whole, {"addresses": [*drawn[:7], "somebody" + "@" + "dolphin-labs.dev"]}, "does not hold the drawn addresses"),
            (whole, {"other": drawn}, "does not hold the drawn addresses"),
            (whole, "DENIED", "could not read workers-stage-agents/lights-test-people"),
        ):
            r, out = self.run_loader("lights-accounts", stage_json=json.dumps(held), FAKE_PEOPLE=people if people == "DENIED" else json.dumps(people))
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn(why, out)
            for word in ("lights-test+", "privaterelay", "somebody"):
                self.assertNotIn(word, out)
        self.assertFalse(self.log.exists(), "wrangler must not run")
        # and no other site hears of them
        r, out = self.run_loader("imagine", stage_json=json.dumps({"A": "b"}), FAKE_PEOPLE=json.dumps({"addresses": drawn}))
        self.assertEqual((r.returncode, json.loads(self.stdin.read_text())), (0, {"A": "b"}), out)

    def test_other_sites_never_assume_a_role(self):
        r, out = self.run_loader("imagine", stage_json=json.dumps({"A": "b"}))
        self.assertEqual(r.returncode, 0, out)
        self.assertFalse([c for c in self.aws_calls() if "assume-role" in c])
        self.assertIn("KEY=- PROFILE=example-profile", [c for c in self.aws_calls() if "workers-stage/imagine" in c][0])

    def test_a_failed_assume_role_stops_before_cloudflare(self):
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps({"A": "b"}), FAKE_ASSUME_FAILS="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("account 484888470752", out)
        self.assertFalse([c for c in self.aws_calls() if "workers-stage/" in c])
        self.assertFalse(self.log.exists())

    def test_a_malformed_session_fails_closed_without_reading_this_account(self):
        r, out = self.run_loader("dolphin-films", stage_json=json.dumps({"A": "b"}), FAKE_ASSUME_MALFORMED="1")
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("no session in account 484888470752", out)
        self.assertFalse([c for c in self.aws_calls() if "workers-stage/" in c])  # not even this account's old copy
        self.assertFalse(self.log.exists())

    def test_a_default_profile_cannot_override_the_assumed_session(self):
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps({"A": "b"}), AWS_DEFAULT_PROFILE="example-profile")
        self.assertEqual(r.returncode, 0, out)
        read = [c for c in self.aws_calls() if "workers-stage/dolphin-labs" in c]
        self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=- DEFAULT=-", read[0])

    def test_a_denied_read_shows_aws_reason(self):
        r, out = self.run_loader("dolphin-labs", stage_json=json.dumps({"A": "b"}), FAKE_ASSUME_FAILS="1")
        self.assertIn("AccessDenied", out)

    def test_this_account_sites_print_names_and_never_a_value_or_the_token(self):
        payload = {"AUTH_SECRET": "super-secret-value-ABC123"}
        r, out = self.run_loader("imagine", stage_json=json.dumps(payload))
        self.assertEqual(r.returncode, 0, out)
        for secret in ("super-secret-value-ABC123", "cfat_fake-deploy-token"):
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, self.log.read_text())


    MUSICKIT = {"MUSICKIT_KEY_ID": "ABCDE12345", "MUSICKIT_TEAM_ID": "TEAM123456",
                "MUSICKIT_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nfake-musickit-key-material-0123\n-----END PRIVATE KEY-----\n"}

    def test_dolphin_maps_gets_the_musickit_key_from_this_account_and_no_other_site_reads_it(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload), FAKE_MUSICKIT=json.dumps(self.MUSICKIT))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**payload, **self.MANAGED, **self.MUSICKIT})
        read = [c for c in self.aws_calls() if "dolphin-maps/musickit" in c]
        self.assertEqual(len(read), 1, read)
        self.assertIn("KEY=- PROFILE=example-profile", read[0])
        self.assertNotIn("fake-musickit-key-material-0123", out)
        for site in ("dolphin-labs", "imagine"):
            self.aws_log.unlink(missing_ok=True)
            r, out = self.run_loader(site, stage_json=json.dumps(payload), FAKE_MUSICKIT=json.dumps(self.MUSICKIT))
            self.assertEqual(r.returncode, 0, out)
            self.assertFalse([c for c in self.aws_calls() if "musickit" in c], site)
            self.assertNotIn("MUSICKIT", self.stdin.read_text())
            self.assertFalse([c for c in self.aws_calls() if "browserbase/credentials" in c], site)

    def test_dolphin_maps_loads_without_a_musickit_value_and_refuses_a_denied_read(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload))
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("dolphin-maps/musickit has no value yet", out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**payload, **self.MANAGED})
        self.log.unlink()
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload), FAKE_MUSICKIT="DENIED")
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("AccessDeniedException", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    APPLE = {"APPLE_KEY_ID": "ABCDE12345", "APPLE_TEAM_ID": "TEAM123456",
             "APPLE_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nZmFrZS1hcHBsZS1rZXktMDEyMw==\n-----END PRIVATE KEY-----\n"}

    def test_the_apple_key_becomes_the_four_apns_names_or_refuses_the_load(self):
        payload = {"AUTH_SECRET": "dolphin-value-0123456789"}
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload), FAKE_APPLE=json.dumps(self.APPLE))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**payload, **self.MANAGED,
                         "APNS_KEY": self.APPLE["APPLE_PRIVATE_KEY"], "APNS_KEY_ID": "ABCDE12345", "APNS_TEAM_ID": "TEAM123456", "APNS_TOPIC": "dev.dolphinlabs.maps"})
        self.assertNotIn("ZmFrZS1hcHBsZS1rZXk", out + self.log.read_text())
        self.log.unlink()
        r, out = self.run_loader("dolphin-maps", stage_json=json.dumps(payload), FAKE_APPLE="DENIED")
        self.assertNotEqual(r.returncode, 0, out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_lights_gets_the_tracking_key_from_this_account_and_no_other_site_reads_it(self):
        key = "test-tracking-key-0123456789"
        r, out = self.run_loader("lights", managed_json=json.dumps(self.LIGHTS), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE), FAKE_TRACKING=key)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.LIGHTS, **self.BROWSERBASE, "LIGHTS_TRACKING_API_KEY": key})
        self.assertIn("LIGHTS_TRACKING_API_KEY", out)
        read = [c for c in self.aws_calls() if "lights/tracking-api-key" in c]
        self.assertEqual(len(read), 1, read)
        self.assertIn("KEY=- PROFILE=example-profile", read[0])
        self.assertNotIn(key, out + self.log.read_text())
        for site in ("imagine", "dolphin-maps"):
            self.aws_log.unlink(missing_ok=True)
            r, out = self.run_loader(site, stage_json=json.dumps({"AUTH_SECRET": "dolphin-value-0123456789"}), FAKE_TRACKING=key)
            self.assertEqual(r.returncode, 0, out)
            self.assertFalse([c for c in self.aws_calls() if "tracking" in c], site)
            self.assertNotIn("LIGHTS_TRACKING_API_KEY", self.stdin.read_text())

    def test_lights_loads_without_a_tracking_value_and_refuses_a_denied_read(self):
        r, out = self.run_loader("lights", managed_json=json.dumps(self.LIGHTS), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE))
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("lights/tracking-api-key has no value yet", out)
        self.assertNotIn("LIGHTS_TRACKING_API_KEY", self.stdin.read_text())
        self.log.unlink()
        r, out = self.run_loader("lights", managed_json=json.dumps(self.LIGHTS), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE), FAKE_TRACKING="DENIED")
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("AccessDeniedException", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_the_tracking_name_cannot_also_come_from_terraform(self):
        managed = {**self.LIGHTS, "LIGHTS_TRACKING_API_KEY": "from-terraform-0123"}
        r, out = self.run_loader("lights", managed_json=json.dumps(managed), FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE), FAKE_TRACKING="test-tracking-key-0123456789")
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("LIGHTS_TRACKING_API_KEY is in a container", out)
        self.assertFalse(self.log.exists())

    def load_lights(self, managed=None, **extra):
        self.log.unlink(missing_ok=True)
        self.aws_log.unlink(missing_ok=True)
        return self.run_loader("lights", managed_json=json.dumps(managed or self.LIGHTS),
                               FAKE_BROWSERBASE=json.dumps(self.BROWSERBASE), **extra)

    def test_a_site_file_that_names_neither_site_refuses_the_load(self):
        for text in ("", "both\n", "Staging\n", " staging\n", "staging production\n", "staging\r\n", None):
            with self.subTest(text=text):
                if text is None:
                    self.site_file.unlink()
                else:
                    self.site_file.write_bytes(text.encode())
                r, out = self.load_lights(FAKE_TRACKING="test-tracking-key-0123456789")
                self.assertEqual(r.returncode, 2, out)
                self.assertIn("must say exactly staging or production", out)
                self.assertFalse(self.aws_log.exists(), "nothing is read")
                self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_when_production_holds_tracking_staging_never_reads_the_key(self):
        self.site_file.write_text("production\n")
        r, out = self.load_lights(FAKE_TRACKING="test-tracking-key-0123456789")
        self.assertEqual(r.returncode, 0, out)
        self.assertFalse([c for c in self.aws_calls() if "tracking" in c])
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.LIGHTS, **self.BROWSERBASE})

    def test_the_site_without_tracking_says_how_to_delete_the_name(self):
        line = "wrangler secret delete LIGHTS_TRACKING_API_KEY --name lights-stage"
        r, out = self.load_lights()
        self.assertEqual(r.returncode, 0, out)
        self.assertNotIn("secret delete", out)
        self.site_file.write_text("production\n")
        r, out = self.load_lights()
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(len([l for l in out.splitlines() if line in l]), 1, out)
        self.assertNotIn("delete", self.log.read_text(), "the loader never deletes a name itself")

    def test_the_site_without_tracking_refuses_the_name_from_a_container(self):
        self.site_file.write_text("production\n")
        r, out = self.load_lights(managed={**self.LIGHTS, "LIGHTS_TRACKING_API_KEY": "from-terraform-0123"})
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("LIGHTS_TRACKING_API_KEY is in a container", out)
        self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_the_committed_site_file_names_one_site(self):
        self.assertIn((SCRIPT.parent / "lights-tracking-site.txt").read_text(), ("staging\n", "production\n"))

if __name__ == "__main__":
    unittest.main(buffer=True)
