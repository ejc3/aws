# spot-zones.tf -- Spot prices of every zone of the four US regions, every five minutes, in one record.
#
# WHY (#1851; owner, 2027-01-01: "get the survey more useful", "be willing to spread across regions in the us when there
# is a large difference"): the manager of dolphin-labs' test machines (dolphin-labs#14887) picks the type and the zone of
# each machine by price, and the same machine costs two to three times as much in one region as in another. The nightly
# survey of pbox-spot-survey.tf is made for the `pbox` menu (one answer a flavor, its best zones, once a night) and stays.
#
# WHAT: scripts/spot-zones.py writes s3://spot-zones-<account>/zones.json. Its "format" says what each field is. Prices
# and history: every run. Placement scores: once an hour, each with the time it was read.
#
# SCORES, AWS's limits (EC2 User Guide, "Spot placement score", read 2027-01-01):
#   - "We can limit the number of new request configurations within a 24-hour period if we detect patterns not associated
#     with the intended use [...]. If you reach the limit, you can retry the request configurations that you've already
#     used". No number is given. So what counts is how many different questions are asked, not how often: this asks the
#     same ten (five groups, two sets of regions) all day, and leaves the rest to `pbox capacity` and the nightly survey.
#   - "you must specify at least three different instance types, otherwise Amazon EC2 will return a low Spot placement
#     score". So a score speaks for a group of like types, never for one type, and a zone that offers fewer than three
#     of them has none (us-west-1: c7a.8xlarge without m7a and r7a, and c8g.metal without c8gn and c8gd).
#
# WHY S3: the record is about 77 KB. Its rows alone, without field names, are 16 KB, over the 8 KB of an SSM parameter.
#
# COST: about $2 a month. Lambda about $1.50 (8,900 runs, reckoned at 25 s and 512 MB; the run took 16 s from a dev box),
# the metric $0.30, the alarm $0.10, S3 requests $0.05. The EC2 questions are free.
#
# READERS: the bucket policy names them. The manager's role is added there when it exists (modules/runner-keeper, #1843).
# A reader uses its usual region when "generated_at" is over 15 minutes old or a region has an "error"; the alarm says so too.
#
# `aws lambda invoke --function-name spot-zones --payload '{"dry_run": true}' --cli-binary-format raw-in-base64-out
# /dev/stdout` answers with the record and writes nothing.

variable "spot_zones_groups" {
  description = "Machine types whose Spot price is read in every US zone (spot-zones.tf), in groups of like machines that share a placement score. types: in the record. also: only named in the score question, which needs three types"
  type = map(object({
    types = list(string)
    also  = optional(list(string), [])
  }))
  default = {
    # Graviton4 bare metal by memory a core (x8g has 16 GB). Both sizes together: of one size, most regions offer only two
    # types with 4 GB a core (m8g, m8gd), and us-west-1 only two with 8 GB.
    "arm-metal-2gb" = { types = ["c8g.metal-24xl", "c8gn.metal-24xl", "c8gd.metal-24xl", "c8g.metal-48xl", "c8gn.metal-48xl", "c8gd.metal-48xl"] }
    "arm-metal-4gb" = { types = ["m8g.metal-24xl", "m8gd.metal-24xl", "m8g.metal-48xl", "m8gd.metal-48xl"] }
    "arm-metal-8gb" = { types = ["r8g.metal-24xl", "r8gd.metal-24xl", "x8g.metal-24xl", "r8g.metal-48xl", "r8gd.metal-48xl", "x8g.metal-48xl"] }

    "amd-metal-24xl" = { types = ["c8a.metal-24xl"], also = ["m8a.metal-24xl", "r8a.metal-24xl"] }
    "amd-8xlarge"    = { types = ["c7a.8xlarge"], also = ["m7a.8xlarge", "r7a.8xlarge"] }
  }

  validation {
    condition     = alltrue([for g in values(var.spot_zones_groups) : length(g.types) > 0 && length(distinct(concat(g.types, g.also))) >= 3])
    error_message = "Each group needs a type to record and three different types in all: AWS scores a question with fewer low, whatever the capacity."
  }
  validation {
    condition     = length(flatten(values(var.spot_zones_groups)[*].types)) == length(distinct(flatten(values(var.spot_zones_groups)[*].types)))
    error_message = "A type belongs to one group."
  }
}

locals {
  # Regions asked for scores together. AWS answers with its best ten zones, so no more than ten zones in a set: 6 + 3, 2 + 4.
  spot_zones_region_sets = [["us-east-1", "us-east-2"], ["us-west-1", "us-west-2"]]
  spot_zones_key         = "zones.json"
  spot_zones_readers     = [aws_iam_role.nextjs_dev.arn, aws_iam_role.dev_server.arn]
}

