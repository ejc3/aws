output "vpc_id" {
  value       = aws_vpc.this.id
  description = "For default-security-groups.tf."
}
