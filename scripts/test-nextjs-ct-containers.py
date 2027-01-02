#!/usr/bin/env python3
"""Offline tests for the container layer of the containerized nextjs box (nextjs-ct-user-data.tf, scripts/nextjs-ct/).

Every host and container script runs here for real against fakes on PATH: the sshd relay, the credential
server, the router from `ndev` records to cloudflared ingress, the firewall and sshd rule generators."""

from pathlib import Path
import http.client
import json
import sys
import os
import pwd
import re
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import types
import unittest

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "nextjs-ct-user-data.tf").read_text()
ALL_TF = "\n".join(p.read_text() for p in sorted(ROOT.glob("*.tf")))
HOST = ROOT / "scripts" / "nextjs-ct" / "host"
CT = ROOT / "scripts" / "nextjs-ct" / "ct"
SCRIPT = TF.split("nextjs_ct_user_data = <<-SCRIPT\n", 1)[1].split("\nSCRIPT\n", 1)[0]


def fake(bin_dir, name, body):
    p = Path(bin_dir) / name
    p.write_text("#!/bin/bash\n" + body)
    p.chmod(0o755)
    return p


CONFIG = {
    "role_arn": "arn:aws:iam::111111111111:role/nextjs-dev-role",
    "serving": False,
    "zones": {"cc-games.dev": "tunnel-a", "dolphin-labs.dev": "tunnel-b"},
    "ssh_hostnames": {"dolphin-labs.dev": "ssh.dolphin-labs.dev"},
    "pinned_routes": {},
    "session_policy": {"Statement": [{"Sid": "everyone"}]},
    "session_policy_arns": {"alice": ["arn:aws:iam::111111111111:policy/nextjs-ct-member-alice"],
                            "carol": ["arn:aws:iam::111111111111:policy/nextjs-ct-member-carol"]},
    "io_box_ip": "172.31.48.10",
    "member_box_ips": ["10.0.69.10", "172.31.47.226", "10.0.69.11", "172.31.47.227"],
    "users": {
        "alice": {"uid": 1001, "zone": "cc-games.dev", "owner": False, "box_ips": ["10.0.69.10", "172.31.47.226"]},
        "carol": {"uid": 1002, "zone": "cc-games.dev", "owner": False, "box_ips": ["10.0.69.11", "172.31.47.227"]},
        # A member whose managed policy is missing from session_policy_arns (a config written mid-change, say).
        "dave": {"uid": 1004, "zone": "cc-games.dev", "owner": False, "box_ips": []},
        "boss": {"uid": 1003, "zone": "dolphin-labs.dev", "owner": True, "box_ips": []},
    },
}


