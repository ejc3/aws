terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.64" # the root's constraint; CI's mocked plan of this module resolves within it
      # aws.primary: the environment's account in its primary Region (the key, the role, the federation
      # provider, the primary alarm rule). aws.replica: the same account in the recovery Region (the replica
      # and its alarm rule). Without a replica, pass the primary provider for both; nothing uses aws.replica.
      configuration_aliases = [aws.primary, aws.replica]
    }
  }
}
