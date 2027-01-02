# After a restore the database has a name of its own (../rds.tf). In a file of its own: the replication is kept from
# being destroyed, so a run that moves it can't follow one that made it.
mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::444455556666:role/example" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:444455556666:function:example" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:444455556666:rule/example" }
  }
}
mock_provider "aws" { alias = "backup_recovery" }
mock_provider "aws" { alias = "prod" }
mock_provider "aws" { alias = "prod_recovery" }

variables {
  restorers = {
    role_arn      = "arn:aws:iam::777788889999:role/example-admin"
    instance_arns = ["arn:aws:ec2:us-west-1:777788889999:instance/i-0123456789abcdef0"]
  }
  alarm_topic_arn       = "arn:aws:sns:us-west-1:444455556666:example-alerts"
  production_account_id = "111122223333"
  backup_account_id     = "444455556666"
  bootstrap_role_name   = "ExampleBootstrap"
  primary_region        = "us-west-1"
  recovery_region       = "us-west-2"
}

override_resource {
  target = aws_iam_role.dump_replication
  values = { arn = "arn:aws:iam::444455556666:role/family-backup-s3-replication" }
}

override_resource {
  target = aws_kms_key.dump
  values = { arn = "arn:aws:kms:us-west-1:444455556666:key/mrk-primary-dump" }
}

override_resource {
  target = aws_kms_replica_key.dump
  values = { arn = "arn:aws:kms:us-west-2:444455556666:key/mrk-primary-dump" }
}

override_resource {
  target = aws_db_instance_automated_backups_replication.production[0]
  values = { id = "arn:aws:rds:us-west-2:111122223333:auto-backup:ab-example" }
}

run "after_a_restore_the_copies_follow_the_new_name" {
  command = apply

  variables {
    enable_rds_replication = true
    database_identifier    = "family-prod-r20261227-0905"
    rds_storage_keys = {
      primary_arn  = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      recovery_arn = "arn:aws:kms:us-west-2:111122223333:key/mrk-approved-db"
    }
  }

  override_data {
    target = data.aws_db_instance.production[0]
    values = {
      engine                  = "postgres"
      multi_az                = true
      storage_encrypted       = true
      kms_key_id              = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      db_instance_arn         = "arn:aws:rds:us-west-1:111122223333:db:family-prod-r20261227-0905"
      backup_retention_period = 7
    }
  }

  assert {
    condition = (
      aws_db_instance_automated_backups_replication.production[0].retention_period == 7 &&
      aws_db_instance_automated_backups_replication.production[0].source_db_instance_arn == "arn:aws:rds:us-west-1:111122223333:db:family-prod-r20261227-0905" &&
      aws_db_instance_automated_backups_replication.production[0].kms_key_id == "arn:aws:kms:us-west-2:111122223333:key/mrk-approved-db" &&
      output.recovery.rds_replicated_backup_arn == "arn:aws:rds:us-west-2:111122223333:auto-backup:ab-example"
    )
    error_message = "The additional AWS-managed recovery point uses the production instance and approved recovery-region key."
  }
}

run "a_practice_copy_is_never_the_database" {
  command = plan
  variables {
    database_identifier = "family-scratch-20261227"
  }
  expect_failures = [var.database_identifier]
}