class HostScriptTests(unittest.TestCase):
    def test_rendered_script_parses(self):
        # Placeholders for every interpolation and directive line: what is left must be valid bash.
        text = re.sub(r"^%\{[^}]*\}\n", "", SCRIPT.replace("$${", "${"), flags=re.M)
        text = re.sub(r"(?<!\$)\$\{(local|var)\.[^}]*\}|\$\{join\([^\n]*\)\}|\$\{[uz]\}", "PLACEHOLDER", text)
        subprocess.run(["bash", "-n"], input=text, text=True, check=True)

    def test_the_host_allows_enough_inotify_instances_for_every_container(self):
        # Every container's user namespace is root's, so all their inotify instances count against the host's one
        # limit; 128 ran out at five containers and OpenCode 2's server hung on EMFILE (2026-10-22).
        conf = SCRIPT.split("cat > /etc/sysctl.d/60-nextjs-ct.conf <<'SYSCTL'\n", 1)[1].split("\nSYSCTL\n", 1)[0]
        value = int(re.search(r"^fs\.inotify\.max_user_instances = (\d+)$", conf, re.M).group(1))
        self.assertGreaterEqual(value, 1024)
        self.assertIn("sysctl -q --system", SCRIPT.split("60-nextjs-ct.conf", 1)[1].split("\n# ----", 1)[0])

    def test_nobody_gets_a_host_shell_or_host_sudo(self):
        # The host is an admin and routing layer: no per-person sudo, no per-person agent units, no second
        # way in (Eternal Terminal), and the tunnels stay down until the cutover.
        for gone in ("NOPASSWD", "etserver", "claude-rc@", "codex-rc@", "ndev@", "agents-enable"):
            self.assertNotIn(gone, SCRIPT, gone)
        self.assertIn("nextjs_ct_serving = true", TF)
        self.assertIn("systemctl disable --now cloudflared@${z}.service", SCRIPT)

    def test_every_account_gets_a_container_including_the_owner(self):
        self.assertIn("%{for u in local.nextjs_users~}\n/usr/local/sbin/nextjs-ct-machine ${u}", SCRIPT)
        self.assertIn('nextjs_ct_owners = ["ejc3"]', TF)

    def test_cc_games_ssh_excludes_preview_service_token_and_pins_audience(self):
        cf = (ROOT / "cloudflare.tf").read_text()
        app = cf.split('resource "cloudflare_zero_trust_access_application" "cc_games_ssh" {', 1)[1].split("\n}\n", 1)[0]
        app_code = "\n".join(line for line in app.splitlines() if not line.lstrip().startswith("#"))
        self.assertIn('domain               = "ssh.cc-games.dev"', app_code)
        self.assertEqual(
            re.findall(r"cloudflare_zero_trust_access_policy\.(\w+)\.id", app_code),
            ["cc_games_allowed", "cc_games_ssh_clients"],
        )
        self.assertNotIn("cc_games_service", app_code)
        self.assertNotIn("bypass", app_code)
        clients = cf.split('resource "cloudflare_zero_trust_access_policy" "cc_games_ssh_clients" {', 1)[1].split("\n}\n", 1)[0]
        self.assertEqual(
            re.findall(r"cloudflare_zero_trust_access_service_token\.(\w+)\.id", clients),
            ["cc_games_ssh_colton_mac", "cc_games_ssh_openclaw_mac"],
        )
        self.assertNotIn("cc_games_automation", clients)
        for token_name in ("cc_games_ssh_colton_mac", "cc_games_ssh_openclaw_mac"):
            pol = cf.split(f'resource "aws_secretsmanager_secret_policy" "{token_name}" {{', 1)[1].split("\n}\n", 1)[0]
            self.assertIn("local.games_mp_admin_principals", pol)
            self.assertIn('Effect    = "Deny"', pol)
            ver = cf.split(f'resource "aws_secretsmanager_secret_version" "{token_name}" {{', 1)[1].split("\n}\n", 1)[0]
            self.assertIn(f"depends_on = [aws_secretsmanager_secret_policy.{token_name}]", ver)
        self.assertIn('{ (local.nextjs_domain) = "ssh.${local.nextjs_domain}" }', TF)
        self.assertIn('("ssh.${local.nextjs_domain}") = {', TF)
        self.assertIn("cloudflare_zero_trust_access_application.cc_games_ssh.aud", TF)
        self.assertIn('owner_ssh_users = sort(distinct(concat(local.nextjs_ct_owners, ["ubuntu"])))', TF)
        self.assertIn('["127.0.0.1", "::1"]', TF)

    def test_dolphin_ssh_scopes_developer_service_tokens_and_pins_audience(self):
        dz = (ROOT / "dolphin-labs-zone.tf").read_text()
        app = dz.split('resource "cloudflare_zero_trust_access_application" "dolphin_ssh" {', 1)[1].split("\n}\n", 1)[0]
        app_code = "\n".join(line for line in app.splitlines() if not line.lstrip().startswith("#"))
        self.assertIn('domain               = "ssh.dolphin-labs.dev"', app_code)
        self.assertEqual(
            re.findall(r"cloudflare_zero_trust_access_policy\.(\w+)\[0\]\.id", app_code),
            ["dolphin_allowed", "dolphin_ssh_clients"],
        )
        self.assertNotIn("bypass", app_code)
        clients = dz.split('resource "cloudflare_zero_trust_access_policy" "dolphin_ssh_clients" {', 1)[1].split("\n}\n", 1)[0]
        self.assertEqual(
            re.findall(r"cloudflare_zero_trust_access_service_token\.(\w+)\[0\]\.id", clients),
            ["dolphin_ssh_dave"],
        )
        wildcard = dz.split('resource "cloudflare_zero_trust_access_application" "dolphin_labs" {', 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("dolphin_ssh_clients", wildcard)
        self.assertNotIn("dolphin_ssh_dave", wildcard)
        pol = dz.split('resource "aws_secretsmanager_secret_policy" "dolphin_ssh_dave" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIn("local.games_mp_admin_principals", pol)
        self.assertIn('Effect    = "Deny"', pol)
        ver = dz.split('resource "aws_secretsmanager_secret_version" "dolphin_ssh_dave" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIn("depends_on = [aws_secretsmanager_secret_policy.dolphin_ssh_dave]", ver)
        self.assertIn('("ssh.${local.dolphin_domain}") = {', TF)
        self.assertIn("cloudflare_zero_trust_access_application.dolphin_ssh[0].aud", TF)
        self.assertIn("cloudflare_zero_trust_access_application.dolphin_ssh,", TF)

    def test_session_policies_narrow_members_and_the_host_only_set(self):
        member = TF.split("nextjs_ct_deny_member = [", 1)[1].split("\n  ]\n", 1)[0]
        host = TF.split("nextjs_ct_deny_host_only = [", 1)[1].split("\n  ]\n", 1)[0]
        self.assertIn('Action   = ["sts:AssumeRole", "ce:*", "budgets:ViewBudget"]', member)
        self.assertIn("aws_secretsmanager_secret.dev_hop.arn", member)
        self.assertIn("data.aws_secretsmanager_secret.nextjs_gdocs", member)
        # ec2:GetConsole*: the owner's pboxes' consoles (pbox-fallback.tf) stay the owner's.
        for action in ("ec2:GetPasswordData", "ssm:SendCommand", "ec2:CreateVolume", "ec2:DeleteVolume", "ec2:CancelSpotInstanceRequests",
                       "ec2:GetConsole*"):
            self.assertIn(f'"{action}"', member, action)
        self.assertIn("data.aws_secretsmanager_secret.nextjs_connector", host)
        self.assertIn("ssmmessages:*", host)
        self.assertIn("security_config.arn}/sessions/*", host)
        self.assertIn("aws_secretsmanager_secret.wbox_admin.arn", member)  # the owner's own wbox password
        # Every one of the owner's Access tokens (MacBook, Colton's and Colin's Macs, the mini, its CI VM): one pattern.
        self.assertIn(":secret:*-ssh-access-nextjs-ejc3-*\"", member)
        owners = re.findall(r'name *= *"([a-z0-9-]+-ssh-access-nextjs-ejc3)"|secret *= *"([a-z0-9-]+-ssh-access-nextjs-ejc3)"', ALL_TF)
        self.assertTrue(owners)
        # ...and it matches no member's token: those end in -nextjs-<member>, and the pattern needs -nextjs-ejc3- after it.
        members = sorted(set(re.findall(r'"([a-z0-9-]+-ssh-access-nextjs-(?!ejc3)[a-z0-9]+)"', ALL_TF)))
        self.assertTrue(members)
        pattern = re.compile(r"^.*-ssh-access-nextjs-ejc3-.*$")
        for name in members:
            self.assertIsNone(pattern.match(name + "-AbCdEf"), name)
        # The owner's `wbox run` output (security review of #502): the bucket (ListBucket) and its objects.
        out = member.split('Sid      = "OwnerOnlyWboxOutput"', 1)[1].split("},", 1)[0]
        self.assertIn('Action   = ["s3:GetObject", "s3:ListBucket"]', out)
        self.assertIn('Resource = [aws_s3_bucket.wbox_output.arn, "${aws_s3_bucket.wbox_output.arn}/*"]', out)

    def test_each_member_has_a_managed_session_policy_naming_their_own_boxes(self):
        # An inline session policy is capped at 2,048 characters; a member's denials name that member's own three
        # boxes, so each member gets a managed policy, attached to nothing and passed with the member's session only.
        res = TF.split('resource "aws_iam_policy" "nextjs_ct_member" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIn("for_each    = toset(local.nextjs_ct_member_users)", res)
        self.assertIn("concat(local.nextjs_ct_allow_all, local.nextjs_ct_deny_member, try(local.nextjs_ct_own_boxes[each.key], "
                      "local.nextjs_ct_no_boxes), local.nextjs_ct_member_machine_ssh[each.key])", res)
        self.assertIn("nextjs_ct_member_users = [for u in local.nextjs_users : u if !contains(local.nextjs_ct_owners, u)]", TF)
        self.assertIn("session_policy_arns = { for u, pol in aws_iam_policy.nextjs_ct_member : u => [pol.arn] }", TF)
        self.assertNotIn("aws_iam_role_policy_attachment\" \"nextjs_ct_member", TF)
        self.assertIn('tags        = { Purpose = "session-policy", AttachedTo = "none", Account = each.key }', res)
        own = TF.split("nextjs_ct_own_boxes = {", 1)[1].split("\n  ] }\n", 1)[0]
        box = TF.split("nextjs_ct_member_box_all = {", 1)[1].split("\n  } }\n", 1)[0]
        # A member pbox is in Ohio with no route from this VPC: no private address of one in PermitOpen or the firewall.
        self.assertIn("ips = [local.member_wbox_ips[p], local.member_gbox_ips[p]]", box)
        self.assertNotIn("member_pbox_ips", TF)
        # Their own: names, launch templates, volumes by explicit ARN, the wbox role, the two secrets.
        for ref in ("local.member_wbox_slots[p]", "local.member_pbox_slots[p]", "local.member_gbox_slots[p]",
                    "aws_launch_template.member_wbox[p].arn", "aws_launch_template.member_pbox[p].arn",
                    "aws_launch_template.member_gbox[p].arn", "aws_ebs_volume.member_wbox_data[p].arn",
                    "aws_ebs_volume.member_pbox_work[p].arn", "aws_iam_role.member_wbox[p].arn",
                    "aws_secretsmanager_secret.member_box_ssh[p].arn", "aws_secretsmanager_secret.member_wbox_admin[p].arn"):
            self.assertIn(ref, box, ref)
        def stmt(sid):
            return re.split(r'Sid +="' + sid + '"', own.replace('= "', '="'), maxsplit=1)[1].split("},\n    {", 1)[0].replace('="', '= "')
        # By the secret's own ARN, never a condition on secretsmanager:SecretId (the caller's text: a name or an ARN).
        self.assertIn("Resource = flatten([for o, ob in local.nextjs_ct_member_box_all : ob.secrets if o != p])", stmt("OtherMembersBoxSecrets"))
        self.assertFalse('"secretsmanager:SecretId" =' in TF)
        self.assertIn('StringNotEquals = { "ec2:CreateAction" = "RunInstances" }', stmt("TagOnlyAtLaunch"))
        self.assertIn('StringNotEquals = { "aws:RequestTag/Name" = b.names }', stmt("OwnBoxNamesOnly"))
        self.assertIn('"ec2:RunInstances", "ec2:CreateTags"', stmt("OwnBoxNamesOnly"))
        self.assertIn('ArnNotEquals = { "ec2:LaunchTemplate" = b.templates }', stmt("OwnLaunchTemplatesOnly"))
        for action in ("TerminateInstances", "StartInstances", "StopInstances", "RebootInstances", "AttachVolume", "DetachVolume"):
            self.assertIn(f'"ec2:{action}"', stmt("OwnBoxesOnly"), action)
        self.assertIn('StringNotEquals = { "ec2:ResourceTag/Name" = b.names }', stmt("OwnBoxesOnly"))
        self.assertIn('NotResource = concat(b.volumes, ["arn:aws:ec2:*:*:instance/*"])', stmt("OwnVolumesOnly"))
        self.assertIn('NotResource = [b.role]', stmt("OwnBoxRoleOnly"))
        self.assertIn('Action      = "iam:PassRole"', stmt("OwnBoxRoleOnly"))

    def test_imds_passes_the_members_managed_policy(self):
        imds = (HOST / "nextjs-ct-imds").read_text()
        self.assertIn('json.dumps(self.config["session_policy"]', imds)
        self.assertIn('cmd += ["--policy-arns"] + [f"arn={a}" for a in arns]', imds)
        self.assertNotIn("session_policies", imds)

    def test_the_owner_can_attach_the_volumes_pbox_launches_with(self):
        # #490 put the EBS actions in the host-only set, so `pbox up` from ejc3's container launched a box and then
        # failed to attach its work volume. A member may attach only their own volumes; the owner is not narrowed.
        host = TF.split("nextjs_ct_deny_host_only = [", 1)[1].split("\n  ]\n", 1)[0]
        for action in ("ec2:AttachVolume", "ec2:CreateVolume", "ec2:DetachVolume", "ec2:DeleteVolume", "ec2:RunInstances"):
            self.assertNotIn(f'"{action}"', host, action)
        self.assertIn("nextjs_ct_session_policy = { Version = \"2012-10-17\", Statement = concat(local.nextjs_ct_allow_all, local.nextjs_ct_deny_host_only) }", TF)

    def test_no_container_can_assume_the_box_role_without_its_session_policy(self):
        # Review of #490 (Codex P1): the owner keeps sts:AssumeRole for the Dolphin role, and the role trusts
        # itself, so without this denial the owner's container could mint an unnarrowed session.
        host = TF.split("nextjs_ct_deny_host_only = [", 1)[1].split("\n  ]\n", 1)[0]
        stmt = host.split('Sid      = "NoSessionWithoutThisPolicy"', 1)[1].split("}", 1)[0]
        self.assertIn('Effect   = "Deny"', stmt)
        self.assertIn('Action   = "sts:AssumeRole"', stmt)
        self.assertIn("Resource = local.nextjs_dev_role_arn", stmt)

    def test_session_policies_fit_the_limits(self):
        # AssumeRole refuses an inline session policy over 2,048 characters; IAM refuses a managed policy over 6,144
        # (whitespace not counted). Render both with realistic ARNs.
        arn = "arn:aws:secretsmanager:us-west-1:111111111111:secret:{}-AbCdEf"
        acts = lambda sid: re.findall(r'"([a-z0-9]+:[A-Za-z*]+)"', TF.split(sid, 1)[1].split("Resource", 1)[0])
        allow = [{"Sid": "UpToTheRole", "Effect": "Allow", "Action": "*", "Resource": "*"}]
        inline = allow + [
            {"Sid": "HostOnlyAgents", "Effect": "Deny", "Action": acts("HostOnlyAgents"), "Resource": "*"},
            {"Sid": "NoSessionWithoutThisPolicy", "Effect": "Deny", "Action": "sts:AssumeRole",
             "Resource": "arn:aws:iam::111111111111:role/nextjs-dev-role"},
            {"Sid": "HostOnlyData", "Effect": "Deny", "Action": ["secretsmanager:GetSecretValue", "s3:GetObject", "s3:PutObject"],
             "Resource": [arn.format("cloudflare-tunnel-credentials"), arn.format("cloudflare-dolphin-tunnel-credentials"),
                          "arn:aws:s3:::ejc3-dev-scripts/*", "arn:aws:s3:::security-config-111111111111-us-west-1/sessions/*"]},
        ]
        size = len(json.dumps({"Version": "2012-10-17", "Statement": inline}, separators=(",", ":")))
        self.assertLess(size, 1900, size)
        sp = "arn:aws:secretsmanager:us-west-1:111111111111:secret:"
        names = ["wbox-colton", "pbox-colton", "gbox-colton"]
        lt = "arn:aws:ec2:{}:111111111111:launch-template/lt-0123456789abcdef0"
        launched = ["arn:aws:ec2:*:*:instance/*", "arn:aws:ec2:*:*:volume/*", "arn:aws:ec2:*:*:network-interface/*"]
        managed = allow + [
            {"Sid": "OwnerOnlyRoles", "Effect": "Deny", "Action": ["sts:AssumeRole", "ce:*", "budgets:ViewBudget"], "Resource": "*"},
            {"Sid": "OwnerOnlySecrets", "Effect": "Deny", "Action": "secretsmanager:GetSecretValue",
             "Resource": [arn.format("dev-hop-ssh-key"), arn.format("wbox/administrator-password"),
                          arn.format("google-docs-oauth-desktop"), arn.format("google-docs-oauth-token"),
                          sp + "*-ssh-access-nextjs-ejc3-*"]},
            {"Sid": "OwnerOnlyWboxOutput", "Effect": "Deny", "Action": ["s3:GetObject", "s3:ListBucket"],
             "Resource": ["arn:aws:s3:::wbox-output-111111111111", "arn:aws:s3:::wbox-output-111111111111/*"]},
            {"Sid": "NoMemberNeedsThese", "Effect": "Deny", "Action": acts("NoMemberNeedsThese"), "Resource": "*"},
            # What nextjs-dev-fcvm-parity.tf gives the owner's container, denied to members again: its real secrets,
            # pointers, models and data, as the live policy carries them (#1083's review: the size check left these out).
            {"Sid": "OwnerOnlyFcvmSecrets", "Effect": "Deny",
             "Action": ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"],
             "Resource": [arn.format(n) for n in ("turso/api-token", "claude-master/backup-api-key", "dolphin-browser/signup-token",
                                                  "dolphin-maps/pems", "claude-master-dashboard/agent-access", "instabox/api-key",
                                                  "dolphin-films/nonprod/auth", "dolphin-films/nonprod/turso")]},
            {"Sid": "OwnerOnlyApplyPointers", "Effect": "Deny", "Action": "ssm:GetParameter",
             "Resource": [f"arn:aws:ssm:*:*:parameter/infra/{a}" for a in ("constellation", "astryx", "family")]},
            {"Sid": "MemberModelsOnly", "Effect": "Deny",
             "Action": ["bedrock:InvokeModel*", "bedrock:Converse*"],
             "NotResource": ["arn:aws:bedrock:*:111111111111:inference-profile/us.anthropic.claude-haiku-5-5",
                             "arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-5-5", "arn:aws:bedrock:*::foundation-model/deepseek.v3.2",
                             "arn:aws:bedrock:*::foundation-model/deepseek.r1-v1:0", "arn:aws:bedrock:*:111111111111:inference-profile/us.deepseek.*"]},
            {"Sid": "OwnerOnlyFcvmServices", "Effect": "Deny",
             "Action": ["bedrock-mantle:*", "aws-marketplace:Subscribe", "ses:*", "codeartifact:*", "sts:GetServiceBearerToken"], "Resource": "*"},
            {"Sid": "OwnerOnlyFcvmData", "Effect": "Deny", "Action": ["logs:*", "s3:*"],
             "Resource": ["arn:aws:logs:us-west-1:111111111111:log-group:/claude-master/server",
                          "arn:aws:logs:us-west-1:111111111111:log-group:/claude-master/server:*",
                          "arn:aws:s3:::dolphin-maps-loop-111111111111", "arn:aws:s3:::dolphin-maps-loop-111111111111/*"]},
            {"Sid": "OtherMembersBoxSecrets", "Effect": "Deny", "Action": "secretsmanager:GetSecretValue",
             "Resource": [sp + f"{k}-AbCdEf" for o in ("connor", "colin", "skevh") for k in (f"member-box/{o}/ssh-key", f"wbox-{o}/administrator-password")]},
            {"Sid": "TagOnlyAtLaunch", "Effect": "Deny", "Action": "ec2:CreateTags", "Resource": launched,
             "Condition": {"StringNotEquals": {"ec2:CreateAction": "RunInstances"}}},
            {"Sid": "OwnBoxNamesOnly", "Effect": "Deny", "Action": ["ec2:RunInstances", "ec2:CreateTags"], "Resource": launched,
             "Condition": {"StringNotEquals": {"aws:RequestTag/Name": names}}},
            {"Sid": "OwnLaunchTemplatesOnly", "Effect": "Deny", "Action": "ec2:RunInstances", "Resource": launched[0],
             "Condition": {"ArnNotEquals": {"ec2:LaunchTemplate": [lt.format("us-west-1"), lt.format("us-east-2"), lt.format("us-west-1")]}}},
            {"Sid": "OwnBoxesOnly", "Effect": "Deny", "Action": acts("Sid       = \"OwnBoxesOnly\""), "Resource": launched[0],
             "Condition": {"StringNotEquals": {"ec2:ResourceTag/Name": names}}},
            {"Sid": "OwnVolumesOnly", "Effect": "Deny", "Action": ["ec2:AttachVolume", "ec2:DetachVolume"],
             "NotResource": ["arn:aws:ec2:us-west-1:111111111111:volume/vol-0123456789abcdef0",
                             "arn:aws:ec2:us-east-2:111111111111:volume/vol-0123456789abcdef0", launched[0]]},
            {"Sid": "OwnBoxRoleOnly", "Effect": "Deny", "Action": "iam:PassRole",
             "NotResource": ["arn:aws:iam::111111111111:role/wbox-colton-role"]},
        ]
        self.assertEqual(len(acts("Sid       = \"OwnBoxesOnly\"")), 6)
        size = len(json.dumps({"Version": "2012-10-17", "Statement": managed}, separators=(",", ":")))
        self.assertLess(size, 6144 - 300, size)
        # Every other member also carries the deny on the members' own machine tokens (Colton's Mac, Colin's PC and Mac).
        other = managed + [{"Sid": "MemberMachineTokensOwnOnly", "Effect": "Deny", "Action": "secretsmanager:GetSecretValue",
                            "Resource": [sp + "colton-mac-ssh-access-nextjs-colton-*", sp + "colin-pc-ssh-access-nextjs-colin-*",
                                         sp + "colin-mac-ssh-access-nextjs-colin-*", sp + "mac-vm-skevh-ssh-access-nextjs-skevh-*"]}]
        size = len(json.dumps({"Version": "2012-10-17", "Statement": other}, separators=(",", ":")))
        # IAM refuses a managed policy over 6,144 characters; the largest member's (connor's) measured 6,132 live before
        # #1083's wildcard. Keep a margin for the next machine or statement.
        self.assertLess(size, 6144 - 100, size)

    def test_family_signing_identity_is_limited_to_the_owner_session(self):
        policy = (ROOT / "family-apple-signing.tf").read_text()
        self.assertIn('family_apple_owner_session = "${aws_iam_role.nextjs_dev.unique_id}:ct-ejc3"', policy)
        allow, deny = policy.split('Sid       = "OwnerContainerReadAndSet"', 1)[1].split(
            'Sid       = "OnlyAdministrationAndOwnerCanAccessIdentity"', 1)
        self.assertIn('Effect    = "Allow"', allow)
        self.assertIn('Principal = { AWS = aws_iam_role.nextjs_dev.arn }', allow)
        self.assertIn('"aws:userid" = local.family_apple_owner_session', allow)
        self.assertIn('StringEquals =', allow)
        self.assertEqual(set(re.findall(r'"secretsmanager:(\w+)"', allow)), {"GetSecretValue", "PutSecretValue"})
        self.assertIn('Effect    = "Deny"', deny)
        self.assertIn('Principal = "*"', deny)
        self.assertIn('ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals }', deny)
        self.assertIn('local.nextjs_ct_serving ? { StringNotEquals = { "aws:userid" = local.family_apple_owner_session } } : {}', deny)
        self.assertEqual(set(re.findall(r'"secretsmanager:(\w+)"', deny)),
                         {"GetSecretValue", "PutSecretValue", "UpdateSecret", "UpdateSecretVersionStage"})
        self.assertNotIn('resource "aws_secretsmanager_secret_version"', policy)

    def test_members_machine_tokens_are_readable_only_from_their_own_containers(self):
        # Security review of #510: every container's session is nextjs-dev-role, which reads every nextjs token for the
        # members' machines. ejc3's are owner-only (above); colton's (Colton's Mac) and colin's (Colin's PC) are each
        # denied to every member but its owner, boxes or not.
        tokens = TF.split("nextjs_ct_member_machine_tokens = {", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn('colton = ["colton-mac-ssh-access-nextjs-colton"]', tokens)
        self.assertIn('colin  = ["colin-pc-ssh-access-nextjs-colin", "colin-mac-ssh-access-nextjs-colin"]', tokens)
        stmt = TF.split("nextjs_ct_member_machine_ssh = {", 1)[1].split("\n\n", 1)[0]
        self.assertIn("for u in local.nextjs_ct_member_users : u =>", stmt)
        self.assertIn('[for secret in secrets : "arn:aws:secretsmanager:', stmt)
        self.assertIn(':secret:${secret}-*"] if owner != u])', stmt)
        self.assertIn(": s if length(s.Resource) > 0] }", stmt)
        self.assertIn('Action   = "secretsmanager:GetSecretValue"', stmt)
        self.assertIn('Effect   = "Deny"', stmt)
        res = TF.split('resource "aws_iam_policy" "nextjs_ct_member" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIn("local.nextjs_ct_member_machine_ssh[each.key])", res)
        self.assertNotIn("nextjs_ct_colton_mac_ssh", TF)


class MigrateTests(unittest.TestCase):
    def test_only_the_final_pass_deletes(self):
        # Review of #490 (Codex P2): the seed must never delete what exists in a home on the new box.
        m = (HOST / "nextjs-ct-migrate").read_text()
        self.assertIn('BW=(--bwlimit=25000); [ -z "$FINAL" ] || BW=(--delete)', m)
        rsync_home = next(l for l in m.splitlines() if "rsync -aHAX" in l)
        self.assertNotIn("--delete", rsync_home)

    def test_seed_is_one_stream_final_is_parallel_and_any_failure_fails(self):
        m = (HOST / "nextjs-ct-migrate").read_text()
        final = m.split('if [ -n "$FINAL" ]; then\n    rsync', 1)[1].split("else", 1)[0]
        self.assertIn('"/var/log/nextjs-ct-migrate-$U.log" 2>&1 &', final)
        seed = m.split('if [ -n "$FINAL" ]; then\n    rsync', 1)[1].split("else", 1)[1].split("fi", 1)[0]
        self.assertNotIn("&\n", seed)
        self.assertIn('wait "${p%%:*}" || FAILED="$FAILED ${p#*:}"', m)
        self.assertIn('[ -z "$FAILED" ] || {', m)

    def test_an_interrupted_final_pass_stops_its_copies(self):
        # Review of #491 (CodeRabbit): SIGTERM while the parallel copies run must kill and reap every one of
        # them and fail, never leave rsync --delete mirroring homes behind the operator's back.
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "config.json").write_text(json.dumps({"users": {"alice": {}, "boss": {}}}))
            fake(d, "rsync", 'echo $$ >> "$PIDFILE"; exec sleep 60\n')
            fake(d, "ssh", "exit 0\n")
            fake(d, "systemctl", "exit 0\n")
            fake(d, "id", "echo 1001\n")
            text = (HOST / "nextjs-ct-migrate").read_text().replace("/etc/nextjs-ct/config.json", str(d / "config.json")) \
                .replace("/var/log/nextjs-ct-migrate-", str(d / "log-"))
            (d / "m.sh").write_text(text)
            env = {"PATH": f"{d}:/usr/bin:/bin", "PIDFILE": str(d / "pids")}
            proc = subprocess.Popen(["bash", str(d / "m.sh"), "10.0.0.1", "--final"], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(100):
                if (d / "pids").exists() and len((d / "pids").read_text().split()) == 2:
                    break
                time.sleep(0.05)
            pids = [int(p) for p in (d / "pids").read_text().split()]
            self.assertEqual(len(pids), 2)
            proc.terminate()
            out, err = proc.communicate(timeout=20)
            time.sleep(0.2)
            alive = []
            for pid in pids:
                try:
                    os.kill(pid, 0)
                    alive.append(pid)
                    os.kill(pid, 9)  # do not leave the fake behind if the script did
                except ProcessLookupError:
                    pass
            self.assertEqual(alive, [], "copies left running after the interrupt")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("interrupted; copies stopped", err)

    def test_final_pass_fails_when_published_projects_cannot_be_copied(self):
        # Review of #490 (Codex P2).
        m = (HOST / "nextjs-ct-migrate").read_text()
        self.assertNotIn('"$T/" || true', m)
        self.assertIn('could not copy the published projects" >&2; [ -z "$FINAL" ] || exit 1; }', m)
        self.assertIn('[ "$HAVE_NDEV" = 255 ]', m)

    def test_final_pass_carries_the_old_host_keys_and_stops_containers_first(self):
        m = (HOST / "nextjs-ct-migrate").read_text()
        self.assertIn("ubuntu@$OLD:/etc/ssh/ssh_host_*", m)
        self.assertLess(m.index('systemctl stop "systemd-nspawn@$U.service"'), m.index("rsync -aHAX"))


class EnterTests(unittest.TestCase):
    """sshd's ForceCommand: every kind of session is relayed to the person's own container."""

    def run_enter(self, env_extra):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            enter_dir = d / "enter" / os.environ.get("USER", "me")
            user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
            enter_dir = d / "enter" / user
            enter_dir.mkdir(parents=True)
            (enter_dir / "ip").write_text("10.88.1.2\n")
            fake(d, "ssh", 'printf "%s\\n" "$@" > "$OUT"\n')
            text = (HOST / "nextjs-ct-enter").read_text().replace("/var/lib/nextjs-ct/enter", str(d / "enter"))
            script = d / "enter.sh"
            script.write_text(text)
            env = {"PATH": f"{d}:/usr/bin:/bin", "OUT": str(d / "args")}
            env.update(env_extra)
            r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return (d / "args").read_text().splitlines(), user

    def test_interactive_login_gets_a_pty(self):
        args, user = self.run_enter({"SSH_TTY": "/dev/pts/3"})
        self.assertEqual(args[0], "-t")
        self.assertEqual(args[-1], f"{user}@10.88.1.2")
        self.assertIn("StrictHostKeyChecking=yes", args)

    def test_a_command_is_passed_whole(self):
        args, user = self.run_enter({"SSH_ORIGINAL_COMMAND": "git-upload-pack 'repo.git'"})
        self.assertEqual(args[0], "-T")
        self.assertEqual(args[-2:], ["--", "git-upload-pack 'repo.git'"])

    def test_sftp_subsystem_becomes_the_container_sftp(self):
        args, user = self.run_enter({"SSH_ORIGINAL_COMMAND": "/usr/lib/openssh/sftp-server"})
        self.assertEqual(args[-3:], ["-s", f"{user}@10.88.1.2", "sftp"])

    def test_agent_is_forwarded_only_when_the_client_forwarded_it(self):
        args, _ = self.run_enter({"SSH_AUTH_SOCK": "/tmp/agent"})
        self.assertIn("-A", args)
        args, _ = self.run_enter({})
        self.assertNotIn("-A", args)


class ImdsTests(unittest.TestCase):
    """The credential server: IMDSv2 only, one container per local address, its own session only."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "config.json").write_text(json.dumps(CONFIG))
        fake(d, "aws", """{ printf '%s\\n' "$@"; echo ---; } >> "$CALLS"
cat <<JSON
{"Credentials": {"AccessKeyId": "AKIAFAKE", "SecretAccessKey": "secret", "SessionToken": "tok",
 "Expiration": "2099-01-01T00:00:00Z"}}
JSON
""")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        cls.calls = d / "calls"
        env = dict(os.environ, NEXTJS_CT_CONFIG=str(d / "config.json"), NEXTJS_CT_IMDS_PORT=str(cls.port),
                   NEXTJS_CT_AWS=str(d / "aws"), NEXTJS_CT_REAL_IMDS="http://127.0.0.1:9",
                   NEXTJS_CT_IMDS_USERS=json.dumps({"127.0.0.1": "alice", "127.0.0.2": "boss", "127.0.0.4": "dave"}), CALLS=str(cls.calls))
        cls.proc = subprocess.Popen(["python3", "-I", str(HOST / "nextjs-ct-imds")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.1).close()
                break
            except OSError:
                time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.tmp.cleanup()

    def req(self, method, path, headers=None, host="127.0.0.1"):
        c = http.client.HTTPConnection(host, self.port, timeout=5)
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        return r.status, r.read().decode()

    def token(self, host="127.0.0.1"):
        status, tok = self.req("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"}, host)
        self.assertEqual(status, 200)
        return tok

    def test_imdsv2_is_required(self):
        self.assertEqual(self.req("GET", "/latest/meta-data/iam/security-credentials/")[0], 401)
        self.assertEqual(self.req("PUT", "/latest/api/token")[0], 400)

    def test_credentials_are_this_containers_session(self):
        tok = self.token()
        status, role = self.req("GET", "/latest/meta-data/iam/security-credentials/", {"X-aws-ec2-metadata-token": tok})
        self.assertEqual((status, role), (200, "nextjs-dev-role"))
        status, body = self.req("GET", "/latest/meta-data/iam/security-credentials/nextjs-dev-role", {"X-aws-ec2-metadata-token": tok})
        self.assertEqual(status, 200)
        doc = json.loads(body)
        self.assertEqual((doc["Code"], doc["AccessKeyId"], doc["Token"]), ("Success", "AKIAFAKE", "tok"))
        call = next(c for c in self.calls.read_text().split("---\n") if "ct-alice" in c)
        self.assertIn('"Sid":"everyone"', call)
        self.assertIn("--policy-arns\narn=arn:aws:iam::111111111111:policy/nextjs-ct-member-alice\n", call)

    def test_owner_gets_no_member_policy(self):
        tok = self.token("127.0.0.2")
        status, _ = self.req("GET", "/latest/meta-data/iam/security-credentials/nextjs-dev-role", {"X-aws-ec2-metadata-token": tok}, "127.0.0.2")
        self.assertEqual(status, 200)
        call = next(c for c in self.calls.read_text().split("---\n") if "ct-boss" in c)
        self.assertIn('"Sid":"everyone"', call)
        self.assertNotIn("--policy-arns", call)  # the owner is not narrowed to any member's boxes

    def test_a_member_without_a_policy_arn_is_refused_never_given_the_owners_session(self):
        # Security review of #502: only the owner flag makes a session without a managed policy.
        tok = self.token("127.0.0.4")
        status, body = self.req("GET", "/latest/meta-data/iam/security-credentials/nextjs-dev-role", {"X-aws-ec2-metadata-token": tok}, "127.0.0.4")
        self.assertEqual(status, 500)
        self.assertNotIn("AKIAFAKE", body)
        self.assertNotIn("ct-dave", self.calls.read_text() if self.calls.exists() else "")

    def test_a_token_is_good_only_where_it_was_issued(self):
        tok = self.token("127.0.0.2")
        self.assertEqual(self.req("GET", "/latest/meta-data/iam/security-credentials/", {"X-aws-ec2-metadata-token": tok})[0], 401)

    def test_unknown_address_and_proxied_requests_are_refused(self):
        self.assertEqual(self.req("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"}, "127.0.0.3")[0], 403)
        self.assertEqual(self.req("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60", "X-Forwarded-For": "1.2.3.4"})[0], 403)

    def test_one_container_cannot_tie_up_the_server(self):
        # Review of #490 (Codex P1): stalled connections are capped per container and time out, and other
        # containers are still served meanwhile.
        stalled = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(8)]
        try:
            time.sleep(0.3)
            extra = socket.create_connection(("127.0.0.1", self.port))
            extra.settimeout(3)
            self.assertEqual(extra.recv(1), b"")  # closed at once: over the per-container cap
            extra.close()
            self.assertEqual(self.req("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"}, "127.0.0.2")[0], 200)
        finally:
            for s in stalled:
                s.close()
        time.sleep(0.5)
        self.assertEqual(self.req("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"})[0], 200)

    def test_a_stalled_client_is_dropped(self):
        s = socket.create_connection(("127.0.0.1", self.port))
        s.settimeout(10)
        began = time.monotonic()
        self.assertEqual(s.recv(1), b"")
        self.assertLess(time.monotonic() - began, 8)
        s.close()

    def test_nothing_else_is_served(self):
        tok = self.token()
        for path in ("/latest/user-data", "/latest/meta-data/identity-credentials/ec2/security-credentials/ec2-instance",
                     "/latest/meta-data/tags/instance/Name", "/latest/meta-data/iam/security-credentials/other-role"):
            self.assertEqual(self.req("GET", path, {"X-aws-ec2-metadata-token": tok})[0], 404, path)



class ImdsPrefetchTests(unittest.TestCase):
    """A new session takes over a second (an `aws sts assume-role` run) and the CLI waits one second, once: a request
    that has to wait for one fails with NoCredentials. So sessions are issued at start and renewed early in the
    background, and a request is answered from the cache at once, even while its session is being renewed."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "config.json").write_text(json.dumps(CONFIG))
        # As slow as the real one, and every session within PREFETCH_BEFORE of its end, so each round renews it.
        fake(d, "aws", """{ printf '%s\\n' "$@"; echo ---; } >> "$CALLS"
sleep 1.2
exp=$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc) + d.timedelta(minutes=18)).strftime("%Y-%m-%dT%H:%M:%SZ"))')
cat <<JSON
{"Credentials": {"AccessKeyId": "AKIAFAKE", "SecretAccessKey": "secret", "SessionToken": "tok", "Expiration": "$exp"}}
JSON
""")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.calls = d / "calls"
        env = dict(os.environ, NEXTJS_CT_CONFIG=str(d / "config.json"), NEXTJS_CT_IMDS_PORT=str(cls.port),
                   NEXTJS_CT_AWS=str(d / "aws"), NEXTJS_CT_REAL_IMDS="http://127.0.0.1:9", NEXTJS_CT_IMDS_REFRESH_EVERY="0.2",
                   NEXTJS_CT_IMDS_USERS=json.dumps({"127.0.0.1": "alice", "127.0.0.2": "boss", "127.0.0.4": "dave"}), CALLS=str(cls.calls))
        cls.proc = subprocess.Popen(["python3", "-I", str(HOST / "nextjs-ct-imds")], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.tmp.cleanup()

    def sessions(self, user):
        return self.calls.read_text().count(f"ct-{user}\n") if self.calls.exists() else 0

    def wait_for(self, check, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return True
            time.sleep(0.1)
        return False

    def credentials_in(self, host):
        """Seconds a container waits for its credentials, as the CLI asks: token, then the role's credentials."""
        c = http.client.HTTPConnection(host, self.port, timeout=5)
        began = time.monotonic()
        c.request("PUT", "/latest/api/token", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        tok = c.getresponse().read().decode()
        c.request("GET", "/latest/meta-data/iam/security-credentials/nextjs-dev-role", headers={"X-aws-ec2-metadata-token": tok})
        r = c.getresponse()
        body = r.read().decode()
        self.assertEqual(r.status, 200, body)
        self.assertEqual(json.loads(body)["AccessKeyId"], "AKIAFAKE")
        return time.monotonic() - began

    def test_sessions_are_issued_at_start_and_renewed_before_anyone_asks(self):
        self.assertTrue(self.wait_for(lambda: self.sessions("alice") >= 2 and self.sessions("boss") >= 2),
                        "both entitled containers get a session, then a renewal, with no request")
        self.assertEqual(self.sessions("dave"), 0, "a member with no session policy gets none, and no refusal each round")

    def test_a_request_never_waits_for_a_renewal(self):
        # The fake logs a call as it starts: a second call for alice means her first session is cached.
        self.assertTrue(self.wait_for(lambda: self.sessions("alice") >= 2))
        # Renewals now run back to back (each 1.2 s, alice's half the time): asks over three seconds land during
        # alice's own renewals too, and every one is answered well inside the CLI's one second.
        waits = []
        for _ in range(12):
            waits.append(self.credentials_in("127.0.0.1"))
            time.sleep(0.25)
        self.assertLess(max(waits), 0.5, waits)


class NdevSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.d = Path(self.tmp.name)
        self.config = json.loads(json.dumps(CONFIG))
        for sub in ("ndev/alice/instances", "ndev/boss/instances", "cf", "home/alice/app", "home/boss/site", "bin"):
            (d / sub).mkdir(parents=True)
        fake(d / "bin", "systemctl", 'printf "%s\\n" "$*" >> "$CALLS"\n')

    def env_file(self, user, label, host, port, d):
        (self.d / "ndev" / user / "instances" / f"{label}.env").write_text(f"HOST={host}\nPORT={port}\nDIR={d}\nWHO={user}\n")

    def sync(self):
        (self.d / "config.json").write_text(json.dumps(self.config))
        env = dict(os.environ, NEXTJS_CT_CONFIG=str(self.d / "config.json"), NEXTJS_CT_NDEV_ROOT=str(self.d / "ndev"),
                   NEXTJS_CT_CLOUDFLARED_DIR=str(self.d / "cf"), NEXTJS_CT_HOME_ROOT=str(self.d / "home"),
                   NEXTJS_CT_SYSTEMCTL=str(self.d / "bin" / "systemctl"), CALLS=str(self.d / "calls"),
                   NEXTJS_CT_UIDS=json.dumps({"alice": 1001, "boss": 1003}))
        r = subprocess.run(["python3", str(HOST / "nextjs-ct-ndev-sync")], env=env, capture_output=True, text=True)
        return r, (self.d / "cf" / "config-cc-games.dev.yml").read_text(), (self.d / "cf" / "config-dolphin-labs.dev.yml").read_text()

    def test_routes_to_the_container_address(self):
        self.env_file("alice", "alice", "alice.cc-games.dev", 3729, self.d / "home/alice/app")
        self.env_file("boss", "boss-site", "boss-site.dolphin-labs.dev", 3203, self.d / "home/boss/site")
        r, games, dolphin = self.sync()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("  - hostname: alice.cc-games.dev\n    service: http://10.88.1.2:3729", games)
        self.assertIn("  - hostname: boss-site.dolphin-labs.dev\n    service: http://10.88.3.2:3203", dolphin)
        self.assertTrue(dolphin.index("ssh.dolphin-labs.dev") < dolphin.index("boss-site"))
        self.assertTrue(games.endswith("  - service: http_status:404\n"))

    def test_a_pinned_service_routes_to_its_owner_without_a_project_record(self):
        self.config["pinned_routes"]["opencode.cc-games.dev"] = {
            "zone": "cc-games.dev", "port": 49374, "user": "boss", "dir": str(self.d / "home/boss"),
        }
        result, games, _ = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("  - hostname: opencode.cc-games.dev\n    service: http://10.88.3.2:49374", games)

    def test_removing_a_pin_keeps_the_original_project_route(self):
        project = self.d / "home/boss/site"
        self.env_file("boss", "boss-site", "boss-site.dolphin-labs.dev", 3722, project)
        self.config["pinned_routes"]["board.cc-games.dev"] = {
            "zone": "cc-games.dev", "port": 3722, "user": "boss", "dir": str(project),
        }
        before, games, dolphin_before = self.sync()
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertIn("  - hostname: board.cc-games.dev\n", games)
        self.assertIn("  - hostname: boss-site.dolphin-labs.dev\n", dolphin_before)

        del self.config["pinned_routes"]["board.cc-games.dev"]
        after, games, dolphin_after = self.sync()
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertNotIn("board.cc-games.dev", games)
        self.assertTrue(games.endswith("  - service: http_status:404\n"))
        self.assertEqual(dolphin_before, dolphin_after)

    def test_protected_routes_require_their_access_audience_at_the_connector(self):
        self.config["pinned_routes"]["opencode.cc-games.dev"] = {
            "zone": "cc-games.dev", "port": 49375, "user": "boss", "dir": str(self.d / "home/boss"),
        }
        self.config["route_access"] = {"opencode.cc-games.dev": {"teamName": "example-team", "audTag": ["owner-audience"]}}
        result, games, _ = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('    originRequest:\n      access:\n        required: true\n        teamName: "example-team"\n        audTag:\n          - "owner-audience"', games)

    def test_protected_ssh_route_requires_its_access_audience_at_the_connector(self):
        self.config["ssh_hostnames"]["cc-games.dev"] = "ssh.cc-games.dev"
        self.config["pinned_routes"]["ssh.cc-games.dev"] = {
            "zone": "cc-games.dev", "port": 9999, "user": "boss", "dir": str(self.d / "home/boss"),
        }
        self.config["route_access"] = {"ssh.cc-games.dev": {"teamName": "example-team", "audTag": ["ssh-audience"]}}
        result, games, _ = self.sync()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            '  - hostname: ssh.cc-games.dev\n'
            '    service: ssh://127.0.0.1:22\n'
            '    originRequest:\n'
            '      access:\n'
            '        required: true\n'
            '        teamName: "example-team"\n'
            '        audTag:\n'
            '          - "ssh-audience"\n',
            games,
        )
        self.assertNotIn(":9999", games)

    def test_untrusted_records_are_not_routed(self):
        home = self.d / "home/alice/app"
        self.env_file("alice", "boss", "boss.cc-games.dev", 3000, home)              # another account's label
        self.env_file("alice", "alice-x", "alice-x.dolphin-labs.dev", 3000, home)     # another zone
        self.env_file("alice", "alice-p", "alice-p.cc-games.dev", 80, home)           # privileged port
        self.env_file("alice", "alice-o", "alice-o.cc-games.dev", 3000, self.d / "home/boss/site")  # outside home
        (self.d / "home/alice/escape").symlink_to(self.d / "home/boss/site")
        self.env_file("alice", "alice-l", "alice-l.cc-games.dev", 3000, self.d / "home/alice/escape")  # symlinked out
        self.env_file("alice", "alice-gone", "alice-gone.cc-games.dev", 3000, self.d / "home/alice/deleted")
        (self.d / "ndev/alice/instances/alice-s.env").symlink_to(self.d / "config.json")  # a symlinked record
        r, games, dolphin = self.sync()
        self.assertNotIn("hostname: boss", games)
        self.assertNotIn("alice-", games + dolphin)

    def test_serving_restarts_only_a_changed_zone(self):
        self.config["serving"] = True
        self.env_file("alice", "alice", "alice.cc-games.dev", 3729, self.d / "home/alice/app")
        self.sync()
        (self.d / "calls").unlink()
        self.env_file("alice", "alice-two", "alice-two.cc-games.dev", 3730, self.d / "home/alice/app")
        self.sync()
        calls = (self.d / "calls").read_text().splitlines()
        self.assertIn("restart cloudflared@cc-games.dev.service", calls)
        self.assertNotIn("restart cloudflared@dolphin-labs.dev.service", calls)

    def test_not_serving_starts_nothing(self):
        self.env_file("alice", "alice", "alice.cc-games.dev", 3729, self.d / "home/alice/app")
        self.sync()
        self.assertFalse((self.d / "calls").exists())


class GeneratorTests(unittest.TestCase):
    """The firewall and sshd rules, generated from config.json with fakes for id, nft and sshd."""

    def generate(self, script, out_name, extra_config=None, expect_rc=0):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg = dict(CONFIG)
            if extra_config:
                cfg.update(extra_config)
            (d / "config.json").write_text(json.dumps(cfg))
            fake(d, "id", 'case "$2" in alice) echo 1001 ;; carol) echo 1002 ;; boss) echo 1003 ;; *) exit 1 ;; esac\n')
            for tool in ("nft", "sysctl", "sshd", "systemctl"):
                fake(d, tool, "exit 0\n")
            text = (HOST / script).read_text().replace("/etc/nextjs-ct/config.json", str(d / "config.json")) \
                .replace("/etc/nextjs-ct/firewall.nft", str(d / "out")).replace("/etc/ssh/sshd_config.d/90-nextjs-ct.conf", str(d / "out"))
            (d / "s.sh").write_text(text)
            r = subprocess.run(["bash", str(d / "s.sh")], env={"PATH": f"{d}:/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertEqual(r.returncode, expect_rc, r.stderr)
            return (d / "out").read_text() if expect_rc == 0 else r.stderr

    def test_firewall_forwards_each_et_port_to_its_own_container(self):
        saved = CONFIG.get("eternal_terminal")
        try:
            CONFIG["eternal_terminal"] = {"url": "u", "sha256": "0" * 64, "ports": {"boss": 2022, "alice": 2023}}
            nft = self.generate("nextjs-ct-firewall", "out")
            CONFIG["eternal_terminal"] = {"url": "u", "sha256": "0" * 64, "user": "boss", "port": 2022}  # an older config
            legacy = self.generate("nextjs-ct-firewall", "out")
        finally:
            if saved is None:
                CONFIG.pop("eternal_terminal", None)
            else:
                CONFIG["eternal_terminal"] = saved
        self.assertIn('iifname != "ve-*" fib daddr type local tcp dport 2022 dnat to 10.88.3.2:2022', nft)
        self.assertIn('iifname != "ve-*" fib daddr type local tcp dport 2023 dnat to 10.88.1.2:2023', nft)
        self.assertIn('iifname != "ve-*" oifname "ve-boss" ip daddr 10.88.3.2 tcp dport 2022 ct status dnat accept', nft)
        self.assertIn('iifname != "ve-*" oifname "ve-alice" ip daddr 10.88.1.2 tcp dport 2023 ct status dnat accept', nft)
        self.assertNotIn("10.88.2.2:", nft.split("chain postrouting", 1)[0])  # carol has no port
        self.assertEqual(nft.count("fib daddr type local"), 2)
        self.assertIn('tcp dport 2022 dnat to 10.88.3.2:2022', legacy)
        self.assertEqual(legacy.count("fib daddr type local"), 1)

    def test_firewall(self):
        nft = self.generate("nextjs-ct-firewall", "out")
        self.assertIn('iifname "ve-alice" ip saddr 10.88.1.2 ip daddr 169.254.169.254 tcp dport 80 dnat to 10.88.1.1:8169', nft)
        self.assertIn('iifname "ve-alice" ip saddr != 10.88.1.2 drop', nft)
        self.assertLess(nft.index('iifname "ve-alice" tcp dport 8169 ct count over 16 drop'),
                        nft.index('iifname "ve-alice" ip saddr 10.88.1.2 ip daddr 10.88.1.1 tcp dport 8169 ct status dnat accept'))
        self.assertIn('iifname "ve-*" oifname "ve-*" drop', nft)
        self.assertIn('iifname "ve-*" meta nfproto ipv6 drop', nft)
        self.assertNotIn("2222", nft)  # no Mac relay: the Mac is reached through Cloudflare only
        self.assertIn("type filter hook forward priority filter; policy drop;", nft)
        # The io-box scratch: refused to a member, not to the owner.
        self.assertIn('iifname "ve-alice" ip daddr 172.31.48.10 drop', nft)
        self.assertNotIn('iifname "ve-boss" ip daddr 172.31.48.10 drop', nft)
        # Before the established/related accept, so a connection open at reload is cut too (review of #499).
        forward = nft.split("chain forward {", 1)[1]
        self.assertLess(forward.index('iifname "ve-alice" ip daddr 172.31.48.10 drop'), forward.index("ct state established,related accept"))
        self.assertLess(forward.index('iifname "ve-alice" ip saddr != 10.88.1.2 drop'), forward.index("ct state established,related accept"))
        # Another member's boxes: refused to each member, their own boxes and the owner untouched.
        self.assertIn('iifname "ve-alice" ip daddr { 10.0.69.11, 172.31.47.227 } drop', nft)
        self.assertIn('iifname "ve-carol" ip daddr { 10.0.69.10, 172.31.47.226 } drop', nft)
        self.assertNotIn('iifname "ve-boss" ip daddr {', nft)
        self.assertLess(forward.index('iifname "ve-alice" ip daddr { 10.0.69.11'), forward.index("ct state established,related accept"))

    def test_sshd(self):
        conf = self.generate("nextjs-ct-sshd", "out")
        alice = conf.split("Match User alice\n", 1)[1].split("\nMatch", 1)[0]
        boss = conf.split("Match User boss\n", 1)[1].split("\nMatch", 1)[0]
        self.assertIn("ForceCommand /usr/local/sbin/nextjs-ct-enter", alice)
        carol = conf.split("Match User carol\n", 1)[1].split("\nMatch", 1)[0]
        # A member may forward to their own container and their own three boxes, nothing else.
        self.assertIn("PermitOpen 10.88.1.2:* 10.0.69.10:* 172.31.47.226:*\n", alice + "\n")
        self.assertIn("PermitOpen 10.88.2.2:* 10.0.69.11:* 172.31.47.227:*\n", carol + "\n")
        self.assertIn("PermitOpen 10.88.3.2:*\n", boss + "\n")
        self.assertIn("AllowTcpForwarding local", alice)
        self.assertIn("PermitListen none", alice)
        self.assertIn("PermitListen none", boss)  # the owner too: no reverse tunnel lands on this box
        self.assertIn("AllowTcpForwarding local", boss)
        self.assertTrue(conf.rstrip().endswith("Match all"))

    def test_sshd_restricts_owner_accounts_to_allowed_addrs(self):
        conf = self.generate(
            "nextjs-ct-sshd",
            "out",
            extra_config={
                "owner_ssh_users": ["boss", "ubuntu"],
                "owner_ssh_allowed_addrs": ["127.0.0.1", "::1", "52.9.31.202"],
            },
        )
        self.assertIn("Match Address *,!127.0.0.1,!::1,!52.9.31.202\n    DenyUsers boss ubuntu\n", conf)
        self.assertLess(conf.index("Match Address *,!127.0.0.1"), conf.index("Match User alice"))
        self.assertTrue(conf.rstrip().endswith("Match all"))
        err = self.generate(
            "nextjs-ct-sshd",
            "out",
            extra_config={"owner_ssh_users": ["boss"], "owner_ssh_allowed_addrs": ["52.9.31.202;bad"]},
            expect_rc=1,
        )
        self.assertIn("refusing invalid owner_ssh_allowed_addrs", err)
        err_u = self.generate(
            "nextjs-ct-sshd",
            "out",
            extra_config={"owner_ssh_users": ["boss*"], "owner_ssh_allowed_addrs": ["127.0.0.1"]},
            expect_rc=1,
        )
        self.assertIn("refusing invalid owner_ssh_users", err_u)


class HostAccountTests(unittest.TestCase):
    def test_host_accounts_get_a_shell_that_reads_nothing_from_the_home(self):
        # sshd runs the ForceCommand through the login shell; bash would source ~/.bashrc (written from inside
        # the container) on the host first. Found on the box: a planted ~/.bashrc ran in the host namespace.
        machine = (HOST / "nextjs-ct-machine").read_text()
        self.assertIn('usermod -s /bin/sh "$U"', machine)
        self.assertEqual(len(re.findall(r"useradd [^\n]*-s /bin/sh", machine)), 2)
        self.assertNotRegex(machine, r"(useradd|usermod)[^\n]*-s /bin/(ba|z)sh")

    def test_sshd_never_runs_the_persons_rc(self):
        self.assertIn('echo "    PermitUserRC no"', (HOST / "nextjs-ct-sshd").read_text())

    def test_tmp_is_a_disk_directory_per_container_not_nspawns_small_tmpfs(self):
        # nspawn's default /tmp is a tmpfs at 10% of RAM (1.6 GB); agents filled it in a day and opencode could not start.
        machine = (HOST / "nextjs-ct-machine").read_text()
        files = machine.split("[Files]", 1)[1].split("[Network]", 1)[0]
        self.assertIn("Bind=$TD:/tmp\n", files)
        self.assertNotIn("Bind=$TD:/tmp:idmap", files)
        self.assertIn('TD=/var/lib/nextjs-ct/tmp/$U', machine)
        self.assertIn('install -d -m 1777 -o "$SHIFT" -g "$SHIFT" "$TD"', machine)
        # its parent is nosuid,nodev on the host, and exec stays allowed (native code is loaded from /tmp)
        unit = machine.split("What=/var/lib/nextjs-ct/tmp", 1)[1].split("[Install]", 1)[0]
        self.assertIn("Options=bind,nosuid,nodev\n", unit)
        self.assertNotIn("noexec", unit)
        # cleared at boot and aged out after 7 days by the container's own tmpfiles rule
        provision = (CT / "provision").read_text()
        self.assertIn("printf 'D /tmp 1777 root root 7d\\n' > /etc/tmpfiles.d/tmp.conf", provision)

    def test_home_is_nosuid_on_the_host_and_idmapped_in_the_container(self):
        machine = (HOST / "nextjs-ct-machine").read_text()
        self.assertIn("Options=bind,nosuid,nodev", machine)
        self.assertIn("Bind=/home/$U:/home/$U:idmap", machine)
        self.assertIn("PrivateUsers=$SHIFT:65536", machine)
        files = machine.split("[Files]", 1)[1].split("[Network]", 1)[0]
        self.assertIn("PrivateUsersOwnership=chown", files)  # a [Files] key: in [Exec] systemd ignores it


class MacTests(unittest.TestCase):
    """Each account's container reaches its Macs the way every box does (owner, 2026-10-18: "cloudflare only"):
    `mac` for ejc3 alone, `colton-mac` for colton and ejc3 (2026-10-19), `mini` and `ci-mac` for ejc3 and `skevh-mac` for
    skevh (2026-11-14), each with that account's own token."""

    def test_the_shared_cloudflare_client_runs_per_alias_with_the_accounts_own_token(self):
        body = TF.split("nextjs_ct_mac_ssh = <<-MACSSH\n", 1)[1].split("\nMACSSH\n", 1)[0]
        for line in ('MAC_USER="$1"', 'MAC_ALIAS="$2"', 'MAC_SECRET="$3"'):
            self.assertIn(line, body)
        self.assertLess(body.index("${local.mac_cloudflared_install}"), body.index("${local.mac_ssh_client_setup}"))
        clients = TF.split("nextjs_ct_mac_clients = {", 1)[1].split("\n  }\n", 1)[0]
        self.assertIn('    ejc3 = {\n'
                      '      mac        = "macbook-ssh-access-nextjs-ejc3"\n'
                      '      colton-mac = "colton-mac-ssh-access-nextjs-ejc3"\n'
                      '      colin-mac  = "colin-mac-ssh-access-nextjs-ejc3"\n'
                      '      air        = "air-ssh-access-nextjs-ejc3"\n'
                      '      mini       = "mini-ssh-access-nextjs-ejc3"\n'
                      '      ci-mac     = "mac-vm-ci-ssh-access-nextjs-ejc3"\n'
                      '      macrun-06  = "macrun-06-ssh-access-nextjs-ejc3"\n'
                      '      macrun-17  = "macrun-17-ssh-access-nextjs-ejc3"\n'
                      '    }\n', clients)
        self.assertIn('colton = { colton-mac = "colton-mac-ssh-access-nextjs-colton" }', clients)
        self.assertIn('colin  = { colin-pc = "colin-pc-ssh-access-nextjs-colin", colin-mac = "colin-mac-ssh-access-nextjs-colin" }', clients)
        # Steve's VM on the Mac mini (mac-vms.tf), his own token only.
        self.assertIn('skevh  = { skevh-mac = "mac-vm-skevh-ssh-access-nextjs-skevh" }', clients)
        self.assertEqual(clients.count(" = {"), 4)  # nobody else
        # Only the machines whose host key is pinned (mac-ssh-client.tf): a client with no pin trusts whatever answers.
        self.assertIn("macs       = { for a, s in lookup(local.nextjs_ct_mac_clients, u, {}) : a => s if contains(local.mac_ssh_pinned, a) }", TF)
        self.assertNotIn("macbook-ssh.sh", TF + (CT / "provision").read_text())
        snippet = TF.split("nextjs_ct_mac_ssh = <<-MACSSH", 1)[1].split("\nMACSSH", 1)[0]
        install = snippet.index("${local.mac_cloudflared_install}")
        check = snippet.index('/home/$MAC_USER/.local/bin/cloudflared" | sha256sum -c - >/dev/null 2>&1 ||')
        self.assertLess(install, check, "a cloudflared that did not install fails the snippet before ssh is configured")
        self.assertLess(check, snippet.index("${local.mac_ssh_client_setup}"))

    def test_provision_gives_windows_mcp_for_each_listed_pc_and_nothing_else(self):
        self.assertIn("windows_mcp = [for a in keys(lookup(local.nextjs_ct_mac_clients, u, {})) : a if contains(local.windows_mcp_pcs, a)]", TF)
        self.assertIn('"/var/lib/nextjs-ct/shared/${trimprefix(f, "scripts/")}"', TF)
        prov = (CT / "provision").read_text()
        loop = prov[prov.index("while read -r alias; do"):]
        loop = loop[:loop.index("\n", loop.index("done < <(cfg --arg u \"$U\" '.users[$u].windows_mcp")) + 1]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "config.json").write_text(json.dumps({"users": {
                "colin": {"windows_mcp": ["colin-pc"]}, "colton": {"windows_mcp": []}, "connor": {}}}))
            (d / "windows").mkdir()
            (d / "windows" / "windows-mcp-client-setup.sh").write_text('echo "$(whoami-stub) $@" >> "$OUT"\n'.replace("$(whoami-stub)", "$U"))
            got = {}
            for u in ("colin", "colton", "connor"):
                out = d / f"{u}.out"
                script = ("set -euo pipefail\nSHARED=%s\nU=%s\nOUT=%s\nexport U OUT\nFAILED=0\nwarn() { FAILED=1; }\n"
                          "as_user() { \"$@\"; }\ncfg() { jq -r \"$@\" \"$SHARED/config.json\"; }\n%s") % (d, u, out, loop)
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                got[u] = out.read_text().split("\n")[:-1] if out.exists() else []
            self.assertEqual(got, {"colin": ["colin colin-pc"], "colton": [], "connor": []})

    def test_provision_configures_each_listed_mac_and_nothing_else(self):
        prov = (CT / "provision").read_text()
        loop = prov[prov.index("# The Macs this account reaches"):prov.index("# Of those, the Windows PCs")]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "config.json").write_text(json.dumps({"users": {
                "ejc3": {"macs": {"mac": "macbook-ssh-access-nextjs-ejc3", "colton-mac": "colton-mac-ssh-access-nextjs-ejc3"}},
                "colton": {"macs": {"colton-mac": "colton-mac-ssh-access-nextjs-colton"}}, "connor": {}}}))
            (d / "snippets").mkdir()
            (d / "snippets" / "mac-ssh.sh").write_text('echo "$@" >> "$OUT"\n')
            got = {}
            for u in ("ejc3", "colton", "connor"):
                out = d / f"{u}.out"
                script = f'CONFIG={d}/config.json; SHARED={d}; U={u}; export OUT={out}\nwarn() {{ echo "$*" >&2; }}\n' \
                    + 'cfg() { jq -r "$@" "$CONFIG"; }\nsystemctl() { echo "$*" >> "$OUT"; }\n' + loop
                subprocess.run(["bash", "-c", script], check=True)
                got[u] = sorted(out.read_text().splitlines()) if out.exists() else []
        self.assertEqual(got["ejc3"], ["ejc3 colton-mac colton-mac-ssh-access-nextjs-ejc3",
                                       "ejc3 mac macbook-ssh-access-nextjs-ejc3", "enable --now mac-artifact-clean.timer"])
        self.assertEqual(got["colton"], ["colton colton-mac colton-mac-ssh-access-nextjs-colton"])
        self.assertEqual(got["connor"], [])

    def test_a_failed_mac_setup_fails_provision(self):
        """warn's FAILED=1 must reach provision's own shell (no pipeline subshell), so the container is not marked ready."""
        prov = (CT / "provision").read_text()
        loop = prov[prov.index("# The Macs this account reaches"):prov.index("# Of those, the Windows PCs")]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "config.json").write_text(json.dumps({"users": {"ejc3": {"macs": {"mac": "s"}}}}))
            (d / "snippets").mkdir()
            (d / "snippets" / "mac-ssh.sh").write_text("exit 1\n")
            script = f'CONFIG={d}/config.json; SHARED={d}; U=ejc3; FAILED=""\nwarn() {{ FAILED=1; }}\n' \
                + 'cfg() { jq -r "$@" "$CONFIG"; }\nsystemctl() { echo "$*" >&2; }\n' + loop + 'echo "FAILED=$FAILED"\n'
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        self.assertIn("FAILED=1", r.stdout)
        self.assertIn("disable --now mac-artifact-clean.timer", r.stderr)

    def test_mac_cleanup_timer_uses_the_owners_existing_remote_login(self):
        service = (CT / "units/mac-artifact-clean.service").read_text().splitlines()
        self.assertIn("User=ejc3", service)
        self.assertIn("ExecStart=/usr/bin/ssh -T -o BatchMode=yes -o ConnectTimeout=15 mac mac-artifact-clean --apply", service)
        timer = (CT / "units/mac-artifact-clean.timer").read_text().splitlines()
        self.assertIn("OnCalendar=hourly", timer)
        self.assertIn("Persistent=true", timer)

    def test_containers_get_the_jumpboxes_terraform(self):
        """The version main.tf requires (both jumpboxes, drift.yml); a full sha256 of the arm64 zip."""
        m = re.search(r'nextjs_ct_terraform = \{ version = "([0-9.]+)", sha256 = "([0-9a-f]{64})" \}', TF)
        self.assertIsNotNone(m)
        version = m.group(1)
        self.assertIn('required_version = "= %s"' % version, (ROOT / "main.tf").read_text())
        self.assertIn('TF_VERSION="%s"' % version, (ROOT / "jumpbox2-user-data.tf").read_text())
        self.assertIn("terraform_version: %s" % version, (ROOT / ".github/workflows/drift.yml").read_text())
        self.assertIn("    terraform           = local.nextjs_ct_terraform\n", TF)

    def _provision_terraform(self, d, version="1.10.3", reports="Terraform v1.10.3", sha=None, stamp=None, have=False):
        """Runs provision's Terraform block against a fake download; returns (installed?, curl calls, FAILED)."""
        import hashlib, zipfile
        prov = (CT / "provision").read_text()
        block = prov[prov.index("# Terraform, the version"):prov.index("# claw-master client")]
        block = block.replace("/usr/local/bin/", f"{d}/bin/").replace("/var/lib/nextjs-ct", f"{d}/state")
        (d / "bin").mkdir(exist_ok=True)
        (d / "fakes").mkdir(exist_ok=True)
        with zipfile.ZipFile(d / "tf.zip", "w") as z:
            info = zipfile.ZipInfo("terraform")
            info.external_attr = 0o755 << 16
            z.writestr(info, f"#!/bin/bash\necho '{reports}'\necho 'on linux_arm64'\n")
        real = hashlib.sha256((d / "tf.zip").read_bytes()).hexdigest()
        if have:
            fake(d / "bin", "terraform", "echo old\n")
        if stamp:
            (d / "state").mkdir(exist_ok=True)
            (d / "state" / "terraform.sha256").write_text((real if stamp == "real" else stamp) + "\n")
        (d / "config.json").write_text(json.dumps({"terraform": {"version": version, "sha256": sha or real}}))
        fake(d / "fakes", "uname", "echo aarch64\n")
        fake(d / "fakes", "curl", f'echo "$@" >> {d}/curl.log\nfor a; do [ "$prev" = -o ] && cp {d}/tf.zip "$a"; prev=$a; done\n')
        script = f'PATH={d}/fakes:$PATH; CONFIG={d}/config.json; FAILED=""\nwarn() {{ echo "$*" >&2; FAILED=1; }}\n' \
            + 'cfg() { jq -r "$@" "$CONFIG"; }\n' + block + 'echo "FAILED=$FAILED"\n'
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        installed = (d / "bin" / "terraform").exists() and "Terraform v" in (d / "bin" / "terraform").read_text()
        calls = (d / "curl.log").read_text().splitlines() if (d / "curl.log").exists() else []
        return installed, calls, "FAILED=1" in r.stdout, real

    def test_provision_installs_the_pinned_terraform_only_when_it_verifies(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            installed, calls, failed, real = self._provision_terraform(d)
            self.assertEqual((installed, failed), (True, False))
            self.assertEqual(len(calls), 1)
            self.assertIn("https://releases.hashicorp.com/terraform/1.10.3/terraform_1.10.3_linux_arm64.zip", calls[0])
            self.assertEqual((d / "state" / "terraform.sha256").read_text().strip(), real)
        for why, kw in (("zip sha256 differs", {"sha": "0" * 64}),
                        ("binary is another version", {"reports": "Terraform v1.9.0"})):
            with self.subTest(why), tempfile.TemporaryDirectory() as d:
                d = Path(d)
                installed, calls, failed, _ = self._provision_terraform(d, **kw)
                self.assertEqual((installed, failed, len(calls)), (False, True, 1))
                self.assertFalse((d / "state" / "terraform.sha256").exists())

    def test_provision_leaves_a_verified_terraform_alone_and_replaces_a_stale_one(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            installed, calls, failed, _ = self._provision_terraform(d, have=True, stamp="real")
            self.assertEqual((installed, calls, failed), (False, [], False))  # the existing binary is kept, no download
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            installed, calls, failed, _ = self._provision_terraform(d, have=True, stamp="f" * 64)
            self.assertEqual((installed, len(calls), failed), (True, 1, False))

    def test_no_reverse_tunnel_relay_is_left(self):
        for f in ("nextjs-ct-machine", "nextjs-ct-sshd", "nextjs-ct-firewall"):
            text = (HOST / f).read_text()
            self.assertNotIn("2222", text, f)
            self.assertNotIn("mac-tunnel", text, f)
            self.assertNotIn(".mac //", text, f)
        self.assertNotRegex(TF, r"\bmac\s+=\s+contains")


class ContainerScriptTests(unittest.TestCase):
    def test_every_container_script_parses(self):
        for f in CT.iterdir():
            if f.is_file() and f.read_text().startswith("#!/bin/bash"):
                subprocess.run(["bash", "-n", str(f)], check=True)

    def test_dev_servers_listen_on_the_container_not_loopback(self):
        run = (CT / "ndev-run").read_text()
        self.assertEqual(run.count("--hostname 0.0.0.0"), 2)
        self.assertNotIn("127.0.0.1", run)

    def test_agents_wait_for_the_cutover(self):
        enable = (CT / "agents-enable").read_text()
        self.assertIn("[ \"$(jq -r '.serving' /opt/nextjs-ct/config.json 2>/dev/null)\" = true ] || exit 0", enable)
        self.assertLess(enable.index("|| exit 0"), enable.index("systemctl enable"))

    def test_no_terraform_left_in_plain_files(self):
        for f in list(CT.rglob("*")) + list(HOST.iterdir()):
            if f.is_file():
                self.assertNotRegex(f.read_text(), r"\$\{(local|var)\.|\$\$\{", str(f))

    def test_container_ndev_register_refuses_another_account(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fake(d, "cat", 'echo alice\n')
            fake(d, "jq", 'echo cc-games.dev\n')
            text = (CT / "ndev-register").read_text().replace("/usr/local/bin/ndev-zone", "jq")
            (d / "r.sh").write_text(text)
            r = subprocess.run(["bash", str(d / "r.sh"), "boss.cc-games.dev", "3000", "boss", "/home/boss/x"],
                               env={"PATH": f"{d}:/usr/bin:/bin"}, capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("belongs to alice", r.stderr)



class NamespaceMitigationTests(unittest.TestCase):
    def exercise(self, *, managed=True, leader="4242", host_namespace=False,
                 fail_mode="", leader_changed=False, namespace_changed=False):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            log = directory / "calls"
            # The wrapper has no file writes or real namespace operations in this harness.
            # Only its root check is bypassed; EVERY external command is a PATH fake.
            source = (HOST / "nextjs-ct-mitigation").read_text()
            gate = '[ "$EUID" = 0 ] || exit 1'
            self.assertEqual(source.count(gate), 1)
            source = source.replace(gate, "true # unprivileged offline fixture")
            fake(directory, "jq", "exit " + ("0" if managed else "1") + "\n")
            fake(directory, "machinectl", f'''n=$(cat "{directory}/machine-count" 2>/dev/null || echo 0)
echo $((n+1)) > "{directory}/machine-count"
if [ "$n" -gt 0 ] && [ '{int(leader_changed)}' = 1 ]; then echo 4243; else echo '{leader}'; fi
''')
            fake(directory, "readlink", f'''[ "$1" != /proc/1/ns/net ] || {{ echo 'net:[1]'; exit; }}
n=$(cat "{directory}/net-count" 2>/dev/null || echo 0)
echo $((n+1)) > "{directory}/net-count"
if [ '{int(host_namespace)}' = 1 ]; then echo 'net:[1]';
elif [ "$n" -gt 0 ] && [ '{int(namespace_changed)}' = 1 ]; then echo 'net:[3]'; else echo 'net:[2]'; fi
''')
            fake(directory, "nsenter", f'''echo "$*" >> "{log}"
[ "${{@: -1}}" != '{fail_mode}' ] || exit 7
echo '{{"status":"PASS"}}'
''')
            result = subprocess.run(["bash", "-c", source, "guard", "alice"],
                                    env={"PATH": f"{directory}:/usr/bin:/bin"},
                                    capture_output=True, text=True, timeout=10)
            return result, log.read_text().splitlines() if log.exists() else []

    def test_load_and_check_use_only_the_network_namespace_and_trusted_host_helper(self):
        result, calls = self.exercise()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [
            "-t 4242 -n -- /usr/local/sbin/cve-2026-98432-mitigation --load",
            "-t 4242 -n -- /usr/local/sbin/cve-2026-98432-mitigation --check",
        ])

    def test_unmanaged_or_invalid_or_host_namespace_is_never_entered(self):
        for options in ({"managed": False}, {"leader": "0"}, {"host_namespace": True}):
            with self.subTest(options=options):
                result, calls = self.exercise(**options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])

    def test_failed_load_or_check_propagates_to_nspawn(self):
        for mode, count in (("--load", 1), ("--check", 2)):
            with self.subTest(mode=mode):
                result, calls = self.exercise(fail_mode=mode)
                self.assertEqual(result.returncode, 7)
                self.assertEqual(len(calls), count)

    def test_changed_leader_or_namespace_never_claims_success(self):
        for options in ({"leader_changed": True}, {"namespace_changed": True}):
            with self.subTest(options=options):
                result, calls = self.exercise(**options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(calls), 2)

    def test_boot_protects_external_traffic_first_and_converges_each_private_namespace(self):
        machine = (HOST / "nextjs-ct-machine").read_text()
        dropin = machine.split('50-cve-2026-98432.conf" <<\'EOF\'\n', 1)[1].split("\nEOF", 1)[0]
        self.assertIn("Requires=cve-2026-98432-mitigation.service", dropin)
        self.assertIn("After=cve-2026-98432-mitigation.service", dropin)
        self.assertIn("ExecStartPost=/usr/local/sbin/nextjs-ct-mitigation %i", dropin)
        self.assertLess(SCRIPT.index("nftables earlyoom"), SCRIPT.index("${local.linux_ip_options_setup}"))
        self.assertLess(SCRIPT.index("${local.linux_ip_options_setup}"), SCRIPT.index("/usr/local/sbin/nextjs-ct-machine ${u}"))
        provision = (CT / "provision").read_text()
        self.assertLess(provision.index("-net.mptcp.enabled = 0"), provision.index('if [ -n "$BASE" ]; then'))
        self.assertIn("-net.ipv4.tcp_migrate_req = 0", provision)
        self.assertIn("<<'SYSCTL' || exit 1", provision)


class ClawMasterAgentTests(unittest.TestCase):
    """Every Claude Code in a container reaches the pool, the desktop app's SSH sessions too (they start their own Claude Code
    with the person's own login, which spent that person's own subscription): claw-master-agent-setup runs the agent for an
    enrolled account and puts its three entries in a managed settings drop-in. Runs for real against a fake systemctl and a
    fake claw-master; `ss` is real, so "ready" is checked against an actual listening socket and its owner."""

    SETUP = CT / "claw-master-agent-setup"
    UNITS = CT / "units"
    TOKEN = "TESTTOKEN"
    USER = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
    GROUP = subprocess.run(["id", "-gn"], capture_output=True, text=True, check=True).stdout.strip()

    def world(self, enrolled=True, listening=True, owner_is_unit=True, env_output=None):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(d)])
        home, bin_, state = d / "home", d / "bin", d / "state"
        for x in (bin_, state, home / ".config/claude-master"):
            x.mkdir(parents=True)
        if enrolled:
            (home / ".config/claude-master/client.pem").write_text("cert")
        fake(bin_, "systemctl", f"""echo "$*" >> "{d}/systemctl.log"
S="{state}"
case "$1" in
  is-active) [ -e "$S/active" ] ;;
  show) case "$3" in ActiveEnterTimestamp) cat "$S/started_at" 2>/dev/null || echo ;; MainPID) cat "$S/mainpid" 2>/dev/null || echo 0 ;; esac ;;
  start|restart) touch "$S/active"; date '+%a %Y-%m-%d %H:%M:%S %Z' > "$S/started_at" ;;
  disable) rm -f "$S/active" ;;
esac
""")
        out = env_output if env_output is not None else (
            'echo "HTTPS_PROXY=http://claw-master:%s@$4"\necho "NODE_EXTRA_CA_CERTS=$8/ca.pem"\n'
            'echo "NO_PROXY=localhost,127.0.0.1,::1"\n' % self.TOKEN)
        cm = fake(bin_, "claw-master", 'echo "$*" >> "%s"\n[ "$1 $2" = "agent env" ] || exit 9\n%s' % (d / "cm.log", out))
        (d / "config.json").write_text(json.dumps({"claw_master": {"server": "192.0.2.10:8443"}}))
        if listening:
            srv = socket.socket()
            srv.bind(("127.0.0.1", 0))
            srv.listen(16)
            self.addCleanup(srv.close)
            port = srv.getsockname()[1]
        else:
            with socket.socket() as sock:   # a port nothing listens on
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        # The unit's main process: this test process owns the listening socket, so its pid is the right answer.
        (state / "mainpid").write_text(str(os.getpid() if owner_is_unit else 1))
        env = {"PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % bin_, "CM_AGENT_HOME": str(home),
               "CM_AGENT_CONFIG": str(d / "config.json"), "CM_AGENT_BIN": str(cm),
               "CM_AGENT_ENVFILE": str(d / "etc/claw-master-agent.env"),
               "CM_AGENT_DROPIN": str(d / "etc/claude-code/managed-settings.d/50-claw-master-agent.json"),
               "CM_AGENT_LISTEN": "127.0.0.1:%d" % port, "CM_AGENT_TRIES": "4", "CM_AGENT_LOCK": str(d / "setup.lock"),
               "CM_AGENT_LOADED": str(d / "loaded.sha256")}
        return types.SimpleNamespace(d=d, home=home, env=env, port=port, state=state, pem=home / ".config/claude-master/client.pem",
                        dropin=Path(env["CM_AGENT_DROPIN"]), log=d / "systemctl.log")

    def run_setup(self, w, *extra):
        return subprocess.run(["bash", str(self.SETUP), self.USER, *extra], env=w.env, capture_output=True, text=True, timeout=60)

    def ours(self, w):
        return {"env": {"HTTPS_PROXY": "http://claw-master:%s@127.0.0.1:%d" % (self.TOKEN, w.port),
                        "NODE_EXTRA_CA_CERTS": "%s/.config/claude-master/ca.pem" % w.home,
                        "NO_PROXY": "localhost,127.0.0.1,::1"}}

    def calls(self, w, verb=None):
        lines = w.log.read_text().splitlines() if w.log.exists() else []
        return [l for l in lines if verb is None or l.split()[0] == verb]

    def test_an_enrolled_account_gets_the_agent_and_a_managed_drop_in(self):
        w = self.world()
        settings = w.home / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text('{"theme": "dark"}')
        r = self.run_setup(w)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(w.dropin.read_text()), self.ours(w))
        st = w.dropin.stat()
        self.assertEqual(oct(st.st_mode & 0o777), "0o640", "the proxy URL carries the agent's token")
        self.assertEqual(subprocess.run(["stat", "-c", "%G", str(w.dropin)], capture_output=True, text=True).stdout.strip(), self.GROUP)
        unit = "claw-master-agent@%s.service" % self.USER
        self.assertEqual(self.calls(w, "enable") + self.calls(w, "start"), ["enable " + unit, "start " + unit])
        self.assertEqual((w.d / "etc/claw-master-agent.env").read_text(),
                         "CLAW_MASTER_SERVER=192.0.2.10:8443\nCLAW_MASTER_AGENT_LISTEN=127.0.0.1:%d\n" % w.port)
        self.assertIn("agent env --listen 127.0.0.1:%d --server 192.0.2.10:8443 --dir %s/.config/claude-master" % (w.port, w.home),
                      (w.d / "cm.log").read_text())
        self.assertEqual(settings.read_text(), '{"theme": "dark"}', "the person's own settings are never touched")
        self.assertEqual(list(w.dropin.parent.glob(".*")), [], "no temporary file is left behind")

    def test_a_second_run_changes_nothing_and_restarts_nothing(self):
        w = self.world()
        self.assertEqual(self.run_setup(w).returncode, 0)
        before = w.dropin.stat()
        r = self.run_setup(w)
        self.assertEqual(r.returncode, 0, r.stderr)
        after = w.dropin.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns),
                         "Claude Code reloads a changed settings file: a run that changes nothing must not touch it")
        self.assertEqual(self.calls(w, "restart"), [])
        self.assertEqual(len(self.calls(w, "start")), 1)

    def test_a_different_certificate_restarts_the_agent_and_so_does_a_new_build(self):
        w = self.world()
        stamp = (time.time() - 3600, time.time() - 3600)
        os.utime(w.pem, stamp)
        self.assertEqual(self.run_setup(w).returncode, 0)
        # Renewed with an OLDER timestamp than the running agent (staged before it started, swapped in after): content counts.
        w.pem.write_text("renewed cert")
        os.utime(w.pem, stamp)
        self.assertEqual(self.run_setup(w).returncode, 0)
        self.assertEqual(len(self.calls(w, "restart")), 1)
        self.assertEqual(self.run_setup(w).returncode, 0)
        self.assertEqual(len(self.calls(w, "restart")), 1, "once restarted, the same certificate restarts nothing")
        self.assertEqual(self.run_setup(w, "--restart").returncode, 0)
        self.assertEqual(len(self.calls(w, "restart")), 2)

    def test_a_lowercase_proxy_in_the_persons_settings_is_reported(self):
        for key in ("https_proxy", "no_proxy", "ALL_PROXY"):
            w = self.world()
            settings = w.home / ".claude/settings.json"
            settings.parent.mkdir()
            settings.write_text(json.dumps({"env": {key: "http://proxy.example.com:3128"}}))
            r = self.run_setup(w)
            self.assertNotEqual(r.returncode, 0, key)
            self.assertIn("sets %s, which Claude would use instead of the agent" % key, r.stderr)
            self.assertEqual(json.loads(w.dropin.read_text()), self.ours(w), "the drop-in is still in place")
            self.assertEqual(json.loads(settings.read_text()), {"env": {key: "http://proxy.example.com:3128"}}, "never edited")

    def test_runs_started_together_take_turns(self):
        """Provision, the path unit and the timer can start a run at the same moment (enabling the timer starts one)."""
        w = self.world()
        procs = [subprocess.Popen(["bash", str(self.SETUP), self.USER], env=w.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) for _ in range(4)]
        results = [(p.wait(timeout=60), p.stderr.read()) for p in procs]
        for p in procs:
            p.stdout.close(); p.stderr.close()
        self.assertEqual([rc for rc, _ in results], [0, 0, 0, 0], results)
        self.assertEqual(json.loads(w.dropin.read_text()), self.ours(w))

    def test_a_certificate_missing_for_a_moment_is_not_unenrollment(self):
        """A renewal swaps the directory with two renames; a run that lands between them must wait, not tear down."""
        w = self.world(enrolled=False)
        threading.Timer(0.6, lambda: w.pem.write_text("cert")).start()
        r = self.run_setup(w)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(w, "disable"), [])
        self.assertEqual(json.loads(w.dropin.read_text()), self.ours(w))

    def test_an_account_that_is_not_enrolled_has_no_agent_and_no_drop_in(self):
        w = self.world()
        self.assertEqual(self.run_setup(w).returncode, 0)
        w.pem.unlink()
        r = self.run_setup(w)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(w.dropin.exists())
        self.assertEqual(self.calls(w, "disable"), ["disable --now claw-master-agent@%s.service" % self.USER])

    def test_an_enrolled_account_with_a_fault_keeps_its_drop_in(self):
        """Every fault fails and leaves the drop-in in place: Claude then fails instead of using the person's own login."""
        w = self.world()
        self.assertEqual(self.run_setup(w).returncode, 0)
        want = w.dropin.read_text()
        cm = Path(w.env["CM_AGENT_BIN"])
        cm.rename(cm.with_name("gone"))
        r = self.run_setup(w)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is missing", r.stderr)
        self.assertEqual((w.dropin.read_text(), self.calls(w, "disable")), (want, []))
        cm.with_name("gone").rename(cm)
        cm.write_text('#!/bin/bash\necho "HTTPS_PROXY=http://elsewhere:1"\n')
        r = self.run_setup(w)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unexpected claw-master agent env output", r.stderr)
        self.assertEqual(w.dropin.read_text(), want)

    def test_first_install_faults_fence_direct_routing(self):
        """A fresh enrolled account must not spend its own login while the client or unit cannot start."""
        for failure in ("missing_binary", "bad_env", "enable_failure", "start_failure"):
            with self.subTest(failure=failure):
                w = self.world(env_output='echo "HTTPS_PROXY=http://elsewhere:1"\n' if failure == "bad_env" else None)
                if failure == "missing_binary":
                    Path(w.env["CM_AGENT_BIN"]).unlink()
                if failure in ("enable_failure", "start_failure"):
                    ctl = w.d / "bin/systemctl"
                    ctl.write_text(ctl.read_text().replace('case "$1" in',
                                   'case "$1" in\n  %s) exit 1 ;;' % failure.removesuffix("_failure")))
                r = self.run_setup(w)
                self.assertNotEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(w.dropin.read_text()), {"env": {
                    "HTTPS_PROXY": "http://127.0.0.1:1",
                    "NODE_EXTRA_CA_CERTS": str(w.home / ".config/claude-master/ca.pem"),
                    "NO_PROXY": "localhost,127.0.0.1,::1"}})
                self.assertEqual(w.dropin.stat().st_mode & 0o777, 0o640)
                self.assertEqual(list(w.dropin.parent.glob(".*")), [], "no temporary file is left behind")

    def test_ready_means_the_units_own_process_listens(self):
        for why, kw in (("nothing listens", {"listening": False}), ("another process listens", {"owner_is_unit": False})):
            w = self.world(**kw)
            r = self.run_setup(w)
            self.assertNotEqual(r.returncode, 0, why)
            self.assertIn("is not the listener", r.stderr, why)
            self.assertEqual(json.loads(w.dropin.read_text()), self.ours(w), why + ": the drop-in still keeps Claude off the person's login")

    def test_an_unready_start_clears_the_loaded_mark_and_retries_with_a_restart(self):
        w = self.world(listening=False)
        loaded = Path(w.env["CM_AGENT_LOADED"])
        loaded.write_text("a previous certificate\n")
        r = self.run_setup(w)
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertFalse(loaded.exists(), "an active but unready unit must not keep a loaded-certificate mark")
        srv = socket.socket()
        self.addCleanup(srv.close)
        srv.bind(("127.0.0.1", w.port))
        srv.listen(16)
        r = self.run_setup(w)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.calls(w, "restart")), 1, "the active unready start must be retried")
        self.assertTrue(loaded.is_file())
        self.assertEqual(self.run_setup(w).returncode, 0)
        self.assertEqual(len(self.calls(w, "restart")), 1, "a ready certificate needs no further restart")

    def test_the_units_run_the_agent_and_set_it_up_again(self):
        agent = (self.UNITS / "claw-master-agent@.service").read_text()
        for line in ("User=%i", "EnvironmentFile=/etc/nextjs-ct/claw-master-agent.env", "Restart=always",
                     "ExecStart=/usr/local/bin/claw-master agent --listen ${CLAW_MASTER_AGENT_LISTEN} "
                     "--server ${CLAW_MASTER_SERVER} --dir /home/%i/.config/claude-master"):
            self.assertIn(line + "\n", agent)
        path = (self.UNITS / "claw-master-agent@.path").read_text()
        self.assertIn("PathChanged=/home/%i/.config/claude-master/client.pem\n", path)
        self.assertIn("Unit=claw-master-agent-setup@%i.service\n", path)
        timer = (self.UNITS / "claw-master-agent@.timer").read_text()
        self.assertIn("OnUnitActiveSec=1h\n", timer)
        self.assertIn("Unit=claw-master-agent-setup@%i.service\n", timer)
        oneshot = (self.UNITS / "claw-master-agent-setup@.service").read_text()
        self.assertIn("ExecStart=/usr/local/bin/claw-master-agent-setup %i\n", oneshot)
        setup = self.SETUP.read_text()
        for default in ("ENVFILE=${CM_AGENT_ENVFILE:-/etc/nextjs-ct/claw-master-agent.env}",
                        "DROPIN=${CM_AGENT_DROPIN:-/etc/claude-code/managed-settings.d/50-claw-master-agent.json}",
                        "LISTEN=${CM_AGENT_LISTEN:-127.0.0.1:8445}"):
            self.assertIn(default, setup)

    def test_provision_sets_up_the_agent_for_its_account_and_restarts_it_for_a_new_build(self):
        prov = (CT / "provision").read_text()
        self.assertIn('for t in "claw-master-agent@$U.path" "claw-master-agent@$U.timer"; do', prov)
        self.assertIn('/usr/local/bin/claw-master-agent-setup "$U" ${CM_UPDATED:+--restart} || warn', prov)
        self.assertLess(prov.index('CM_UPDATED=""'), prov.index("&& CM_UPDATED=1"))
        self.assertLess(prov.index("&& CM_UPDATED=1"), prov.index('claw-master-agent-setup "$U"'))
        self.assertLess(prov.index('U=$(cat "$ME/user")'), prov.index('claw-master-agent-setup "$U"'))


