terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
      # aws: the organization's management account (the rule on the production account).
      # aws.primary, aws.replica: the production account in its two Regions.
      configuration_aliases = [aws.primary, aws.replica]
    }
  }
}
