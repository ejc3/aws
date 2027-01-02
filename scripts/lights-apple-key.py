#!/usr/bin/env python3
"""A Worker's four APNS_ settings from its site's Apple key, for both loaders: Lights' (lights-apple-key.tf) and
dolphin-maps' (dolphin-maps-apple-key.tf), named by the one argument. For lights-accounts (lights-accounts-stage.tf) and costume-accounts
(costume-accounts-stage.tf), the private key alone, as APPLE_SIGN_IN_KEY: Lights', and Costume Party's own (costume-apple-key.tf).

Reads the container's JSON from the environment (APPLE_KEY_JSON) and, for Lights' bundle id, Terraform's container from
MANAGED, and writes {"APNS_KEY": ..., ...} to stdout. Refuses anything that is not the key, naming no value.
"""
import json
import os
import re
import sys

SITE = sys.argv[1]
WHERE = {"lights-accounts": "lights", "costume-accounts": "costume"}.get(SITE, SITE) + "/apple-key"
TOPICS = {"dolphin-maps": "dev.dolphinlabs.maps"}  # Lights' is in Terraform's container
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
    if SITE in ("lights-accounts", "costume-accounts"):  # the two ids are no secrets, and settings of that service
        json.dump({"APPLE_SIGN_IN_KEY": d["APPLE_PRIVATE_KEY"]}, sys.stdout)
        return
    try:
        topic = TOPICS.get(SITE) or json.loads(os.environ["MANAGED"])["APPLE_BUNDLE_ID"]
    except (ValueError, KeyError, TypeError):
        sys.exit("%s: Terraform's container has no APPLE_BUNDLE_ID to send messages for" % WHERE)
    json.dump({"APNS_KEY": d["APPLE_PRIVATE_KEY"], "APNS_KEY_ID": d["APPLE_KEY_ID"],
               "APNS_TEAM_ID": d["APPLE_TEAM_ID"], "APNS_TOPIC": topic}, sys.stdout)


main()