class AgentUpdateTests(unittest.TestCase):
    """The nightly agent-update brings every account to the latest Claude Code. Claude's own updater never runs in pool
    sessions (`claw-master connect` sets DISABLE_AUTOUPDATER=1), so on 2026-10-26 the job logged "2.1.294 -> 2.1.294" in every
    container: it only ever installed a missing copy. Runs the real script against a fake sudo, claude, curl and systemctl."""

    def run_update(self, claude="2.1.294", update_ok=True):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(d)])
        home, bin_ = d / "home", d / "bin"
        (home / ".local/bin").mkdir(parents=True)
        bin_.mkdir()
        user = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
        (d / "users").write_text(user + "\n")
        # sudo -u USER -H CMD...: the test already is USER, with HOME set to the fake home.
        fake(bin_, "sudo", 'while [ "${1#-}" != "$1" ]; do case "$1" in -u) shift 2 ;; *) shift ;; esac; done\nexec "$@"\n')
        fake(bin_, "systemctl", "exit 1\n")
        fake(bin_, "npm", "exit 0\n")
        fake(bin_, "curl", "echo 'echo installer-ran >> %s/log'\n" % d)
        if claude:
            (d / "version").write_text(claude)
            fake(home / ".local/bin", "claude", f"""case "$1" in
  --version) echo "$(cat {d}/version) (Claude Code)" ;;
  update) echo "update DISABLE_AUTOUPDATER=${{DISABLE_AUTOUPDATER:-unset}}" >> {d}/log; {'echo 2.1.311 > ' + str(d) + '/version' if update_ok else 'exit 1'} ;;
esac
""")
        env = {"PATH": "%s:/usr/bin:/bin" % bin_, "HOME": str(home), "AGENT_UPDATE_USERS": str(d / "users"), "AGENT_UPDATE_HOMES": str(d / "homes"), "AGENT_UPDATE_REFRESH": str(fake(bin_, "kid-agents-refresh", 'echo "refresh $1" >> %s/log\n' % d)),
               "DISABLE_AUTOUPDATER": "1"}
        r = subprocess.run(["bash", str(CT / "agent-update")], env=env, capture_output=True, text=True, timeout=60)
        log = (d / "log").read_text() if (d / "log").exists() else ""
        return r, user, log

    def test_every_account_is_updated_to_the_latest_claude_code(self):
        r, user, log = self.run_update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude[%s]: 2.1.294 (Claude Code) -> 2.1.311 (Claude Code)" % user, r.stdout)
        self.assertEqual(log, "update DISABLE_AUTOUPDATER=unset\nrefresh %s\n" % user, "the update must not inherit a disabled updater")

    def test_a_failed_update_is_reported(self):
        r, user, _ = self.run_update(update_ok=False)
        self.assertIn("WARNING: claude update failed for %s" % user, r.stdout)
        self.assertIn("claude[%s]: 2.1.294 (Claude Code) -> 2.1.294 (Claude Code)" % user, r.stdout)

    def test_an_account_without_claude_gets_the_installer(self):
        r, user, log = self.run_update(claude=None)
        self.assertIn("installer-ran", log)
        self.assertIn("claude[%s]: none -> none" % user, r.stdout)

