#!/usr/bin/env python3
"""dolphin-labs-merge-queue-ruleset.tf: only the merge queue's own GitHub App may create, move or delete a
`merge-queue/batch-*` branch in dolphin-labs-hq/dolphin-labs (dolphin-labs#2515). Offline."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "dolphin-labs-merge-queue-ruleset.tf").read_text()
CI_LOGS = (ROOT / "dolphin-labs-ci-logs.tf").read_text()
# `gh api /apps/dolphin-labs-merge-queue -q .id`
MERGE_QUEUE_APP_ID = "5944557"


def code(text):
    """The file without its comments, so no assertion is met by prose."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


CODE = code(TF)


def ruleset():
    found = re.findall(r'^resource "github_repository_ruleset" "([a-z_]+)" \{\n(.*?)^\}', CODE, re.M | re.S)
    assert [name for name, _ in found] == ["dolphin_labs_merge_queue_batches"], found
    return found[0][1]


def nested(body, name):
    return re.findall(r"^  %s \{\n(.*?)^  \}" % name, body, re.M | re.S)


class RulesetTests(unittest.TestCase):
    def test_it_is_an_active_branch_ruleset_on_dolphin_labs_through_the_administration_app(self):
        body = ruleset()
        self.assertIn("provider    = github.dolphin_labs_ci", body)
        self.assertIn("repository  = local.dolphin_labs_ci_repository", body)
        self.assertIn('dolphin_labs_ci_repository  = "dolphin-labs"', CI_LOGS)
        provider = re.search(r'^provider "github" \{\n  alias = "dolphin_labs_ci"\n(.*?)^\}', CI_LOGS, re.M | re.S).group(1)
        self.assertIn('owner = "dolphin-labs-hq"', provider)
        self.assertIn('target      = "branch"', body)
        # "evaluate" only reports, and "disabled" does nothing: a push would go through.
        self.assertIn('enforcement = "active"', body)

    def test_it_covers_the_batch_branches_and_nothing_else(self):
        (conditions,) = nested(ruleset(), "conditions")
        self.assertEqual(re.findall(r"include = (\[.*?\])", conditions), ['["refs/heads/merge-queue/batch-*"]'])
        self.assertEqual(re.findall(r"exclude = (\[.*?\])", conditions), ["[]"])

    def test_creation_update_and_deletion_are_all_restricted(self):
        (rules,) = nested(ruleset(), "rules")
        self.assertEqual(sorted(re.findall(r"^    (\w+)\s*=\s*(\w+)$", rules, re.M)),
                         [("creation", "true"), ("deletion", "true"), ("update", "true")])

    def test_the_merge_queue_app_is_the_only_bypass_actor(self):
        actors = nested(ruleset(), "bypass_actors")
        self.assertEqual(len(actors), 1, actors)
        self.assertEqual(sorted(re.findall(r"^    (\w+)\s*=\s*(.+)$", actors[0], re.M)),
                         [("actor_id", "local.dolphin_labs_merge_queue_app_id"),
                          ("actor_type", '"Integration"'),
                          # The queue pushes; "pull_request" would let it bypass only by merging a pull request.
                          ("bypass_mode", '"always"')])
        self.assertEqual(re.findall(r"dolphin_labs_merge_queue_app_id = (\S+)", CODE), [MERGE_QUEUE_APP_ID])
        # No dynamic block or second resource can add another actor.
        self.assertNotIn("dynamic", CODE)
        self.assertEqual(CODE.count("bypass_actors"), 1)
        for other in ("OrganizationAdmin", "RepositoryRole", "Team", "DeployKey"):
            self.assertNotIn(other, CODE)


if __name__ == "__main__":
    unittest.main(buffer=True)
