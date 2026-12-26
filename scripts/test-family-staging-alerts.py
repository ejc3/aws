#!/usr/bin/env python3
"""family-staging-alerts.tf: which switches are on, and README's own command that puts the bot's token and the owner's chat into one
secret of the staging account, run against stand-ins: both go through pipes, and never into an argument or onto the screen."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-staging-alerts.tf").read_text()
SECTION = (ROOT / "README.md").read_text().split("### Family staging's alarms\n")[1].split("\n### ")[0]
TOKEN = "123:synthetic-token"


class Switches(unittest.TestCase):
    def test_the_alarms_are_on_and_the_sending_address_uses_the_set(self):
        for name, value in (("family_staging_alerts_enabled", "true"), ("family_staging_sign_in_events_enabled", "true")):
            self.assertRegex(TF, r'variable "%s" \{\n  type\s+= bool\n  default\s+= %s\b' % (name, value))

    def test_no_plan_needs_a_private_value(self):
        # applies run from a fresh worktree, which has no terraform.tfvars
        self.assertNotRegex(TF, r"var\.family_(prod|staging)_alert_")
        self.assertIn("email_endpoint      = local.browser_manager_owner", TF)
        self.assertIn("telegram_secret_arn = aws_secretsmanager_secret.family_staging_alert_telegram[0].arn", TF)
        self.assertNotIn("aws_secretsmanager_secret_version", TF)

    def test_the_function_reads_the_secret_the_jumpbox_fills_it_and_nobody_else_does_either(self):
        policy = re.search(r'^resource "aws_secretsmanager_secret_policy" "family_staging_alert_telegram" \{\n(.*?)^\}', TF, re.M | re.S)[1]
        read, change = policy.split('Sid       = "OnlyAdministrationChanges"')
        for part in (read, change):
            self.assertIn('Effect    = "Deny"', part.replace('        Effect    = "Deny"', 'Effect    = "Deny"'))
            self.assertIn("ArnNotEquals", part)
        self.assertIn('["OrganizationAccountAccessRole", "family-alerts-telegram"]', read)
        self.assertNotIn("family-alerts-telegram", change)
        self.assertRegex((ROOT / "modules/family-alerts/main.tf").read_text(), r'resource "aws_iam_role" "channel" \{\n  for_each = local\.channels\n  name\s+= "family-alerts-\$\{each\.key\}"')
        self.assertIn("recovery_window_in_days = 0", TF)  # off and on again within a week

    def test_the_identity_service_may_send_with_the_set_before_the_address_uses_it(self):
        self.assertRegex((ROOT / "family-identity-mail.tf").read_text(),
                         r"configuration_set_arn\s+= one\(aws_sesv2_configuration_set\.family_staging\[\*\]\.arn\)")


class Secret(unittest.TestCase):
    def run_it(self, shell, bot, alerts, session="AK\\tSK\\tST"):
        block = re.findall(r"```bash\n(.*?)```", SECTION, re.S)[0]
        self.assertNotRegex(block, r"\$[A-Za-z_]+:")  # zsh reads the `:r` of `$id:role` as an instruction
        fakes = f"""
          T=$(mktemp -d); trap 'rm -rf $T' EXIT
          terraform() {{ echo '{{"account_id":"000000000000"}}'; }}
          aws() {{ printf '%s\\n' "$*" >> $T/args
            case "$*" in
              *assume-role*) printf '{session}\\n' ;;
              *put-secret-value*) cat > $T/in; [ -s $T/in ] || return 1; {{ printf '%s ' "$AWS_ACCESS_KEY_ID"; cat $T/in; }} > $T/put; echo family-alerts/telegram ;;
              *family/telegram-bot*) printf %s '{json.dumps(bot)}' ;;
              *alerts/telegram*) printf %s '{json.dumps(alerts)}' ;;
            esac; }}
        """
        code = fakes + re.sub(r"(?m)^   ", "", block) + "\necho ---; cat $T/put 2>/dev/null; echo; echo ---; cat $T/args"
        r = subprocess.run([shell, "-c", code], capture_output=True, text=True, timeout=60)
        said, put, args = r.stdout.split("---\n")
        self.assertNotIn(TOKEN, said + args + r.stderr)
        self.assertNotIn("987654", said + args + r.stderr)
        return said.strip(), put.strip(), args

    def test_both_go_into_the_staging_accounts_secret_and_nobody_sees_them(self):
        for shell in filter(shutil.which, ("bash", "zsh")):
            for chat in ("987654", 987654):
                with self.subTest(shell=shell, chat=chat):
                    said, put, args = self.run_it(shell, {"TELEGRAM_BOT_TOKEN": TOKEN}, {"bot_token": "other", "chat_id": chat})
                    self.assertEqual(said, "family-alerts/telegram")
                    self.assertEqual(put, "AK " + json.dumps({"bot_token": TOKEN, "chat_id": "987654"}, separators=(",", ":")))
                    self.assertIn("arn:aws:iam::000000000000:role/OrganizationAccountAccessRole", args)

    def test_nothing_is_written_without_a_token_a_persons_chat_or_a_session(self):
        good = {"TELEGRAM_BOT_TOKEN": TOKEN}, {"chat_id": "987654"}
        for shell in filter(shutil.which, ("bash", "zsh")):
            for bot, alerts, more in (({}, good[1], {}), (good[0], {"chat_id": "-100987654"}, {}), (good[0], {}, {}), (*good, {"session": ""})):
                with self.subTest(shell=shell, bot=bool(bot), alerts=alerts, **more):
                    said, put, _ = self.run_it(shell, bot, alerts, **more)
                    self.assertEqual((said, put), ("", ""))



class Simulations(unittest.TestCase):
    def test_each_policy_simulation_says_which_region_it_is_about(self):
        """AWS's simulator has none of its own, and the accounts' rules on Regions then refuse everything: the plan would fail on main."""
        root = Path(__file__).resolve().parents[1]
        found = [(path.name, body) for path in [*root.glob("*.tf"), *root.glob("modules/**/*.tf")] if ".terraform" not in path.parts
                 for body in re.findall(r'^data "aws_iam_principal_policy_simulation" "\w+" \{\n(.*?)^\}', path.read_text(), re.M | re.S)]
        self.assertGreaterEqual(len(found), 1)
        for name, body in found:
            self.assertRegex(body, r'context \{\n\s+key\s+= "aws:RequestedRegion"\n\s+type\s+= "string"\n\s+values\s+= \[(local\.family_primary_region|var\.\w*region)\]\n', name)


if __name__ == "__main__":
    unittest.main(buffer=True)
