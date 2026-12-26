terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.64"
      # aws: the management account (the rule). aws.there: the account that runs the restores (the users).
      configuration_aliases = [aws.there]
    }
  }
}
