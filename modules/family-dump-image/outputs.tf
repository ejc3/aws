output "release_environment" {
  value       = github_repository_environment.job["family-prod-dump"].environment
  description = "The environment of dolphin-labs' workflow that gives production's schedule its image, and the weekly test the same one."
}
