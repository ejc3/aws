#!/usr/bin/env python3
"""Production's and the backup account's alarms: no plan needs a private value, and scripts/family-alerts-secret.sh, run here for real
against stand-ins, puts the bot's token and the owner's chat into the right account without anybody seeing them."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "family-alerts-secret.sh"
TOKEN, CHAT = "123:synthetic-token", "987654"
ACCOUNTS = {"production": ("/infra/family-prod", "111111111111"), "backup": ("/infra/family-backup", "222222222222")}

AWS = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
here, a = Path(os.environ["HERE"]), " ".join(sys.argv[1:])
open(here / "seen", "a").write(a + repr(dict(os.environ)))
open(here / "log", "a").write(os.environ.get("AWS_ACCESS_KEY_ID", "-") + "/" + os.environ.get("AWS_PROFILE", "-") + " " + a + "\n")
if "ssm get-parameter" in a: print(json.dumps({"account_id": json.loads(os.environ["POINTERS"])[sys.argv[sys.argv.index("--name") + 1]]}))
elif "assume-role" in a: print(os.environ.get("SESSION", "ASIAFAMILY\tfake-secret\tfake-session"))
elif "put-secret-value" in a:
    if os.environ.get("MISSING"): sys.exit("An error occurred (ResourceNotFoundException)")
    (here / "put").write_text(sys.stdin.read()); print("family-alerts/telegram")
else:
    held = json.loads(os.environ["HELD"]).get(sys.argv[sys.argv.index("--secret-id") + 1])
    if held is None: sys.exit("An error occurred (ResourceNotFoundException)")
    print(json.dumps(held))
"""


class Wiring(unittest.TestCase):
    def test_no_plan_needs_a_private_value_and_both_are_off(self):
        # applies run from a fresh worktree, which has no terraform.tfvars
        for account, name in (("prod", "family-production-alerts.tf"), ("backup", "family-production-backup.tf")):
            text = (ROOT / name).read_text()
            self.assertRegex(text, rf'variable "family_{account}_alerts_enabled" \{{\n  type\s+= bool\n  default\s+= false')
            self.assertNotRegex(text, r"family_\w+_alert_(email|telegram_secret_arn)")
            call = re.search(rf'module "family_{account}_alerts" \{{\n(.*?)^\}}', text, re.M | re.S)[1]
            self.assertRegex(call, r"email_endpoint\s+= local\.browser_manager_owner\b")
            self.assertRegex(call, rf"telegram_secret_arn = module\.family_{account}_alerts_secret\[0\]\.arn")
            secret = re.search(rf'module "family_{account}_alerts_secret" \{{\n(.*?)^\}}', text, re.M | re.S)[1]
            self.assertRegex(secret, rf"aws = aws\.family_{account}\b")
            self.assertRegex(secret, rf"account_id\s+= module\.family_{account}_account\.account_id")

    def test_a_value_is_whole_by_the_functions_own_measure(self):
        delivery = (ROOT / "modules/family-alerts/delivery.py").read_text()
        self.assertIn('[0-9]{1,20}:[A-Za-z0-9_-]{1,128}', delivery)
        self.assertIn('[0-9]{1,20}:[A-Za-z0-9_-]{1,128}', SCRIPT.read_text())

    def test_the_names_are_the_ones_used_elsewhere(self):
        module = (ROOT / "modules/family-alerts-secret/main.tf").read_text()
        self.assertNotIn("aws_secretsmanager_secret_version", module)
        self.assertRegex((ROOT / "modules/family-alerts/main.tf").read_text(), r'"aws_iam_role" "channel" \{\n  for_each = local\.channels\n  name\s+= "family-alerts-\$\{each\.key\}"')
        accounts = (ROOT / "family-production-accounts.tf").read_text()
        self.assertIn('bootstrap_role_name       = "FamilyAccountBootstrapRole"', accounts)
        self.assertIn("role/FamilyAccountBootstrapRole", SCRIPT.read_text())
        for app in ("family-prod", "family-backup"):
            self.assertRegex(accounts, rf'app\s+= "{app}"')


class Script(unittest.TestCase):
    def run_it(self, *args, held=None, **more):
        with tempfile.TemporaryDirectory() as tmp:
            here = Path(tmp)
            (here / "aws").write_text(AWS)
            (here / "jq").write_text(f'#!/bin/sh\n{{ echo "$*"; env; }} >> "$HERE/seen"\nexec {shutil.which("jq")} "$@"\n')
            for name in ("aws", "jq"):
                (here / name).chmod(0o700)
            held = {"family/telegram-bot": {"TELEGRAM_BOT_TOKEN": TOKEN}, "alerts/telegram": {"bot_token": "other", "chat_id": CHAT}} if held is None else held
            pointers = {pointer: account for pointer, account in ACCOUNTS.values()}
            # HELD is the stand-ins' own and is taken out of what is searched
            env = {"HERE": tmp, "PATH": f"{tmp}:{os.environ['PATH']}", "HELD": json.dumps(held), "POINTERS": json.dumps(pointers), "AWS_PROFILE": "example-profile", **more}
            r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)
            read = lambda name: (here / name).read_text() if (here / name).exists() else ""
            seen = r.stdout + r.stderr + re.sub(r"(?m)^HELD=.*$|'HELD': '.*?\}\}'", "", read("seen"))
            self.assertFalse(TOKEN in seen or CHAT in seen, "a value was seen")
            return r.returncode, r.stdout.strip(), read("put"), read("log")

    def test_both_go_into_the_accounts_own_secret(self):
        for which, (pointer, account) in ACCOUNTS.items():
            code, said, put, log = self.run_it(which)
            self.assertEqual((code, said.splitlines()[0]), (0, "family-alerts/telegram"))
            self.assertIn("look at every alarm once", said)
            self.assertEqual(put, json.dumps({"bot_token": TOKEN, "chat_id": CHAT}, separators=(",", ":")))
            self.assertIn(f"arn:aws:iam::{account}:role/FamilyAccountBootstrapRole", log)
            self.assertEqual([l.split()[0] for l in log.splitlines() if "put-secret-value" in l], ["ASIAFAMILY/-"])
            self.assertEqual([l.split()[0] for l in log.splitlines() if "get-secret-value" in l], ["-/example-profile"] * 2)

    def test_nothing_is_put_and_it_says_so(self):
        bot, chat = {"family/telegram-bot": {"TELEGRAM_BOT_TOKEN": TOKEN}}, {"alerts/telegram": {"chat_id": CHAT}}
        for case in (dict(held=bot), dict(held=chat), dict(held={}), dict(held={**bot, "alerts/telegram": {"chat_id": "-100" + CHAT}}),
                     dict(held={**bot, "alerts/telegram": {}}), dict(held={**bot, "alerts/telegram": {"chat_id": CHAT + "\n"}}),
                     *(dict(held={**chat, "family/telegram-bot": {"TELEGRAM_BOT_TOKEN": bad}}) for bad in ("", TOKEN + "\n", "synthetic-token")), dict(SESSION=""), dict(MISSING="1"), dict(POINTERS='{"/infra/family-prod": null}')):
            code, said, put, _ = self.run_it("production", **case)
            self.assertNotEqual(code, 0, case)
            self.assertEqual((said, put), ("", ""), case)
        for args in ((), ("staging",), ("production", "backup")):
            self.assertEqual(self.run_it(*args)[0], 2)

    def test_names_the_caller_exported_hand_nothing_on(self):
        self.assertEqual(self.run_it("backup", ID="x", SECRET="x", TOKEN="x", ACCOUNT="x", line="x")[0], 0)


if __name__ == "__main__":
    unittest.main(buffer=True)
