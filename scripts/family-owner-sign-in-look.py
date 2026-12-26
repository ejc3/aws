#!/usr/bin/env python3
"""Is the owner's own sign-in for restores as it was made, and does the organization's rule keep it so (family-owner-sign-in.tf)?

Once a day as a function of the management account. It tells the owner what is not as it has to be, daily until it is. It changes nothing.
And on the jumpbox, before the rule goes on, where it prints each registered key's SHA-256 and refuses while a key is missing:

  python3 scripts/family-owner-sign-in-look.py before "$(terraform output -json family_owner_sign_in | jq -c .stage)"
"""

import datetime
import hashlib
import json
import os
import sys

LEVELS = ("L2", "L2plus", "L3", "L3plus")  # as in modules/app-account
HARDWARE = ":u2f/user/"  # what AWS calls a security key; a code from an app is ":mfa/"


def hashed(arn):
    return hashlib.sha256(arn.encode()).hexdigest()


def every(client, call, field, **asked):
    found, more = [], {}
    while True:
        page = getattr(client, call)(**asked, **more)
        found += page[field]
        if not page.get("IsTruncated"):
            return found
        more = {"Marker": page["Marker"]}


def absent(error):
    return getattr(error, "response", {}).get("Error", {}).get("Code") == "NoSuchEntity"


def user_as_made(iam, name, reviewed, keys_known):
    """What is wrong with one user, and its hardware keys' ARNs."""
    try:
        user = iam.get_user(UserName=name)["User"]
    except Exception as error:
        if absent(error):
            return [f"{name} is gone"], []
        raise
    wrong = []
    try:
        iam.get_login_profile(UserName=name)
    except Exception as error:
        if not absent(error):
            raise
        wrong.append(f"{name} has no password")
    devices = [one["SerialNumber"] for one in every(iam, "list_mfa_devices", "MFADevices", UserName=name)]
    if any(HARDWARE not in one for one in devices):
        wrong.append(f"{name} has a second factor that is no hardware key")
    if keys_known and reviewed["count"] < reviewed["meant"]:  # written down for a stolen one, and told daily, or "for some days" becomes for good
        wrong.append(f"{name} has fewer hardware keys than it's meant to have ({reviewed['count']}, not {reviewed['meant']}): the new one is still missing")
    # As the FIDO Alliance had it at the registration. A passkey that a browser keeps has the same kind of name and no certificate, and level 1 doesn't say that it's hardware.
    for one in devices:
        level = (iam.get_mfa_device(SerialNumber=one, UserName=name).get("Certifications") or {}).get("FIDO") if HARDWARE in one else None
        if HARDWARE in one and level not in LEVELS and (level or hashed(one) not in reviewed["uncertified"]):  # excused only where AWS knows none
            wrong.append(f"{name} has a key without a certificate of level 2 or more (AWS says {level or 'none'}; {hashed(one)})")
    if len(devices) != reviewed["count"]:
        wrong.append(f"{name} has {len(devices)} hardware keys, and not {reviewed['count']}")
    if keys_known and sorted(map(hashed, devices)) != sorted(reviewed["keys"]):
        wrong.append(f"{name}'s keys are not the ones that were registered")
    for call, field, what in (("list_access_keys", "AccessKeyMetadata", "an access key"), ("list_attached_user_policies", "AttachedPolicies", "a right attached from outside"),
                              ("list_groups_for_user", "Groups", "a group"), ("list_ssh_public_keys", "SSHPublicKeys", "an SSH key"), ("list_signing_certificates", "Certificates", "a certificate")):
        if every(iam, call, field, UserName=name):
            wrong.append(f"{name} has {what}")
    if iam.list_service_specific_credentials(UserName=name)["ServiceSpecificCredentials"]:
        wrong.append(f"{name} has a password for a single service")
    if user.get("PermissionsBoundary"):
        wrong.append(f"{name} has a boundary")
    own = every(iam, "list_user_policies", "PolicyNames", UserName=name)
    if own != ["choose-a-role"] or iam.get_user_policy(UserName=name, PolicyName=own[0])["PolicyDocument"] != json.loads(reviewed["policy"]):
        wrong.append(f"{name} may do something else than reviewed")
    return wrong, devices


def role_as_made(iam, role, expected):
    """Whether these people alone take the role, with a hardware key that they signed in with within the hour."""
    people = sorted(f"arn:aws:iam::{expected['account']}:user/{name}" for name in expected["users"])
    try:
        statements = iam.get_role(RoleName=role)["Role"]["AssumeRolePolicyDocument"]["Statement"]
    except Exception as error:
        if absent(error):
            return [f"the role {role} is gone"]
        raise
    for one in statements if isinstance(statements, list) else [statements]:
        who, asks = (one.get("Principal") or {}), one.get("Condition") or {}
        named = who.get("AWS", []) if isinstance(who, dict) and set(who) == {"AWS"} else ["somebody else"]
        if one.get("Effect") != "Allow" or one.get("Action") != "sts:AssumeRole" or sorted([named] if isinstance(named, str) else named) != people or \
                asks.get("Bool") != {"aws:MultiFactorAuthPresent": "true"} or asks.get("NumericLessThan") != {"aws:MultiFactorAuthAge": "3600"}:
            return [f"the role {role} may be taken by somebody else, or without a key"]
    return [] if statements else [f"nobody may take the role {role}"]


