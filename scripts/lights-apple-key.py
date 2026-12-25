#!/usr/bin/env python3
"""The Worker's four APNS_ settings from Lights' Apple key (lights-apple-key.tf), for both of its loaders.

Reads the container's JSON from the environment (APPLE_KEY_JSON) and Terraform's container from MANAGED, for the app's
bundle id, and writes {"APNS_KEY": ..., ...} to stdout. Refuses anything that is not the key, naming no value.
"""
import json
import os
import re
import sys

WHERE = "lights/apple-key"
NAMES = {"APPLE_KEY_ID", "APPLE_TEAM_ID", "APPLE_PRIVATE_KEY"}


def main():
    try:
        d = json.loads(os.environ["APPLE_KEY_JSON"])
    except ValueError:
        sys.exit("%s: not JSON" % WHERE)
    if not isinstance(d, dict) or set(d) != NAMES or not all(isinstance(v, str) for v in d.values()):
        sys.exit("%s must hold exactly these, as text: %s" % (WHERE, " ".join(sorted(NAMES))))
    for k in ("APPLE_KEY_ID", "APPLE_TEAM_ID"):
        if not re.fullmatch(r"[A-Z0-9]{10}", d[k]):
            sys.exit("%s: %s is not a 10-character Apple id" % (WHERE, k))
    pem = r"-----BEGIN PRIVATE KEY-----\s+[A-Za-z0-9+/=\s]+-----END PRIVATE KEY-----\s*"
    if not re.fullmatch(pem, d["APPLE_PRIVATE_KEY"]):
        sys.exit("%s: APPLE_PRIVATE_KEY is not the PEM text of the .p8" % WHERE)
    try:
        topic = json.loads(os.environ["MANAGED"])["APPLE_BUNDLE_ID"]
    except (ValueError, KeyError, TypeError):
        sys.exit("%s: Terraform's container has no APPLE_BUNDLE_ID to send messages for" % WHERE)
    json.dump({"APNS_KEY": d["APPLE_PRIVATE_KEY"], "APNS_KEY_ID": d["APPLE_KEY_ID"],
               "APNS_TEAM_ID": d["APPLE_TEAM_ID"], "APNS_TOPIC": topic}, sys.stdout)


main()
