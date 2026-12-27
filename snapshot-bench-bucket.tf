# snapshot-bench-bucket.tf
#
# A scratch bucket for one measurement: how fast an fcvm VM starts when its snapshot (6 GB and more) is in S3 and not on
# the host. It holds snapshots of public browser images with public pages, made on a pbox for the test, and nothing else.
#
# In the home region of the parallel boxes, so the reads stay in the region. dev-server-role writes and reads it; the
# grant is in the bucket's policy because that role's inline policies are at IAM's limit. A box has no role: the dev box
# gives it presigned URLs, which end with the dev box's session. Every object is deleted after 3 days.

resource "aws_s3_bucket" "snapshot_bench" {
  provider = aws.ohio
  bucket   = "ejc3-snapshot-bench-use2"
  tags     = { Name = "snapshot-bench", Project = "fcvm" }
}

resource "aws_s3_bucket_public_access_block" "snapshot_bench" {
  provider                = aws.ohio
  bucket                  = aws_s3_bucket.snapshot_bench.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "snapshot_bench" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.snapshot_bench.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "snapshot_bench" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.snapshot_bench.id
  rule {
    id     = "scratch"
    status = "Enabled"
    filter {}
    expiration {
      days = 3
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_policy" "snapshot_bench" {
  provider = aws.ohio
  bucket   = aws_s3_bucket.snapshot_bench.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TlsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.snapshot_bench.arn, "${aws_s3_bucket.snapshot_bench.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "DevServerObjects"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.dev_server.arn }
        Action    = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource  = "${aws_s3_bucket.snapshot_bench.arn}/*"
      },
      {
        Sid       = "DevServerList"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.dev_server.arn }
        Action    = ["s3:ListBucket", "s3:ListBucketMultipartUploads"]
        Resource  = aws_s3_bucket.snapshot_bench.arn
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.snapshot_bench]
}
