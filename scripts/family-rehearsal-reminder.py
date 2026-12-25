"""Once a day: is the rehearsal of Family's restore still there after the day it was to be gone (family-rehearsal.tf)?

It looks at the one public document that the rehearsal's directory answers with for as long as it is there, and is told by Terraform
how much of the AWS side is. From that day on it names what is left, daily, until nothing is. It deletes nothing.

"Gone" has to be seen: the zone's login answers for an address that nobody has. Every other answer, or none, is told as not known.
"""

from datetime import date, datetime, timezone
import json
import os
import urllib.error
import urllib.request

DOCUMENT = "/aws-federation/.well-known/openid-configuration"
LOGIN = ".cloudflareaccess.com/cdn-cgi/access/login/"
AWS_SIDE = {
    "all": "at AWS all of it: the sign-in, the keys, the tables and the store for its copies",
    "no-sign-in": "at AWS the keys, the tables and the store for its copies (its sign-in is gone)",
    "none": None,
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def ask(host):
    """(status, where it points, the first of its text)."""
    request = urllib.request.Request(f"https://{host}{DOCUMENT}", headers={"User-Agent": "family-rehearsal-reminder"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as answer:
            return answer.status, "", answer.read(65536)
    except urllib.error.HTTPError as answer:
        return answer.code, answer.headers.get("Location") or "", b""


def directory(host, asked=ask):
    """there, gone or unknown."""
    try:
        status, to, text = asked(host)
        if status == 200 and json.loads(text).get("issuer") == f"https://{host}/aws-federation":
            return "there"
        if status == 302 and to.startswith("https://") and f"{LOGIN}{host}" in to:
            return "gone"
    except (OSError, ValueError, AttributeError):
        pass
    return "unknown"


def message(until, today, aws_side, seen, host):
    """What to tell the owner, or None: before the day, and once nothing is left."""
    if today < until:
        return None
    left = [{"there": f"its directory, at {host}", "gone": None, "unknown": f"perhaps its directory: {host} gave no clear answer"}[seen], AWS_SIDE[aws_side]]
    left = [one for one in left if one]
    if not left:
        return None
    day = "today" if today == until else f"on {until:%B} {until.day}, {(today - until).days} day{'s' if (today - until).days > 1 else ''} ago"
    return ("The trial copy for Family's restore was to be gone " + day + ".\nStill there: " + "; ".join(left) + ".\n"
            "It holds made-up households only. Nothing deletes itself, so somebody has to: the order is at the top of family-rehearsal.tf in ejc3/aws.\n"
            "This comes daily until it is gone.")


def handler(_event, _context, now=None, asked=ask, publish=None):
    today = (now or datetime.now(timezone.utc)).date()
    seen = directory(os.environ["HOST"], asked)
    text = message(date.fromisoformat(os.environ["UNTIL"]), today, os.environ["AWS_SIDE"], seen, os.environ["HOST"])
    print(json.dumps({"directory": seen, "aws": os.environ["AWS_SIDE"], "told": bool(text)}))
    if text:
        if publish is None:
            import boto3
            publish = boto3.client("sns").publish
        publish(TopicArn=os.environ["TOPIC"], Subject="Family's trial copy is still there", Message=text)
