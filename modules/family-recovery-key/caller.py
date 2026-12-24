"""Which task is calling the handing-out function (dolphin-labs docs/family/RESTORE-RUNNER.md, "The recovery key", "Who is
calling"). It returns the task's full ARN, or raises Refused.

The task signs a GetCallerIdentity request. This builds the address itself, sends the task's signature there and reads who AWS
says signed it. A task's session is named after the task (seen in the practice trial, ejc3/aws#1588), so the task's ARN is
built from AWS's answer alone, never from anything the caller says.
"""

from datetime import datetime, timezone
import json
import os
import re
import urllib.request
from xml.etree import ElementTree

BODY = b"Action=GetCallerIdentity&Version=2011-06-15"
OLDEST = 60  # seconds a signed request is good
AHEAD = 5  # seconds that two of AWS's clocks may be apart
OURS = ("x-family-restore-function", "x-family-restore-purpose", "x-family-restore-request")
TAKEN = frozenset(("authorization", "content-type", "x-amz-date", "x-amz-security-token", *OURS))
NAMESPACE = "{https://sts.amazonaws.com/doc/2011-06-15/}"
TASK_ID = re.compile(r"[0-9a-f]{32}")


class Refused(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def send(url, headers):
    """The answer's status and body. A redirect is not followed, so the signature goes nowhere else."""
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, data=BODY, headers=headers, method="POST"), timeout=10) as answer:
            return answer.status, answer.read(65536)
    except urllib.error.HTTPError as error:
        return error.code, b""


def checked(request, purpose, name, now):
    """The headers to send on, or Refused. Each of ours is there once, however it might be spelt, and under the signature."""
    if not isinstance(request, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in request.items()):
        raise Refused("the signed request does not read")
    # lower case only, so that no header can be there twice under two spellings
    if not set(request) <= TAKEN:
        raise Refused("the signed request has a header that is not taken")
    if any("\r" in v or "\n" in v for v in request.values()):
        raise Refused("the signed request does not read")
    found = re.fullmatch(r"AWS4-HMAC-SHA256 Credential=[^,\s]+, SignedHeaders=([a-z0-9;-]+), Signature=[0-9a-f]+",
                         request.get("authorization", ""))
    if not found:
        raise Refused("the signed request does not read")
    signed = found.group(1).split(";")
    if len(set(signed)) != len(signed) or not {"host", "x-amz-date", *OURS} <= set(signed):
        raise Refused("what has to be signed is not")
    if request.get("x-family-restore-function") != name or request.get("x-family-restore-purpose") != purpose:
        raise Refused("it was signed for another function or purpose")
    try:
        at = datetime.strptime(request["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (KeyError, ValueError):
        raise Refused("the signed request has no date") from None
    if not now - OLDEST <= at <= now + AHEAD:
        raise Refused("the signed request is too old, or from a time still to come")
    return request


def task(request, purpose, function_arn, now, cluster=None, programs=None, ask=send):
    cluster = cluster or os.environ["CLUSTER"]
    programs = programs or json.loads(os.environ["PROGRAMS"])
    region, name = function_arn.split(":")[3], function_arn.split(":")[6]
    headers = checked(request, purpose, name, now)
    status, body = ask(f"https://sts.{region}.amazonaws.com/", headers)
    if status != 200:
        raise Refused("AWS does not take that signature")
    try:
        said = ElementTree.fromstring(body).find(f"{NAMESPACE}GetCallerIdentityResult/{NAMESPACE}Arn").text
        found = re.fullmatch(r"arn:aws:sts::(\d{12}):assumed-role/([A-Za-z0-9+=,.@_-]{1,64})/([^/]+)", said)
        account, role, session = found.groups()
    except (ElementTree.ParseError, AttributeError, TypeError):
        raise Refused("what AWS answered does not read") from None
    # the role of a restore program that may ask for this purpose, in the account and Region of the restores' cluster
    roles = {p["role"] for p in programs.values() if purpose in p["purposes"]}
    if f"arn:aws:iam::{account}:role/{role}" not in roles:
        raise Refused("who signed is no restore program's task")
    _, _, _, place, owner, resource = cluster.split(":", 5)
    if (place, owner) != (region, account) or not TASK_ID.fullmatch(session):
        raise Refused("who signed is no task of the restores' cluster")
    return f"arn:aws:ecs:{region}:{account}:task/{resource.split('/', 1)[1]}/{session}"
