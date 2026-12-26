terraform {
  required_version = ">= 1.9" # validations that read other variables
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.64" # the root's constraint
      # aws.first: the environment's account in its first Region (everything but one table). aws.second: that table.
      configuration_aliases = [aws.first, aws.second]
    }
  }
}
