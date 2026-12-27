#!/usr/bin/env python3
"""family-directory-access.tf, family-directory-site.tf: Family's staging server has an Access token of its own for the directory, let in to the addresses the
server calls and to nothing else, held for administration alone, and renewed before it ends. So has its website, for the app's addresses."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-directory-access.tf").read_text()
SCRIPT = ROOT / "scripts/family-directory-access.sh"
EVERYTHING = "\n".join(path.read_text() for path in sorted(ROOT.glob("*.tf")))
ACCESS, POLICY, TOKEN = ("cloudflare_zero_trust_access_" + kind for kind in ("application", "policy", "service_token"))


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), code(text), re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


# Who the host lets in and these few addresses needn't: the outside watcher asks /health alone. Whoever else is added there is added here too.
ONLY_AT_THE_HOST = {"family_outside_identity"}


def policies(app):
    assert len(re.findall(r"\bprecedence\b", app)) == len(re.findall(r"id\s*=\s*cloudflare_zero_trust_access_policy\.\w+\.id,?\s+precedence\s*=", app)), "a policy in another form"
    return re.findall(r"id\s*=\s*cloudflare_zero_trust_access_policy\.(\w+)\.id,?\s+precedence\s*=\s*(\d+)", app)


class Door(unittest.TestCase):
    def test_the_token_is_let_in_to_what_the_server_calls_and_nowhere_else(self):
        app = block(ACCESS, "family_directory_server")
        paths = re.search(r"family_directory_server_paths = \[(.*?)\]", code(TF)).group(1)
        self.assertEqual(re.findall(r'"([^"]*)"', paths), ["v1/family", "v1/keys/request"])
        self.assertIn('for path in local.family_directory_server_paths : { type = "public", uri = "${local.family_identity_stage_hostname}/${path}" }', app)
        self.assertIn('domain           = "${local.family_identity_stage_hostname}/${local.family_directory_server_paths[0]}"', app)
        self.assertNotIn("*", app)
        policy = block(POLICY, "family_directory_server")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertIn('session_duration = "15m"', policy)  # nobody goes on for long after the secret is changed
        self.assertEqual(re.findall(r"token_id = (\S+)", policy), [TOKEN + ".family_directory_server.id"])
        self.assertEqual(code(EVERYTHING).count(TOKEN + ".family_directory_server.id"), 1)
        self.assertEqual(code(EVERYTHING).count(POLICY + ".family_directory_server.id"), 1)
        self.assertNotRegex(code(TF), r'"bypass"|everyone')

    def test_whoever_reached_these_addresses_still_does(self):
        host = [name for name, _ in policies(block(ACCESS, "family_identity_stage_host", (ROOT / "family-identity-stage.tf").read_text()))]
        own = policies(block(ACCESS, "family_directory_server"))
        self.assertEqual([name for name, _ in own], [name for name in host if name not in ONLY_AT_THE_HOST] + ["family_directory_server"])
        self.assertEqual([number for _, number in own], [str(n + 1) for n in range(len(own))])


class Values(unittest.TestCase):
    def test_both_halves_are_in_one_container_for_administration_and_in_no_output(self):
        version = block("aws_secretsmanager_secret_version", "family_directory_access")
        self.assertEqual(re.findall(r"(\w+)\s+= %s\.family_directory_server\.(client_id|client_secret)\n" % TOKEN, version),
                         [("FAMILY_DIRECTORY_ACCESS_ID", "client_id"), ("FAMILY_DIRECTORY_ACCESS_SECRET", "client_secret")])
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.family_directory_access]", version)
        policy = block("aws_secretsmanager_secret_policy", "family_directory_access")
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }', policy)
        for part in ('Effect    = "Deny"', 'Principal = "*"', "secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue",
                     '"aws:PrincipalArn" = local.games_mp_admin_principals', "block_public_policy = true"):
            self.assertIn(part, policy)
        self.assertEqual(code(EVERYTHING).count(TOKEN + ".family_directory_server.client_secret"), 1)
        self.assertNotIn('output "', TF)

    def test_it_ends_with_a_warning_and_is_renewed_not_replaced(self):
        token = block(TOKEN, "family_directory_server")
        self.assertIn('duration   = "8760h"', token)
        self.assertIn("prevent_destroy = true", token)
        self.assertIn('timecmp(plantimestamp(), timeadd(%s.family_directory_server.expires_at, "-1440h")) < 0' % TOKEN, TF)


class Website(unittest.TestCase):
    """The same for the website, checked by what differs: with these names put back, the two files make the same things."""

    SITE = (ROOT / "family-directory-site.tf").read_text()

    def same(self, kind, *swap):
        name = lambda n: n if kind.startswith("cloudflare") else n.replace("directory_server", "directory_access")
        a, b = block(kind, name("family_directory_server")), block(kind, "family_directory_site", self.SITE)
        b = b.replace("family_directory_site", name("family_directory_server"))
        for was, now in swap:
            self.assertIn(was, b)
            b = b.replace(was, now)
        self.assertEqual(re.sub(r"\s+", " ", b), re.sub(r"\s+", " ", a))

    def test_the_token_its_policy_and_who_reads_it(self):
        self.same(TOKEN, ("family-stage-website-directory", "family-stage-server-directory"))
        self.same(POLICY, ("Family's website", "Family's own server"), ("the Worker shows", "the server shows"))
        self.same("aws_secretsmanager_secret_policy")
        version = block("aws_secretsmanager_secret_version", "family_directory_site", self.SITE)
        self.assertEqual(re.findall(r"(\w+)\s+= %s\.family_directory_site\.(client_id|client_secret)\n" % TOKEN, version),
                         [("FAMILY_DIRECTORY_ACCESS_ID", "client_id"), ("FAMILY_DIRECTORY_ACCESS_SECRET", "client_secret")])
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.family_directory_site]", version)
        self.assertIn('timecmp(plantimestamp(), timeadd(%s.family_directory_site.expires_at, "-1440h")) < 0' % TOKEN, self.SITE)

    def test_it_opens_the_apps_addresses_and_nowhere_else(self):
        self.assertIn('family_directory_site_path = "v1/app"', code(self.SITE))
        app = block(ACCESS, "family_directory_site", self.SITE)
        address = "${local.family_identity_stage_hostname}/${local.family_directory_site_path}"
        self.assertEqual(re.findall(r'(?:uri|domain)\s*= "([^"]*)"', app), [address] * 2)
        server = policies(block(ACCESS, "family_directory_server"))
        self.assertEqual(policies(app), server[:-1] + [("family_directory_site", server[-1][1])])
        for thing in (TOKEN + ".family_directory_site.id", POLICY + ".family_directory_site.id", TOKEN + ".family_directory_site.client_secret"):
            self.assertEqual(code(EVERYTHING).count(thing), 1)


AWS = r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
here, a = Path(os.environ["HERE"]), " ".join(sys.argv[1:])
open(here / "seen", "a").write(a + repr({k: v for k, v in os.environ.items() if k != "HELD"}))
open(here / "log", "a").write(os.environ.get("AWS_ACCESS_KEY_ID", "-") + "/" + os.environ.get("AWS_PROFILE", os.environ.get("AWS_DEFAULT_PROFILE", "-")) + " " + a + "\n")
if "put-secret-value" not in a: open(here / "others", "a").write(repr({k: v for k, v in os.environ.items() if k != "SESSION"}))
if "assume-role" in a: print(os.environ.get("SESSION", "ASIAFAMILY\tfake-secret\tfake-session"))
elif "put-secret-value" in a:
    if os.environ.get("MISSING"): sys.exit("An error occurred (ResourceNotFoundException)")
    (here / "put").write_text(sys.stdin.read())
    if os.environ.get("LOST"): sys.exit("Read timeout")
    print(sys.argv[sys.argv.index("--secret-id") + 1])
elif not os.environ["HELD"]: sys.exit("An error occurred (ResourceNotFoundException)")
else: print(os.environ["HELD"])
"""
HALVES = {"FAMILY_DIRECTORY_ACCESS_ID": "0123456789abcdef.access", "FAMILY_DIRECTORY_ACCESS_SECRET": "example-half-".ljust(64, "0")}


