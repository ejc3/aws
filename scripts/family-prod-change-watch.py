"""Tell of changes to Family production at Cloudflare that are not a release (family-prod-change-watch.tf).

Every 5 minutes it reads the last hour of the Cloudflare account's audit log (v2, GET /accounts/<id>/logs/audit), and once
a day ({"check": "daily"}) the last 48 hours. It counts the writes, successful or refused, to what AREAS and the Workers
in WORKERS cover (with EVERY_WRITE, to anything). A write is any method but GET, HEAD and OPTIONS. The only writes left
out are a release's own calls on its own Worker (RELEASE_CALLS), made by the token RELEASE_TOKENS names for that Worker,
known by its immutable id.

Each entry it counts is told once by mail and once by Telegram, each sent here, so that one failing leaves the other; what
was told is kept in the table STATE_TABLE. A message has the area, what was done, the time and whether a person or a token did it. The
rest goes to this function's log only.

A run that read its whole window puts Changes in the namespace Family/ProdChangeWatch, and the 5-minute run Looked (1) too.
A read that fails or is partial raises, and so does a message that could not be sent.
"""
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

NAMESPACE = "Family/ProdChangeWatch"
TIMEOUT = 10
READ_METHODS = ("GET", "HEAD", "OPTIONS")
USER_AGENT = "family-prod-change-watch"
RUNS = {"recent": {"minutes": 60, "pages": 20}, "daily": {"minutes": 48 * 60, "pages": 200}}
KEEP_SECONDS = 7 * 86400
LINES = 20

# What is watched besides the Workers in WORKERS, by the part of /accounts/<id>/<part>/... that a write names.
ACCOUNT = "account members, tokens, sign-in, settings or logs"
AREAS = {
    "access": "Access",
    **{p: ACCOUNT for p in ("members", "roles", "iam", "tokens", "sso_connectors", "logpush", "logs", "audit_logs")},
    **{p: "tunnels" for p in ("cfd_tunnel", "tunnels", "warp_connector", "teamnet")},
    **{p: "rules" for p in ("rulesets", "rules")},
    **{p: "certificates" for p in ("certificates", "mtls_certificates", "ssl")},
    "email": "mail routing",
    "load_balancers": "load balancing",
    "registrar": "domain registration",
    "r2": "the file store",
}
ZONE = "a zone: DNS, routes, rules, certificates, scripts, mail or settings"
UNPLACED = "an entry that cannot be placed"
UNNAMED = "a Worker the entry does not name"
# Parts of /accounts/<id>/workers/ that change nothing watched.
NOT_WATCHED_WORKERS = ("account-settings", "assets", "dispatch")
LOG_READS = ("keys", "query", "values")
# What a release calls on its own Worker: the method and what follows /workers/scripts/<name>/.
RELEASE_CALLS = {("PUT", ""), ("POST", "versions"), ("POST", "deployments"), ("POST", "assets-upload-session"),
                 ("POST", "subdomain"), ("PUT", "schedules"), ("PATCH", "script-settings")}
# What a message calls the thing written, by the last of these parts that the path has.
THINGS = {"versions": "version", "deployments": "deployment", "secrets": "secret", "secrets-bulk": "secret", "tails": "live log session",
          "subdomain": "workers.dev address", "schedules": "schedule", "settings": "setting", "script-settings": "setting",
          "dns_records": "DNS record", "routes": "route", "rulesets": "ruleset", "apps": "application", "policies": "policy",
          "groups": "group", "service_tokens": "service token", "identity_providers": "identity provider", "members": "member"}
UUID = re.compile(r"[0-9a-f]{32}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def part(entry, name):
    value = entry.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} is not an object")
    return value


def read(entry):
    """(method, path segments, the entry's zone id, whether it only reads)."""
    raw, action, zone = (part(entry, n) for n in ("raw", "action", "zone"))
    method = (raw.get("method") or "").upper()
    segments = [urllib.parse.unquote(s) for s in urllib.parse.urlsplit(raw.get("uri") or "").path.split("/") if s]
    if segments[:2] == ["client", "v4"]:
        segments = segments[2:]
    reads = method in READ_METHODS or (not method and action.get("type") == "view")
    return method, segments, zone.get("id"), reads


