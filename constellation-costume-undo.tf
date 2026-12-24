# constellation-costume-undo.tf
#
# The right to undo one person's pending data deletion in Costume Party for them, at their own word (ejc3/constellation
# docs/COSTUME.md, "Delete my data"; its command apps/api/src/costume/data-undo-run.ts). Administration takes this role on
# a jumpbox for that one job, instead of its own rights over the whole account, and only when the owner has said yes for
# that person.
#
# It lists and reads the deletion requests, and changes one that exists. It cannot delete a file, read a photo, a clip or a
# room, or make a request for someone who has none (a write has to name the version it replaces). What it writes does
# decide whether the deletion job deletes that person, so it is for that command only. A session ends after an hour, the
# shortest limit IAM has; ask for 15 minutes:
#
#   aws sts assume-role --role-arn <this role> --role-session-name costume-undo --duration-seconds 900
#
# It covers the server in the constellation account, which testers' apps use until the move, not the one in the Dolphin
# account. It goes away with Costume Party's part of that account (issue #1212).

locals {
  costume_undo_bucket_arn = "arn:aws:s3:::constellation-costume-${local.constellation_account_id}"
}

resource "aws_iam_role" "costume_undo" {
  provider             = aws.constellation
  name                 = "costume-deletion-undo"
  description          = "Undo one person's pending Costume Party deletion, at their word and with the owner's yes. Jumpbox only."
  max_session_duration = 3600 # the smallest IAM allows
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${local.constellation_account_id}:role/OrganizationAccountAccessRole" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "costume_undo" {
  provider = aws.constellation
  name     = "deletion-requests-only"
  role     = aws_iam_role.costume_undo.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = local.costume_undo_bucket_arn
        Condition = { StringLike = { "s3:prefix" = "data/ledger/*" } }
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${local.costume_undo_bucket_arn}/data/ledger/*"
      },
      {
        Effect    = "Allow"
        Action    = "s3:PutObject"
        Resource  = "${local.costume_undo_bucket_arn}/data/ledger/*"
        Condition = { Null = { "s3:if-match" = "false" } }
      },
    ]
  })
}
