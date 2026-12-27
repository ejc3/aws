#!/usr/bin/env python3
"""Dolphin Maps production on Cloudflare (dolphin-labs-zone.tf, scripts/workers-prod-secrets.sh; ejc3/aws #529):
maps.dolphin-labs.dev is a proxied placeholder record and a Workers route to dolphin-maps-prod; it is public through an
Access application of its own with a bypass-everyone policy, which exists only after the record and the route, while the
*.dolphin-labs.dev wildcard application is unchanged; and the loader reads workers-prod/dolphin-maps and the
Terraform-written workers-prod/dolphin-maps/terraform (the moderation key) in the Dolphin account and merges them, run here
for real against stub `aws` and `npx`."""
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-labs-zone.tf").read_text()
SCRIPT = ROOT / "scripts" / "workers-prod-secrets.sh"
DOLPHIN_ROLE = "arn:aws:iam::484888470752:role/OrganizationAccountAccessRole"
# The names dolphin-maps-prod reads (issue #529, the arrival page's server-side place lookups and the trivia queue).
# APP_ORIGIN is a wrangler.jsonc var, not a secret.
NAMES = ["ACCOUNT_TOKEN_KEY", "APPLE_BUNDLE_ID", "APPLE_KEY_ID", "APPLE_PRIVATE_KEY", "APPLE_SERVICES_ID", "APPLE_TEAM_ID",
         "BROWSERBASE_API_KEY", "BROWSERBASE_PROJECT_ID", "EXA_API_KEY", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
         "LEDGER_AUTH_TOKEN", "LEDGER_DATABASE_URL", "SCRAPINGDOG_API_KEY", "TRIVIA_QUEUE_TOKEN", "TURSO_AUTH_TOKEN",
         "TURSO_DATABASE_URL"]
# What Terraform writes into workers-prod/dolphin-maps/terraform (dolphin-maps-moderation.tf).
MANAGED_NAMES = ["MODERATION_AWS_ACCESS_KEY_ID", "MODERATION_AWS_REGION", "MODERATION_AWS_SECRET_ACCESS_KEY",
                 "MODERATION_TEXT_REGION"]


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), code(TF), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class ServingTests(unittest.TestCase):
    def test_the_host_and_worker_are_named_once(self):
        self.assertIn('dolphin_maps_host   = "maps.dolphin-labs.dev"', TF)
        self.assertIn('dolphin_maps_worker = "dolphin-maps-prod"', TF)

    def test_the_record_is_a_proxied_placeholder_with_no_origin(self):
        record = block("cloudflare_dns_record", "dolphin_maps")
        self.assertIn("zone_id = var.dolphin_zone_id\n", record)
        self.assertIn("name    = local.dolphin_maps_host\n", record)
        self.assertIn('type    = "A"\n', record)
        self.assertIn('content = "192.0.2.1"\n', record)
        self.assertIn("proxied = true\n", record)
        self.assertIn("ttl     = 1\n", record)
        comment = re.search(r'comment = "(.*)"\n', record).group(1)
        self.assertTrue(comment.startswith("proxied; Worker ${local.dolphin_maps_worker} route serves all"), comment)
        # Cloudflare's Free plan caps a record comment at 100 characters.
        self.assertLessEqual(len(comment.replace("${local.dolphin_maps_worker}", "dolphin-maps-prod")), 100)

    def test_the_route_sends_the_whole_host_to_the_production_worker(self):
        route = block("cloudflare_workers_route", "dolphin_maps")
        self.assertIn("zone_id = var.dolphin_zone_id\n", route)
        self.assertIn('pattern = "${local.dolphin_maps_host}/*"\n', route)
        self.assertIn("script  = local.dolphin_maps_worker\n", route)

    def test_production_does_not_follow_the_previews_switch(self):
        for kind, name in (("cloudflare_dns_record", "dolphin_maps"), ("cloudflare_workers_route", "dolphin_maps"),
                           ("cloudflare_zero_trust_access_policy", "dolphin_maps_public"),
                           ("cloudflare_zero_trust_access_application", "dolphin_maps_public"),
                           ("cloudflare_zone_setting", "dolphin_always_use_https")):
            body = block(kind, name)
            self.assertNotRegex(body, r"(?m)^\s*(count|for_each)\s*=", name)

    def test_http_is_upgraded_on_the_zone(self):
        setting = block("cloudflare_zone_setting", "dolphin_always_use_https")
        self.assertIn("zone_id    = var.dolphin_zone_id", setting)
        self.assertIn('setting_id = "always_use_https"', setting)
        self.assertIn('value      = "on"', setting)


