"""Tell of changes to Family production at Cloudflare that are not a release (family-prod-change-watch.tf).

One function reads the last hour of the Cloudflare account's audit log (v2, GET /accounts/<id>/logs/audit) every 5
minutes; a second ({"check": "daily"}) reads the last 48 hours once a day. Each counts the writes, successful or refused,
to what AREAS and the Workers in WORKERS cover, and to any part of the account that is not in NOT_WATCHED (with
EVERY_WRITE, to anything). A write is any method but GET, HEAD and OPTIONS. A read of the token of a tunnel in TUNNELS
counts too, except by ADMIN_TOKEN_ID. The only writes left out are a release's own calls on its own Worker
(RELEASE_CALLS), made by the token RELEASE_TOKENS names for that Worker, known by its immutable id.

Each entry it counts is told once, and what was told is kept in the table STATE_TABLE. A run takes an entry there before it
sends it, so that two runs side by side do not both send it, and marks it told only once a message that carries it has gone:
  - at once, by mail and by Telegram, each sent here, so that one failing leaves the other;
  - but a change in the zone or in Access that shows it is not production's (not_productions) goes in one mail a day,
    by number and kind.
A message has the area, what was done, when and whether a person or a token did it. The rest goes to this function's log.

A run that read its whole window puts Changes (what is told at once) in the namespace Family/ProdChangeWatch, and with it
Looked (1) from the 5-minute run or DailyLooked (1) from the daily one. A message that could not be sent puts NotSent. A read that fails or is partial raises, and
so does a message that could not be sent.
"""
import fnmatch
import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

NAMESPACE = "Family/ProdChangeWatch"
TIMEOUT = 10
READ_METHODS = ("GET", "HEAD", "OPTIONS")
USER_AGENT = "family-prod-change-watch"
RUNS = {"recent": {"minutes": 60, "pages": 20}, "daily": {"minutes": 48 * 60, "pages": 200}}
KEEP_SECONDS = 7 * 86400
# How long a run holds an entry that it is sending: longer than a function may run.
HELD_SECONDS = 360
# Changes in one message: few enough that no message is cut. What is over goes in more messages.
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
# The parts of /accounts/<id>/<part>/ that are known and not watched. Any other part that AREAS does not have is UNPLACED.
NOT_WATCHED = ("ai", "ai-gateway", "d1", "hyperdrive", "images", "pages", "queues", "storage", "stream", "vectorize")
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
          "token": "token", "groups": "group", "service_tokens": "service token", "identity_providers": "identity provider", "members": "member"}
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
        # A tunnel's token lets its holder serve the tunnel's names.
        of_tunnel = segments[:1] == ["accounts"] and segments[2:3] == ["cfd_tunnel"] and segments[4:] == ["token"]
        return "tunnels" if of_tunnel and segments[3] in watched["tunnels"] else None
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
            area = AREAS.get(top, None if top in NOT_WATCHED else UNPLACED)
    elif segments[:1] == ["zones"]:
        # With no id, a zone is being made.
        area = ZONE if len(segments) == 1 or segments[1] in watched["zones"] else None
    elif segments[:1] == ["certificates"]:
        area = "certificates"
    elif not segments:
        area = ZONE if zone_id in watched["zones"] else None if zone_id else UNPLACED
    else:
        area = UNPLACED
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


def admin_read(entry, token_id):
    """Whether the entry is a read by the token that this repository applies with."""
    try:
        reads, actor = read(entry)[3], part(entry, "actor")
    except (AttributeError, TypeError, ValueError):
        return False
    return bool(reads and token_id and actor.get("context") == "api_token" and actor.get("token_id") == token_id)


def counted(entries, watched, tokens, admin=""):
    """(entry, area) for each entry that counts."""
    judged = ((e, judge(e, watched)) for e in entries)
    return [(e, area) for e, area in judged if area and not release_call(e, tokens) and not admin_read(e, admin)]


def hostnames(entry, segments):
    """The hostnames that the entry's request and response show."""
    found = []
    for side in ("request", "response"):
        body = field(entry, "resource", side)
        if isinstance(body, dict) and isinstance(body.get("result"), dict):
            body = body["result"]
        if not isinstance(body, dict):
            continue
        values = [body.get("domain"), body.get("hostname"), body.get("pattern")]
        if "dns_records" in segments:
            values.append(body.get("name"))
        if isinstance(body.get("self_hosted_domains"), list):
            values += body["self_hosted_domains"]
        if isinstance(body.get("destinations"), list):
            values += [d.get("uri") for d in body["destinations"] if isinstance(d, dict)]
        found += [_normalize_host(v) for v in values if isinstance(v, str) and v.strip()]
    return found


