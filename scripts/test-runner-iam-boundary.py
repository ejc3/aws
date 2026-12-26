#!/usr/bin/env python3
"""Offline IAM source guards. Rendered-policy simulation/live canaries remain gates."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent


def source(name):
    return (ROOT / name).read_text()


def block(filename, kind, name):
    match = re.search(r'^resource "' + re.escape(kind) + r'" "' + re.escape(name)
                      + r'" \{\n.*?^\}', source(filename), re.M | re.S)
    if not match:
        raise AssertionError(f'Missing {kind}.{name}')
    return match.group()


def statements(policy):
    return re.split(r'\n      \},\n      \{\n', policy)


def statement(policy, sid):
    return next(s for s in statements(policy) if re.search(r'Sid\s*=\s*"' + sid + '"', s))


def actions(item):
    field = re.search(r'\bAction\s*=\s*(\[.*?\]|"[^"]+")', item, re.S).group(1)
    return set(re.findall(r'"([^"]+)"', field))


class RunnerIAMBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.runner = block('runner-vpc.tf', 'aws_iam_role_policy', 'runner')
        self.controller = block('runner-autoscale.tf', 'aws_iam_role_policy', 'runner_lambda')

    def test_ssm_agent_attachment_swaps_after_deny_without_connectivity_gap(self):
        attachment = block('runner-vpc.tf', 'aws_iam_role_policy_attachment', 'runner_ssm')
        self.assertIn('aws_iam_policy.ssm_managed_instance.arn', attachment)
        self.assertRegex(attachment, r'create_before_destroy\s*=\s*true')
        self.assertIn('depends_on = [aws_iam_role_policy.runner]', attachment)
        self.assertNotIn('AmazonSSMManagedInstanceCore', source('runner-vpc.tf'))
        self.assertNotIn('aws_ssm_parameter.github_runner_pat', self.runner)

    def test_reusable_parameters_explicitly_denied_even_under_broad_allow(self):
        denied = statement(self.runner, 'DenyReusableParameterPayloads')
        self.assertRegex(denied, r'Effect\s*=\s*"Deny"')
        self.assertEqual(actions(denied), {'ssm:GetParameter', 'ssm:GetParameters',
                                         'ssm:GetParameterHistory', 'ssm:GetParametersByPath'})
        self.assertRegex(denied, r'NotResource\s*=\s*"arn:aws:ssm:us-west-1:.*:parameter/github-runner/bootstrap/\*"')
        self.assertNotIn('Condition', denied)

    def test_ancestor_batch_and_history_paths_are_unconditionally_denied(self):
        denied = statement(self.runner, 'DenyBulkAndHistoricalParameterPayloads')
        self.assertRegex(denied, r'Effect\s*=\s*"Deny"')
        self.assertRegex(denied, r'Resource\s*=\s*"\*"')
        self.assertEqual(actions(denied), {'ssm:GetParameters', 'ssm:GetParameterHistory',
                                         'ssm:GetParametersByPath'})
        self.assertNotIn('Condition', denied)

    def test_own_bootstrap_and_null_guarded_ddb_claim_stay_in_producer(self):
        producer = block('runner-bootstrap.tf', 'aws_iam_role_policy', 'runner_bootstrap')
        for text in ['ssm:GetParameter', 'ssm:DeleteParameter', 'ssm:resourceTag/InstanceArn',
                     'dynamodb:LeadingKeys', '$${ec2:SourceInstanceARN}']:
            self.assertIn(text, producer)
        self.assertRegex(producer, r'Null\s*=\s*\{ "ec2:SourceInstanceARN" = "false" \}')
        self.assertNotIn('dynamodb:', self.runner)

    def test_ipv6_assignment_requires_existing_runner_eni_in_runner_subnet(self):
        ipv6 = statement(self.runner, 'AssignRunnerIpv6')
        self.assertEqual(actions(ipv6), {'ec2:AssignIpv6Addresses'})
        self.assertIn(':network-interface/*', ipv6)
        self.assertIn('"aws:ResourceTag/Role" = "github-runner"', ipv6)
        self.assertIn('"ec2:Subnet" = local.runner_fcvm_subnet_arns', ipv6)
        self.assertNotIn(':subnet/*', ipv6)

    def test_launch_pins_ami_owner_purpose_and_exact_network_inputs(self):
        image = statement(self.controller, 'LaunchApprovedRunnerImages')
        self.assertIn('[for r in local.runner_regions : "arn:aws:ec2:${r}::image/*"]', image)
        self.assertRegex(image, r'"ec2:Owner"\s*=\s*data.aws_caller_identity.current.account_id')
        self.assertIn('"aws:ResourceTag/Purpose" = "github-runner"', image)
        network = statement(self.controller, 'LaunchExactRunnerNetwork')
        for reference in ['local.runner_fcvm_subnet_arns', 'local.runner_fcvm_sg_arns', ':key-pair/fcvm-ec2']:
            self.assertIn(reference, network)
        self.assertNotIn(':subnet/*', network)
        self.assertNotIn(':security-group/*', network)
        eni = statement(self.controller, 'LaunchTaggedRunnerENI')
        self.assertIn('"ec2:Subnet" = local.runner_fcvm_subnet_arns', eni)
        self.assertNotIn(':subnet/*', eni)

    def test_launch_subnets_are_exactly_the_two_runner_subnets(self):
        vpc = source('runner-vpc.tf')
        self.assertRegex(vpc, r'\n  runner_launch_subnets\s*=\s*concat\(aws_subnet\.runner_us_west_1c, aws_subnet\.runner\)\n')
        self.assertRegex(vpc, r'\n  runner_launch_subnet_arns\s*=\s*local\.runner_launch_subnets\[\*\]\.arn\n')
        # Changing either address would replace the subnet live runners occupy.
        original = block('runner-vpc.tf', 'aws_subnet', 'runner')
        self.assertRegex(original, r'\n  cidr_block\s*=\s*"10\.1\.1\.0/24"\n')
        self.assertRegex(original, r'\n  availability_zone\s*=\s*"us-west-1a"\n')
        self.assertRegex(original, r'ipv6_cidr_block\s*=\s*cidrsubnet\(aws_vpc\.runner\[0\]\.ipv6_cidr_block, 8, 1\)')
        added = block('runner-vpc.tf', 'aws_subnet', 'runner_us_west_1c')
        self.assertRegex(added, r'\n  cidr_block\s*=\s*"10\.1\.2\.0/24"\n')
        self.assertRegex(added, r'\n  availability_zone\s*=\s*"us-west-1c"\n')
        self.assertRegex(added, r'ipv6_cidr_block\s*=\s*cidrsubnet\(aws_vpc\.runner\[0\]\.ipv6_cidr_block, 8, 2\)')
        self.assertRegex(added, r'assign_ipv6_address_on_creation\s*=\s*true')
        self.assertRegex(added, r'map_public_ip_on_launch\s*=\s*true')
        # fcvm's build-ami.sh requires Name=github-runner-subnet to match exactly one subnet.
        self.assertNotRegex(added, r'Name\s*=\s*"github-runner-subnet"')
        association = block('runner-vpc.tf', 'aws_route_table_association', 'runner_us_west_1c')
        self.assertRegex(association, r'subnet_id\s*=\s*aws_subnet\.runner_us_west_1c\[0\]\.id')
        self.assertRegex(association, r'route_table_id\s*=\s*aws_route_table\.runner\[0\]\.id')

    def test_launcher_update_waits_for_new_subnet_route_and_ipv6_grant(self):
        function = block('runner-autoscale.tf', 'aws_lambda_function', 'runner_webhook')
        dependencies = re.search(r'depends_on = \[(.*?)\n  \]', function, re.S).group(1)
        for dependency in ['aws_route_table_association.runner_us_west_1c,',
                           'aws_iam_role_policy.runner,', 'aws_iam_role_policy.runner_lambda,']:
            self.assertIn(dependency, dependencies)

    def test_all_created_resources_require_tags_profile_and_encryption(self):
        for sid in ['LaunchTaggedRunnerInstance', 'LaunchTaggedRunnerENI', 'LaunchEncryptedRunnerVolume']:
            item = statement(self.controller, sid)
            self.assertEqual(actions(item), {'ec2:RunInstances'})
            self.assertIn('"aws:RequestTag/Role" = "github-runner"', item)
        instance = statement(self.controller, 'LaunchTaggedRunnerInstance')
        self.assertIn('"ec2:InstanceProfile" = aws_iam_instance_profile.runner[0].arn', instance)
        self.assertIn('"ec2:MetadataHttpTokens" = "required"', instance)
        self.assertIn('"ec2:Encrypted" = "true"', statement(self.controller, 'LaunchEncryptedRunnerVolume'))

    def test_launch_tagging_cannot_be_used_to_adopt_existing_fleet(self):
        launch = statement(self.controller, 'TagOnlyDuringRunnerLaunch')
        self.assertEqual(actions(launch), {'ec2:CreateTags'})
        self.assertIn('"ec2:CreateAction" = "RunInstances"', launch)
        self.assertIn('"aws:RequestTag/Role" = "github-runner"', launch)
        denial = statement(self.controller, 'DenyNonLeaseTagChangesOutsideLaunch')
        self.assertRegex(denial, r'Effect\s*=\s*"Deny"')
        self.assertIn('StringNotEqualsIfExists', denial)
        self.assertIn('"ForAnyValue:StringNotEquals"', denial)
        self.assertIn('"aws:TagKeys" = ["LeaseExpires", "RunnerSeenAt", "CapacityFailedAt"]', denial)
        lease = statement(self.controller, 'UpdateRunnerLeaseOnly')
        self.assertIn('"aws:ResourceTag/Role" = "github-runner"', lease)
        self.assertIn('"aws:TagKeys" = ["LeaseExpires", "RunnerSeenAt", "CapacityFailedAt"]', lease)

    def test_termination_only_covers_runners_and_existing_temporary_builders(self):
        terminating = [s for s in statements(self.controller) if 'ec2:TerminateInstances' in s]
        self.assertEqual(len(terminating), 2)
        for item in terminating:
            self.assertIn(':instance/*', item)
            self.assertIn('Condition', item)
        self.assertIn('"aws:ResourceTag/Role" = "github-runner"', statement(self.controller, 'TerminateRunnerOnly'))
        self.assertIn('"aws:ResourceTag/Name" = "ami-builder-temp"', statement(self.controller, 'ReapExistingTemporaryAMIBuilder'))
        self.assertNotIn('ec2:StopInstances', self.controller)

    def test_image_pruning_only_covers_unpublished_runner_images(self):
        # The cleanup function prunes the images the builder never published. It can never deregister a
        # published one, and the only snapshots it can delete carry the runner image tag.
        deregistering = [s for s in statements(self.controller) if 'ec2:DeregisterImage' in s]
        self.assertEqual(len(deregistering), 1)
        prune = statement(self.controller, 'PruneUnpublishedRunnerImage')
        self.assertEqual(actions(prune), {'ec2:DeregisterImage'})
        self.assertIn('"arn:aws:ec2:us-west-1::image/*"', prune)
        self.assertIn('"aws:ResourceTag/Purpose" = ["github-runner-candidate", "github-runner-failed"]', prune)
        deleting = [s for s in statements(self.controller) if 'ec2:DeleteSnapshot' in s]
        self.assertEqual(len(deleting), 1)
        snapshot = statement(self.controller, 'DeletePrunedRunnerImageSnapshot')
        self.assertEqual(actions(snapshot), {'ec2:DeleteSnapshot'})
        self.assertIn('"arn:aws:ec2:us-west-1::snapshot/*"', snapshot)
        self.assertIn('"aws:ResourceTag/Purpose" = "github-runner"', snapshot)

    def test_controller_wildcard_allow_contains_no_mutating_ec2_actions(self):
        for item in statements(self.controller):
            if re.search(r'Effect\s*=\s*"Allow"', item) and re.search(r'Resource\s*=\s*"\*"', item):
                self.assertEqual(actions(item), {'ec2:DescribeImages', 'ec2:DescribeInstances', 'ec2:DescribeSnapshots'})
        self.assertIn('["pat", "user-data"]', self.controller)
        self.assertNotIn('parameter/github-runner/*', self.controller)
        self.assertNotIn('arn:aws:logs:*:*:*', self.controller)

    def test_controller_registration_writes_stay_on_the_registration_table(self):
        rows = [s for s in statements(self.controller) if 'dynamodb:' in s]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(actions(rows[0]), {'dynamodb:GetItem', 'dynamodb:PutItem',
                                            'dynamodb:UpdateItem'})
        self.assertRegex(rows[0], r'Resource\s*=\s*aws_dynamodb_table\.runner_registration\[0\]\.arn')
        producer = block('runner-bootstrap.tf', 'aws_iam_role_policy', 'runner_bootstrap')
        self.assertNotIn('dynamodb:UpdateItem', producer)

    def test_front_role_may_invoke_only_the_webhook_delivery_alias_and_the_app_runner(self):
        policy = block('runner-webhook-front.tf', 'aws_iam_role_policy', 'runner_webhook_front')
        allows = [s for s in statements(policy) if re.search(r'Effect\s*=\s*"Allow"', s)]
        self.assertEqual(len(allows), 3, allows)
        app = statement(policy, 'InvokeTheAppRunner')
        self.assertEqual(actions(app), {'lambda:InvokeFunction'})
        self.assertRegex(app, r'Resource\s*=\s*aws_lambda_function\.runner_app\[0\]\.arn$')
        invoke = statement(policy, 'InvokeTheWebhookDeliveryAlias')
        self.assertEqual(actions(invoke), {'lambda:InvokeFunction'})
        self.assertRegex(invoke, r'Resource\s*=\s*aws_lambda_alias\.runner_webhook_delivery\[0\]\.arn$')
        logs = statement(policy, 'OwnLogs')
        self.assertEqual(actions(logs), {'logs:CreateLogGroup', 'logs:CreateLogStream', 'logs:PutLogEvents'})
        self.assertEqual(set(re.findall(r'log-group:([^"]+)"', logs)),
                         {'/aws/lambda/github-runner-webhook-front', '/aws/lambda/github-runner-webhook-front:*'})
        deny = statement(policy, 'DenyInvokingAnythingElse')
        self.assertRegex(deny, r'Effect\s*=\s*"Deny"')
        self.assertRegex(deny, r'NotResource\s*=\s*\[aws_lambda_alias\.runner_webhook_delivery\[0\]\.arn, aws_lambda_function\.runner_app\[0\]\.arn\]')
        self.assertNotRegex(policy, r'Resource\s*=\s*"\*"')
        role = block('runner-webhook-front.tf', 'aws_iam_role', 'runner_webhook_front')
        self.assertIn('Principal = { Service = "lambda.amazonaws.com" }', role)
        function = block('runner-webhook-front.tf', 'aws_lambda_function', 'runner_webhook_front')
        self.assertRegex(function, r'role\s*=\s*aws_iam_role\.runner_webhook_front\[0\]\.arn')

    def test_the_webhook_role_does_not_widen_for_the_front(self):
        invoke = [s for s in statements(self.controller) if 'lambda:InvokeFunction' in s]
        self.assertEqual(len(invoke), 1, invoke)
        self.assertIn('[for name in ["github-runner-webhook", "github-runner-reuse"]', invoke[0])
        self.assertNotIn('webhook-front', self.controller)
        self.assertNotIn(':delivery', self.controller)

    def test_fcvm_runner_ssh_is_self_and_operator_eips_only(self):
        sg = block('runner-vpc.tf', 'aws_security_group', 'runner')
        ingress = re.findall(r'\n  ingress \{\n.*?\n  \}', sg, re.S)
        self.assertEqual(len(ingress), 1, ingress)
        rule = ingress[0]
        self.assertRegex(rule, r'from_port\s*=\s*22\b')
        self.assertRegex(rule, r'\bself\s*=\s*true\b')
        self.assertNotIn('aws_vpc.runner', rule, 'the whole VPC (and every app runner in it) must not reach port 22')
        self.assertNotIn('ipv6_cidr_blocks', rule)
        cidrs = re.search(r'cidr_blocks\s*=\s*concat\((.*?)\n\s*\)', rule, re.S).group(1)
        self.assertEqual(re.findall(r'aws_eip\.(\w+)\[0\]\.public_ip', cidrs),
                         ['jumpbox', 'x86_dev'])
        self.assertIn('[for ip in local.fcvm_arm_active_public_ips : "${ip}/32"]', cidrs)
        self.assertNotRegex(cidrs, r'"\d+\.\d+\.\d+\.\d+/\d+"')


class RunnerCostAlarmTests(unittest.TestCase):
    """The runner alarms must read series that exist; an alarm on a query that returns no
    data is permanently OK (notBreaching) and never fires."""

    def test_no_alarm_queries_ec2_by_tag(self):
        self.assertNotIn('SCHEMA(\\"AWS/EC2\\"', source('cost-alerts.tf'))
        self.assertNotRegex(source('cost-alerts.tf'), r'namespace\s*=\s*"AWS/Billing"')

    def test_the_fleet_alarm_is_set_at_both_architecture_pools_cap(self):
        # LiveRunners counts arm64 and x86_64 together; each pool may run its own cap.
        alarm = block('cost-alerts.tf', 'aws_cloudwatch_metric_alarm', 'too_many_runners')
        self.assertRegex(alarm, r'threshold\s*=\s*sum\(values\(local\.runner_max_by_arch\)\)')

    def test_the_long_running_alarm_sits_just_past_the_age_ceiling(self):
        # A host is reused until MAX_INSTANCE_AGE_HOURS and then drains for up to
        # DRAIN_GRACE_MINUTES, so any threshold below that fires on a healthy busy fleet (the
        # old 120 was in ALARM most hours of a heavy day). Four 5-minute polls of margin.
        lambdas = source('runner-autoscale.tf')
        hours = int(re.search(r'^\s*MAX_INSTANCE_AGE_HOURS = (\d+)$', lambdas, re.M).group(1))
        grace = int(re.search(r'^\s*DRAIN_GRACE_MINUTES = (\d+)$', lambdas, re.M).group(1))
        alarm = block('cost-alerts.tf', 'aws_cloudwatch_metric_alarm', 'runner_long_running')
        threshold = int(re.search(r'threshold\s*=\s*(\d+)', alarm).group(1))
        self.assertEqual(threshold, hours * 60 + grace + 20)

    def test_fleet_alarms_read_the_cleanup_metrics(self):
        emitted = source('runner-autoscale.tf')
        for name, metric in [('too_many_runners', 'LiveRunners'),
                             ('runner_long_running', 'OldestRunnerAgeMinutes'),
                             ('runner_cleanup_silent', 'LiveRunners')]:
            alarm = block('cost-alerts.tf', 'aws_cloudwatch_metric_alarm', name)
            self.assertRegex(alarm, r'namespace\s*=\s*"GitHubRunners"', name)
            self.assertRegex(alarm, r'metric_name\s*=\s*"' + metric + '"', name)
            self.assertIn(f"'{metric}':", emitted, f'{metric} is not emitted by the cleanup Lambda')
        self.assertIn("'Namespace': 'GitHubRunners'", emitted)
        silent = block('cost-alerts.tf', 'aws_cloudwatch_metric_alarm', 'runner_cleanup_silent')
        self.assertRegex(silent, r'treat_missing_data\s*=\s*"breaching"')
        # Breaching on missing data: it must go away with the fleet, or a teardown alarms forever.
        self.assertRegex(silent, r'count\s*=\s*var\.enable_github_runner \? 1 : 0')

    def test_ec2_spend_is_a_budget_not_a_billing_alarm(self):
        self.assertNotIn('"high_ec2_spend"', source('cost-alerts.tf'))
        budget = block('cost-alerts.tf', 'aws_budgets_budget', 'ec2_daily')
        self.assertRegex(budget, r'time_unit\s*=\s*"DAILY"')
        self.assertIn('Amazon Elastic Compute Cloud - Compute', budget)
        self.assertIn('aws_sns_topic.cost_alerts', budget)


if __name__ == '__main__':
    unittest.main(verbosity=2, buffer=True)