class NoContainerRestartTests(unittest.TestCase):
    """A re-run of setup (any change to the published script) must not restart the containers. Every
    systemd-nspawn@<user> unit Requires= the firewall and its home mount, and restarting a required unit restarts the
    containers that require it: on 2026-10-20 two routine applies ended every session (13:54, 14:04)."""

    MACHINE = (ROOT / "scripts/nextjs-ct/host/nextjs-ct-machine").read_text()

    def required_units(self):
        req = re.search(r"^Requires=(.*)$", self.MACHINE, re.M).group(1).split()
        self.assertIn("nextjs-ct-firewall.service", req)
        return req

    def test_setup_never_restarts_a_unit_the_containers_require(self):
        hosts = [TF] + [f.read_text() for f in (ROOT / "scripts/nextjs-ct/host").iterdir() if f.is_file()]
        for unit in self.required_units():
            name = unit.replace("$HOME_UNIT", "").strip()
            if not name:
                # the home mount unit: only ever enabled/started, never restarted
                for text in hosts:
                    self.assertNotRegex(text, r"systemctl (restart|try-restart|reload-or-restart)[^\n]*\$HOME_UNIT")
                continue
            for text in hosts:
                self.assertNotRegex(text, r"systemctl (restart|try-restart|reload-or-restart)[^\n]*" + re.escape(name))
                # stopping it happens only in the fail-closed branch of a rejected reload, in setup itself
                self.assertLessEqual(len(re.findall(r"systemctl stop[^\n]*" + re.escape(name), text)), 1 if text is TF else 0)

    def test_firewall_rules_are_reloaded_by_running_the_script(self):
        self.assertIn("if ! { systemctl start nextjs-ct-firewall.service && /usr/local/sbin/nextjs-ct-firewall; }; then", TF)

    def test_a_failed_reload_stops_the_firewall_so_the_containers_fail_closed(self):
        block = TF.split("if ! { systemctl start nextjs-ct-firewall.service && /usr/local/sbin/nextjs-ct-firewall; }; then", 1)[1].split("\nfi", 1)[0]
        self.assertIn("systemctl stop nextjs-ct-firewall.service", block)
        self.assertIn("exit 1", block)