def _normalize_host(value):
    v = value.strip()
    if "://" in v:
        v = v.split("://", 1)[1]
    elif v.startswith("//"):
        v = v[2:]
    for sep in ("/", "?", "#"):
        v = v.split(sep, 1)[0]
    if v != "@" and "@" in v:
        v = v.rsplit("@", 1)[1]
    if not v.startswith("[") and ":" in v:
        v = v.split(":", 1)[0]
    return v.strip().lower().rstrip(".")


def touches(name, host):
    """Whether a name that an entry shows, with its zone or without, is production's `host`, under it or above it."""
    if not name or name == "@":
        return True
    labels = host.split(".")
    # Under: ends with the host's first label, or first two, and so on. A host of two labels is a zone's own name, which
    # every name in the zone is under: it covers only itself.
    under = len(labels) > 2 and any(name.endswith("." + ".".join(labels[:n])) for n in range(1, len(labels) + 1))
    # The same or above: a run of the host's own labels. A name with "*" covers others.
    return under or f".{name}." in f".{host}." or fnmatch.fnmatchcase(host, name)


def not_productions(entry, area, prod):
    """Whether a change in the zone or in Access shows that it is not production's. When it does not show, it is taken
    to be. `prod` has production's hostnames, and the ids of its Access applications, policies and groups."""
    if area not in (ZONE, "Access"):
        return False
    try:
        method, segments, _, _ = read(entry)
        shown = hostnames(entry, segments)
    except (AttributeError, TypeError, ValueError):
        return False
    if any(touches(h, p) for h in shown for p in prod["hosts"]):
        return False
    another_name = bool(shown and prod["hosts"])
    if "access" in segments:
        rest = segments[segments.index("access") + 1:]
        if any(prod.get(kind) and name in prod[kind] for kind, name in zip(rest, rest[1:])):
            return False
        if rest[:1] not in (["apps"], ["policies"], ["groups"]):
            return False
        # A change to an application itself may give it another name: it waits only if it shows one that is not production's.
        if rest[:1] == ["apps"] and len(rest) == 2 and method != "DELETE":
            return method in ("PUT", "PATCH", "POST") and another_name and bool(prod["apps"])
        if len(rest) > 1:
            return bool(prod[rest[0]])
        return rest == ["apps"] and method == "POST" and another_name
    # Only a new record or route shows all it is about: a change to one that exists does not say what it was.
    made = method == "POST" and segments[:1] == ["zones"] and segments[2:] in (["dns_records"], ["workers", "routes"])
    return made and another_name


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


def kind(entry, area):
    """What a message says of a change, but for its time: nothing of the entry's own words, addresses, ids or path."""
    who = {"api_token": "by a token", "oauth": "by a token", "api_key": "by a person", "dash": "by a person"}
    try:
        thing = next((THINGS[s] for s in reversed(read(entry)[1]) if s in THINGS), "")
    except (AttributeError, TypeError, ValueError):
        thing = ""
    did = field(entry, "action", "type")
    did = {"create": "create", "update": "update", "delete": "delete", "view": "read"}.get(str(did), "write")
    refused = ", not successful" if field(entry, "action", "result") not in (None, "success") else ""
    return (f"{area}: {' '.join(filter(None, [thing, did]))}, "
            f"{who.get(str(field(entry, 'actor', 'context')), 'by an unknown caller')}{refused}")


def line(entry, area):
    when = str(field(entry, "action", "time") or "")
    when = when[:16].replace("T", " ") + " UTC" if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d.*", when) else "time unknown"
    return f"- {kind(entry, area)}, {when}"


def message(found):
    return "\n".join([f"Family production: {len(found)} change(s) at Cloudflare outside a release",
                      *(line(e, area) for e, area in found)])


def digest(found):
    kinds = Counter(kind(e, area) for e, area in found)
    return "\n".join([f"Family production: {len(found)} other change(s) in the zone and Access, not naming production",
                      *(f"- {n} x {what}" for what, n in sorted(kinds.items()))])


