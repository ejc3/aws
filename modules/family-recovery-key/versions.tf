terraform {
  required_version = ">= 1.9" # validations that read other variables
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.64" # the root's constraint; CI's mocked plan uses the root's locked provider (drift.yml -plugin-dir)
      # aws: the organization's management account (the two rules on the environment's account).
      # aws.copies: the account that holds the copies, and this key.
      configuration_aliases = [aws.copies]
    }
    archive = {
      source = "hashicorp/archive"
    }
  }
}
