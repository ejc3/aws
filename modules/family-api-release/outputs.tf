# What the nightly copy's image shares with the API's: GitHub's identity provider and the table of proofs (modules/family-dump-image).
output "release" {
  value = {
    oidc_provider_arn = aws_iam_openid_connect_provider.github.arn
    proof_table_arn   = aws_dynamodb_table.stage_tested.arn
    proof_table       = aws_dynamodb_table.stage_tested.name
  }
}
