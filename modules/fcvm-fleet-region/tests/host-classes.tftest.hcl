# Mocked applies of the region module: no credentials, no network, made-up ids. Which of the renders and Starts host
# classes exist for which inputs, and what a Starts template launches.
mock_provider "aws" {
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d", "us-east-1e", "us-east-1f"] }
  }
  override_data {
    target = data.aws_ec2_instance_type_offerings.host
    values = { locations = ["us-east-1a", "us-east-1b", "us-east-1f"] }
  }
  override_data {
    target = data.aws_ec2_instance_type_offerings.renders
    values = { locations = ["us-east-1a", "us-east-1f"] }
  }
  override_data {
    target = data.aws_ec2_instance_type_offerings.starts
    values = { locations = ["us-east-1d", "us-east-1a", "us-east-1c", "us-east-1b"] }
  }
  override_resource {
    target = aws_vpc.this
    values = { ipv6_cidr_block = "2001:db8::/56" }
  }
}

variables {
  fleet                     = "stage"
  name_prefix               = "example"
  cidr_block                = "10.0.0.0/16"
  gpu_amis                  = {}
  tile_amis                 = {}
  hosts_enabled             = true
  alert_topic               = false
  alert_email               = "alerts@example.com"
  ip_options_bootstrap      = "true"
  ip_options_guard_sha256   = "example"
  slot_tls_ports            = { from = 20200, to = 20207 }
  windows_count             = 0
  minecraft_count           = 0
  host_profile_name         = "example-host"
  tile_profile_name         = "example-tile"
  renders_profile_name      = "example-renders"
  renders_agent_args        = "--dial wss://example.com/agent"
  flow_log_destination      = "arn:aws:s3:::example/vpc-flow"
  flow_log_bucket_policy_id = "example"
  # Set, because Terraform 1.10.3 fails an apply in a test that leaves an ephemeral variable unset.
  ami_release_parameter_version     = 1
  renders_release_parameter_version = 1
}

run "no_released_image_makes_no_class" {
  variables {
    starts_enabled = true
  }
  assert {
    condition     = length(aws_launch_template.starts) == 0 && length(aws_launch_template.renders) == 0 && length(aws_security_group.renders) == 0 && length(aws_security_group.starts) == 0
    error_message = "a class exists without a renders image"
  }
  assert {
    condition     = length(concat(output.starts_template_names, output.starts_template_arns, output.starts_types, output.starts_subnet_ids, output.renders_image_templates)) == 0
    error_message = "the coordinator, its role or the publisher is given something of a class that does not exist"
  }
}

run "an_image_without_the_starts_role_makes_the_renders_class_alone" {
  variables {
    renders_amis = { arm64 = "ami-0123456789abcdef0" }
  }
  assert {
    condition     = length(aws_launch_template.renders) == 1 && length(aws_launch_template.starts) == 0 && length(aws_security_group.starts) == 0
    error_message = "the Starts class needs starts_enabled"
  }
  assert {
    condition     = length(concat(output.starts_template_names, output.starts_template_arns, output.starts_types, output.starts_subnet_ids)) == 0 && [for t in output.renders_image_templates : t.kind] == ["renders"]
    error_message = "something of the Starts class is given out without its template"
  }
}

run "an_image_with_the_role_makes_both" {
  variables {
    renders_amis   = { arm64 = "ami-0123456789abcdef0" }
    starts_enabled = true
  }
  assert {
    condition     = join(",", output.starts_template_names) == "example-starts-arm64-c9gd" && join(",", output.starts_types) == "c9gd.metal-48xl"
    error_message = "the class is one c9gd.metal-48xl template"
  }
  assert {
    condition     = [for t in output.renders_image_templates : t.kind] == ["renders", "starts"] && length(distinct(output.renders_image_templates[*].id)) == 2
    error_message = "the publisher moves both templates"
  }
  assert {
    condition     = aws_launch_template.starts["arm64"].image_id == aws_launch_template.renders["arm64"].image_id && length(aws_launch_template.starts["arm64"].instance_market_options) == 0
    error_message = "both templates boot one image, and the coordinator's request names the market"
  }
  assert {
    condition     = aws_launch_template.starts["arm64"].tag_specifications[0].tags == tomap({ Name = "fcvm-fleet-starts", Purpose = "fcvm-fleet-starts", Fleet = "stage" })
    error_message = "its instances carry the class's Purpose and the stack's Fleet tag"
  }
  assert {
    condition = (join(",", aws_launch_template.starts["arm64"].network_interfaces[0].security_groups) == aws_security_group.starts[0].id &&
      join(",", aws_launch_template.renders["arm64"].network_interfaces[0].security_groups) == aws_security_group.renders[0].id &&
    join(",", output.starts_security_group_ids) == aws_security_group.starts[0].id && aws_security_group.starts[0].id != aws_security_group.renders[0].id)
    error_message = "each class has a group of its own"
  }
  assert {
    condition = length(aws_security_group.starts[0].ingress) == 1 && alltrue([for r in aws_security_group.starts[0].ingress :
      r.from_port == 443 && r.to_port == 443 && r.protocol == "tcp" && join(",", r.cidr_blocks) == "0.0.0.0/0" && join(",", r.ipv6_cidr_blocks) == "::/0"
    ])
    error_message = "the Starts group admits TCP 443 over both families, and nothing else"
  }
  assert {
    condition     = length(aws_security_group.renders[0].ingress) == 0
    error_message = "the renders group stays closed beside it"
  }
  assert {
    condition     = output.starts_subnet_ids == [for az in ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d"] : aws_subnet.public[az].id]
    error_message = "it launches in the zones that offer its type, and no other"
  }
  assert {
    condition = endswith(base64decode(aws_launch_template.starts["arm64"].user_data), join("\n", [
      "install -d -m 0755 /etc/fcvm-fleet",
      "agent_args='--dial wss://example.com/agent'",
      "printf 'FLEET_AGENT_ARGS=%s\\n' \"$agent_args\" > /etc/fcvm-fleet/starts-agent.env",
      "systemctl start --no-block fcvm-fleet-starts-agent.service",
      "",
    ]))
    error_message = "the boot writes the Starts role's file and starts its unit"
  }
}

run "hosts_off_gives_the_coordinator_nothing" {
  variables {
    renders_amis   = { arm64 = "ami-0123456789abcdef0" }
    starts_enabled = true
    hosts_enabled  = false
  }
  assert {
    condition     = length(concat(output.starts_template_names, output.starts_template_arns, output.starts_types)) == 0
    error_message = "the hosts gate covers this class"
  }
}
