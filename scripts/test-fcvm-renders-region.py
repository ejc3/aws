#!/usr/bin/env python3
"""Evaluate the real renders release selection, and what its group admits, in Terraform without providers or state."""

import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def assignment(source, name):
    return re.search(rf"^  {name}\s*= (.+)$", source, re.MULTILINE)[1]


class RendersRegionTests(unittest.TestCase):
    def test_release_selection(self):
        release = (ROOT / "fcvm-fleet-ami-release.tf").read_text()
        fleet = (ROOT / "fcvm-fleet.tf").read_text()
        active = assignment(release, "fcvm_active_renders_amis").replace(
            "data.aws_ssm_parameter.fcvm_ami_renders_release[0].value",
            "sensitive(var.pointer)",
        )
        gate = fleet.index("  fcvm_fleet_renders_enabled")
        region_locals = fleet[
            fleet.rindex("locals {", 0, gate) : fleet.index("\n}", gate) + 2
        ]
        east_module = fleet.split('module "fcvm_fleet_east1" {', 1)[1].split("\n}", 1)[
            0
        ]
        images = assignment(east_module, "renders_amis")
        fixture = f"""variable "fcvm_ami_pipeline_enabled" {{ type = bool }}
variable "pointer" {{ type = string }}
locals {{
  fcvm_active_renders_amis = {active}
  images = {images}
}}
{region_locals}
"""
        east = {"arm64": "ami-00000000000000001"}
        west = {"arm64": "ami-00000000000000002"}
        published = {"us-west-2": west, "us-east-1": east}
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "main.tf").write_text(fixture)
            for pipeline, manifest, expected in (
                (True, published, east),
                (True, {"us-west-2": west}, {}),
                (True, {}, {}),
                (False, published, {}),
            ):
                with self.subTest(pipeline=pipeline, manifest=manifest):
                    result = subprocess.run(
                        [
                            "terraform",
                            "console",
                            "-no-color",
                            f"-var=fcvm_ami_pipeline_enabled={str(pipeline).lower()}",
                            "-var=pointer=" + json.dumps({"renders_amis": manifest}),
                        ],
                        cwd=directory,
                        input="jsonencode([local.fcvm_fleet_renders_enabled, local.images])\n",
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("Error:", result.stderr)
                    self.assertEqual(
                        json.loads(json.loads(result.stdout)),
                        [bool(expected), expected],
                    )

    def group_rules(self, pointer, first, pipeline=True):
        """The renders group's inbound rules for a value of the renders pointer and a first open generation."""
        release = (ROOT / "fcvm-fleet-ami-release.tf").read_text()
        fleet = (ROOT / "fcvm-fleet.tf").read_text()
        module = (ROOT / "modules/fcvm-fleet-region/main.tf").read_text()
        gate = assignment(release, "fcvm_fleet_renders_ingress_open").replace(
            "data.aws_ssm_parameter.fcvm_ami_renders_release[0].value",
            "sensitive(var.pointer)",
        )
        east = fleet.split('module "fcvm_fleet_east1" {', 1)[1].split("\n}", 1)[0]
        handed = assignment(east, "renders_ingress_open")
        group = module.split('resource "aws_security_group" "renders" {', 1)[1]
        ingress = group.split("\n  ingress = ", 1)[1].split("\n\n", 1)[0]
        ingress = ingress.replace("var.renders_ingress_open", f"({handed})")
        fixture = f"""variable "fcvm_ami_pipeline_enabled" {{ type = bool }}
variable "pointer" {{ type = string }}
locals {{
  fcvm_fleet_renders_first_open_generation = {json.dumps(first)}
  fcvm_fleet_renders_ingress_open = {gate}
  ingress = {ingress}
}}
"""
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "main.tf").write_text(fixture)
            result = subprocess.run(
                [
                    "terraform",
                    "console",
                    "-no-color",
                    f"-var=fcvm_ami_pipeline_enabled={str(pipeline).lower()}",
                    "-var=pointer=" + json.dumps(pointer),
                ],
                cwd=directory,
                input="jsonencode(local.ingress)\n",
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return json.loads(json.loads(result.stdout))

    def test_the_first_open_generation_is_the_reviewed_release(self):
        # Built from ejc3/fcvm 3cf74b665, which has the frame socket's admission checks (#2903).
        fleet = (ROOT / "fcvm-fleet.tf").read_text()
        self.assertEqual(
            assignment(fleet, "fcvm_fleet_renders_first_open_generation"), "3"
        )

    def test_the_group_opens_443_from_the_first_open_generation_on(self):
        image = {"us-east-1": {"arm64": "ami-00000000000000001"}}
        release = lambda n: {"track": "renders", "generation": n, "renders_amis": image}
        # Every attribute: the provider takes ingress as an argument only when none is missing.
        https = {
            "description": "HTTPS",
            "from_port": 443,
            "to_port": 443,
            "protocol": "tcp",
            "cidr_blocks": ["0.0.0.0/0"],
            "ipv6_cidr_blocks": ["::/0"],
            "prefix_list_ids": [],
            "security_groups": [],
            "self": False,
        }
        for name, pointer, first, pipeline, expected in (
            ("no generation named", release(5), None, True, []),
            ("below", release(4), 5, True, []),
            ("at", release(5), 5, True, [https]),
            ("above", release(6), 5, True, [https]),
            ("put back to an older release", release(1), 5, True, []),
            ("no generation in the pointer", {"renders_amis": image}, 5, True, []),
            ("the pipeline off", release(5), 5, False, []),
        ):
            with self.subTest(name):
                self.assertEqual(self.group_rules(pointer, first, pipeline), expected)


if __name__ == "__main__":
    unittest.main(buffer=True)