class Script(unittest.TestCase):
    """scripts/family-directory-access.sh, run for real against stand-ins."""

    def run_it(self, *args, held=HALVES, account="000000000000", traced=False, **more):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            (here / "aws").write_text(AWS)
            (here / "terraform").write_text('#!/bin/sh\necho \'{"account_id":"%s"}\'\n' % account)
            (here / "jq").write_text('#!/bin/sh\n{ echo "$*"; env | grep -v ^HELD=; } | tee -a "$HERE/others" >> "$HERE/seen"\nexec %s "$@"\n' % shutil.which("jq"))
            for name in ("aws", "terraform", "jq"):
                (here / name).chmod(0o700)
            env = {"HERE": tmp, "PATH": f"{tmp}:{os.environ['PATH']}", "HELD": held if isinstance(held, str) else json.dumps(held), "AWS_PROFILE": "example-profile",
                   "AWS_DEFAULT_PROFILE": "example-default", **more}
            r = subprocess.run(["bash", *(["-x"] if traced else []), str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)
            read = lambda name: (here / name).read_text() if (here / name).exists() else ""
            shown = r.stdout + r.stderr + read("seen")
            # not even the beginning of one, and this doesn't say which
            self.assertFalse(any(half[:10] in shown for half in HALVES.values()), "a half was seen")
            self.assertNotIn("fake-s", re.sub(r"SESSION=.*", "", r.stdout + r.stderr + read("others")), "the session went to a program that doesn't need it")
            return r.returncode, r.stdout.strip(), read("put"), read("log").splitlines()

    def test_both_halves_go_into_familys_own_container_and_nothing_else(self):
        code_, said, put, log = self.run_it()
        self.assertEqual((code_, said), (0, "constellation/nonprod/family-directory-access"))
        self.assertEqual(json.loads(put), HALVES)
        self.assertIn("arn:aws:iam::000000000000:role/OrganizationAccountAccessRole", log[0])
        self.assertEqual([(l.split()[0], re.search(r"--secret-id (\S+)", l)[1]) for l in log[1:]],
                         [("-/example-profile", "family-stage/directory-access"), ("ASIAFAMILY/-", "constellation/nonprod/family-directory-access")])
        self.assertRegex(block("aws_secretsmanager_secret", "family_directory_access"), r'name\s+= "family-stage/directory-access"')

    def test_nothing_is_stored_by_halves_or_in_the_wrong_account_and_it_says_so(self):
        one, two = HALVES.items()
        for case in (dict(held=""), dict(held="{}"), dict(held="null"), dict(held="not json"), dict(held=json.dumps(one[1])), dict(held=json.dumps(two[1])), dict(held=json.dumps(list(HALVES.values()))), dict(held=dict([one])), dict(held=dict([two])),
                     dict(held={**HALVES, "OTHER": "x"}), dict(held={**HALVES, one[0]: two[1]}), dict(held={**HALVES, two[0]: two[1] + "\n"}),
                     dict(held={**HALVES, two[0]: ""}), dict(held={**HALVES, two[0]: 1}), dict(SESSION=""), dict(SESSION="None\tNone\tNone"), dict(account="null")):
            code_, said, put, _ = self.run_it(**case)
            self.assertNotEqual(code_, 0, sorted(case))
            self.assertEqual((said, put), ("", ""), sorted(case))
        self.assertNotEqual(self.run_it(MISSING="1")[0], 0)
        self.assertNotEqual(self.run_it(LOST="1")[0], 0)  # it may be stored: said as that, and run again
        self.assertEqual(self.run_it("--help")[0], 2)

    def test_a_traced_run_shows_nothing_either(self):
        self.assertEqual(self.run_it(traced=True)[0], 0)
        self.assertEqual(SCRIPT.read_text().count('"$line"'), 1)  # to the shell's own printf, and to no program

    def test_names_the_caller_exported_hand_nothing_on(self):
        self.assertEqual(self.run_it(**{name: "x" for name in ("ACCOUNT", "ID", "SECRET", "TOKEN", "line")})[0], 0)


KEYS = ("ab" * 32, "cd" * 32)


class Loader(unittest.TestCase):
    """scripts/workers-stage-secrets.sh family, run for real against stand-ins: what the website's Worker gets."""

    SITE_AWS = """#!/usr/bin/env python3
import os, sys
from pathlib import Path
where = sys.argv[sys.argv.index("--secret-id") + 1]
open(Path(os.environ["HERE"]) / "asked", "a").write(where + "\\n")
if where != "workers-stage/family-identity" and "STATES" in os.environ: open(Path(os.environ["HERE"]) / "handed", "w").write("on")
if where == "workers-stage/family/terraform" and os.environ["HELD"]: print(os.environ["HELD"])
elif where == "cloudflare-workers-deploy-token": print("example-deploy-token")
elif where == "workers-stage/family-identity" and os.environ.get("DIRECTORY") == "DENIED": sys.exit("An error occurred (AccessDeniedException)")
elif where == "workers-stage/family-identity" and os.environ.get("DIRECTORY"): print(os.environ["DIRECTORY"])
else: sys.exit("An error occurred (ResourceNotFoundException)")
"""

    def load(self, held, directory=""):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            (here / "aws").write_text(self.SITE_AWS)
            (here / "npx").write_text('#!/bin/sh\necho "$*" > "$HERE/args"\ncat > "$HERE/worker"\necho "Successfully created"\n')
            for name in ("aws", "npx"):
                (here / name).chmod(0o700)
            env = {"HERE": tmp, "HOME": tmp, "PATH": f"{tmp}:{os.environ['PATH']}", "HELD": held if isinstance(held, str) else json.dumps(held),
                   "DIRECTORY": directory if isinstance(directory, str) else json.dumps(directory), "STATES": "exported"}
            r = subprocess.run(["bash", str(ROOT / "scripts/workers-stage-secrets.sh"), "family"], capture_output=True, text=True, env=env, timeout=60)
            self.assertFalse(any(half[:10] in r.stdout + r.stderr for half in (*HALVES.values(), *KEYS)), "a half or a key was shown")
            self.assertNotIn(KEYS[0], (here / "args").read_text() if (here / "args").exists() else "")
            self.assertFalse((here / "handed").exists(), "what the directory's container holds was handed on, by a name the caller exported")
            given = json.loads((here / "worker").read_text()) if (here / "worker").exists() else None
            self.assertEqual(r.returncode == 0, given is not None, r.stderr)
            if given is not None:
                self.assertIn("--name family-stage", (here / "args").read_text())
            return given, set((here / "asked").read_text().split())

    def test_the_worker_gets_the_token_and_nothing_else(self):
        asked = {"workers-stage/family/terraform", "workers-stage/family-identity", "cloudflare-workers-deploy-token"}
        self.assertEqual(self.load(HALVES), (HALVES, asked))
        # the directory's container is there, and has no such key yet
        self.assertEqual(self.load(HALVES, {"AWS_FEDERATION_SIGNING_KEYS": "x"}), (HALVES, asked))

    def test_with_the_directorys_visitor_key_the_worker_gets_that_too_and_nothing_else_of_it(self):
        held = {"AWS_FEDERATION_SIGNING_KEYS": "example-signing-key", "VISITOR_KEYS": KEYS[0], "CHECK_ACCOUNTS": "example"}
        self.assertEqual(self.load(HALVES, held)[0], {**HALVES, "FAMILY_DIRECTORY_VISITOR_KEY": KEYS[0]})
        # of two the first is the newer: the directory knows both, and the website signs with one
        self.assertEqual(self.load(HALVES, {**held, "VISITOR_KEYS": ",".join(KEYS)})[0], {**HALVES, "FAMILY_DIRECTORY_VISITOR_KEY": KEYS[0]})

    def test_a_key_that_is_none_or_a_container_that_cannot_be_read_loads_nothing(self):
        for bad in ("DENIED", "not json", "[]", *({"VISITOR_KEYS": v} for v in ("", "x", KEYS[0][1:], KEYS[0].upper(), ",".join((*KEYS, KEYS[0])), 5, ["a"]))):
            self.assertIsNone(self.load(HALVES, bad)[0], str(bad)[:20])

    def test_half_a_token_or_anything_beside_it_loads_nothing(self):
        one, two = HALVES.items()
        for held in ("", "{}", "not json", dict([one]), dict([two]), {**HALVES, "OTHER": "x"}, {**HALVES, two[0]: ""}):
            self.assertIsNone(self.load(held)[0], sorted(held))


if __name__ == "__main__":
    unittest.main(buffer=True)