resource "aws_s3_bucket" "spot_zones" {
  bucket = "spot-zones-${data.aws_caller_identity.current.account_id}"
  tags   = { Name = "spot-zones" }
}

resource "aws_s3_bucket_public_access_block" "spot_zones" {
  bucket                  = aws_s3_bucket.spot_zones.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "spot_zones" {
  bucket = aws_s3_bucket.spot_zones.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# Here and not in the readers' own policies: a dev box role is near IAM's size limit (applied-status.tf).
resource "aws_s3_bucket_policy" "spot_zones" {
  bucket = aws_s3_bucket.spot_zones.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ReadTheRecord"
        Effect    = "Allow"
        Principal = { AWS = local.spot_zones_readers }
        Action    = "s3:GetObject"
        Resource  = "${aws_s3_bucket.spot_zones.arn}/${local.spot_zones_key}"
      },
      {
        Sid       = "TlsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.spot_zones.arn, "${aws_s3_bucket.spot_zones.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.spot_zones]
}

data "archive_file" "spot_zones" {
  type        = "zip"
  output_path = "${path.module}/.terraform/spot-zones.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/spot-zones.py")
  }
}

resource "aws_iam_role" "spot_zones" {
  name = "spot-zones"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "spot_zones" {
  name = "spot-zones"
  role = aws_iam_role.spot_zones.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Read-only questions about EC2 capacity and prices; none of these can be resource scoped.
        Sid    = "AskAboutSpot"
        Effect = "Allow"
        Action = ["ec2:GetSpotPlacementScores", "ec2:DescribeSpotPriceHistory", "ec2:DescribeInstanceTypeOfferings",
        "ec2:DescribeInstanceTypes", "ec2:DescribeAvailabilityZones"]
        Resource = "*"
      },
      {
        # It reads the record before writing it, for the scores that are still fresh.
        Sid      = "ItsOwnRecord"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.spot_zones.arn}/${local.spot_zones_key}"
      },
      {
        Sid      = "ItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.spot_zones.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "spot_zones" {
  name              = "/aws/lambda/spot-zones"
  retention_in_days = 30
}

resource "aws_lambda_function" "spot_zones" {
  function_name                  = "spot-zones"
  role                           = aws_iam_role.spot_zones.arn
  handler                        = "index.lambda_handler"
  runtime                        = "python3.12"
  architectures                  = ["arm64"]
  timeout                        = 240 # under the five minutes between runs
  memory_size                    = 512
  reserved_concurrent_executions = 1
  filename                       = data.archive_file.spot_zones.output_path
  source_code_hash               = data.archive_file.spot_zones.output_base64sha256

  environment {
    variables = {
      GROUPS      = jsonencode(var.spot_zones_groups)
      REGION_SETS = jsonencode(local.spot_zones_region_sets)
      BUCKET      = aws_s3_bucket.spot_zones.id
      KEY         = local.spot_zones_key
    }
  }

  depends_on = [aws_cloudwatch_log_group.spot_zones, aws_iam_role_policy.spot_zones]
}

# A failed run is not retried asynchronously: the next scheduled run arrives in five minutes.
resource "aws_lambda_function_event_invoke_config" "spot_zones" {
  function_name                = aws_lambda_function.spot_zones.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 60
}

resource "aws_cloudwatch_event_rule" "spot_zones" {
  name                = "spot-zones"
  description         = "Spot prices of every US zone, every five minutes (spot-zones.tf)"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "spot_zones" {
  rule = aws_cloudwatch_event_rule.spot_zones.name
  arn  = aws_lambda_function.spot_zones.arn
}

resource "aws_lambda_permission" "spot_zones" {
  statement_id  = "AllowSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.spot_zones.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.spot_zones.arn
}

# One alarm for everything that makes the record unfit: too old (no run wrote one: no datapoint, filled with 0), a region
# missing from it or answered with nothing, or scores that cannot be renewed. One good record in the 15 minutes keeps it quiet.
resource "aws_cloudwatch_metric_alarm" "spot_zones" {
  alarm_name          = "spot-zones-old-or-incomplete"
  alarm_description   = "For 15 minutes no complete record of Spot prices was written: it is old, lacks a US region, or its placement scores are over three hours old. Whoever starts machines from it uses its usual region meanwhile. Read /aws/lambda/spot-zones: \"failed\" names the region or question."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  metric_query {
    id          = "fit"
    expression  = "FILL(complete, 0)"
    label       = "A complete record in the last 15 minutes"
    return_data = true
  }
  metric_query {
    id = "complete"
    metric {
      namespace   = "SpotZones"
      metric_name = "Complete"
      period      = 900
      stat        = "Maximum"
    }
  }
}