class AccessTests(unittest.TestCase):
    def test_the_bypass_policy_lets_everyone_in_and_does_nothing_else(self):
        policy = block("cloudflare_zero_trust_access_policy", "dolphin_maps_public")
        self.assertIn('decision   = "bypass"', policy)
        self.assertEqual(re.sub(r"\s+", "", re.search(r"include = (\[.*?\])", policy, re.S).group(1)), "[{everyone={}}]")
        self.assertNotRegex(policy, r"\b(exclude|require)\b")

    def test_the_bypass_application_covers_exactly_the_maps_host(self):
        app = block("cloudflare_zero_trust_access_application", "dolphin_maps_public")
        self.assertIn('type       = "self_hosted"', app)
        self.assertIn("domain     = local.dolphin_maps_host\n", app)
        dests = re.search(r"destinations = \[(.*?)\n  \]", app, re.S).group(1)
        self.assertEqual(re.sub(r"\s+", "", dests), '{type="public",uri=local.dolphin_maps_host},')
        policies = re.findall(r"id\s+= (cloudflare_zero_trust_access_policy\.\w+)\.id", app)
        self.assertEqual(policies, ["cloudflare_zero_trust_access_policy.dolphin_maps_public"])
        self.assertNotIn("*", app.replace("/*", ""))

    def test_the_bypass_exists_only_after_the_host_is_the_workers(self):
        # Without the record the name falls to the * wildcard, the previews tunnel; a bypass then would make a preview
        # public. Without the route the record answers nothing.
        app = block("cloudflare_zero_trust_access_application", "dolphin_maps_public")
        self.assertIn("depends_on = [cloudflare_dns_record.dolphin_maps, cloudflare_workers_route.dolphin_maps]", app)

    def test_the_bypass_policy_is_attached_nowhere_else(self):
        self.assertEqual(code(TF).count("cloudflare_zero_trust_access_policy.dolphin_maps_public.id"), 1)
        everywhere = "\n".join(code(p.read_text()) for p in ROOT.glob("*.tf"))
        self.assertEqual(everywhere.count("dolphin_maps_public.id"), 1)
        self.assertEqual(len(re.findall(r'decision\s+= "bypass"', code(TF))), 1)

    def test_the_wildcard_application_is_unchanged(self):
        app = block("cloudflare_zero_trust_access_application", "dolphin_labs")
        self.assertIn("count            = local.dolphin_enabled ? 1 : 0", app)
        self.assertIn('domain           = "*.dolphin-labs.dev"', app)
        self.assertIn("allowed_idps              = [cloudflare_zero_trust_access_identity_provider.github[0].id]", app)
        self.assertIn("auto_redirect_to_identity = true", app)
        self.assertEqual(re.findall(r"id\s+= (cloudflare_zero_trust_access_policy\.[\w\[\]0-9]+)\.id", app),
                         ["cloudflare_zero_trust_access_policy.dolphin_allowed[0]"])
        self.assertNotIn("destinations", app)
        self.assertNotIn("bypass", app)
        policy = block("cloudflare_zero_trust_access_policy", "dolphin_allowed")
        self.assertIn('decision         = "allow"', policy)
        self.assertIn("github_organization = {", policy)
        self.assertNotIn("everyone", policy)

    def test_the_wildcard_record_still_points_at_the_previews_tunnel(self):
        record = block("cloudflare_dns_record", "dolphin_wildcard")
        self.assertIn('name    = "*"', record)
        self.assertIn('content = "${cloudflare_zero_trust_tunnel_cloudflared.dolphin_labs[0].id}.cfargotunnel.com"', record)


