#!/usr/bin/env python3
"""Terraform data "external" program (lights-receipts.tf): report whether Cloudflare Email Routing's subaddressing
(support_subaddress) is on for a zone. Read-only: one GET. The provider token is read from Secrets Manager through the
AWS CLI's stdout, never put on a command line, and never printed. Always exits 0 with {"support_subaddress": "true" |
"false" | "unreachable"}, so a network blip warns rather than failing every plan."""
import json
import subprocess
import sys
import urllib.request


def main():
    query = json.load(sys.stdin)
    try:
        token = subprocess.run(
            ["aws", "secretsmanager", "get-secret-value", "--region", query["region"], "--secret-id", query["secret_id"],
             "--query", "SecretString", "--output", "text"],
            check=True, capture_output=True, text=True, timeout=60).stdout.strip()
        req = urllib.request.Request(
            "https://api.cloudflare.com/client/v4/zones/" + query["zone_id"] + "/email/routing",
            headers={"Authorization": "Bearer " + token})
        with urllib.request.urlopen(req, timeout=30) as r:
            on = json.load(r)["result"].get("support_subaddress") is True
        state = "true" if on else "false"
    except Exception:  # noqa: BLE001 - any failure to read is "unreachable", never a failed plan
        state = "unreachable"
    json.dump({"support_subaddress": state}, sys.stdout)


if __name__ == "__main__":
    main()