def worker_area(rest, watched):
    """The area of /accounts/<id>/workers/<rest>, or None."""
    kind, name = (rest + [None, None])[:2]
    if kind in ("scripts", "services", "workers"):
        # The /workers/workers/ routes take an id as well as a name, and an id says nothing about which Worker.
        if name is None or (kind == "workers" and UUID.fullmatch(name.lower())):
            return UNNAMED
        return f"Worker {name.lower()}" if name.lower() in watched["workers"] else None
    if kind == "durable_objects":
        namespace = rest[2] if rest[1:2] == ["namespaces"] and len(rest) > 2 else None
        if namespace and watched["namespaces"] and namespace not in watched["namespaces"]:
            return None
        return "stored data (Durable Objects)"
    if kind == "observability":
        return None if name == "telemetry" and rest[2:3] and rest[2] in LOG_READS else "Worker logs"
    if kind == "domains":
        return "custom domains"
    if kind == "subdomain":
        return "the workers.dev address"
    return None if kind in NOT_WATCHED_WORKERS else UNNAMED


def judge(entry, watched):
    """The area that a counted write is in, or None."""
    try:
        _, segments, zone_id, reads = read(entry)
    except (AttributeError, TypeError, ValueError):
        return UNPLACED
    if reads:
        return None
    area = None
    if segments[:1] == ["accounts"]:
        top, rest = (segments[2:3] or [None])[0], segments[3:]
        if top is None:
            area = ACCOUNT
        elif top == "workers":
            area = worker_area(rest, watched)
        elif top == "r2" and rest[:1] == ["buckets"] and rest[1:] and watched["buckets"] and rest[1] not in watched["buckets"]:
            area = None
        elif top == "cfd_tunnel" and rest and watched["tunnels"] and rest[0] not in watched["tunnels"]:
            area = None
        else:
            area = AREAS.get(top)
    elif segments[:1] == ["zones"]:
        # With no id, a zone is being made.
        area = ZONE if len(segments) == 1 or segments[1] in watched["zones"] else None
    elif segments[:1] == ["certificates"]:
        area = "certificates"
    elif not segments:
        area = ZONE if zone_id in watched["zones"] else None if zone_id else UNPLACED
    if not area and zone_id in watched["zones"]:
        area = ZONE
    if not area and watched["every"]:
        area = "the account"
    return area


def release_call(entry, tokens):
    """Whether the entry is a release's own call on its own Worker. `tokens` is Worker name -> release token id."""
    try:
        method, segments, _, _ = read(entry)
        actor = part(entry, "actor")
    except (AttributeError, TypeError, ValueError):
        return False
    if actor.get("context") != "api_token" or not actor.get("token_id") or segments[:1] != ["accounts"]:
        return False
    rest = segments[2:]
    if method == "POST" and rest == ["workers", "assets", "upload"]:
        return actor["token_id"] in tokens.values()
    if rest[:2] != ["workers", "scripts"] or len(rest) < 3 or tokens.get(rest[2].lower()) != actor["token_id"]:
        return False
    return (method, "/".join(rest[3:])) in RELEASE_CALLS


def counted(entries, watched, tokens):
    """(entry, area) for each entry that counts."""
    judged = ((e, judge(e, watched)) for e in entries)
    return [(e, area) for e, area in judged if area and not release_call(e, tokens)]


def audit_entries(account, token, since, before, pages, opener):
    entries, cursor = [], None
    for _ in range(pages):
        query = {"since": since, "before": before, "limit": "1000"}
        if cursor:
            query["cursor"] = cursor
        url = f"https://api.cloudflare.com/client/v4/accounts/{account}/logs/audit?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT})
        with opener(request, timeout=TIMEOUT) as response:
            body = json.loads(response.read())
        if not isinstance(body, dict) or body.get("success") is not True or not isinstance(body.get("result"), list):
            raise RuntimeError("audit log read failed: " + str(body.get("errors") if isinstance(body, dict) else body)[:500])
        entries += body["result"]
        cursor = (body.get("result_info") or {}).get("cursor")
        if not cursor:
            return entries
    raise RuntimeError(f"audit log has more than {pages} pages in the window; not counting a partial read")


def field(entry, name, key):
    value = entry.get(name) if isinstance(entry, dict) else None
    return value.get(key) if isinstance(value, dict) else None


def entry_id(entry):
    value = entry.get("id") if isinstance(entry, dict) else None
    return value if isinstance(value, str) and value else hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


def line(entry, area):
    """One change as a message says it: no address, token id or path, and nothing of the entry's but its time."""
    who = {"api_token": "by a token", "oauth": "by a token", "api_key": "by a person", "dash": "by a person"}
    when = str(field(entry, "action", "time") or "")
    when = when[:16].replace("T", " ") + " UTC" if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d.*", when) else "time unknown"
    refused = ", not successful" if field(entry, "action", "result") not in (None, "success") else ""
    try:
        thing = next((THINGS[s] for s in reversed(read(entry)[1]) if s in THINGS), "")
    except (AttributeError, TypeError, ValueError):
        thing = ""
    kind = field(entry, "action", "type")
    done = " ".join(filter(None, [thing, kind if kind in ("create", "update", "delete") else "write"]))
    return f"- {area}: {done}, {who.get(field(entry, 'actor', 'context'), 'by an unknown caller')}, {when}{refused}"