FAKE_AWS = r'''#!/usr/bin/env python3
import os, sys
a = " ".join(sys.argv[1:])
open(os.environ["AWS_LOG"], "a").write("ARGV %s KEY=%s PROFILE=%s\n" % (a, os.environ.get("AWS_ACCESS_KEY_ID", "-"), os.environ.get("AWS_PROFILE", "-")))
if a.startswith("sts assume-role"):
    if os.environ.get("FAKE_ASSUME_FAILS"):
        sys.stderr.write("An error occurred (AccessDenied)\n"); sys.exit(254)
    if os.environ.get("FAKE_ASSUME_MALFORMED"):
        print("None\tNone\tNone"); sys.exit(0)
    print("ASIAFAKEDOLPHIN\tfake-secret-key-0123\tfake-session-token-4567")
elif "workers-prod/" in a:
    p = os.environ.get("FAKE_MANAGED" if "workers-prod/dolphin-maps/terraform " in a + " " else "FAKE_OOB")
    if p is None or os.environ.get("AWS_ACCESS_KEY_ID") != "ASIAFAKEDOLPHIN":
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    print(p)
elif any("--secret-id %s " % n in a for n in ("scrapingdog/api-key", "browserbase/credentials", "therundown/api-key",
                                              "dolphin-labs/sync-touch", "dolphin-labs/sync-config")):
    source = ("FAKE_SCRAPINGDOG" if "--secret-id scrapingdog/api-key " in a else
              "FAKE_THERUNDOWN" if "--secret-id therundown/api-key " in a else
              "FAKE_SYNCTOUCH" if "--secret-id dolphin-labs/sync-touch " in a else
              "FAKE_SYNCCONFIG" if "--secret-id dolphin-labs/sync-config " in a else "FAKE_BROWSERBASE")
    if os.environ.get("AWS_ACCESS_KEY_ID") != "ASIAFAKEDOLPHIN" or source not in os.environ:
        sys.exit(254)
    print(os.environ[source])
elif "--secret-id dolphin-flags-stop/sports/production " in a:
    if os.environ.get("AWS_ACCESS_KEY_ID") == "ASIAFAKEDOLPHIN" or "FAKE_FLAGSSTOP" not in os.environ:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    print(os.environ["FAKE_FLAGSSTOP"])
elif "dolphin-maps/musickit" in a or "dolphin-maps/apple-key" in a:
    p = os.environ.get("FAKE_MUSICKIT" if "musickit" in a else "FAKE_APPLE")
    if p is None:
        sys.stderr.write("An error occurred (ResourceNotFoundException)\n"); sys.exit(254)
    if p == "DENIED":
        sys.stderr.write("An error occurred (AccessDeniedException)\n"); sys.exit(254)
    print(p)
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
    VALUES = {name: "%s-VALUE-%02d-abcdefghijklmnop" % (name.lower(), i) for i, name in enumerate(NAMES)}
    MANAGED = {name: "%s-MANAGED-%02d-qrstuvwxyz" % (name.lower(), i) for i, name in enumerate(MANAGED_NAMES)}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        for name, body in (("aws", FAKE_AWS), ("npx", FAKE_NPX)):
            p = self.tmp / name
            p.write_text(body)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.log, self.stdin, self.aws_log = self.tmp / "npx.log", self.tmp / "npx.stdin", self.tmp / "aws.log"

    def run_loader(self, oob, managed=MANAGED, site="dolphin-maps", **extra):
        env = dict(os.environ, PATH="%s:%s" % (self.tmp, os.environ["PATH"]), NPX_LOG=str(self.log),
                   NPX_STDIN=str(self.stdin), AWS_LOG=str(self.aws_log), AWS_PROFILE="example-profile", **extra)
        env.pop("AWS_ACCESS_KEY_ID", None)
        for name, value in (("FAKE_OOB", oob), ("FAKE_MANAGED", managed)):
            if value is None:
                env.pop(name, None)
            else:
                env[name] = json.dumps(value)
        r = subprocess.run(["bash", str(SCRIPT), site], capture_output=True, text=True, env=env, timeout=60)
        return r, r.stdout + r.stderr

    def test_the_site_gets_only_its_six_keys_from_the_dolphin_secrets(self):
        # The two scorebook fetch keys, TheRundown's (dolphin-labs #2205), the sync's writers' bearer (dolphin-labs #5536,
        # dolphin-sync-touch.tf), the key of its switches (#9449, dolphin-sync-config.tf) and the key that can only stop a
        # feature flag (#11391, dolphin-flags-stop.tf), each only its one field.
        expected = {"SCRAPINGDOG_API_KEY": "fake-dog-key-938", "BROWSERBASE_API_KEY": "fake-browser-key-938",
                    "THERUNDOWN_API_KEY": "fake-rundown-key-938", "SYNC_TOUCH_SECRET": "fake-touch-938",
                    "SYNC_CONFIG_SECRET": "fake-config-938", "FLAGS_STOP_SECRET": "fake-stop-938"}
        private_project = "unused-private-project-938"
        r, out = self.run_loader(None, site="dolphin-labs",
                                 FAKE_SCRAPINGDOG=json.dumps({"SCRAPINGDOG_API_KEY": expected["SCRAPINGDOG_API_KEY"]}),
                                 FAKE_BROWSERBASE=json.dumps({"BROWSERBASE_API_KEY": expected["BROWSERBASE_API_KEY"],
                                                             "BROWSERBASE_PROJECT_ID": private_project}),
                                 FAKE_THERUNDOWN=json.dumps({"THERUNDOWN_API_KEY": expected["THERUNDOWN_API_KEY"]}),
                                 FAKE_SYNCTOUCH=json.dumps({"SYNC_TOUCH_SECRET": expected["SYNC_TOUCH_SECRET"]}),
                                 FAKE_SYNCCONFIG=json.dumps({"SYNC_CONFIG_SECRET": expected["SYNC_CONFIG_SECRET"]}),
                                 FAKE_FLAGSSTOP=json.dumps({"FLAGS_STOP_SECRET": expected["FLAGS_STOP_SECRET"]}))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), expected)
        self.assertIn("secret bulk --name dolphin-labs-prod", self.log.read_text())
        calls = self.aws_log.read_text()
        for name in ("browserbase/credentials", "scrapingdog/api-key", "therundown/api-key", "dolphin-labs/sync-touch",
                     "dolphin-labs/sync-config"):
            read, = [line for line in calls.splitlines() if "--secret-id " + name + " " in line]
            self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=-", read)
        stop_read, = [line for line in calls.splitlines() if "--secret-id dolphin-flags-stop/sports/production " in line]
        self.assertIn("KEY=- PROFILE=example-profile", stop_read)  # read in this (management) account, not Dolphin's
        self.assertNotIn("workers-stage/", calls)
        self.assertNotIn("workers-prod/", calls)
        for value in (*expected.values(), private_project):
            self.assertNotIn(value, out + calls + self.log.read_text())

    def test_scorebook_refuses_a_missing_malformed_or_empty_provider_key_before_upload(self):
        good = {"FAKE_SCRAPINGDOG": '{"SCRAPINGDOG_API_KEY":"fake-dog-key-938"}',
                "FAKE_BROWSERBASE": '{"BROWSERBASE_API_KEY":"fake-browser-key-938"}',
                "FAKE_THERUNDOWN": '{"THERUNDOWN_API_KEY":"fake-rundown-key-938"}',
                "FAKE_SYNCTOUCH": '{"SYNC_TOUCH_SECRET":"fake-touch-938"}',
                "FAKE_SYNCCONFIG": '{"SYNC_CONFIG_SECRET":"fake-config-938"}',
                "FAKE_FLAGSSTOP": '{"FLAGS_STOP_SECRET":"fake-stop-938"}'}
        for field in good:
            for invalid in (None, "{broken-json", "{}", "[]", '{"BROWSERBASE_API_KEY":"[SENSITIVE]"}'):
                with self.subTest(field=field, invalid=invalid):
                    values = dict(good)
                    if invalid is None:
                        del values[field]
                    else:
                        values[field] = invalid
                    r, out = self.run_loader(None, site="dolphin-labs", **values)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertFalse(self.log.exists(), "no partial update of the production Worker")
                    self.assertNotIn("fake-browser-key-938", out)
                    self.assertNotIn("fake-dog-key-938", out)
                    self.assertNotIn("fake-rundown-key-938", out)
                    self.assertNotIn("fake-touch-938", out)

    def test_it_loads_both_dolphin_account_containers_into_the_prod_worker(self):
        r, out = self.run_loader(self.VALUES)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.VALUES, **self.MANAGED})
        self.assertIn("secret bulk --name dolphin-maps-prod", self.log.read_text())
        self.assertNotIn("-stage", self.log.read_text())
        aws = self.aws_log.read_text()
        self.assertIn("sts assume-role --role-arn %s" % DOLPHIN_ROLE, aws)
        reads = [l for l in aws.splitlines() if "workers-prod/" in l]
        # Two reads, the out-of-band container and Terraform's, each with the Dolphin session and no profile to override it.
        self.assertEqual(len(reads), 2, reads)
        self.assertIn("--secret-id workers-prod/dolphin-maps ", reads[0])
        self.assertIn("--secret-id workers-prod/dolphin-maps/terraform ", reads[1])
        for read in reads:
            self.assertIn("KEY=ASIAFAKEDOLPHIN PROFILE=-", read)
        self.assertNotIn("workers-stage/", aws)

    def test_the_moderation_key_comes_from_terraform_and_is_refused_from_both(self):
        # A missing Terraform container stops the load; a moderation name put out of band as well is refused.
        r, out = self.run_loader(self.VALUES, managed=None)
        self.assertNotEqual(r.returncode, 0, out)
        r, out = self.run_loader({**self.VALUES, "MODERATION_AWS_REGION": "us-west-1"})
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("must hold exactly", out)
        r, out = self.run_loader(self.VALUES, managed={**self.MANAGED, "TURSO_AUTH_TOKEN": "x-0123456789"})
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("in both containers", out)
        for secret in list(self.MANAGED.values()):
            self.assertNotIn(secret, out)
        self.assertFalse(self.log.exists())

    def test_all_moderation_names_are_required_and_other_managed_names_are_preserved(self):
        for name in self.MANAGED:
            with self.subTest(name=name):
                r, out = self.run_loader(self.VALUES, managed={k: v for k, v in self.MANAGED.items() if k != name})
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(name, out)
                self.assertFalse(self.log.exists(), "a missing moderation binding must not reach Wrangler")
        extra = {**self.MANAGED, "EXTRA_MANAGED": "extra-managed-value-0123"}
        r, out = self.run_loader(self.VALUES, managed=extra)
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.VALUES, **extra})

    def test_it_prints_names_never_values_or_credentials(self):
        r, out = self.run_loader(self.VALUES)
        self.assertIn("APPLE_PRIVATE_KEY", out)
        for secret in list(self.VALUES.values()) + list(self.MANAGED.values()) + ["cfat_fake-deploy-token", "fake-secret-key-0123", "fake-session-token-4567"]:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, self.log.read_text())

    def test_no_session_means_no_read_and_no_load(self):
        for extra in ({"FAKE_ASSUME_FAILS": "1"}, {"FAKE_ASSUME_MALFORMED": "1"}):
            if self.aws_log.exists():
                self.aws_log.unlink()
            r, out = self.run_loader(self.VALUES, **extra)
            self.assertNotEqual(r.returncode, 0, extra)
            self.assertIn("no session in account 484888470752", out)
            self.assertNotIn("workers-prod/", self.aws_log.read_text(), "never read with the caller's own credentials")
        self.assertFalse(self.log.exists())

    def test_an_incomplete_or_extra_set_is_refused(self):
        missing = {k: v for k, v in self.VALUES.items() if k != "APPLE_PRIVATE_KEY"}
        for oob in (missing, {**self.VALUES, "APP_ORIGIN": "https://maps.dolphin-labs.dev"}):
            r, out = self.run_loader(oob)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("must hold exactly", out)
        self.assertFalse(self.log.exists())

    def test_placeholders_empties_and_a_missing_container_are_refused(self):
        for oob in ({**self.VALUES, "GOOGLE_CLIENT_SECRET": "[SENSITIVE]"}, {**self.VALUES, "TURSO_AUTH_TOKEN": " "}, None, {}):
            r, out = self.run_loader(oob)
            self.assertNotEqual(r.returncode, 0, oob)
        self.assertFalse(self.log.exists())

    def test_each_place_lookup_credential_is_required_before_loading(self):
        for name in ("BROWSERBASE_API_KEY", "BROWSERBASE_PROJECT_ID", "EXA_API_KEY", "SCRAPINGDOG_API_KEY"):
            with self.subTest(name=name):
                r, out = self.run_loader({k: v for k, v in self.VALUES.items() if k != name})
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("must hold exactly", out)
                self.assertFalse(self.log.exists(), "a missing credential must not reach Wrangler")

    def test_the_loader_names_are_the_workers(self):
        text = SCRIPT.read_text()
        case = re.search(r"\n  dolphin-maps\)\n(.*?)\n    ;;", text, re.S).group(1)
        names = " ".join(re.findall(r'OUT_OF_BAND_NAMES\+?="([^"]+)"', case)).split()
        self.assertEqual(sorted(names), NAMES)
        self.assertIn("SOURCE_ACCOUNT=$DOLPHIN_ACCOUNT_ID", case)
        self.assertIn("MANAGED_CONTAINER=1", case)
        self.assertNotIn("MODERATION_", " ".join(names))  # Terraform's names are never also out of band


    MUSICKIT = {"MUSICKIT_KEY_ID": "ABCDE12345", "MUSICKIT_TEAM_ID": "TEAM123456",
                "MUSICKIT_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nfake-musickit-key-material-0123\n-----END PRIVATE KEY-----\n"}

    def test_the_musickit_key_is_read_in_this_account_and_merged(self):
        r, out = self.run_loader(self.VALUES, FAKE_MUSICKIT=json.dumps(self.MUSICKIT))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.VALUES, **self.MANAGED, **self.MUSICKIT})
        reads = [l for l in self.aws_log.read_text().splitlines() if "dolphin-maps/musickit" in l]
        self.assertEqual(len(reads), 1, reads)
        self.assertIn("KEY=- PROFILE=example-profile", reads[0])  # the caller's own credentials, not the Dolphin session
        self.assertIn("MUSICKIT_PRIVATE_KEY", out)
        self.assertNotIn("fake-musickit-key-material-0123", out)
        self.assertNotIn("fake-musickit-key-material-0123", self.log.read_text())

    def test_no_musickit_value_yet_loads_without_it(self):
        r, out = self.run_loader(self.VALUES)
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("dolphin-maps/musickit has no value yet", out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.VALUES, **self.MANAGED})

    def test_a_denied_or_malformed_musickit_container_refuses_the_load(self):
        bad = ("DENIED", json.dumps({**self.MUSICKIT, "EXTRA": "x-0123456789"}),
               json.dumps({k: v for k, v in self.MUSICKIT.items() if k != "MUSICKIT_TEAM_ID"}),
               json.dumps({**self.MUSICKIT, "MUSICKIT_PRIVATE_KEY": "not a key"}),
               json.dumps({**self.MUSICKIT, "MUSICKIT_KEY_ID": "short"}), "not json")
        for value in bad:
            with self.subTest(value=value[:20]):
                r, out = self.run_loader(self.VALUES, FAKE_MUSICKIT=value)
                self.assertNotEqual(r.returncode, 0, out)
                self.assertFalse(self.log.exists(), "wrangler must not run")
        r, out = self.run_loader({**self.VALUES}, managed={**self.MANAGED, "MUSICKIT_KEY_ID": "ABCDE12345"}, FAKE_MUSICKIT=json.dumps(self.MUSICKIT))
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn("in both containers", out)

    APPLE = {"APPLE_KEY_ID": "ABCDE12345", "APPLE_TEAM_ID": "TEAM123456",
             "APPLE_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nZmFrZS1hcHBsZS1rZXktMDEyMw==\n-----END PRIVATE KEY-----\n"}

    def test_the_apple_key_becomes_the_four_apns_names_or_refuses_the_load(self):
        r, out = self.run_loader(self.VALUES, FAKE_APPLE=json.dumps(self.APPLE))
        self.assertEqual(r.returncode, 0, out)
        self.assertEqual(json.loads(self.stdin.read_text()), {**self.VALUES, **self.MANAGED,
                         "APNS_KEY": self.APPLE["APPLE_PRIVATE_KEY"], "APNS_KEY_ID": "ABCDE12345", "APNS_TEAM_ID": "TEAM123456", "APNS_TOPIC": "dev.dolphinlabs.maps"})
        self.assertNotIn("ZmFrZS1hcHBsZS1rZXk", out + self.log.read_text())
        self.log.unlink()
        for value in ("DENIED", json.dumps({**self.APPLE, "APPLE_KEY_ID": "short"})):
            r, out = self.run_loader(self.VALUES, FAKE_APPLE=value)
            self.assertNotEqual(r.returncode, 0, out)
            self.assertFalse(self.log.exists(), "wrangler must not run")

    def test_only_administration_reads_the_apple_key_and_terraform_holds_no_value(self):
        tf = (ROOT / "dolphin-maps-apple-key.tf").read_text()
        self.assertRegex(tf, r'Sid\s+= "OnlyAdministrationCanRead"\s+Effect\s+= "Deny"\s+Principal = "\*"\s+Action\s+= "secretsmanager:GetSecretValue"')
        self.assertNotIn('Effect    = "Allow"', tf)
        self.assertNotIn("aws_secretsmanager_secret_version", tf)

class DocsTests(unittest.TestCase):
    def test_agents_md_names_the_host_and_worker(self):
        agents = (ROOT / "AGENTS.md").read_text()
        para = agents[agents.index("**Which production is behind Cloudflare"):]
        para = para[:para.index("\n\n")]
        self.assertIn("maps.dolphin-labs.dev", para)
        self.assertIn("dolphin-maps-prod", para)
        self.assertNotIn("dolphin-maps had no public production", agents)


class SyncTouchTests(unittest.TestCase):
    """dolphin-sync-touch.tf: production's sync writers' bearer, made here and kept in the Dolphin account, where the
    loader above and the Dolphin functions read it (dolphin-labs #5536)."""

    TF = (ROOT / "dolphin-sync-touch.tf").read_text()

    def test_a_generated_value_in_the_dolphin_account_under_the_name_the_loader_reads(self):
        secret = re.search(r'resource "aws_secretsmanager_secret" "dolphin_sync_touch_prod" \{\n(.*?)\n\}', self.TF, re.S).group(1)
        version = re.search(r'resource "aws_secretsmanager_secret_version" "dolphin_sync_touch_prod" \{\n(.*?)\n\}', self.TF, re.S).group(1)
        self.assertIn('name                    = "dolphin-labs/sync-touch"', secret)
        for body in (secret, version):
            self.assertIn("provider", body)
            self.assertIn("aws.dolphin", body)
        self.assertIn("jsonencode({ SYNC_TOUCH_SECRET = random_password.dolphin_sync_touch_prod.result })", version)
        self.assertIn('read_container "dolphin-labs/sync-touch"', SCRIPT.read_text())
        # Production's own value: nothing here reads or writes staging's.
        self.assertNotIn("workers-stage/", re.sub(r"(?m)^#.*$", "", self.TF))


if __name__ == "__main__":
    unittest.main(buffer=True)
