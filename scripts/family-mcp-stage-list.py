#!/usr/bin/env python3
"""Who may use Family's remote MCP server on staging (README.md, "Family staging MCP"), from a jumpbox.

The list is kept in this account, in workers-stage/family-mcp-people (administration only), beside the secret the server's
Worker proves itself with. Every change is written whole from there to constellation/nonprod/family-service in the Family
account, which this may write and not read. Family's API reads that while the server is used, so a change counts within 30
seconds.

    scripts/family-mcp-stage-list.py start    the first time: the Worker's secret, and only the checking account on the list
    scripts/family-mcp-stage-list.py add      one more person
    scripts/family-mcp-stage-list.py remove   one person less
    scripts/family-mcp-stage-list.py close    nobody at all
    scripts/family-mcp-stage-list.py check    the checking account again, after close: without it every deploy fails
    scripts/family-mcp-stage-list.py secret   the Worker's secret again, after it was replaced; the list stays
    scripts/family-mcp-stage-list.py send     the list as it is, to Family's API again, after a change that did not get there

An address is asked for without being shown (or read from a pipe). Nothing here prints an address or a secret, or puts one on
a command line or in a file. Nothing is written unless all of it is right, and nobody else changed it meanwhile: with a
mistake in it, the API lets nobody in. A change that is kept here and did not reach Family's API says so and fails.
"""
import getpass
import json
import os
import re
import subprocess
import sys

REGION = "us-west-1"
SETTINGS = "workers-stage/family-mcp-people"
FAMILYS = "constellation/nonprod/family-service"
WORKER = "workers-stage/family-mcp"
CHECK = "family-stage/check"
NOBODY = "nobody"
# The label a new version has until it takes the current one's place.
WAITING = "FAMILYLISTWAITING"
# As Family's API reads them (dolphin-labs apps/family/server/src/family/remote-gate.ts).
ADDRESS = re.compile(r"[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)+", re.I | re.A)
SECRET = re.compile(r"[A-Za-z0-9]{32,}")


class Stop(Exception):
    pass


def aws(args, env=None, stdin=None):
    """An aws command's output. What it was given on stdin is never repeated, whatever goes wrong."""
    done = subprocess.run(["aws", *args], input=stdin, capture_output=True, text=True, env={**os.environ, **(env or {})})
    if done.returncode:
        raise Stop(f"aws {args[0]} {args[1]}: {done.stderr.strip() or 'failed'}")
    return done.stdout


def family():
    """The environment for commands in the Family account."""
    out = subprocess.run(["terraform", "output", "-json", "family_terraform"], capture_output=True, text=True)
    if out.returncode:
        raise Stop("terraform output family_terraform failed: run this in this repository's checkout on a jumpbox")
    account = json.loads(out.stdout)["account_id"]
    got = json.loads(aws(["sts", "assume-role", "--role-arn", f"arn:aws:iam::{account}:role/OrganizationAccountAccessRole",
                          "--role-session-name", "family-mcp-list", "--output", "json"]))["Credentials"]
    return {"AWS_ACCESS_KEY_ID": got["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": got["SecretAccessKey"],
            "AWS_SESSION_TOKEN": got["SessionToken"]}


def read(name):
    """What a secret holds, and which version of it that is."""
    got = json.loads(aws(["secretsmanager", "get-secret-value", "--region", REGION, "--secret-id", name, "--query",
                          "{value: SecretString, version: VersionId}", "--output", "json"]))
    try:
        value = json.loads(got["value"])
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, dict):
        raise Stop(f"{name} does not hold what it should")
    return value, got["version"]


def settings():
    """The settings there are, or none where the container has no value yet."""
    try:
        return read(SETTINGS)
    except Stop as e:
        if "ResourceNotFoundException" in str(e) and "staging label" in str(e):
            return {}, None
        raise


def people(text):
    """The addresses in a list; no list at all is a mistake, as it is to the API, and never an empty one."""
    if not isinstance(text, str) or not text.strip(" \t\r\n,;"):
        raise Stop("the settings hold no list, which the API takes for a mistake: put it right, or close")
    return [] if text.strip(" \t\r\n,;").lower() == NOBODY else [a for a in re.split(r"[\s,;]+", text) if a]


