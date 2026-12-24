# dolphin-costume-archive.tf
#
# Costume Party's archive in the Dolphin account (dolphin-aws costume.tf: every costume seen, versioned) keeps every
# version, whoever asks. Only one role here in the management account may delete a version for good, for a person who asked
# for their data to be deleted.
#
# Why not in the Dolphin account itself: its administrator is every agent on nextjs-dev (dolphin-bootstrap.tf,
# "BOX-WIDE GRANT"). A bucket policy or a role there could be rewritten from inside, and Object Lock's governance mode would
# let that administrator past. A resource control policy cannot be lifted from there, not even by that account's root user.
#
# Instead of S3's MFA delete, which only the account's root user can turn on, and which then needs root and its device for
# every deletion. What differs: with MFA delete, administration of this management account could not delete either. Here it can,
# through the role below, or by taking this policy away.
#
# What it stops in that bucket: deleting a version, suspending versioning, a lifecycle rule (S3 itself would then delete),
# and deleting the bucket. A plain delete still works; it leaves a marker, and every version stays.

locals {
  costume_archive_arn = "arn:aws:s3:::dolphin-costume-archive-${local.dolphin_account_id}"
  costume_archive_keep = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "VersionsGoByOneRoleOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:DeleteObjectVersion"
        Resource  = "${local.costume_archive_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.costume_archive_purge.arn } }
      },
      {
        Sid       = "TheBucketKeepsEveryVersion"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteBucket", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration"]
        Resource  = local.costume_archive_arn
      },
    ]
  }
}

resource "aws_organizations_policy" "costume_archive_keep" {
  name        = "costume-archive-keep"
  description = "Costume Party's archive in the Dolphin account keeps every version; one role may delete one"
  type        = "RESOURCE_CONTROL_POLICY"
  content     = jsonencode(local.costume_archive_keep)
  depends_on  = [aws_organizations_organization.security]
}

# The Dolphin account alone: never its OU or the root.
resource "aws_organizations_policy_attachment" "costume_archive_keep" {
  policy_id = aws_organizations_policy.costume_archive_keep.id
  target_id = aws_organizations_account.dolphin.id
}

# Taken on a jumpbox for one person's deletion, with the list the deletion job wrote for it (dolphin-labs
# docs/costume/COSTUME.md, "Delete my data"). Before it deletes, the purge checks from the archive's own records that each
# file is that person's, so the role reads those and the saved rooms, but no picture and no clip. The two buckets let it in
# by their own policies (dolphin-aws costume.tf); without those it reaches nothing.
resource "aws_iam_role" "costume_archive_purge" {
  name                 = "costume-archive-purge"
  description          = "Delete one person's versions from Costume Party's archive, after they asked for it. Jumpbox only."
  max_session_duration = 3600 # the smallest IAM allows
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.jumpbox_admin[0].arn }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "costume_archive_purge" {
  name = "one-persons-versions"
  role = aws_iam_role.costume_archive_purge.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "arn:aws:s3:::dolphin-costume-${local.dolphin_account_id}/data/purge/*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource = local.costume_archive_arn
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource = [for p in ["records/*.json", "people/*", "snapshots/*"] : "${local.costume_archive_arn}/${p}"]
      },
      {
        Effect   = "Allow"
        Action   = "s3:DeleteObjectVersion"
        Resource = "${local.costume_archive_arn}/*"
      },
    ]
  })
}