class MemoryLimitRemovalTests(unittest.TestCase):
    """Run the real reset commands against systemctl so legacy live/persistent caps cannot survive."""

    def command(self):
        return SCRIPT.split("# ---- shared container memory\n", 1)[1].split("\n# ----", 1)[0]

    def run_command(self, failure=0, command=None, remove_failure=0):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            filesystem = root / "fs"
            command = self.command() if command is None else command
            unit = "systemd-nspawn@alice.service" if "systemd-nspawn@" in command else "machine.slice"
            controls = [filesystem / "run/systemd/system.control", filesystem / "etc/systemd/system.control"]
            properties = ("MemoryHigh", "MemoryMax", "MemorySwapMax")
            for control in controls:
                directory = control / (unit + ".d")
                directory.mkdir(parents=True)
                for name, value in zip(properties, ("80%", "75%" if unit.startswith("systemd-nspawn") else "85%", "50%")):
                    (directory / ("50-" + name + ".conf")).write_text(name + "=infinity\n")
                    (directory / ("50-" + name + "Scale.conf")).write_text(name + "=" + value + "\n")
                (directory / "40-CPUWeight.conf").write_text("CPUWeight=100\n")
                unrelated = control / "unrelated.service.d"
                unrelated.mkdir()
                (unrelated / "50-MemoryMaxScale.conf").write_text("MemoryMax=50%\n")
            helper = root / "fake-control.py"
            helper.write_text("""import json,os,sys
from pathlib import Path
root=Path(os.environ["MEMORY_FS"])
unit=os.environ["MEMORY_UNIT"]
operation=sys.argv[1]
with open(os.environ["MEMORY_CALLS"],"a") as f:f.write(" ".join(sys.argv[1:])+"\\n")
if operation=="rm":
    if int(os.environ["MEMORY_REMOVE_FAILURE"]):sys.exit(int(os.environ["MEMORY_REMOVE_FAILURE"]))
    for value in sys.argv[2:]:
        if value=="--":continue
        p=Path(value)
        assert p.parent.resolve().is_relative_to(root.resolve()), "refusing to touch real filesystem"
        p.unlink()
elif operation=="set-property":
    if int(os.environ["MEMORY_FAILURE"]):sys.exit(int(os.environ["MEMORY_FAILURE"]))
    assert sys.argv[2]==unit
    directory=root/"etc/systemd/system.control"/(unit+".d")
    for value in sys.argv[3:]:
        key=value.split("=",1)[0]
        (directory/("50-"+key+".conf")).write_text(value+"\\n")
elif operation=="daemon-reload":
    files={}
    for prefix in ("run","etc"):
        directory=root/prefix/"systemd/system.control"/(unit+".d")
        files.update({p.name:p for p in directory.glob("*.conf")})
    effective={}
    for name in sorted(files):
        for line in files[name].read_text().splitlines():
            if "=" in line:
                key,value=line.split("=",1)
                if key.startswith("Memory"):effective[key]=value
    with open(os.environ["MEMORY_RELOADS"],"a") as f:f.write(json.dumps(effective)+"\\n")
else:raise AssertionError(operation)
""")
            fake(root, "systemctl", 'exec /usr/bin/python3 "$MEMORY_FAKE" "$@"\n')
            fake(root, "rm", 'exec /usr/bin/python3 "$MEMORY_FAKE" rm "$@"\n')
            env = dict(os.environ, PATH=str(root) + ":" + os.environ["PATH"], U="alice",
                       MEMORY_FS=str(filesystem), MEMORY_FAKE=str(helper), MEMORY_UNIT=unit,
                       MEMORY_CALLS=str(root / "calls"), MEMORY_RELOADS=str(root / "reloads"),
                       MEMORY_FAILURE=str(failure), MEMORY_REMOVE_FAILURE=str(remove_failure))
            command = command.replace("/etc/systemd/system.control", str(controls[1])).replace(
                "/run/systemd/system.control", str(controls[0]))
            shell_options = re.search(r"^set -[^\n]+$", SCRIPT, re.M).group()
            result = subprocess.run(["bash"], input=shell_options + '\nsystemctl daemon-reload\n' + command
                                    + '\nsystemctl daemon-reload\nsystemctl daemon-reload\necho completed\n',
                                    text=True, capture_output=True, env=env)
            reloads = [json.loads(line) for line in (root / "reloads").read_text().splitlines()]
            self.assertNotEqual(reloads[0]["MemoryHigh"], "infinity", "fixture reproduces Scale precedence")
            if result.returncode == 0:
                for values in reloads[-2:]:
                    self.assertEqual(values, {name: "infinity" for name in properties})
                for control in controls:
                    self.assertFalse(list((control / (unit + ".d")).glob("*Scale.conf")))
                    self.assertTrue((control / (unit + ".d") / "40-CPUWeight.conf").exists())
                    self.assertTrue((control / "unrelated.service.d/50-MemoryMaxScale.conf").exists())
            calls = (root / "calls").read_text().splitlines()
            return result, [line for line in calls if line.startswith("set-property ")]

    def assert_unlimited_properties(self, call, unit):
        args = call.split()
        self.assertEqual(args[:2], ["set-property", unit])
        self.assertEqual(dict(arg.split("=", 1) for arg in args[2:]), {
            "MemoryHigh": "infinity", "MemoryMax": "infinity", "MemorySwapMax": "infinity",
        })

    def test_shared_parent_resets_live_and_persistent_limits(self):
        result, calls = self.run_command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "completed")
        self.assertEqual(len(calls), 1)
        self.assert_unlimited_properties(calls[0], "machine.slice")
        self.assertLess(SCRIPT.index(self.command()), SCRIPT.index('/usr/local/sbin/nextjs-ct-machine ${u}'))

    def container_command(self):
        machine = (HOST / "nextjs-ct-machine").read_text()
        command = machine.split("# ---- clear legacy memory scales\n", 1)[1].split("\nnetworkctl reload", 1)[0]
        self.assertNotRegex(machine, r'systemctl (restart|try-restart)[^\n]*systemd-nspawn')
        dropin = machine.split('cat > "/etc/systemd/system/systemd-nspawn@$U.service.d/nextjs-ct.conf" <<EOF\n', 1)[1].split("\nEOF", 1)[0]
        for prop in ("MemoryHigh", "MemoryMax", "MemorySwapMax"):
            self.assertIn(prop + "=infinity", dropin)
        self.assertNotIn("75%", dropin)
        return command

    def test_each_container_clears_legacy_control_overrides_without_restart(self):
        result, calls = self.run_command(command=self.container_command())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "completed")
        self.assertEqual(len(calls), 1)
        self.assert_unlimited_properties(calls[0], "systemd-nspawn@alice.service")

    def test_failed_reset_stops_setup_instead_of_recording_success(self):
        for command in (self.command(), self.container_command()):
            with self.subTest(command=command.splitlines()[0]):
                result, calls = self.run_command(failure=17, command=command)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("completed", result.stdout)

    def test_failed_legacy_file_removal_stops_before_reset(self):
        for command in (self.command(), self.container_command()):
            with self.subTest(command=command.splitlines()[0]):
                result, calls = self.run_command(remove_failure=17, command=command)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
                self.assertNotIn("completed", result.stdout)



class ClaudeRemoteControlWatchdogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        account = pwd.getpwuid(os.getuid()).pw_name
        self.log = self.root / "keys"
        self.log.touch()
        recheck = self.root / "recheck"
        user_file = self.root / "user"
        user_file.write_text(account + "\n")
        ensure = self.bin / "claude-rc-ensure"
        ensure.write_text((CT / ensure.name).read_text().replace('H="/home/$WHO"', f'H="{self.home}"')
                          .replace("STATEDIR=/var/lib/claude-rc-ensure", f'STATEDIR="{self.root / "state"}"'))
        ensure.chmod(0o755)
        self.watchdog = self.root / "watchdog"
        self.watchdog.write_text((CT / "claude-rc-watchdog").read_text()
                                 .replace("/etc/nextjs-ct/user", str(user_file))
                                 .replace("/usr/local/bin/claude-rc-ensure", str(ensure)))
        fake(self.bin, "sudo", '[[ "$1 $2 $3" == "-u $RC_ACCOUNT -H" ]] || exit 1\nshift 3\nexec "$@"\n')
        fake(self.bin, "sleep", "exit 0\n")
        fake(self.bin, "tmux", r"""
count=$(( $(wc -l < "$RC_LOG") - RC_KEYS_BEFORE ))
case "$1" in
  list-windows)
    [[ "$*" == *'#{pane_id} #{pane_pid} #{@tclaude_path}'* ]] || exit 1
    printf '%%72 %s %s\n' "$RC_PANE_PID" "$RC_MARKER"
    ;;
  display-message)
    [[ "$4" == %72 ]] || exit 1
    if [[ "$5" == '#{pane_pid}' ]]; then
      touch "$RC_RECHECK"
      if [[ "$RC_SCREEN" == ended || ( "$RC_SCREEN" == after_moved && "$count" -ge 4 ) ]]; then
        echo 1
      else
        echo "$RC_PANE_PID"
      fi
    else
      echo /example/repo
    fi
    ;;
  capture-pane)
    [[ "${*: -1}" == %72 ]] || exit 1
    case "$count" in
      0)
        if [[ "$RC_SCREEN" != healthy || "$*" == *" -S "* ]]; then
          echo "Couldn't reconnect to your Remote Control session"
        fi
        case "$RC_SCREEN" in
          overloaded) echo "Session creation failed" ;;
          late_overload) [[ -e "$RC_RECHECK" ]] && echo "Session creation failed" ;;
          busy) echo "Esc to interrupt" ;;
        esac
        echo '────────────────'
        if [[ "$RC_SCREEN" == draft ]]; then
          echo '❯ do not submit me'
        else
          echo '❯'
        fi
        [[ "$RC_SCREEN" == multiline ]] && echo '  continuation of draft'
        [[ "$RC_SCREEN" != ambiguous ]] && echo '────────────────'
        case "$RC_SCREEN" in
          healthy|recovered) echo '  ? for shortcuts · /rc' ;;
          connected) echo "Remote Control is connected" ;;
        esac
        ;;
      1)
        [[ "$RC_SCREEN" == old_disconnect ]] && echo "Remote Control disconnected."
        echo "Disconnect this session"
        ;;
      4)
        [[ "$RC_SCREEN" != no_disconnect ]] && echo "Remote Control disconnected."
        case "$RC_SCREEN" in
          after_busy) echo "Esc to interrupt" ;;
          after_upstream) echo "Session creation failed" ;;
          after_api_error) echo "API Error: 503" ;;
        esac
        echo '────────────────'
        if [[ "$RC_SCREEN" == after_draft ]]; then echo '❯ do not submit me'; else echo '❯'; fi
        echo '────────────────'
        [[ "$RC_SCREEN" == after_recovery ]] && echo '  ? for shortcuts · /rc'
        ;;
      *) echo "Enable Remote Control" ;;
    esac
    ;;
  send-keys) printf '%s\n' "$*" >> "$RC_LOG" ;;
esac
""")
        self.env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}', RC_ACCOUNT=account, RC_LOG=str(self.log),
                        RC_RECHECK=str(recheck))

    def process_tree(self, name, native):
        parent = self.home / ".local/share/claude/versions" if native else self.root / "unrelated"
        parent.mkdir(parents=True, exist_ok=True)
        exe = parent / name
        shutil.copy2("/bin/bash", exe)
        # Have the renamed native executable report its own PID after exec,
        # then block in its own read builtin. A parent's $! is visible before
        # /proc/<pid>/exe can reliably describe the child that started.
        tree = subprocess.Popen(
            ["/bin/bash", "-c", r'''
exec 3<&0
"$1" --noprofile --norc -c 'printf "%s\n" "$$"; read -r _' <&3 &
child=$!
trap 'kill "$child" 2>/dev/null; wait "$child"; exit 0' TERM
wait "$child"
''', "pane", str(exe)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def cleanup():
            if tree.poll() is None:
                tree.terminate()
            tree.communicate(timeout=3)

        self.addCleanup(cleanup)
        self.assertTrue(select.select([tree.stdout], [], [], 3)[0], "versioned fixture did not start")
        ready = tree.stdout.readline().strip()
        if not ready:
            self.fail(f"versioned fixture exited before its ready signal: {tree.communicate(timeout=3)[1]}")
        self.assertEqual(os.readlink(f"/proc/{int(ready)}/exe"), str(exe))
        return tree.pid

    def check_watchdog(self, pane, screen, marker="/example/repo"):
        Path(self.env["RC_RECHECK"]).unlink(missing_ok=True)
        env = dict(self.env, RC_PANE_PID=str(pane), RC_SCREEN=screen, RC_MARKER=marker,
                   RC_KEYS_BEFORE=str(len(self.log.read_text().splitlines())))
        return subprocess.run(["bash", str(self.watchdog)], env=env, check=True, text=True,
                              capture_output=True, timeout=10).stdout

    def test_native_claude_repairs_only_the_verified_pane(self):
        pane = self.process_tree("2.1.325", native=True)
        self.assertIn("re-enabled", self.check_watchdog(pane, "stale"))
        self.assertEqual(self.log.read_text().splitlines(), [
            "send-keys -t %72 /remote-control Enter",
            "send-keys -t %72 Up",
            "send-keys -t %72 Up",
            "send-keys -t %72 Enter",
            "send-keys -t %72 /remote-control Enter",
            "send-keys -t %72 1",
            "send-keys -t %72 Enter",
        ])
        self.assertIn("backing off", self.check_watchdog(pane, "stale"))
        self.assertEqual(len(self.log.read_text().splitlines()), 7)

    def test_healthy_native_claude_ignores_stale_error_in_scrollback(self):
        pane = self.process_tree("2.1.325", native=True)
        self.assertIn("nothing to repair", self.check_watchdog(pane, "healthy"))
        self.assertFalse(self.log.read_text())

    def test_managed_pane_needs_its_own_claude_and_an_explicit_failure(self):
        pane = self.process_tree("2.1.325", native=True)
        self.check_watchdog(1, "stale")
        self.check_watchdog(pane, "stale", marker="")
        self.assertIn("upstream 503", self.check_watchdog(pane, "overloaded"))
        self.assertFalse(self.log.read_text())

    def test_visible_error_does_not_interrupt_a_draft_busy_or_recovered_session(self):
        pane = self.process_tree("2.1.325", native=True)
        for screen in ("draft", "multiline", "busy", "recovered", "connected", "ambiguous", "ended", "late_overload"):
            with self.subTest(screen=screen):
                self.assertIn("has no idle stale prompt", self.check_watchdog(pane, screen))
                self.assertFalse(self.log.read_text())

    def test_second_command_requires_a_new_disconnect_and_same_idle_pane(self):
        pane = self.process_tree("2.1.325", native=True)
        for screen in ("after_draft", "after_busy", "after_recovery", "after_upstream",
                       "after_api_error", "after_moved", "no_disconnect", "old_disconnect"):
            with self.subTest(screen=screen):
                for stamp in (self.root / "state").glob("*"):
                    stamp.unlink()
                self.log.write_text("")
                self.assertIn("did not return to the idle disconnected prompt", self.check_watchdog(pane, screen))
                self.assertEqual(self.log.read_text().splitlines(), [
                    "send-keys -t %72 /remote-control Enter",
                    "send-keys -t %72 Up",
                    "send-keys -t %72 Up",
                    "send-keys -t %72 Enter",
                ])

    def test_legacy_claude_process_is_still_recognized(self):
        pane = self.process_tree("claude", native=False)
        self.assertIn("nothing to repair", self.check_watchdog(pane, "healthy"))
        self.assertFalse(self.log.read_text())

    def test_same_version_name_outside_the_install_path_is_not_claude(self):
        pane = self.process_tree("2.1.325", native=False)
        self.check_watchdog(pane, "stale")
        self.assertFalse(self.log.read_text())


class NdevCrashLoopAndDisableTests(unittest.TestCase):
    """Regression tests for ejc3/aws#1798 (ndev@ start limits, broken-dir skip/prune, preserve disabled)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test-ndev-1798.")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ndev_dir = self.root / "ndev"
        (self.ndev_dir / "instances").mkdir(parents=True)
        self.systemd_dir = self.root / "systemd"
        self.systemd_dir.mkdir(parents=True)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.calls = self.root / "systemctl.calls"
        self.calls.write_text("")
        fake = self.bin_dir / "systemctl"
        fake.write_text(f"#!/bin/bash\nprintf '%s\\n' \"$*\" >> {self.calls}\nexit 0\n")
        fake.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin_dir}:{os.environ.get('PATH', '')}",
                        NDEV_DIR=str(self.ndev_dir), SYSTEMD_DIR=str(self.systemd_dir))

    def _write_instance(self, label, project_dir):
        (self.ndev_dir / "instances" / f"{label}.env").write_text(
            f"HOST={label}.cc-games.dev\nPORT=3200\nDIR={project_dir}\nWHO=ejc3\n"
        )
        drop = self.systemd_dir / f"ndev@{label}.service.d"
        drop.mkdir(parents=True, exist_ok=True)
        (drop / "user.conf").write_text("[Service]\nUser=ejc3\n")

    def test_ndev_unit_sets_start_limit_in_unit_section(self):
        unit = (ROOT / "scripts/nextjs-ct/ct/units/ndev@.service").read_text()
        unit_section = unit.split("[Service]")[0]
        self.assertIn("StartLimitIntervalSec=600", unit_section)
        self.assertIn("StartLimitBurst=5", unit_section)

    def test_ndev_run_check_skips_leftover_dir_and_allows_dev_script_or_app_dir(self):
        script = str(ROOT / "scripts/nextjs-ct/ct/ndev-run")
        # Leftover folder: package.json without scripts.dev and no app/pages dir.
        leftover = self.root / "leftover"
        leftover.mkdir()
        (leftover / "package.json").write_text('{"name": "stale"}')
        self._write_instance("ejc3-stale", leftover)
        r = subprocess.run(["bash", script, "--check", "ejc3-stale"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no scripts.dev or Next.js app/pages", r.stderr)

        # Missing package.json even when app/ exists: skipped.
        no_pkg = self.root / "no-pkg"
        (no_pkg / "app").mkdir(parents=True)
        self._write_instance("ejc3-nopkg", no_pkg)
        r = subprocess.run(["bash", script, "--check", "ejc3-nopkg"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)

        # Custom scripts.dev without Next.js app/pages (e.g. Vite preview): allowed.
        vite = self.root / "vite-app"
        vite.mkdir()
        (vite / "package.json").write_text('{"scripts": {"dev": "vite"}}')
        self._write_instance("ejc3-vite", vite)
        r = subprocess.run(["bash", script, "--check", "ejc3-vite"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

        # Next.js app/ with package.json (no scripts.dev): allowed.
        nextjs = self.root / "next-app"
        (nextjs / "src" / "app").mkdir(parents=True)
        (nextjs / "package.json").write_text('{"name": "next-only"}')
        self._write_instance("ejc3-next", nextjs)
        r = subprocess.run(["bash", script, "--check", "ejc3-next"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_ndev_prune_only_retires_deleted_dirs_and_unmasks_retired_units(self):
        script = str(ROOT / "scripts/nextjs-ct/ct/ndev-prune")
        # Existing dir without runnable app must stay registered (AGENTS.md: key only on DIR gone).
        leftover = self.root / "leftover"
        leftover.mkdir()
        (leftover / "package.json").write_text('{"name": "stale"}')
        self._write_instance("ejc3-stale", leftover)

        # Deleted dir must be disabled, unmasked, reset-failed, and cleaned up.
        gone = self.root / "deleted-checkout"
        self._write_instance("ejc3-gone", gone)

        r = subprocess.run(["bash", script], env=self.env, capture_output=True, text=True, check=True)
        self.assertIn("ejc3-gone", r.stdout)
        self.assertTrue((self.ndev_dir / "instances/ejc3-stale.env").exists())
        self.assertFalse((self.ndev_dir / "instances/ejc3-gone.env").exists())
        self.assertFalse((self.systemd_dir / "ndev@ejc3-gone.service.d").exists())
        calls = self.calls.read_text().splitlines()
        self.assertIn("disable --now ndev@ejc3-gone.service", calls)
        self.assertIn("unmask ndev@ejc3-gone.service", calls)
        self.assertIn("reset-failed ndev@ejc3-gone.service", calls)

    def test_provision_executes_ndev_loop_preserving_disabled_and_masked_units(self):
        provision = (ROOT / "scripts/nextjs-ct/ct/provision").read_text()
        start = provision.index("declare -A ndev_existed=()")
        end = provision.index("/usr/local/bin/ndev-prune || true")
        snippet = provision[start:end]
        snippet = snippet.replace("/var/lib/ndev", str(self.ndev_dir))
        snippet = snippet.replace("/etc/systemd/system", str(self.systemd_dir))

        states = {
            "ndev@ejc3-fresh.service": "disabled",
            "ndev@ejc3-hand-disabled.service": "disabled",
            "ndev@ejc3-enabled.service": "enabled",
            "ndev@ejc3-masked.service": "masked",
            "ndev@ejc3-masked-rt.service": "masked-runtime",
        }
        state_file = self.root / "states.json"
        state_file.write_text(json.dumps(states))
        fake = self.bin_dir / "systemctl"
        fake.write_text(
            "#!/bin/bash\n"
            f"printf '%s\\n' \"$*\" >> {self.calls}\n"
            'if [ "$1" = is-enabled ]; then\n'
            f'  python3 -c "import json,sys; s=json.load(open({str(state_file)!r})).get(sys.argv[1], \'\'); print(s); sys.exit(0 if s==\'enabled\' else 1)" "$2"\n'
            '  exit $?\n'
            'fi\n'
            "exit 0\n"
        )
        fake.chmod(0o755)

        for label in ("ejc3-fresh", "ejc3-hand-disabled", "ejc3-enabled", "ejc3-masked", "ejc3-masked-rt"):
            proj = self.root / f"proj-{label}"
            proj.mkdir()
            (self.ndev_dir / "instances" / f"{label}.env").write_text(f"DIR={proj}\n")
        # Already-provisioned drop-ins exist for hand-disabled and enabled, NOT for fresh or masked.
        for label in ("ejc3-hand-disabled", "ejc3-enabled"):
            drop = self.systemd_dir / f"ndev@{label}.service.d"
            drop.mkdir(parents=True)
            (drop / "user.conf").write_text("[Service]\nUser=ejc3\n")

        run_script = f"set -uo pipefail\nU=ejc3\n{snippet}\n"
        r = subprocess.run(["bash", "-c", run_script], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertIn("enable --now ndev@ejc3-fresh.service", calls)
        self.assertIn("enable --now ndev@ejc3-enabled.service", calls)
        self.assertNotIn("enable --now ndev@ejc3-hand-disabled.service", calls)
        self.assertNotIn("enable --now ndev@ejc3-masked.service", calls)
        self.assertNotIn("enable --now ndev@ejc3-masked-rt.service", calls)

        register = (ROOT / "scripts/nextjs-ct/ct/ndev-register").read_text()
        self.assertIn('systemctl unmask "ndev@$LABEL.service"', register)
        self.assertIn('systemctl reset-failed "ndev@$LABEL.service"', register)


class PerUserTmuxServerTests(unittest.TestCase):
    """Offline tests for per-user TMUX_TMPDIR resolution and split-brain-free migration (#1858)."""

    def _snippet(self, legacy_tmp):
        dev_ud = (ROOT / "dev-user-data.tf").read_text()
        snippet = dev_ud.split("  tmux_tmpdir_sh = <<-TMUXSH\n", 1)[1].split("\nTMUXSH\n", 1)[0]
        # Unescape HCL `$${...}` interpolation escape as Terraform renders it.
        snippet = snippet.replace("$${", "${")
        return snippet.replace("/tmp/tmux-", f"{legacy_tmp}/tmux-").replace("TMUX_TMPDIR=/tmp", f"TMUX_TMPDIR={legacy_tmp}")

    def test_tmux_tmpdir_snippet_shells_nounset_minimal_path_and_explicit_override(self):
        import socket as sockmod
        shells = [s for s in ("sh", "bash", "zsh") if shutil.which(s)]
        self.assertIn("sh", shells)
        self.assertIn("bash", shells)
        with tempfile.TemporaryDirectory(prefix="test-tmux-sh.") as td:
            home = Path(td) / "home"
            legacy_tmp = Path(td) / "tmp"
            home.mkdir()
            legacy_tmp.mkdir()
            uid = os.getuid()
            # Pre-create loose mode to verify chmod 700 tightens it.
            (home / ".local/state/tmux").mkdir(parents=True)
            (home / ".local/state/tmux").chmod(0o755)
            local_bin = home / ".local/bin"
            local_bin.mkdir(parents=True)
            sh = self._snippet(legacy_tmp)

            for shell in shells:
                cmd_base = [shell, "-f", "-u", "-c"] if shell == "zsh" else [shell, "-u", "-c"]
                with self.subTest(shell=shell):
                    # 1. Explicit TMUX_TMPDIR is preserved (not clobbered).
                    r_exp = subprocess.run(cmd_base + [f"{sh}\nprintf '%s' \"$TMUX_TMPDIR\""],
                                           env={"HOME": str(home), "PATH": "/usr/bin:/bin", "TMUX_TMPDIR": "/custom/tmux"},
                                           capture_output=True, text=True, check=True)
                    self.assertEqual(r_exp.stdout, "/custom/tmux")

                    # 2. Empty HOME under set -u is a safe no-op.
                    r_nohome = subprocess.run(cmd_base + [f"{sh}\nprintf '%s' \"${{TMUX_TMPDIR:-unset}}\""],
                                              env={"HOME": "", "PATH": "/usr/bin:/bin"},
                                              capture_output=True, text=True, check=True)
                    self.assertEqual(r_nohome.stdout, "unset")

                    # 3. No legacy socket -> private dir, tightened to 0700.
                    r = subprocess.run(cmd_base + [f"{sh}\nprintf '%s' \"$TMUX_TMPDIR\""],
                                       env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                                       capture_output=True, text=True, check=True)
                    self.assertEqual(r.stdout, str(home / ".local/state/tmux"))
                    self.assertEqual(os.stat(home / ".local/state/tmux").st_mode & 0o777, 0o700)

            # 4. Live legacy socket under minimal PATH=/usr/bin:/bin prefers $HOME/.local/bin/tmux-scroll
            # over distro /usr/bin/tmux so protocol-mismatched distro tmux never causes split-brain.
            probe_stub = local_bin / "tmux-scroll"
            probe_stub.write_text("#!/bin/sh\nexit 0\n")
            probe_stub.chmod(0o755)
            leg_dir = legacy_tmp / f"tmux-{uid}"
            leg_dir.mkdir(mode=0o700)
            s = sockmod.socket(sockmod.AF_UNIX, sockmod.SOCK_STREAM)
            try:
                s.bind(str(leg_dir / "default"))
                for shell in shells:
                    cmd_base = [shell, "-f", "-u", "-c"] if shell == "zsh" else [shell, "-u", "-c"]
                    with self.subTest(shell=shell, mode="live_legacy"):
                        r2 = subprocess.run(cmd_base + [f"{sh}\nprintf '%s' \"$TMUX_TMPDIR\""],
                                            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                                            capture_output=True, text=True, check=True)
                        self.assertEqual(r2.stdout, str(legacy_tmp))

                # 5. Stale legacy socket (list-sessions fails) -> switches to private dir.
                probe_stub.write_text("#!/bin/sh\nexit 1\n")
                for shell in shells:
                    cmd_base = [shell, "-f", "-u", "-c"] if shell == "zsh" else [shell, "-u", "-c"]
                    with self.subTest(shell=shell, mode="stale_legacy"):
                        r3 = subprocess.run(cmd_base + [f"{sh}\nprintf '%s' \"$TMUX_TMPDIR\""],
                                            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                                            capture_output=True, text=True, check=True)
                        self.assertEqual(r3.stdout, str(home / ".local/state/tmux"))
            finally:
                s.close()

    def test_claude_rc_ensure_selects_private_or_live_legacy_tmux_tmpdir(self):
        import socket as sockmod
        account = pwd.getpwuid(os.getuid()).pw_name
        uid = os.getuid()
        with tempfile.TemporaryDirectory(prefix="test-rc-ensure-tmux.") as td:
            root = Path(td)
            home = root / "home"
            legacy_tmp = root / "tmp"
            bin_ = root / "bin"
            seen = root / "seen-tmpdir"
            home.mkdir()
            legacy_tmp.mkdir()
            bin_.mkdir()
            ensure = bin_ / "claude-rc-ensure"
            ensure.write_text(
                (CT / "claude-rc-ensure").read_text()
                .replace('H="/home/$WHO"', f'H="{home}"')
                .replace("/tmp/tmux-", f"{legacy_tmp}/tmux-")
                .replace("TMUX_TMPDIR=/tmp", f"TMUX_TMPDIR={legacy_tmp}")
                .replace("TMUX_DIR=/tmp", f'TMUX_DIR="{legacy_tmp}"')
            )
            ensure.chmod(0o755)
            fake(bin_, "sudo", 'shift 3\nexec "$@"\n')
            fake(bin_, "ps", 'echo "99999 claude"\n')
            fake(bin_, "tmux", f"""
case "$1" in
  list-sessions) exit 0 ;;
  list-windows) printf '%s\\n' "$TMUX_TMPDIR" > "{seen}"; exit 0 ;;
esac
""")
            env = {"PATH": f"{bin_}:/usr/bin:/bin", "HOME": str(home)}

            # 1. No legacy socket -> private dir.
            subprocess.run(["bash", str(ensure), account], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(seen.read_text().strip(), str(home / ".local/state/tmux"))

            # 2. Live legacy socket -> legacy_tmp.
            leg_dir = legacy_tmp / f"tmux-{uid}"
            leg_dir.mkdir(mode=0o700)
            s = sockmod.socket(sockmod.AF_UNIX, sockmod.SOCK_STREAM)
            try:
                s.bind(str(leg_dir / "default"))
                seen.unlink()
                subprocess.run(["bash", str(ensure), account], env=env, capture_output=True, text=True, check=True)
                self.assertEqual(seen.read_text().strip(), str(legacy_tmp))
            finally:
                s.close()

    def test_claude_rc_ensure_and_shell_rc_files_wire_tmux_tmpdir(self):
        dev_ud = (ROOT / "dev-user-data.tf").read_text()
        for rc in ("~/.zshenv", "~/.bashrc", "~/.profile"):
            self.assertIn(rc, dev_ud)
        ensure = (ROOT / "scripts/nextjs-ct/ct/claude-rc-ensure").read_text()
        self.assertIn('TMUX_TMPDIR="$TMUX_DIR"', ensure)
        self.assertIn("TMUX_TMPDIR=/tmp tmux list-sessions", ensure)
        metal = (ROOT / "claude-remote-control.tf").read_text()
        self.assertIn("sudo -u ubuntu -H bash -c", metal)
        self.assertNotIn("install -d -m 700 -o ubuntu -g ubuntu /home/ubuntu/.local/state/tmux", metal)


if __name__ == "__main__":
    unittest.main(buffer=True)
