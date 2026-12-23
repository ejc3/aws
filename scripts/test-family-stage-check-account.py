#!/usr/bin/env python3
"""family-stage-check-account.tf: the account Family's staging is checked with is made by Terraform, read by administration
only, given to dolphin-labs' main-only `cloudflare-deploy` environment, and in no file, output or public address."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "family-stage-check-account.tf").read_text()
README = (ROOT / "README.md").read_text()
OTHERS = {p.name: p.read_text() for p in ROOT.glob("*.tf") if p.name != "family-stage-check-account.tf"}
SECTION = README.split("### Family staging's checking account\n")[1].split("\n### ")[0]


def block(kind, name):
    m = re.search(r'^resource "%s" "%s" \{\n(.*?)^\}' % (kind, name), TF, re.M | re.S)
    assert m, (kind, name)
    return m.group(1)


class Account(unittest.TestCase):
    def test_what_family_accepts_and_nobody_guesses(self):
        # dolphin-labs apps/family/server/src/family/check-account.ts: 24 letters and digits or more, and 8 digits.
        for suffix in ("", "_teen"):
            self.assertRegex(block("random_password", f"family_stage_check{suffix}_name"),
                             r"length\s+= 32\n\s+upper\s+= false\n\s+special = false")
            self.assertRegex(block("random_password", f"family_stage_check{suffix}_code"),
                             r"length\s+= 8\n\s+upper\s+= false\n\s+lower\s+= false\n\s+special = false")
        self.assertIn('"check-${random_password.family_stage_check_name.result}@family-smoke.invalid"', TF)
        self.assertIn('"teen-${random_password.family_stage_check_teen_name.result}@family-smoke.invalid"', TF)
        self.assertIn(
            'FAMILY_CHECK = "${local.family_stage_check_address} ${local.family_stage_check_code}\\n${local.family_stage_check_teen_address} ${local.family_stage_check_teen_code}"',
            TF,
        )

    def test_only_administration_reads_it_and_the_rule_is_there_first(self):
        policy = block("aws_secretsmanager_secret_policy", "family_stage_check")
        for part in ('Effect    = "Deny"', 'Principal = "*"', "secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue",
                     '"aws:PrincipalArn" = local.games_mp_admin_principals', "block_public_policy = true"):
            self.assertIn(part, policy)
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.family_stage_check]",
                      block("aws_secretsmanager_secret_version", "family_stage_check"))

    def test_dolphin_labs_gets_it_in_the_main_only_environment_in_two_parts(self):
        # GitHub masks a secret as a whole, and a check uses the address and the code apart.
        for suffix in ("", "_teen"):
            for part in ("address", "code"):
                given = block("github_actions_environment_secret", f"family_stage_check{suffix}_{part}")
                self.assertIn(f'"FAMILY_STAGE_CHECK{suffix.upper()}_{part.upper()}"', given)
                self.assertRegex(given, rf"plaintext_value = local\.family_stage_check{suffix}_{part}\n")
                self.assertIn("github_repository_environment.dolphin_labs_cloudflare_deploy.environment", given)
                self.assertIn("github_repository_environment_deployment_policy.dolphin_labs_cloudflare_deploy_main", given)
        self.assertRegex(OTHERS["dolphin-labs-ci-logs.tf"], r'dolphin_labs_cloudflare_deploy_main" \{(?s:.)*?branch_pattern = "main"')

    def test_nowhere_else_and_no_address_of_its_own(self):
        for name, text in OTHERS.items():
            self.assertNotRegex(text, r"family_stage_check(_teen)?_(address|code|name)\b", name)
        self.assertNotIn('output "', TF)
        self.assertNotRegex(TF, r'resource "cloudflare_')
        self.assertNotRegex(TF + SECTION, r"(check|teen)-[a-z0-9]{24}|@family-smoke\.invalid \d{8}")


class Commands(unittest.TestCase):
    """The README's own commands, against stand-ins: the account goes through pipes, never an argument or the screen."""

    def test_step_three_and_four(self):
        blocks = re.findall(r"```bash\n(.*?)```", SECTION, re.S)
        self.assertEqual(len(blocks), 2)
        # A jumpbox's shell is zsh, which reads the `:r` of `$id:role` as an instruction: every such name is braced.
        self.assertNotRegex("".join(blocks), r"\$[A-Za-z_]+:")
        account = "check-0123456789abcdef01234567@family-smoke.invalid 24681357"
        fakes = f"""
          T=$(mktemp -d); export DOLPHIN=$T; mkdir -p $T/apps/family/scripts
          printf 'import sys; open("%s/script","w").write(sys.stdin.read())' $T > $T/apps/family/scripts/family-check-household.py
          terraform() {{ echo '{{"account_id":"000000000000"}}'; }}
          aws() {{ printf '%s\\n' "$*" >> $T/args
            case "$*" in
              *assume-role*) printf 'AK\\tSK\\tST\\n' ;;
              *get-secret-value*) printf %s '{json.dumps({"FAMILY_CHECK": account})}' ;;
              *put-secret-value*) printf '%s %s ' "$AWS_ACCESS_KEY_ID" "$AWS_SESSION_TOKEN" > $T/put; cat >> $T/put; echo constellation/nonprod/family-check ;;
            esac; }}
        """
        tail = "\necho ---; cat $T/put; echo; echo ---; cat $T/script; echo ---; cat $T/args; rm -rf $T"
        code = "\n".join(re.sub(r"(?m)^   ", "", b) for b in blocks)
        for shell in filter(shutil.which, ("bash", "zsh")):
            with self.subTest(shell):
                self.moves_only_through_pipes([shell, "-c", fakes + code + tail], account)

    def moves_only_through_pipes(self, command, account):
        out = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        said, put, script, args = out.stdout.split("---\n")
        self.assertEqual(said, "constellation/nonprod/family-check\n")
        self.assertEqual(put.strip(), "AK ST " + json.dumps({"FAMILY_CHECK": account}, separators=(",", ":")))
        self.assertEqual(script.strip(), account)
        self.assertNotIn("check-0", args + out.stderr)
        self.assertIn("arn:aws:iam::000000000000:role/OrganizationAccountAccessRole", args)


if __name__ == "__main__":
    unittest.main(buffer=True)