def message(found):
    more = [f"- and {len(found) - LINES} more"] if len(found) > LINES else []
    return "\n".join([f"Family production: {len(found)} change(s) at Cloudflare outside a release",
                      *(line(e, area) for e, area in found[:LINES]), *more])


class Told:
    """What has been told, one item for each channel and entry."""

    def __init__(self, db, table, now):
        self.db, self.table, self.now = db, table, now

    def new(self, channel, found):
        return [(e, a) for e, a in found if "Item" not in self.db.get_item(
            TableName=self.table, Key={"id": {"S": f"{channel}#{entry_id(e)}"}}, ConsistentRead=True)]

    def add(self, channel, found):
        for e, _ in found:
            self.db.put_item(TableName=self.table, Item={"id": {"S": f"{channel}#{entry_id(e)}"},
                                                         "expires": {"N": str(int(self.now.timestamp()) + KEEP_SECONDS)}})


def telegram(text, secrets, secret_id, opener):
    value = json.loads(secrets.get_secret_value(SecretId=secret_id)["SecretString"])
    token, chat = str(value.get("bot_token") or "").strip(), str(value.get("chat_id") or "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?\d+", chat):
        raise RuntimeError("the Telegram secret is not whole")
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", method="POST",
                                     data=json.dumps({"chat_id": chat, "text": text[:4000]}).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with opener(request, timeout=TIMEOUT) as response:
            response.read()
    except Exception as error:  # noqa: BLE001 - it may carry the URL, and with it the token
        raise RuntimeError(f"Telegram did not take the message: {type(error).__name__}") from None


def watch(run, secrets, cloudwatch, db, sns, now=None, opener=urllib.request.urlopen, telegram_opener=urllib.request.urlopen):
    env = os.environ
    watched = {name: set(json.loads(env[name.upper()])) for name in ("workers", "zones", "tunnels", "buckets", "namespaces")}
    watched["workers"] = {w.lower() for w in watched["workers"]}
    watched["every"] = env["EVERY_WRITE"] == "true"
    if not watched["workers"]:
        raise ValueError("no Worker is named")
    tokens = {w.lower(): t for w, t in json.loads(env["RELEASE_TOKENS"]).items()}
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(minutes=RUNS[run]["minutes"])
    token = secrets.get_secret_value(SecretId=env["CF_TOKEN_SECRET"])["SecretString"].strip()
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    entries = audit_entries(env["CF_ACCOUNT_ID"], token, since.strftime(stamp), now.strftime(stamp), RUNS[run]["pages"], opener)
    found = counted(entries, watched, tokens)

    told = Told(db, env["STATE_TABLE"], now)
    channels = {
        "mail": lambda text: sns.publish(TopicArn=env["TOPIC_ARN"], Subject="Family production changed outside a release", Message=text),
        "telegram": lambda text: telegram(text, secrets, env["TELEGRAM_SECRET"], telegram_opener),
    }
    new = {channel: told.new(channel, found) for channel in channels}
    for entry, area in {entry_id(e): (e, area) for some in new.values() for e, area in some}.values():
        actor = {k: field(entry, "actor", k) for k in ("type", "context", "token_name", "token_id", "email")}
        print(json.dumps({"change_outside_release": {
            "area": area, "id": entry_id(entry), "time": field(entry, "action", "time"),
            "result": field(entry, "action", "result"), "method": field(entry, "raw", "method"),
            "uri": field(entry, "raw", "uri"), **actor}}))

    # A daily run tells what came late; the alarm has had the rest.
    changes = len({entry_id(e) for some in new.values() for e, _ in some}) if run == "daily" else len(found)
    metrics = [{"MetricName": "Changes", "Value": changes, "Unit": "Count"}]
    if run == "recent":
        metrics.append({"MetricName": "Looked", "Value": 1, "Unit": "Count"})
    cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=metrics)

    failed = []
    for channel, send in channels.items():
        if not new[channel]:
            continue
        try:
            send(message(new[channel]))
            told.add(channel, new[channel])
        except Exception as error:  # noqa: BLE001 - the other channel is still tried
            print(json.dumps({"not_sent": channel, "error": type(error).__name__}))
            failed.append(channel)
    if failed:
        raise RuntimeError("not sent by " + " and ".join(failed))
    return {"entries": len(entries), "outside_release": len(found)}


def handler(event, context):
    import boto3

    run = "daily" if event.get("check") == "daily" else "recent"
    return watch(run, *(boto3.client(name) for name in ("secretsmanager", "cloudwatch", "dynamodb", "sns")))
