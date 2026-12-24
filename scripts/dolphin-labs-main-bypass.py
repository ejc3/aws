#!/usr/bin/env python3
"""The merge queue's bypass of dolphin-labs' `main-pr-required` ruleset: take it off, or put it back.

    scripts/dolphin-labs-main-bypass.py off            # what would change; writes nothing
    scripts/dolphin-labs-main-bypass.py off --apply    # GitHub then holds the queue's App to main's rules
    scripts/dolphin-labs-main-bypass.py on --apply     # the way back

Run it on the jumpbox as someone who administers dolphin-labs (`gh`'s own sign-in, or GH_TOKEN from
scripts/github-app-token.py). `off --apply` needs the owner's yes: AGENTS.md, "dolphin-labs merge queue batch branches".

It changes the bypass list of the ruleset as it is live, never from a saved copy, so a rule changed in between stays.
It refuses a bypass list it does not know: another actor there is somebody's decision, not this script's to drop.
Afterwards it reads the ruleset back and compares. The ruleset is not in Terraform on purpose: dolphin-labs'
tools/ci-controller-rollback.sh writes it in an emergency, and the next apply here would undo that.
"""
import argparse
import json
import subprocess
import sys

REPOSITORY = "repos/dolphin-labs-hq/dolphin-labs"
NAME = "main-pr-required"
# `gh api /apps/dolphin-labs-merge-queue -q .id`; "pull_request": it may only merge a pull request past the rules.
QUEUE = {"actor_id": 5944557, "actor_type": "Integration", "bypass_mode": "pull_request"}
WANTED = {"off": [], "on": [QUEUE]}
# Without these four on main, taking the bypass off would hold the queue to nothing.
CHECKS = {"dolphin / unit", "review decision", "head review", "preflight / checks"}
# What GitHub takes back; the rest of its answer (id, dates, links) it only gives.
FIELDS = ("name", "target", "enforcement", "conditions", "rules", "bypass_actors")


class Refused(Exception):
    pass


def gh(*args, body=None):
    done = subprocess.run(["gh", "api", *args], input=json.dumps(body) if body else None, text=True, capture_output=True)
    if done.returncode:
        raise Refused(f"gh api {' '.join(args)}: {done.stderr.strip()}")
    return json.loads(done.stdout)


def read():
    found = [one["id"] for one in gh(f"{REPOSITORY}/rulesets") if one["name"] == NAME]
    if len(found) != 1:
        raise Refused(f"expected one ruleset named {NAME}, found {len(found)}")
    path = f"{REPOSITORY}/rulesets/{found[0]}"
    live = gh(path)
    if "bypass_actors" not in live:
        raise Refused("GitHub does not show the bypass list to this account: it does not administer the repository")
    return path, {field: live[field] for field in FIELDS}


def checked(ruleset):
    if ruleset["enforcement"] != "active":
        raise Refused(f"{NAME} is {ruleset['enforcement']}, not active")
    if ruleset["bypass_actors"] not in WANTED.values():
        raise Refused(f"a bypass list this script does not know: {json.dumps(ruleset['bypass_actors'])}")
    required = {
        check["context"]
        for rule in ruleset["rules"]
        if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    }
    if CHECKS - required:
        raise Refused(f"main does not require {', '.join(sorted(CHECKS - required))}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bypass", choices=sorted(WANTED))
    parser.add_argument("--apply", action="store_true", help="write it; without this it only says what would change")
    args = parser.parse_args()
    path, before = read()
    checked(before)
    after = {**before, "bypass_actors": WANTED[args.bypass]}
    if after == before:
        print(f"{NAME}: the queue's bypass is already {args.bypass}; nothing to do")
        return
    print(f"{NAME}: bypass_actors {json.dumps(before['bypass_actors'])} -> {json.dumps(after['bypass_actors'])}")
    if not args.apply:
        print("nothing written; add --apply")
        return
    gh("-X", "PUT", path, "--input", "-", body=after)
    live = read()[1]
    if live != after:
        changed = ", ".join(field for field in FIELDS if live[field] != after[field])
        raise Refused(f"written, but GitHub now answers something else in: {changed}. Look at it before anything lands")
    print(f"written and read back: the queue's bypass is {args.bypass}, everything else as it was")


if __name__ == "__main__":
    try:
        main()
    except Refused as problem:
        sys.exit(f"refused: {problem}")
