#!/usr/bin/env python3
"""Evaluate the real renders release selection in Terraform without providers or state."""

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


if __name__ == "__main__":
    unittest.main(buffer=True)
