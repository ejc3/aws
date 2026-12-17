#!/usr/bin/env python3
"""The parallel boxes' move to us-east-2 (ohio-pbox.tf): both sites wired, IAM follows the sites, the data and the
NFS path are protected, and `pbox` reads its region from Terraform rather than a hardcoded line."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OHIO = (ROOT / "ohio-pbox.tf").read_text()
LAUNCH = (ROOT / "parallel-box-launch.tf").read_text()
FLAVORS = (ROOT / "pbox-flavors.tf").read_text()
SCRIPT = (ROOT / "scripts" / "parallel-box.sh").read_text()
IO = (ROOT / "io-box.tf").read_text()
STATUS = (ROOT / "applied-status.tf").read_text()


def block(text, header):
    m = re.search(re.escape(header) + r" \{\n.*?\n\}\n", text, re.S)
    assert m, header
    return m.group(0)


class PointerTests(unittest.TestCase):
    def test_the_region_is_the_one_site(self):
        # us-west-2's site is retired: the pointer can only name the region that still has volumes and templates.
        self.assertRegex(OHIO, r'\n  parallel_box_region = "us-east-2"\n')

    def test_the_pointer_is_published_for_the_dev_boxes_and_they_may_read_it(self):
        self.assertIn('name        = "/infra/parallel-box"', OHIO)
        self.assertIn("jsonencode({ region = local.parallel_box_region, x86_image = local.parallel_box_sites[local.parallel_box_region].ami_x86, open = local.parallel_box_open_pointer, fallback = local.pbox_fallback_pointer })", OHIO)
        self.assertIn("aws_ssm_parameter.parallel_box_region.arn", STATUS)
        # read only, and only that one parameter
        stmt = re.search(r'Sid\s+= "ReadParallelBoxRegion".*?\n    \},', STATUS, re.S).group(0)
        self.assertIn('Action   = ["ssm:GetParameter"]', stmt)

    def test_the_script_reads_the_pointer_and_hardcodes_no_region(self):
        self.assertNotRegex(SCRIPT, r'(?m)^REGION="us-')
        self.assertIn("--name /infra/parallel-box", SCRIPT)
        self.assertIn('PARALLEL_BOX_REGION', SCRIPT)
        # fail closed: no region is an error, never a silent default
        self.assertRegex(SCRIPT, r'if \[ -z "\$REGION" \]; then\n\s+say "FATAL')
        self.assertLess(SCRIPT.index("say() {"), SCRIPT.index("--name /infra/parallel-box"))


class SiteTests(unittest.TestCase):
    def test_there_is_one_site_us_east_2_with_everything_regional(self):
        sites = re.search(r"parallel_box_sites = \{.*?\n  \}\n", LAUNCH, re.S).group(0)
        self.assertEqual(re.findall(r'^    "(us-[a-z]+-\d)" = \{', sites, re.M), ["us-east-2"])
        for field in ("ami", "ami_x86", "subnet_id", "security_group_id", "open_security_group_id", "key_name", "volumes"):
            self.assertEqual(len(re.findall(r"^\s+%s\s+=" % field, sites, re.M)), 1, field)

    def test_no_launch_policy_pins_a_literal_region(self):
        policy = re.search(r'data "aws_iam_policy_document" "parallel_box_control" \{.*?\n\}\n', LAUNCH, re.S).group(0)
        self.assertNotIn("arn:aws:ec2:us-west-2", policy)
        self.assertNotIn("arn:aws:ec2:us-east-2", policy)
        for local in ("parallel_box_instance_arns", "parallel_box_eni_arns", "parallel_box_new_volume_arns",
                      "parallel_box_referenced_arns", "parallel_box_template_arns"):
            self.assertIn("local." + local, policy, local)
        # The work volumes' attach grant moved to pbox-flavor-types (pbox-flavors.tf) for room, region-free all the same.
        flavor_types = re.search(r'data "aws_iam_policy_document" "pbox_flavor_types" \{.*?\n\}\n', FLAVORS, re.S).group(0)
        self.assertNotIn("arn:aws:ec2:us-east-2", flavor_types)
        self.assertIn("resources = local.parallel_box_volume_arns", flavor_types)

    def test_the_one_template_per_box_is_pinned_in_the_policy(self):
        self.assertIn("parallel_box_template_arns = [for lt in aws_launch_template.parallel_box_ohio : lt.arn]", LAUNCH)
        self.assertEqual(LAUNCH.count("values   = local.parallel_box_template_arns"), 2)
        self.assertEqual(re.findall(r'resource "aws_launch_template" "(\w+)"', LAUNCH), ["parallel_box_ohio"])

    def test_one_boot_script_never_formats_a_disk_with_data(self):
        self.assertEqual(LAUNCH.count("mkfs.ext4"), 1)
        self.assertIn("mkfs.ext4 -L parallel-work", LAUNCH)
        self.assertIn('user_data = local.parallel_box_user_data["us-east-2/${each.value.box}"]', LAUNCH)
        self.assertNotIn("us-west-2/", LAUNCH)
        self.assertNotIn("each.value.volume_id", LAUNCH)


class RetiredSiteTests(unittest.TestCase):
    """us-west-2's pbox site is gone: its volumes, the snapshots each move took, the launch templates and the security group.
    The data lives on the Ohio volumes."""

    ALL_TF = {p.name: p.read_text() for p in ROOT.glob("*.tf")}

    def test_nothing_declares_the_old_volumes_snapshots_templates_or_security_group(self):
        joined = "\n".join(self.ALL_TF.values())
        for gone in ('resource "aws_ebs_volume" "parallel_work"', 'resource "aws_ebs_volume" "parallel_work_2"',
                     'resource "aws_ebs_snapshot" "pbox_move"', 'resource "aws_ebs_snapshot_copy" "pbox_move"',
                     'resource "aws_security_group" "parallel_box"', 'resource "aws_launch_template" "parallel_box"',
                     "var.parallel_box_ami\n", "var.parallel_box_az"):
            self.assertNotIn(gone, joined, gone)
        self.assertNotIn('variable "parallel_box_az"', joined)
        self.assertNotIn('variable "parallel_box_ami"', joined)

    def test_the_us_west_2_key_pair_stays_because_the_io_box_launches_with_it(self):
        self.assertIn('resource "aws_key_pair" "parallel_box"', (ROOT / "parallel-box.tf").read_text())
        self.assertIn("aws_key_pair.parallel_box.key_name", IO)

    def test_the_ohio_volumes_are_the_only_copy_and_cannot_be_deleted_by_accident(self):
        vol = block(OHIO, 'resource "aws_ebs_volume" "ohio_parallel_work"')
        self.assertIn("prevent_destroy = true", vol)
        self.assertIn("ignore_changes  = [snapshot_id]", vol)
        self.assertNotRegex(vol, r"(?m)^\s*snapshot_id\s*=")
        self.assertIn("encrypted         = true", vol)
        self.assertIn("availability_zone = local.ohio_pbox_az", vol)
        self.assertNotIn("Live", vol)

    def test_names_and_sizes_are_what_the_script_finds_them_by(self):
        self.assertIn('"1" = { size = 300, name = "parallel-box-work" }', OHIO)
        for n in range(2, 9):
            self.assertIn(f'"{n}" = {{ size = 100, name = "parallel-box-{n}-work" }}', OHIO)
        # exactly one volume per slot: no ninth, and no slot without one
        vols = re.search(r'ohio_pbox_volumes = \{\n(.*?)\n  \}', OHIO, re.S).group(1)
        self.assertEqual(re.findall(r'^    "(\d)" = ', vols, re.M), [str(n) for n in range(1, 9)])

    def test_eight_slots_and_slot_one_keeps_its_name(self):
        # the slot list, the volume list and the watchdog's tag list are one thing
        self.assertRegex(LAUNCH, r'parallel_boxes\s*=\s*\{ for n in \[1, 2, 3, 4, 5, 6, 7, 8\] : tostring\(n\) => \{ name = n == 1 \? "parallel-box" : "parallel-box-\$\{n\}" \} \}')
        self.assertRegex(LAUNCH, r'parallel_box_names\s*=\s*\[for k in sort\(keys\(local\.parallel_boxes\)\) : local\.parallel_boxes\[k\]\.name\]')
        self.assertIn('1|2|3|4|5|6|7|8) BOX="$1" ;;', SCRIPT)
        self.assertIn("""[0-9]*) say "unknown box '$1' (use 1-8)"; exit 1 ;;""", SCRIPT)
        self.assertIn('for n in 1 2 3 4 5 6 7 8; do status_one "$n"; done', SCRIPT)
        self.assertIn('VOLTAG="$NAME-work"', SCRIPT)

    def test_the_spot_quota_fits_every_slot_at_full_size(self):
        # one resource owns L-34B43A08 in Ohio, next to the slot list, and it grows with the slots (us-west-1's is the
        # app runners', runner-app.tf; fcvm-fleet's us-east-1 quota is in fcvm-fleet-account.tf: one per account/region)
        tf = "".join(p.read_text() for p in ROOT.glob("*.tf"))
        owners = re.findall(r'resource "aws_servicequotas_service_quota" "(\w+)" \{\n([^}]*)\}', tf)
        standard_spot = {
            name: (m.group(1) if (m := re.search(r"provider\s+= (\S+)", body)) else "default")
            for name, body in owners
            if 'quota_code   = "L-34B43A08"' in body
        }
        self.assertEqual(standard_spot, {
            "ohio_spot_standard": "aws.ohio",
            "app_runner_spot": "default",
            "fcvm_fleet_spot_standard_east1": "aws.fcvm_fleet_east1",
        })
        q = block(OHIO, 'resource "aws_servicequotas_service_quota" "ohio_spot_standard"')
        self.assertIn("provider     = aws.ohio", q)
        self.assertIn('service_code = "ec2"', q)
        self.assertIn("value        = 1536 + length(local.parallel_boxes) * local.parallel_box_max_vcpus", q)
        self.assertIn("parallel_box_max_vcpus = 192", OHIO)
        # the largest types the script tries are 192 vCPU (48xlarge / metal-48xl), and none larger
        self.assertNotRegex(SCRIPT, r"\.(?:96xlarge|metal-96xl)\b")
        self.assertIn("c8g.48xlarge", SCRIPT)
        slots = len(re.search(r"for n in \[([\d, ]+)\]", LAUNCH).group(1).split(","))
        self.assertEqual(1536 + slots * 192, 3072)

    def test_the_script_has_no_stale_copy_check_left(self):
        self.assertNotIn("Live", SCRIPT)
        self.assertNotIn("PARALLEL_BOX_ALLOW_STALE", SCRIPT)


class ControlPolicyTests(unittest.TestCase):
    """dev-server-role's inline policies total about 10,060 of IAM's 10,240 characters per role, so the two-region control
    policy (about 4,100) could not be inline there: PutRolePolicy failed LimitExceeded. It is one managed policy."""

    def test_it_is_a_managed_policy_attached_to_both_roles_and_not_inline(self):
        self.assertIn('resource "aws_iam_policy" "parallel_box_control"', LAUNCH)
        self.assertIn("policy = data.aws_iam_policy_document.parallel_box_control.json", LAUNCH)
        for name, role in (("dev_server_parallel_box", "aws_iam_role.dev_server.name"),
                           ("nextjs_dev_parallel_box", "aws_iam_role.nextjs_dev.name")):
            att = block(LAUNCH, 'resource "aws_iam_role_policy_attachment" "%s"' % name)
            self.assertIn(role, att)
            self.assertIn("aws_iam_policy.parallel_box_control.arn", att)
        self.assertNotIn('resource "aws_iam_role_policy" "dev_server_parallel_box"', LAUNCH)
        self.assertNotIn('resource "aws_iam_role_policy" "nextjs_dev_parallel_box"', LAUNCH)


class NetworkTests(unittest.TestCase):
    def test_the_nfs_path_is_one_subnet_never_a_vpc(self):
        route = block(OHIO, 'resource "aws_route" "ohio_pbox_to_io_box"')
        self.assertIn("data.aws_subnet.io_box.cidr_block", route)
        self.assertNotIn("172.31.0.0/16", route)
        self.assertIn("[aws_subnet.ohio_pbox.cidr_block]", IO)
        self.assertNotIn("aws_vpc.ohio_pbox.cidr_block", re.search(r"io_box_nfs_client_cidrs = concat\(.*?\n  \)", IO, re.S).group(0))
        back = block(OHIO, 'resource "aws_route" "west2_to_ohio_pbox"')
        self.assertIn("aws_vpc.ohio_pbox.cidr_block", back)

    def test_the_route_table_does_not_fight_its_separate_peering_route(self):
        table = block(OHIO, 'resource "aws_route_table" "ohio_pbox"')
        self.assertIn("ignore_changes = [route]", table)
        self.assertNotIn("vpc_peering_connection_id", table)

    def test_peering_is_accepted_before_a_route_uses_it(self):
        for name in ("ohio_pbox_to_io_box", "west2_to_ohio_pbox"):
            self.assertIn("depends_on = [aws_vpc_peering_connection_accepter.ohio_pbox_io]",
                          block(OHIO, 'resource "aws_route" "%s"' % name))

    def test_the_vpc_cidr_is_used_nowhere_else_and_is_logged(self):
        self.assertIn('cidr_block                       = "10.12.0.0/16"', OHIO)
        hits = [p.name for p in ROOT.glob("*.tf") if "10.12.0.0/16" in p.read_text() and p.name != "ohio-pbox.tf"]
        self.assertEqual(hits, [])
        self.assertIn('resource "aws_flow_log" "security_ohio_pbox"', OHIO)

    def test_ssh_only_and_ipv6_egress_like_the_original(self):
        sg = block(OHIO, 'resource "aws_security_group" "ohio_pbox"')
        self.assertEqual(sg.count("ingress {"), 1)
        self.assertIn("from_port   = 22", sg)
        self.assertIn('ipv6_cidr_blocks = ["::/0"]', sg)


class WatchdogTests(unittest.TestCase):
    def test_ohio_has_the_same_function_watching_only_the_parallel_boxes(self):
        fn = block(OHIO, 'resource "aws_lambda_function" "parallel_watchdog_ohio"')
        self.assertIn("aws_iam_role.parallel_watchdog.arn", fn)
        self.assertIn("data.archive_file.parallel_watchdog.output_path", fn)
        # the owner's boxes, and the members' pboxes (member-pbox.tf, tested in test-member-boxes.py)
        self.assertIn('TAG_NAMES       = join(",", concat(local.parallel_box_names, local.member_pbox_names))', fn)
        self.assertNotIn("gpu-box", fn)
        self.assertIn('schedule_expression = "rate(5 minutes)"', OHIO)
        self.assertIn("aws_lambda_permission", OHIO)


if __name__ == "__main__":
    unittest.main(buffer=True)
