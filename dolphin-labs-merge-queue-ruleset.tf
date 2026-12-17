# dolphin-labs-merge-queue-ruleset.tf
#
# Only the merge queue's own GitHub App may create, move or delete a merge queue batch branch in
# dolphin-labs-hq/dolphin-labs (dolphin-labs#2515; owner, 2026-11-28: "Yes do whatever we need to").
#
# The pooled merge queue there (docs/MERGE_QUEUE.md, .github/scripts/merge-queue.cjs) pushes each batch as
# `merge-queue/batch-<time>-<first PR>` and opens it as one pull request. Until this ruleset anyone with write access
# could push to such a branch. The review gates then fail the batch, because `merge-queue.cjs verify-batch` requires
# the branch's newest push to be the App's, but only after the push. With the ruleset GitHub refuses the push itself.
#
# What the queue does to these branches, each as the App's installation token (merge-queue.yml mints it and gives it
# to the checkout, so `git push` is the App's too), which is why the App is a bypass actor for all three rules:
#   creation   openBatch: `git push --force origin <head>:refs/heads/merge-queue/batch-...`
#   update     a rebuild force-pushes the same branch (so the bypass must cover a non-fast-forward update)
#   deletion   closeBatch: `DELETE /repos/.../git/refs/heads/<branch>`
# Landing is a rebase merge of the batch's pull request into main (`PUT /pulls/N/merge`), which moves main and not
# the batch branch, so main's own ruleset (`main-pr-required`, not managed here) is what governs it, as before.
#
# Not matched, on purpose: `merge-queue/preflight/*` (a unit's preflight branch) and `merge-queue/revert-<N>` (a
# revert a person lands). The queue pushes those with the same token, but nothing trusts them as a batch.
#
# The bypass list is the whole point: an organization admin, a repository role or a deploy key added to it could
# push a batch branch again. scripts/test-dolphin-labs-merge-queue-ruleset.py holds it to the one App.

locals {
  # The App's id, which is how a ruleset names an App as a bypass actor (never an installation id):
  # `gh api /apps/dolphin-labs-merge-queue -q .id`.
  dolphin_labs_merge_queue_app_id = 5944557
}

# Through the administration agent's GitHub App on dolphin-labs-hq (provider github.dolphin_labs_ci,
# dolphin-labs-ci-logs.tf). A ruleset needs the repository's Administration write, as the environments that provider
# already manages do.
resource "github_repository_ruleset" "dolphin_labs_merge_queue_batches" {
  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_labs_ci_repository
  name        = "merge-queue-batches"
  target      = "branch"
  enforcement = "active"

  conditions {
    ref_name {
      include = ["refs/heads/merge-queue/batch-*"]
      exclude = []
    }
  }

  bypass_actors {
    actor_id    = local.dolphin_labs_merge_queue_app_id
    actor_type  = "Integration"
    bypass_mode = "always"
  }

  rules {
    creation = true
    update   = true
    deletion = true
  }
}