def write(env, now, over):
    """All of it or nothing, and only in place of the version it was made from (`over`; none at the start)."""
    secret, listed = now.get("FAMILY_SERVICE_SECRET"), now.get("FAMILY_MCP_ALLOWED")
    if not isinstance(secret, str) or not SECRET.fullmatch(secret):
        raise Stop("the Worker's secret is missing or not one: nothing was written")
    if not isinstance(listed, list) or not all(isinstance(a, str) and ADDRESS.fullmatch(a) for a in listed):
        raise Stop("an entry of the list is not an address: nothing was written")
    whole = {**now, "FAMILY_MCP_ALLOWED": ",".join(listed) or NOBODY}
    on = ["--region", REGION, "--secret-id", SETTINGS]
    new = aws(["secretsmanager", "put-secret-value", *on, "--secret-string", "file:///dev/stdin", *(["--version-stages", WAITING]
              if over else []), "--query", "VersionId", "--output", "text"], None, json.dumps(whole)).strip()
    if over:
        # AWS refuses this unless `over` is still the current one.
        try:
            aws(["secretsmanager", "update-secret-version-stage", *on, "--version-stage", "AWSCURRENT", "--move-to-version-id",
                 new, "--remove-from-version-id", over])
        except Stop as e:
            raise Stop(f"NOTHING WAS CHANGED: somebody else may have changed it meanwhile. Run it again. ({e})")
    send(env)
    n = len(listed)
    print(f"Written. {'Nobody is' if n == 0 else '1 address is' if n == 1 else f'{n} addresses are'} on the list; it counts within 30 seconds.")


def send(env):
    """The settings, whole, to Family's API: again when somebody changed them meanwhile, so the last word there is the last here."""
    try:
        while True:
            now, version = settings()
            if not version:
                raise Stop("there are no settings yet: start first")
            aws(["secretsmanager", "put-secret-value", "--region", REGION, "--secret-id", FAMILYS, "--secret-string",
                 "file:///dev/stdin", "--query", "VersionId", "--output", "text"], env, json.dumps(now))
            if settings()[1] == version:
                return
    except Stop as e:
        raise Stop(f"FAMILY'S API MAY STILL GO BY THE OLD LIST: run send until it works. ({e})")


def address(twice=False):
    asked = sys.stdin.isatty()
    said = (getpass.getpass("Address (not shown): ") if asked else sys.stdin.readline()).strip()
    if asked and twice and getpass.getpass("The same again: ").strip() != said:
        raise Stop("the two are not the same: nothing was written")
    if not ADDRESS.fullmatch(said):
        raise Stop("that is not an address: nothing was written")
    return said


def checking():
    return str(read(CHECK)[0].get("FAMILY_CHECK", "")).split(" ")[0]


def start(env):
    if settings()[1]:
        raise Stop("there are settings already, and this would start the list anew: use add, remove or secret")
    write(env, {"FAMILY_SERVICE_SECRET": read(WORKER)[0].get("FAMILY_SERVICE_SECRET"), "FAMILY_MCP_ALLOWED": [checking()]}, None)


def changed(env, change, listed=people):
    now, version = settings()
    if not version:
        raise Stop("there are no settings yet: start first")
    write(env, change(now, listed(now.get("FAMILY_MCP_ALLOWED"))), version)


def add(env):
    put(env, address(twice=True))


def check(env):
    put(env, checking())


def put(env, who):
    def change(now, listed):
        if who.lower() in [a.lower() for a in listed]:
            raise Stop("that address is on the list already: nothing was written")
        return {**now, "FAMILY_MCP_ALLOWED": [*listed, who]}
    changed(env, change)


def remove(env):
    who = address()

    def change(now, listed):
        left = [a for a in listed if a.lower() != who.lower()]
        if len(left) == len(listed):
            raise Stop("THAT ADDRESS IS NOT ON THE LIST: nobody was taken off")
        return {**now, "FAMILY_MCP_ALLOWED": left}
    changed(env, change)


def close(env):
    changed(env, lambda now, _: {**now, "FAMILY_MCP_ALLOWED": []}, lambda _: [])


def secret(env):
    new = read(WORKER)[0].get("FAMILY_SERVICE_SECRET")
    changed(env, lambda now, listed: {**now, "FAMILY_SERVICE_SECRET": new, "FAMILY_MCP_ALLOWED": listed})


COMMANDS = {"start": start, "add": add, "remove": remove, "close": close, "check": check, "secret": secret, "send": send}


def main(argv):
    if len(argv) != 1 or argv[0] not in COMMANDS:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        COMMANDS[argv[0]](family())
    except Stop as e:
        print(f"family-mcp-stage-list: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
