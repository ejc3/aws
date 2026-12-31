#!/usr/bin/env python3
"""The key and the records of whose an old Lights sign-in is (lights-owners.tf). SITE is stage or prod.

    lights-owners.py loaded SITE   for the two loaders: the container's LIGHTS_OWNERS_KEY (its JSON in MANAGED) is the one in the
                                   second copy, or nothing is loaded. A container with neither of the two names passes.
    lights-owners.py check SITE    on a jumpbox, after the applies and BEFORE accounts are turned on: the key is the same in the
                                   container, the second copy and its replica; and the site's own user can add, read and list a
                                   record, and can't replace or remove it. Administration then removes what this wrote.

No value is ever shown, or put on a command line.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile

REGION, SECOND_REGION = "us-west-1", "us-east-1"
DOLPHIN_ADMIN = "arn:aws:iam::484888470752:role/OrganizationAccountAccessRole"
NAMES = {"LIGHTS_OWNERS_KEY", "LIGHTS_CLAIMS_BUCKET"}


def aws(*args, region=REGION, env=None):
    """(what it answered, None) or (None, why not: AWS's own word for it)."""
    r = subprocess.run(["aws", *args, "--region", region, "--output", "json"], capture_output=True, text=True, env=env)
    if r.returncode == 0:
        return json.loads(r.stdout or "{}"), None
    code = re.search(r"An error occurred \((\w+)\)", r.stderr)
    return None, code.group(1) if code else (r.stderr.strip().splitlines() or ["no answer from AWS"])[-1]


def secret(name, region=REGION):
    got, why = aws("secretsmanager", "get-secret-value", "--secret-id", name, "--query", "SecretString", region=region)
    if why:
        sys.exit("could not read %s in %s: %s" % (name, region, why))
    try:
        return json.loads(got)
    except (TypeError, ValueError):
        sys.exit("%s in %s: not JSON" % (name, region))


def settings(site, container):
    """The two names of a site's container, checked against the second copy; None when it has neither."""
    if not isinstance(container, dict):
        sys.exit("the container is not a JSON object (lights-owners.tf)")
    if not NAMES & set(container):
        return None
    if not NAMES <= set(container):
        sys.exit("the container has one of %s without the other (lights-owners.tf)" % " and ".join(sorted(NAMES)))
    bucket = container["LIGHTS_CLAIMS_BUCKET"]
    if not isinstance(bucket, str) or not re.fullmatch(r"dolphin-lights-claims-%s-[0-9]{12}" % site, bucket):
        sys.exit("LIGHTS_CLAIMS_BUCKET is not this site's bucket of records (lights-owners.tf)")
    key = container["LIGHTS_OWNERS_KEY"]
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
        sys.exit("LIGHTS_OWNERS_KEY is not 32 bytes as lowercase hex (lights-owners.tf)")
    if secret("lights/%s/owners" % site) != {"LIGHTS_OWNERS_KEY": key}:
        sys.exit("LIGHTS_OWNERS_KEY is not the one in lights/%s/owners. It is never replaced: find out which one the records were made with (lights-owners.tf)" % site)
    return container


def as_session(key, secret_key, token=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_ACCESS_KEY_ID=key, AWS_SECRET_ACCESS_KEY=secret_key, **({"AWS_SESSION_TOKEN": token} if token else {}))
    return env


def check(site):
    container = settings(site, secret("workers-%s/lights/terraform" % site))
    if container is None:
        sys.exit("the container has neither of the two names yet: apply first (lights-owners.tf)")
    if secret("lights/%s/owners" % site, SECOND_REGION) != {"LIGHTS_OWNERS_KEY": container["LIGHTS_OWNERS_KEY"]}:
        sys.exit("the replica in %s does not hold the same key" % SECOND_REGION)
    print("ok   the key is the same in the container, lights/%s/owners and its replica in %s" % (site, SECOND_REGION))

    # Administration's session first: what is written below must be removable.
    got, why = aws("sts", "assume-role", "--role-arn", DOLPHIN_ADMIN, "--role-session-name", "lights-owners-check")
    if why:
        sys.exit("no session of administration in the Dolphin account, so nothing was written: %s" % why)
    c = got["Credentials"]
    admin = as_session(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"])
    user = as_session(container["LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID"], container["LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY"])

    bucket_name = container["LIGHTS_CLAIMS_BUCKET"]
    bucket = ["--bucket", bucket_name, "--expected-bucket-owner", bucket_name.rsplit("-", 1)[1]]
    folder = "owners/check/"
    name = folder + datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H%M%S.json")
    failed = []

    def say(good, what, why=None):
        print("%s %s%s" % ("ok  " if good else "NO  ", what, "" if good else ": %s" % why))
        if not good:
            failed.append(what)

    def refused(what, code, *args):
        why = aws("s3api", *args, *bucket, "--key", name, env=user)[1]
        say(why == code, what, "S3 answered %s, not %s" % (why or "yes", code))

    with tempfile.TemporaryDirectory() as tmp:
        body, back = os.path.join(tmp, "body"), os.path.join(tmp, "back")
        with open(body, "w") as f:
            f.write('{"check":"lights-owners.py"}')
        once = ["--body", body, "--if-none-match", "*"]
        try:
            made, why = aws("s3api", "put-object", *bucket, "--key", name, *once, env=user)
            say(not why, "the site's user adds a record", why)
            if not why:
                _, why = aws("s3api", "get-object", *bucket, "--key", name, back, env=user)
                same = not why and open(back).read() == open(body).read()
                say(same, "it reads it", why or "not what was written")
                got, why = aws("s3api", "list-objects-v2", *bucket, "--prefix", "owners/", env=user)
                say(not why and name in [o["Key"] for o in got.get("Contents", [])], "it lists it", why or "not in the list")
                refused("writing it again is refused", "PreconditionFailed", "put-object", *once)
                refused("writing over it is refused", "AccessDenied", "put-object", "--body", body)
                refused("deleting it is refused", "AccessDenied", "delete-object")
                vid = made.get("VersionId")
                versioned = isinstance(vid, str) and bool(vid) and vid != "null"
                say(versioned, "the bucket is versioned", "put-object returned %r" % (vid,) if vid else "put-object returned no VersionId")
                if versioned:
                    refused("deleting its version is refused", "AccessDenied", "delete-object", "--version-id", vid)
                why = aws("s3api", "get-object", *bucket, "--key", name + ".none", back, env=user)[1]
                # The site takes a 404 for "not there", and any other answer for a failure.
                say(why == "NoSuchKey", "a record that isn't there is NoSuchKey (dolphin-labs' owner-rebuild counts on it)", "S3 answered %s" % (why or "yes"))
        finally:
            got, why = aws("s3api", "list-object-versions", *bucket, "--prefix", folder, env=admin)
            for v in [] if why else (got.get("Versions") or []) + (got.get("DeleteMarkers") or []):
                why = why or aws("s3api", "delete-object", *bucket, "--key", v["Key"], "--version-id", v["VersionId"], env=admin)[1]
            if not why:
                got, why = aws("s3api", "list-object-versions", *bucket, "--prefix", folder, env=admin)
                why = why or ("something is left" if got.get("Versions") or got.get("DeleteMarkers") else None)
            say(not why, "administration removed what this wrote (%s)" % folder, why)
    if failed:
        sys.exit("%d of the checks failed" % len(failed))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("loaded", "check") or sys.argv[2] not in ("stage", "prod"):
        sys.exit(__doc__)
    if sys.argv[1] == "check":
        check(sys.argv[2])
    else:
        raw = os.environ.get("MANAGED")
        if raw is None:
            sys.exit("MANAGED is not set")
        try:
            managed = json.loads(raw)
        except ValueError:
            sys.exit("managed: not JSON")
        if not isinstance(managed, dict):
            sys.exit("managed: not a JSON object")
        settings(sys.argv[2], managed)
