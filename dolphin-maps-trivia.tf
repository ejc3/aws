# The downloaded squares' trivia pass (ejc3/aws#1054 item 2; dolphin-maps pipeline/src/trivia-gen.ts, mode "trivia" of the
# loops' bundle). The function, its log group, schedule and dropped-pass alarm come from the "trivia" entry in
# dolphin-maps-loop.tf; this file holds what is its own: a role that reads no other loop's secret, the secret no other
# loop may read, and an R2 token for the tiles bucket.
#
#   dolphin-maps/trivia   JSON. Terraform seeds R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_BUCKET once
#                         and then leaves the value alone. TRIVIA_QUEUE_TOKEN (production's, as in
#                         workers-prod/dolphin-maps; never a new one) is added on a jumpbox, keeping the four R2 keys.
#                         Until then a pass fails and dolphin-maps-loop-trivia-failed says so.
#
# R2 cannot scope a token to a prefix: the token reads and writes objects of dolphin-maps-tiles, and the code writes only
# trivia/ keys and deletes nothing.
#
# Not here (items 3 and 4): ffmpeg and ELEVENLABS_API_KEY. Without them the pass makes squares and name stories and
# journals the voice and photos as skipped.

variable "dolphin_maps_trivia_enabled" {
  description = "Run dolphin-maps' daily trivia pass. Its own switch: turn on once dolphin-maps/trivia holds TRIVIA_QUEUE_TOKEN, deploy-loop.yml has shipped the bundle to dolphin-maps-loop-trivia, and a pass run by hand has succeeded."
  type        = bool
  default     = false
}

resource "cloudflare_account_token" "dolphin_maps_trivia_r2" {
  provider   = cloudflare.token_minter
  account_id = var.cloudflare_account_id
  name       = "dolphin-maps-trivia-r2"
  policies = [{
    effect            = "allow"
    permission_groups = [{ id = local.r2_bucket_item_read }, { id = local.r2_bucket_item_write }]
    resources = jsonencode({
      "com.cloudflare.edge.r2.bucket.${var.cloudflare_account_id}_default_${cloudflare_r2_bucket.dolphin_maps_tiles.name}" = "*"
    })
  }]

  # The credential is returned once. Do not silently replace it after state loss.
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_secretsmanager_secret" "dolphin_maps_trivia" {
  name                    = "dolphin-maps/trivia"
  description             = "dolphin-maps' trivia pass (JSON: TRIVIA_QUEUE_TOKEN, R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET). The queue token is set on a jumpbox; see dolphin-maps-trivia.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "dolphin-maps/trivia", Project = "dolphin-maps" }
}

resource "aws_secretsmanager_secret_policy" "dolphin_maps_trivia" {
  secret_arn = aws_secretsmanager_secret.dolphin_maps_trivia.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheTriviaPassCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.dolphin_maps_trivia.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.dolphin_maps_trivia.arn]) } }
    }]
  })
}

resource "aws_secretsmanager_secret_version" "dolphin_maps_trivia" {
  secret_id = aws_secretsmanager_secret.dolphin_maps_trivia.id
  secret_string = jsonencode({
    R2_ACCOUNT_ID        = var.cloudflare_account_id
    R2_ACCESS_KEY_ID     = cloudflare_account_token.dolphin_maps_trivia_r2.id
    R2_SECRET_ACCESS_KEY = sha256(cloudflare_account_token.dolphin_maps_trivia_r2.value)
    R2_BUCKET            = cloudflare_r2_bucket.dolphin_maps_tiles.name
  })
  depends_on = [aws_secretsmanager_secret_policy.dolphin_maps_trivia]

  # The queue token is added to this value by hand: an apply must not put the four R2 keys back alone.
  lifecycle {
    ignore_changes = [secret_string]
  }
}

resource "aws_iam_role" "dolphin_maps_trivia" {
  name = "dolphin-maps-loop-trivia"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "dolphin-maps-loop-trivia", Project = "dolphin-maps" }
}

resource "aws_iam_role_policy" "dolphin_maps_trivia" {
  name = "trivia"
  role = aws_iam_role.dolphin_maps_trivia.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteItsJournal"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:AbortMultipartUpload"]
        Resource = "${aws_s3_bucket.dolphin_maps_loop.arn}/journal/trivia/*"
      },
      {
        Sid      = "ReadItsSecret"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.dolphin_maps_trivia.arn
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.dolphin_maps_loop["trivia"].arn}:*"
      },
    ]
  })
}

# Daily, so one failure is a day's squares not made; they stay queued for the next pass.
resource "aws_cloudwatch_metric_alarm" "dolphin_maps_loop_trivia_failed" {
  alarm_name          = "dolphin-maps-loop-trivia-failed"
  alarm_description   = "dolphin-maps' trivia pass failed: it made none of the squares it took. See /aws/lambda/dolphin-maps-loop-trivia and journal/trivia/ in the dolphin-maps-loop bucket; rerun it with {\"mode\": \"trivia\"}."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.dolphin_maps_loop["trivia"].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
}