def way_in_as_made(iam, mend):
    """The role by which the owner sets these up and mends them. With the rule on it can do nothing, but the next time it could let in somebody else."""
    try:
        held = iam.get_role(RoleName=mend["role"])["Role"]["AssumeRolePolicyDocument"]
        may, more = iam.list_role_policies(RoleName=mend["role"])["PolicyNames"], iam.list_attached_role_policies(RoleName=mend["role"])["AttachedPolicies"]
        good = held == json.loads(mend["trust"]) and may == ["passwords-and-keys"] and not more and iam.get_role_policy(RoleName=mend["role"], PolicyName=may[0])["PolicyDocument"] == json.loads(mend["policy"])
    except Exception as error:
        if not absent(error):
            raise
        good = False
    return [] if good else [f"the role {mend['role']}, by which only you mend it, is gone or lets in or may do something else"]


def rules_missing(organizations, expected):
    """Which of the two rules isn't where it has to be, on the account or on its unit, with the reviewed words."""
    there = set()
    for name, rule in expected["rules"].items():
        token = {}
        while name not in there and token is not None:
            page = organizations.list_policies_for_target(TargetId=rule["target"], Filter="SERVICE_CONTROL_POLICY", **token)
            for policy in page["Policies"]:
                if policy["Name"] == name and json.loads(organizations.describe_policy(PolicyId=policy["Id"])["Policy"]["Content"]) == json.loads(rule["content"]):
                    there.add(name)
            token = {"NextToken": page["NextToken"]} if page.get("NextToken") else None
    return sorted(set(expected["rules"]) - there)


def look(iam, organizations, expected, before=False, now=None):
    """(what is wrong, {user: its keys' ARNs}). `before` the last rule goes on, neither it nor the keys' names are known yet."""
    wrong, keys = [], {}
    for name, reviewed in sorted(expected["users"].items()):
        found, keys[name] = user_as_made(iam, name, reviewed, not before)
        wrong += found
    if len({one for its in keys.values() for one in its}) != sum(map(len, keys.values())):
        wrong.append("two sign-ins have the same key")
    if every(iam, "list_virtual_mfa_devices", "VirtualMFADevices"):
        wrong.append("a second factor that is no hardware key was made in that account")
    for role in expected["roles"]:
        wrong += role_as_made(iam, role, expected)
    wrong += way_in_as_made(iam, expected["mend"])
    if (now or datetime.datetime.now(datetime.timezone.utc)) < datetime.datetime.fromisoformat((expected.get("any_level_until") or "2000-01-01T00:00:00Z").replace("Z", "+00:00")):
        wrong.append(f"the account takes any key until {expected['any_level_until']}, a passkey that a browser keeps too")
    if not before:
        wrong += [f"the rule {name}, which protects it, is off or says something else" for name in rules_missing(organizations, expected)]
    return wrong, keys


def message(where, wrong):
    return (f"Your own sign-in for restores of {where} is not as it was made:\n" + "".join(f"- {one}\n" for one in wrong)
            + "If you are just setting it up or mending it, that's why. If not, somebody changed it: don't approve or start anything until it's clear who.\n"
            "This comes daily until it is right.")


def handler(_event, _context):
    import boto3
    taken = boto3.client("sts").assume_role(RoleArn=os.environ["READER"], RoleSessionName="family-owner-sign-in-look")["Credentials"]
    iam = boto3.client("iam", aws_access_key_id=taken["AccessKeyId"], aws_secret_access_key=taken["SecretAccessKey"], aws_session_token=taken["SessionToken"])
    wrong, _ = look(iam, boto3.client("organizations", region_name="us-east-1"), json.loads(os.environ["EXPECTED"]))
    print(json.dumps({"wrong": len(wrong)}))
    if wrong:
        boto3.client("sns").publish(TopicArn=os.environ["TOPIC"], Subject="Your own sign-in for restores", Message=message(os.environ["WHERE"], wrong))


def main(arguments, clients=None):
    try:
        expected = json.loads(arguments[1]) if len(arguments) == 2 and arguments[0] == "before" else None
    except ValueError:
        expected = None
    if not expected:
        print(__doc__, file=sys.stderr)
        return 2
    if clients is None:
        import boto3
        taken = boto3.client("sts").assume_role(RoleArn=f"arn:aws:iam::{expected['account']}:role/OrganizationAccountAccessRole", RoleSessionName="family-owner-sign-in-look")["Credentials"]
        clients = (boto3.client("iam", aws_access_key_id=taken["AccessKeyId"], aws_secret_access_key=taken["SecretAccessKey"], aws_session_token=taken["SessionToken"]), None)
    try:
        wrong, keys = look(*clients, expected, before=True)
    except Exception as error:
        print(f"NOT CHECKED: {error}. The rule waits until this has run.", file=sys.stderr)
        return 1
    for one in wrong:
        print(f"FOUND: {one}")
    if wrong:
        print("The rule waits: it refuses the owner's own changes as well.")
        return 1
    for name, its in keys.items():
        for key in its:
            print(f"{name}: {hashed(key)}")
    print("Everything is there and nothing else. Put these into keys, with rule_on, in one change.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