class Told:
    """What has been told or is being told, one item for each way of telling and entry. An item with `held` is not told:
    a run holds it until then."""

    def __init__(self, db, table, now):
        self.db, self.table, self.now = db, table, int(now.timestamp())

    def key(self, way, entry):
        return {"S": f"{way}#{entry_id(entry)}"}

    def put(self, way, entry, held=None, **more):
        item = {"id": self.key(way, entry), "expires": {"N": str(self.now + KEEP_SECONDS)}}
        if held is not None:
            item["held"] = {"N": str(held)}
        self.db.put_item(TableName=self.table, Item=item, **more)

    def new(self, way, found):
        items = ((e, a, self.db.get_item(TableName=self.table, Key={"id": self.key(way, e)}, ConsistentRead=True).get("Item"))
                 for e, a in found)
        return [(e, a) for e, a, item in items if item is None or "held" in item]

    def take(self, way, entry):
        """Whether this run may send the entry now."""
        try:
            self.put(way, entry, held=self.now + HELD_SECONDS, ConditionExpression="attribute_not_exists(id) OR held < :now",
                     ExpressionAttributeValues={":now": {"N": str(self.now)}})
        except Exception as error:  # noqa: BLE001
            if getattr(error, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def give_back(self, way, found):
        for e, _ in found:
            self.put(way, e, held=0)

    def add(self, way, found):
        for e, _ in found:
            self.put(way, e)


def telegram(text, secrets, secret_id, opener):
    value = json.loads(secrets.get_secret_value(SecretId=secret_id)["SecretString"])
    token, chat = str(value.get("bot_token") or "").strip(), str(value.get("chat_id") or "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?\d+", chat):
        raise RuntimeError("the Telegram secret is not whole")
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", method="POST",
                                     data=json.dumps({"chat_id": chat, "text": text}).encode(),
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
    found = counted(entries, watched, tokens, env["ADMIN_TOKEN_ID"])
    prod = {name: set(json.loads(env[name.upper()])) for name in ("hosts", "apps", "policies", "groups")}
    prod["hosts"] = {h.lower() for h in prod["hosts"]}
    others = [(e, a) for e, a in found if not_productions(e, a, prod)]
    at_once = [(e, a) for e, a in found if not not_productions(e, a, prod)]

    told = Told(db, env["STATE_TABLE"], now)
    def mail(subject, text):
        sns.publish(TopicArn=env["TOPIC_ARN"], Subject=subject, Message=text)

    # Each way of telling: the name it is remembered by, what it has to say, how many go in one message (the day's mail is
    # by number and kind, and has them all), and how it sends them.
    ways = [
        ("mail", at_once, LINES, lambda some: mail("Family production changed outside a release", message(some))),
        ("telegram", at_once, LINES, lambda some: telegram(message(some), secrets, env["TELEGRAM_SECRET"], telegram_opener)),
    ]
    if run == "daily":
        ways.append(("daily", others, max(len(others), 1),
                     lambda some: mail("Family production: the day's other changes", digest(some))))
    ways = [(name, told.new(name, some), size, send) for name, some, size, send in ways]
    for entry, area in {entry_id(e): (e, a) for _, some, _, _ in ways for e, a in some}.values():
        actor = {k: field(entry, "actor", k) for k in ("type", "context", "token_name", "token_id", "email")}
        print(json.dumps({"change_outside_release": {
            "area": area, "id": entry_id(entry), "time": field(entry, "action", "time"),
            "result": field(entry, "action", "result"), "method": field(entry, "raw", "method"),
            "uri": field(entry, "raw", "uri"), **actor}}))

    def put(*metrics):
        cloudwatch.put_metric_data(Namespace=NAMESPACE, MetricData=[
            {"MetricName": name, "Value": value, "Unit": "Count"} for name, value in metrics])

    # A daily run tells what came late; the alarm has had the rest.
    changes = len({entry_id(e) for name, some, _, _ in ways if name != "daily" for e, _ in some}) if run == "daily" else len(at_once)
    put(("Changes", changes), ("Looked" if run == "recent" else "DailyLooked", 1))

    failed = []
    for name, some, size, send in ways:
        try:
            for start in range(0, len(some), size):
                batch = [(e, a) for e, a in some[start:start + size] if told.take(name, e)]
                if not batch:
                    continue
                try:
                    send(batch)
                except Exception:
                    told.give_back(name, batch)
                    raise
                told.add(name, batch)
        except Exception as error:  # noqa: BLE001 - the other ways are still tried; what was not sent goes another run
            print(json.dumps({"not_sent": name, "error": type(error).__name__}))
            failed.append(name)
    if failed:
        put(("NotSent", len(failed)))
        raise RuntimeError("not sent: " + " and ".join(failed))
    return {"entries": len(entries), "outside_release": len(found)}


def handler(event, context):
    import boto3

    run = "daily" if event.get("check") == "daily" else "recent"
    return watch(run, *(boto3.client(name) for name in ("secretsmanager", "cloudwatch", "dynamodb", "sns")))
