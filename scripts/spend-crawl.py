"""spend-crawl: every 15 minutes, what we spend on things billed by the minute (or second, or hour), with dimensions.
See spend-crawl.tf for why and for where everything lives.

Each source uses the provider's own BILLING data where one exists, and says which in every row's `basis`:

  run-cloud     billed           GET /run-cloud/usage: cumulative seconds and costUsd per meter (simulator.ios,
                                 simulator.android, compute.*). Each crawl takes the change since the last one, then
                                 shares it among the sessions and sandboxes that ran in the window (by seconds), for
                                 their names and tags. The shares always add up to the meter's change exactly.
  browserbase   billed-quantity  GET /v1/projects/{id}/usage: cumulative browser minutes and proxy bytes. The API gives
                                 no dollars, so the change is priced at our plan's rates (BROWSERBASE_USD_PER_MINUTE,
                                 BROWSERBASE_USD_PER_GB) and shared among the sessions that ran in the window.
  github        billed           GET /organizations/{org}|/users/{user}/settings/billing/usage?year&month&day for today
                                 and yesterday (UTC): netAmount per product, SKU and repository. Day granularity: each
                                 crawl REPLACES those two days. Inert until spend-crawl/github holds a token.
  aws-cur       billed           The CUR 2.0 Data Export this stack delivers into its own bucket (hourly, resource
                                 level, every account in the organization, cost allocation tags). Read only when its
                                 Manifest.json changes (AWS refreshes it at least daily); each read REPLACES that
                                 billing period's hours.
  aws-estimate  estimate         The fallback for the hours the export has not settled yet: every EC2 instance in this
                                 account that ran in the window (running, or stopped/terminated within the last hour,
                                 which DescribeInstances still lists), times its spot price (DescribeSpotPriceHistory)
                                 or on-demand list price (Price List API). Used only for hours after `cur_through`.

Storage (S3, BUCKET):
  state/state.json.gz           the crawler's memory: counters, hourly/quarter-hour/daily aggregates, the export's
                                fingerprint, price cache. Read and rewritten every crawl (the function's reserved
                                concurrency is 1, so there is one writer).
  raw/date=YYYY-MM-DD/HHMMSSZ.jsonl.gz
                                every row this crawl produced, with the per-session and per-run detail (session id,
                                CI job id, region) that the aggregates drop.
  rollup/latest.json            the compact view the dashboard reads (schema below, ROLLUP_SCHEMA).

Metrics (namespace METRIC_NAMESPACE, kept small: each dimension value is a billed custom metric): SpendUSD (no
dimension, and by Service) for this crawl's window from the real-time sources, ActiveUnits by Service, SourceUp by
Source.

Every secret is read on each run and never printed; every line printed, error raised and object written has each
secret replaced by [redacted]. run.cloud's session `url` carries a viewer token and is never read into a row.
HTTP is urllib; boto3 (in the Lambda runtime) does AWS.
"""
import calendar
import csv
import datetime
import gzip
import io
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

ROLLUP_SCHEMA = 1
USER_AGENT = "spend-crawl/1"  # Cloudflare in front of api.run.cloud refuses Python-urllib's default (2026-11-24)
REQUEST_TIMEOUT = 30
MAX_PAGES = 50

QUARTER = 900
HOUR = 3600
DAY = 86400
KEEP_HOURS = 33 * 24          # hourly aggregates: the 30-day view plus a margin
KEEP_QUARTERS = 26 * 4        # quarter-hour aggregates: the 24-hour view plus a margin
KEEP_DAYS = 33                # day-granular sources (GitHub)
MAX_WINDOW = 6 * HOUR         # after an outage, the estimate looks back at most this far
ROWS_PER_BUCKET = 60          # per bucket and source; the rest is folded into one "(other)" row
PRICE_TTL = DAY
TOP_N = 8                     # series per dimension in the rollup; the rest is "other"
TOP_ROWS = 15

DIMS = ("service", "kind", "project", "user", "box", "account", "metered")


def env(name, default=""):
    return os.environ.get(name, default)


# ------------------------------------------------------------------ never print a secret

_SECRETS = set()  # a set, cleared per invocation: a warm Lambda does not grow it


def redact(text):
    text = str(text)
    for secret in _SECRETS:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[redacted]")
    return text


def emit(record):
    print(redact(json.dumps(record, sort_keys=True, default=str)))


def remember_secret(value):
    if isinstance(value, str) and value:
        _SECRETS.add(value)
    return value


# ------------------------------------------------------------------ time

def parse_time(value):
    """Epoch seconds from ISO 8601 (or epoch s/ms); None when absent or unreadable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime.datetime):  # boto3 parses LaunchTime and Timestamp into these
        return (value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)).timestamp()
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value.strip():
        v = value.strip().replace("Z", "+00:00")
        if " " in v and "T" not in v:
            v = v.replace(" ", "T", 1)
        try:
            dt = datetime.datetime.fromisoformat(v)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    return None


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key_minute(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def key_day(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


def from_key(k):
    return parse_time(k)


def floor(t, step):
    return math.floor(t / step) * step


def spread(start, end):
    """[(quarter_start, fraction)] for an amount accrued evenly over [start, end). A zero-length span is one point."""
    if end <= start:
        return [(floor(end, QUARTER), 1.0)]
    out, q, total = [], floor(start, QUARTER), end - start
    while q < end:
        overlap = min(end, q + QUARTER) - max(start, q)
        if overlap > 0:
            out.append((q, overlap / total))
        q += QUARTER
    return out


def overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


# ------------------------------------------------------------------ rows

def clean(value, limit=80):
    """A dimension value: a short single-line string."""
    if value is None:
        return ""
    s = re.sub(r"[\x00-\x1f]+", " ", str(value)).strip()
    return s[:limit]


def row(source, basis, usd, start, end, service, kind="", project="", user="", box="", account="", metered="time",
        **detail):
    r = {"source": source, "basis": basis, "usd": float(usd or 0.0), "start": start, "end": end,
         "service": clean(service), "kind": clean(kind), "project": clean(project), "user": clean(user),
         "box": clean(box), "account": clean(account), "metered": metered}
    for k, v in detail.items():
        if v is not None and v != "":
            r[k] = v if isinstance(v, (int, float, bool)) else clean(v, 120)
    return r


def tag_dims(tags):
    """project / user / run from a provider's free-form labels (run.cloud tags, Browserbase userMetadata)."""
    if not isinstance(tags, dict):
        return {}
    low = {str(k).lower(): v for k, v in tags.items() if isinstance(v, (str, int, float))}
    pick = lambda *names: next((str(low[n]) for n in names if n in low and str(low[n]).strip()), "")
    return {"project": pick("project", "repo", "repository"), "user": pick("user", "owner", "person"),
            "run": pick("run", "run_id", "job", "job_id", "ci_run")}


def share(total, items, weight_of):
    """Split `total` among items by weight; [] when there is no weight to split by."""
    weights = [max(0.0, weight_of(i)) for i in items]
    w = sum(weights)
    if total == 0 or w <= 0:
        return []
    return [(i, total * x / w) for i, x in zip(items, weights) if x > 0]


def counter_delta(prev, cur, resets=True):
    """The change of a cumulative counter. A drop is a reset that counts from zero when the counter is per billing
    period (resets=True), and an anomaly when it is a lifetime total (resets=False): then nothing is counted and the
    new value becomes the baseline, rather than booking a lifetime of spend in one window."""
    if prev is None or cur is None:
        return None
    if cur >= prev:
        return cur - prev
    return cur if resets else 0.0


# ------------------------------------------------------------------ HTTP

class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(redact(message))
        self.status = status


MAX_BODY = 32 * 1024 * 1024  # Browserbase's full session list was about 2 MB (5,000 sessions) on 2026-12-02


def urllib_transport(method, url, headers, timeout, data=None):
    """(status, body). A body over MAX_BODY fails the call rather than filling the Lambda's memory."""
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise ApiError(resp.status, "%s %s: answer larger than %d bytes" % (method, url.split("?")[0], MAX_BODY))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(64 * 1024)


def get_json(transport, url, headers, what, post=None):
    """GET url, or POST the JSON `post` to it; the parsed answer. Errors name `what` and the status, never the body
    or the URL: some providers echo the key, and ScrapingDog takes it in the query string."""
    hdrs = dict(headers, **{"Accept": "application/json", "User-Agent": USER_AGENT})
    if post is None:
        status, body = transport("GET", url, hdrs, REQUEST_TIMEOUT)
    else:
        hdrs["Content-Type"] = "application/json"
        status, body = transport("POST", url, hdrs, REQUEST_TIMEOUT, json.dumps(post).encode())
    if status >= 400:
        raise ApiError(status, "%s: HTTP %d" % (what, status))  # never the body: some echo the key
    try:
        return json.loads(body or b"null")
    except ValueError:
        raise ApiError(status, "%s: not JSON" % what) from None


# ------------------------------------------------------------------ context

class Ctx:
    """What a source needs: clock, window, state, AWS clients and HTTP."""

    def __init__(self, deps, state, start, end, context=None):
        self.deps, self.state, self.start, self.end, self.context = deps, state, start, end, context

    def time_left(self):
        """Seconds left in this invocation (unbounded when there is no Lambda context, as in the tests)."""
        get = getattr(self.context, "get_remaining_time_in_millis", None)
        return get() / 1000.0 if get else float("inf")

    def secret(self, secret_id):
        """The secret's string, or None when the container has no value yet (not configured)."""
        try:
            value = self.deps.sm.get_secret_value(SecretId=secret_id)["SecretString"]
        except Exception as exc:
            if "ResourceNotFoundException" in (getattr(exc, "response", {}) or {}).get("Error", {}).get("Code", "") \
                    or exc.__class__.__name__ == "ResourceNotFoundException":
                return None
            raise RuntimeError("could not read %s: %s" % (secret_id, exc.__class__.__name__)) from None
        return remember_secret(value)

    def secret_json(self, secret_id):
        raw = self.secret(secret_id)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            raise RuntimeError("%s is not JSON" % secret_id) from None
        for v in _secret_fields(data):
            remember_secret(v)
        return data


SECRET_FIELD = re.compile(r"(?:^|_)(?:key|token|secret|password)$", re.I)  # DEEPSEEK_API_KEY, service_key, token; not api_keys or names


def _secret_fields(obj, secret=False):
    """The credential strings in a secret's JSON (fields named like key/token), not names or ids beside them."""
    if isinstance(obj, str):
        if secret:
            yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _secret_fields(v, secret or bool(SECRET_FIELD.search(str(k))))
    elif isinstance(obj, list):
        for v in obj:
            yield from _secret_fields(v, secret)


class Result:
    """What one source returns. `add` rows accrue over [start, end); `replace_hours`/`replace_days` overwrite buckets."""

    def __init__(self, status="ok", mechanism="", basis="billed", detail=""):
        self.status, self.mechanism, self.basis, self.detail = status, mechanism, basis, detail
        self.add, self.replace_hours, self.replace_days = [], None, None
        self.meters, self.active = None, None
        self.raw = []          # rows for the raw file (add rows are written there automatically)
        self.extra_state = {}


# ------------------------------------------------------------------ run.cloud

RUN_CLOUD_METER_KINDS = (("simulator.ios", "ios"), ("simulator.android", "android"), ("compute", "sandbox"),
                         ("sandbox", "sandbox"))


def _run_cloud_sessions(api, path):
    data = api(path)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    raise ApiError(0, "GET %s returned neither a list nor {items}" % path)


def _run_cloud_sandboxes(api):
    items, cursor, seen = [], None, set()
    for _ in range(MAX_PAGES):
        data = api("/run-cloud/sandboxes" + ("?" + urllib.parse.urlencode({"cursor": cursor}) if cursor else ""))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ApiError(0, "GET /run-cloud/sandboxes did not return {items}")
        items.extend(data["items"])
        cursor = data.get("nextCursor")
        if not cursor or cursor in seen:
            return items
        seen.add(cursor)
    return items


def _f(obj, camel, snake):
    return obj.get(camel) if camel in obj else obj.get(snake)


def run_cloud(ctx):
    res = Result(mechanism="GET /run-cloud/usage counters (billed); sessions for attribution", basis="billed")
    raw = ctx.secret(env("RUN_CLOUD_SECRET_ID", "run-cloud/api-key"))
    if raw is None:
        res.status, res.detail = "unconfigured", "run-cloud/api-key has no value"
        return res
    try:
        key = remember_secret(json.loads(raw)["RUN_CLOUD_API_KEY"].strip())
    except Exception:
        raise RuntimeError("run-cloud/api-key is not JSON with RUN_CLOUD_API_KEY") from None
    base = env("RUN_CLOUD_API_URL", "https://api.run.cloud").rstrip("/")
    api = lambda path: get_json(ctx.deps.transport, base + path, {"Authorization": "Bearer " + key}, "run.cloud GET " + path.split("?")[0])

    usage = api("/run-cloud/usage")
    if not isinstance(usage, dict) or not isinstance(usage.get("items"), list):
        raise ApiError(0, "GET /run-cloud/usage did not return {items}")
    now_meters = {}
    for item in usage["items"]:
        if isinstance(item, dict) and item.get("meter"):
            cost = item.get("costUsd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                now_meters[str(item["meter"])] = {"usd": float(cost), "seconds": float(item.get("seconds") or 0)}
    prev = (ctx.state.get("meters") or {}).get("run-cloud") or {}
    # A meter missing from one answer keeps its last reading, so its spend is counted when it comes back.
    res.meters = dict(prev, **now_meters)

    sessions = {"ios": [], "android": [], "sandbox": []}
    for kind in ("ios", "android"):
        for s in _run_cloud_sessions(api, "/run-cloud/%s?all=1" % kind):
            if isinstance(s, dict):
                t0 = parse_time(s.get("createdAt"))
                # Not active and no releasedAt: its end is unknown, so it takes no share (as for sandboxes).
                t1 = ctx.end if s.get("status") == "active" else parse_time(s.get("releasedAt"))
                if t0 is not None:
                    sessions[kind].append((s, t0, t1 if t1 is not None else t0))
    for s in _run_cloud_sandboxes(api):
        if isinstance(s, dict):
            t0 = parse_time(_f(s, "createdAt", "created_at"))
            if s.get("state") == "running":
                t1 = ctx.end
            else:
                t1 = parse_time(_f(s, "destroyedAt", "destroyed_at")) or parse_time(_f(s, "stateChangedAt", "state_changed_at"))
            if t0 is not None:
                sessions["sandbox"].append((s, t0, t1 if t1 is not None else t0))
    res.active = sum(1 for k in ("ios", "android") for s, _, _ in sessions[k] if s.get("status") == "active") + \
        sum(1 for s, _, _ in sessions["sandbox"] if s.get("state") == "running")

    baseline, dropped = [], []
    for meter, m in sorted(now_meters.items()):
        if meter not in prev:
            baseline.append(meter)
            continue
        # The SDK documents usage as "a running total, not a per-billing-period figure": a drop is an anomaly, so
        # it re-baselines (counts nothing) and is reported, rather than booking the whole new total as one window.
        delta = counter_delta(prev[meter].get("usd"), m["usd"], resets=False)
        if m["usd"] < (prev[meter].get("usd") or 0):
            dropped.append(meter)
        if not delta:
            continue
        kind = next((k for prefix, k in RUN_CLOUD_METER_KINDS if meter.startswith(prefix)), None)
        pool = sessions.get(kind, []) if kind else []
        shares = share(delta, pool, lambda p: overlap(p[1], p[2], ctx.start, ctx.end))
        for (s, t0, t1), usd in shares:
            dims = tag_dims(s.get("tags"))
            res.add.append(row("run-cloud", "billed", usd, ctx.start, ctx.end, "run.cloud", meter,
                               project=dims.get("project"), user=dims.get("user"),
                               box=s.get("displayName") or s.get("name") or s.get("image") or "",
                               session=s.get("id"), run=dims.get("run"),
                               device=s.get("deviceName") or s.get("model") or s.get("size_class"),
                               seconds=round(overlap(t0, t1, ctx.start, ctx.end), 1)))
        if not shares:
            res.add.append(row("run-cloud", "billed", delta, ctx.start, ctx.end, "run.cloud", meter, box="(unattributed)"))
    notes = []
    if baseline:
        notes.append("first reading of %s: counted from the next crawl" % ", ".join(baseline))
    if dropped:
        notes.append("lifetime counter dropped for %s: re-baselined, nothing counted" % ", ".join(dropped))
    res.detail = "; ".join(notes)
    return res


# ------------------------------------------------------------------ Browserbase

def browserbase(ctx):
    res = Result(mechanism="GET /v1/projects/{id}/usage counters (billed quantity x plan price); sessions for attribution",
                 basis="billed-quantity")
    creds = ctx.secret_json(env("BROWSERBASE_SECRET_ID", "browserbase/credentials"))
    if creds is None:
        res.status, res.detail = "unconfigured", "browserbase/credentials has no value"
        return res
    key, project = creds.get("BROWSERBASE_API_KEY"), creds.get("BROWSERBASE_PROJECT_ID")
    if not key or not project:
        raise RuntimeError("browserbase/credentials lacks BROWSERBASE_API_KEY or BROWSERBASE_PROJECT_ID")
    h = {"X-BB-API-Key": key}
    api = lambda path, what: get_json(ctx.deps.transport, "https://api.browserbase.com" + path, h, "Browserbase GET " + what)
    usage = api("/v1/projects/%s/usage" % urllib.parse.quote(project, safe=""), "/usage")
    minutes, proxy = usage.get("browserMinutes"), usage.get("proxyBytes")
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
        raise ApiError(0, "Browserbase /usage returned no numeric browserMinutes")
    now_meters = {"browser-minutes": {"qty": float(minutes)}}
    if isinstance(proxy, (int, float)) and not isinstance(proxy, bool):
        now_meters["proxy-bytes"] = {"qty": float(proxy)}
    prev = (ctx.state.get("meters") or {}).get("browserbase") or {}
    # A meter missing from one answer keeps its last reading (never a 0 that would later read as a reset).
    res.meters = dict(prev, **now_meters)

    listed = api("/v1/sessions", "/v1/sessions")
    if not isinstance(listed, list):
        raise ApiError(0, "Browserbase /v1/sessions did not return a list")
    pool = []
    for s in listed:
        if not isinstance(s, dict):
            continue
        t0 = parse_time(s.get("startedAt") or s.get("createdAt"))
        t1 = ctx.end if s.get("status") == "RUNNING" else parse_time(s.get("endedAt") or s.get("updatedAt"))
        if t0 is not None and t1 is not None and t1 > ctx.start - 120:
            pool.append((s, t0, t1))
    res.active = sum(1 for s, _, _ in pool if s.get("status") == "RUNNING")

    rates = {"browser-minutes": float(env("BROWSERBASE_USD_PER_MINUTE", "0.002")),
             "proxy-bytes": float(env("BROWSERBASE_USD_PER_GB", "12")) / 1e9}
    baseline = []
    for meter, cur in now_meters.items():
        if meter not in prev:
            baseline.append(meter)
            continue
        qty = counter_delta(prev[meter].get("qty"), cur["qty"])
        if not qty:
            continue
        usd = qty * rates[meter]
        weight = (lambda p: overlap(p[1], p[2], ctx.start, ctx.end)) if meter == "browser-minutes" else \
            (lambda p: float(p[0].get("proxyBytes") or 0) if overlap(p[1], p[2], ctx.start, ctx.end) > 0 else 0)
        shares = share(usd, pool, weight)
        for (s, t0, t1), part in shares:
            dims = tag_dims(s.get("userMetadata"))
            res.add.append(row("browserbase", "billed-quantity", part, ctx.start, ctx.end, "Browserbase", meter,
                               project=dims.get("project"), user=dims.get("user"), box=s.get("region") or "",
                               session=s.get("id"), run=dims.get("run"), region=s.get("region"),
                               seconds=round(overlap(t0, t1, ctx.start, ctx.end), 1)))
        if not shares:
            res.add.append(row("browserbase", "billed-quantity", usd, ctx.start, ctx.end, "Browserbase", meter,
                               box="(unattributed)", quantity=qty))
    if baseline:
        res.detail = "first reading of %s: counted from the next crawl" % ", ".join(baseline)
    return res


# ------------------------------------------------------------------ GitHub billing

def github(ctx):
    res = Result(mechanism="GET .../settings/billing/usage for today and yesterday (billed, day granularity, replaces those days)",
                 basis="billed")
    cfg = ctx.secret_json(env("GITHUB_SECRET_ID", "spend-crawl/github"))
    if cfg is None:
        res.status, res.detail = "unconfigured", "spend-crawl/github has no value: the owner mints a billing-read token"
        return res
    owners = cfg.get("owners") if isinstance(cfg, dict) else None
    if not isinstance(owners, list) or not owners:
        raise RuntimeError("spend-crawl/github is not {\"owners\": [{name, type, token}, ...]}")
    days = {}
    for day_t in (ctx.end - 2 * DAY, ctx.end - DAY, ctx.end):  # three days: late corrections land in older days
        days[key_day(day_t)] = []
    for o in owners:
        name, kind, token = o.get("name"), o.get("type"), o.get("token")
        if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9-]{1,39}", name) and kind in ("org", "user") and token):
            raise RuntimeError("spend-crawl/github: each owner needs name, type org|user and token")
        base = "https://api.github.com/%s/%s/settings/billing/usage" % ("organizations" if kind == "org" else "users", name)
        for day in days:
            y, m, d = day.split("-")
            q = urllib.parse.urlencode({"year": int(y), "month": int(m), "day": int(d)})
            data = get_json(ctx.deps.transport, base + "?" + q,
                            {"Authorization": "Bearer " + token, "X-GitHub-Api-Version": "2022-11-28",
                             "Accept": "application/vnd.github+json"}, "GitHub billing usage %s %s" % (name, day))
            items = data.get("usageItems") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise ApiError(0, "GitHub billing usage for %s did not return usageItems" % name)
            for it in items:
                if not isinstance(it, dict):
                    continue
                item_day = key_day(parse_time(it.get("date")) or from_key(day))
                if item_day not in days:
                    continue
                net = it.get("netAmount")
                if not isinstance(net, (int, float)) or isinstance(net, bool):
                    continue
                product = str(it.get("product") or "github")
                unit = str(it.get("unitType") or "")
                timed = bool(re.search(r"minute|hour|second", unit, re.I))
                days[item_day].append(row("github", "billed", net, from_key(item_day), from_key(item_day) + DAY,
                                          "GitHub " + product.replace("_", " ").title(), it.get("sku"),
                                          project=it.get("repositoryName") or "", account=name,
                                          metered="time" if timed else "other", quantity=it.get("quantity"),
                                          unit=unit, gross_usd=it.get("grossAmount")))
    res.replace_days = days
    res.raw = [r for rows in days.values() for r in rows]
    return res


# ------------------------------------------------------------------ fetcher and scraper services

def _num(value):
    """A number from an int, float or numeric string (DeepSeek's balances are strings); None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def deepseek(ctx):
    res = Result(mechanism="GET /user/balance: a drop in total_balance is spend; a rise is a top-up, re-baselined",
                 basis="billed")
    cfg = ctx.secret_json(env("DEEPSEEK_SECRET_ID", "deepseek/api-key"))
    if cfg is None:
        res.status, res.detail = "unconfigured", "deepseek/api-key has no value"
        return res
    key = cfg.get("DEEPSEEK_API_KEY") if isinstance(cfg, dict) else None
    if not key:
        raise RuntimeError("deepseek/api-key lacks DEEPSEEK_API_KEY")
    data = get_json(ctx.deps.transport, "https://api.deepseek.com/user/balance", {"Authorization": "Bearer " + key},
                    "DeepSeek GET /user/balance")
    now_meters = {}
    for info in (data.get("balance_infos") if isinstance(data, dict) else None) or []:
        if isinstance(info, dict) and info.get("currency") and _num(info.get("total_balance")) is not None:
            now_meters["balance-" + str(info["currency"])] = {"qty": _num(info["total_balance"])}
    if not now_meters:
        raise ApiError(0, "DeepSeek /user/balance returned no numeric total_balance")
    prev = (ctx.state.get("meters") or {}).get("deepseek") or {}
    res.meters = dict(prev, **now_meters)
    notes = []
    for meter, cur in sorted(now_meters.items()):
        currency = meter.split("-", 1)[1]
        if meter not in prev:
            notes.append("first reading of the %s balance: counted from the next crawl" % currency)
            continue
        before = prev[meter].get("qty") or 0.0
        if cur["qty"] > before:
            # A top-up (or a grant). Spend in the same window is hidden by it: counted as nothing, and said so.
            notes.append("%s balance rose by %.2f (a top-up): re-baselined, nothing counted" % (currency, cur["qty"] - before))
            continue
        spent = before - cur["qty"]
        if spent <= 0:
            continue
        if currency != "USD":
            notes.append("%s spend of %.4f not converted to USD" % (currency, spent))
            continue
        res.add.append(row("deepseek", "billed", spent, ctx.start, ctx.end, "DeepSeek", "api-balance", box="(account)",
                           balance=cur["qty"]))
    res.detail = "; ".join(notes)
    return res


def scrapingdog(ctx):
    res = Result(mechanism="GET /account requestUsed: credits used since the last crawl x the plan's price per credit",
                 basis="billed-quantity")
    cfg = ctx.secret_json(env("SCRAPINGDOG_SECRET_ID", "scrapingdog/api-key"))
    if cfg is None:
        res.status, res.detail = "unconfigured", "scrapingdog/api-key has no value"
        return res
    key = cfg.get("SCRAPINGDOG_API_KEY") if isinstance(cfg, dict) else None
    if not key:
        raise RuntimeError("scrapingdog/api-key lacks SCRAPINGDOG_API_KEY")
    # The key goes in the query string, as ScrapingDog requires; get_json never prints a URL or a body (the answer
    # echoes the key and the account's address), and the key is registered for redaction.
    data = get_json(ctx.deps.transport, "https://api.scrapingdog.com/account?" + urllib.parse.urlencode({"api_key": key}),
                    {}, "ScrapingDog GET /account")
    used = _num(data.get("requestUsed")) if isinstance(data, dict) else None
    if used is None:
        raise ApiError(0, "ScrapingDog /account returned no numeric requestUsed")
    now_meters = {"credits-used": {"qty": used}}
    prev = (ctx.state.get("meters") or {}).get("scrapingdog") or {}
    res.meters = dict(prev, **now_meters)
    if "credits-used" not in prev:
        res.detail = "first reading of credits used: counted from the next crawl"
        return res
    before = prev["credits-used"].get("qty") or 0.0
    credits = counter_delta(before, used, resets=True)  # requestUsed restarts with each monthly credit period
    if used < before:
        res.detail = "credits used fell from %d to %d: a new credit period, counted from zero" % (before, used)
    if credits:
        res.add.append(row("scrapingdog", "billed-quantity", credits * float(env("SCRAPINGDOG_USD_PER_CREDIT", "0.00009")),
                           ctx.start, ctx.end, "ScrapingDog", "credits", box="(account)", quantity=credits))
    return res


EXA_ADMIN = "https://admin-api.exa.ai/team-management"


def exa(ctx):
    res = Result(mechanism="GET /team-management/api-keys/{id}/usage total_cost_usd per key and day (billed, replaces "
                           "the last three days); needs a Team Management service key", basis="billed")
    cfg = ctx.secret_json(env("EXA_SECRET_ID", "spend-crawl/exa"))
    if cfg is None:
        res.status, res.detail = "unconfigured", "spend-crawl/exa has no value: Exa enables a Team Management service key on request"
        return res
    service_key = cfg.get("service_key") if isinstance(cfg, dict) else None
    keys = cfg.get("api_keys") if isinstance(cfg, dict) else None
    if not service_key or not isinstance(keys, list) or not keys:
        raise RuntimeError('spend-crawl/exa is not {"service_key": ..., "api_keys": [{"id": ..., "name": ...}]}')
    days = {key_day(ctx.end - n * DAY): [] for n in (2, 1, 0)}
    for k in keys:
        kid, name = (k.get("id"), k.get("name") or k.get("id")) if isinstance(k, dict) else (None, None)
        if not (isinstance(kid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", kid)):
            raise RuntimeError("spend-crawl/exa: each api_keys entry needs an id")
        for day in days:
            t0 = from_key(day)
            q = urllib.parse.urlencode({"start_date": iso(t0), "end_date": iso(min(t0 + DAY, ctx.end))})
            data = get_json(ctx.deps.transport, "%s/api-keys/%s/usage?%s" % (EXA_ADMIN, kid, q),
                            {"x-api-key": service_key}, "Exa GET api-keys/{id}/usage")
            usd = _num(data.get("total_cost_usd")) if isinstance(data, dict) else None
            if usd is None:
                raise ApiError(0, "Exa usage for a key returned no numeric total_cost_usd")
            if usd:
                days[day].append(row("exa", "billed", usd, t0, t0 + DAY, "Exa", "api", project=name, box=name, key=kid))
    res.replace_days = days
    res.raw = [r for rows in days.values() for r in rows]
    return res


CF_GRAPHQL = "https://api.cloudflare.com/client/v4/graphql"
CF_BROWSER_QUERY = """query ($account: string!, $since: Time!, $until: Time!) { viewer { accounts(filter: {accountTag: $account}) {
  browserRenderingBrowserTimeUsageAdaptiveGroups(limit: 1000, filter: {datetimeHour_geq: $since, datetimeHour_lt: $until},
    orderBy: [datetimeHour_ASC]) { count sum { totalSessionDurationMs } dimensions { datetimeHour } } } } }"""


def cloudflare_browser_run(ctx):
    res = Result(mechanism="GraphQL browserRenderingBrowserTimeUsageAdaptiveGroups: browser time per hour x the "
                           "Workers Paid price per browser hour (replaces the last 48 hours)", basis="billed-quantity")
    token = ctx.secret(env("CF_OBSERVABILITY_SECRET_ID", "cloudflare-observability-token"))
    if token is None:
        res.status, res.detail = "unconfigured", "cloudflare-observability-token has no value"
        return res
    token = remember_secret(token.strip())
    since, until = floor(ctx.end - 48 * HOUR, HOUR), floor(ctx.end, HOUR) + HOUR
    data = get_json(ctx.deps.transport, CF_GRAPHQL, {"Authorization": "Bearer " + token},
                    "Cloudflare GraphQL browser time",
                    post={"query": CF_BROWSER_QUERY,
                          "variables": {"account": env("CF_ACCOUNT_ID"), "since": iso(since), "until": iso(until)}})
    if not isinstance(data, dict) or data.get("errors"):
        codes = [((e or {}).get("extensions") or {}).get("code") or "error" for e in (data or {}).get("errors") or []]
        raise ApiError(0, "Cloudflare GraphQL browser time: %s" % ", ".join(map(str, codes[:3])))
    accounts = ((data.get("data") or {}).get("viewer") or {}).get("accounts")
    if not isinstance(accounts, list) or len(accounts) != 1:
        raise ApiError(0, "Cloudflare GraphQL browser time: the account was not returned")
    rate = float(env("CF_BROWSER_USD_PER_HOUR", "0.09"))
    hours = {key_minute(h): [] for h in range(int(since), int(until), HOUR)}
    for g in accounts[0].get("browserRenderingBrowserTimeUsageAdaptiveGroups") or []:
        h = parse_time(((g or {}).get("dimensions") or {}).get("datetimeHour"))
        ms = _num(((g or {}).get("sum") or {}).get("totalSessionDurationMs"))
        if h is None or ms is None or key_minute(floor(h, HOUR)) not in hours:
            continue
        hours[key_minute(floor(h, HOUR))].append(
            row("cloudflare-browser-run", "billed-quantity", ms / 3.6e6 * rate, h, h + HOUR, "Cloudflare Browser Run",
                "browser-hours", box="(account)", quantity=ms / 3.6e6, sessions=g.get("count")))
    res.replace_hours = hours
    return res


# ------------------------------------------------------------------ AWS: boxes

MEMBER_BOX = re.compile(r"^(pbox|wbox|gbox)-([a-z][a-z0-9]*)$")


def classify_box(name, tags, instance_type=""):
    """(kind, user, project, run) for an EC2 instance, from its Name and tags (instance tags or CUR resource tags)."""
    n, t = (name or "").lower(), {k.lower(): v for k, v in (tags or {}).items()}
    purpose = str(t.get("purpose", "")).lower()
    if purpose.startswith("fcvm-fleet"):
        kind = purpose
    elif n.startswith("github-app-runner"):
        kind = "runner-app"
    elif n.startswith("github-runner"):
        kind = "runner-metal"
    elif n.startswith(("parallel-box", "pbox")):
        kind = "pbox"
    elif n.startswith(("gpu-box", "gbox")):
        kind = "gbox"
    elif n.startswith("wbox"):
        kind = "wbox"
    elif n.startswith("fcvm-metal"):
        kind = "metal"
    elif n.startswith("jumpbox"):
        kind = "jumpbox"
    elif n.startswith("nextjs"):
        kind = "nextjs"
    elif n.startswith("io-box"):
        kind = "io-box"
    elif n.startswith(("claude-master", "claw-master")):
        kind = "claw-master"
    elif instance_type.startswith("mac"):
        kind = "mac"
    else:
        kind = "other"
    member = MEMBER_BOX.match(n)
    owner = str(t.get("pboxowner", ""))
    user = member.group(2) if member else (owner.split("/")[0] if owner else str(t.get("pboxlaunchedby", "")))
    project = str(t.get("project") or t.get("repo") or "")
    return kind, user, project, str(t.get("jobid", ""))


def _instance_span(inst, now):
    """[start, end) of the instance's billed running time, or None. Stopped/terminated: end from StateTransitionReason."""
    start = parse_time(inst.get("LaunchTime"))
    state = (inst.get("State") or {}).get("Name")
    if start is None or state == "pending":
        return None
    if state in ("running", "stopping", "shutting-down"):
        return start, now
    m = re.search(r"\((\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) GMT\)", inst.get("StateTransitionReason") or "")
    if not m:
        return None
    end = parse_time(m.group(1) + "Z")
    return (start, end) if end and end > start else None


def _on_demand_price(ctx, region, itype, os_name):
    cache = ctx.state.setdefault("prices", {})
    k = "od|%s|%s|%s" % (region, itype, os_name)
    hit = cache.get(k)
    if hit and hit.get("at", 0) > ctx.end - PRICE_TTL:
        return hit.get("usd")
    usd = None
    filters = [{"Type": "TERM_MATCH", "Field": f, "Value": v} for f, v in (
        ("instanceType", itype), ("regionCode", region), ("operatingSystem", os_name), ("tenancy", "Shared"),
        ("preInstalledSw", "NA"), ("capacitystatus", "Used"), ("licenseModel", "No License required"))]
    resp = ctx.deps.pricing.get_products(ServiceCode="AmazonEC2", Filters=filters, MaxResults=10)
    for item in resp.get("PriceList") or []:
        doc = json.loads(item) if isinstance(item, str) else item
        for term in ((doc.get("terms") or {}).get("OnDemand") or {}).values():
            for dim in (term.get("priceDimensions") or {}).values():
                try:
                    usd = float(dim["pricePerUnit"]["USD"])
                except (KeyError, TypeError, ValueError):
                    continue
                if usd > 0:
                    break
        if usd:
            break
    cache[k] = {"usd": usd, "at": ctx.end}
    return usd


def _spot_prices(ec2, az_types, now):
    """{(az, type, product): usd/hour} for the current spot price."""
    out = {}
    for (az, product), types in az_types.items():
        kwargs = {"InstanceTypes": sorted(types), "AvailabilityZone": az, "ProductDescriptions": [product],
                  "StartTime": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)}
        token = None
        for _ in range(MAX_PAGES):
            resp = ec2.describe_spot_price_history(**(dict(kwargs, NextToken=token) if token else kwargs))
            for p in resp.get("SpotPriceHistory") or []:
                k = (p.get("AvailabilityZone"), p.get("InstanceType"), product)
                ts = parse_time(p.get("Timestamp")) or 0
                if k not in out or ts > out[k][1]:
                    out[k] = (float(p["SpotPrice"]), ts)
            token = resp.get("NextToken")
            if not token:
                break
    return {k: v[0] for k, v in out.items()}


def aws_estimate(ctx):
    res = Result(mechanism="DescribeInstances x spot price / on-demand list price (ESTIMATE; fallback for hours the export has not settled)",
                 basis="estimate")
    regions = [r for r in env("ESTIMATE_REGIONS", "us-west-1,us-east-2,us-west-2,us-east-1").split(",") if r]
    account = env("ACCOUNT_ID", "")
    active, unpriced = 0, []
    for region in regions:
        ec2 = ctx.deps.ec2(region)
        seen, token = [], None
        for _ in range(MAX_PAGES):
            kw = {"MaxResults": 1000}
            if token:
                kw["NextToken"] = token
            resp = ec2.describe_instances(**kw)
            for r in resp.get("Reservations") or []:
                seen.extend(r.get("Instances") or [])
            token = resp.get("NextToken")
            if not token:
                break
        billed = []
        for inst in seen:
            span = _instance_span(inst, ctx.end)
            if not span or overlap(span[0], span[1], ctx.start, ctx.end) <= 0:
                continue
            billed.append((inst, span))
            active += (inst.get("State") or {}).get("Name") == "running"
        az_types = {}
        for inst, _ in billed:
            if inst.get("InstanceLifecycle") == "spot":
                product = "Windows" if inst.get("Platform") == "windows" else "Linux/UNIX"
                az_types.setdefault(((inst.get("Placement") or {}).get("AvailabilityZone"), product), set()).add(inst.get("InstanceType"))
        spot = _spot_prices(ec2, az_types, ctx.end) if az_types else {}
        for inst, (t0, t1) in billed:
            itype = inst.get("InstanceType") or ""
            tags = {t.get("Key"): t.get("Value") for t in inst.get("Tags") or [] if isinstance(t, dict)}
            name = tags.get("Name", "")
            kind, user, project, run = classify_box(name, tags, itype)
            windows = inst.get("Platform") == "windows"
            purchase = "spot" if inst.get("InstanceLifecycle") == "spot" else "on-demand"
            if itype.startswith("mac"):
                usd_h = None  # billed per dedicated host, which the export prices; nothing to estimate per instance
            elif purchase == "spot":
                usd_h = spot.get(((inst.get("Placement") or {}).get("AvailabilityZone"), itype, "Windows" if windows else "Linux/UNIX"))
            else:
                usd_h = _on_demand_price(ctx, region, itype, "Windows" if windows else "Linux")
            a0, a1 = max(t0, ctx.start), min(t1, ctx.end)
            if usd_h is None:
                unpriced.append(itype)
            res.add.append(row("aws-estimate", "estimate", (usd_h or 0.0) * (a1 - a0) / HOUR, a0, a1, "AmazonEC2", kind,
                               project=project, user=user, box=name or inst.get("InstanceId"), account=account,
                               instance=inst.get("InstanceId"), instance_type=itype, purchase=purchase, region=region,
                               run=run, usd_per_hour=usd_h, seconds=round(a1 - a0, 1)))
    res.active = active
    if unpriced:
        res.detail = "no price for %s" % ", ".join(sorted(set(unpriced)))
    return res


# ------------------------------------------------------------------ AWS: the CUR 2.0 export

def _cur_tags(raw):
    """CUR 2.0 resource_tags (a JSON map, keys like user_name or user_Name) -> {normalised key: value}."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            k = str(k)
            for prefix in ("user_", "user:"):
                if k.startswith(prefix):
                    k = k[len(prefix):]
            out[re.sub(r"[^a-z0-9]", "", k.lower())] = v
    return out


TIME_UNIT = re.compile(r"hr|hour|second|minute", re.I)


def _cur_periods(now):
    d = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    prev = (d.replace(day=1) - datetime.timedelta(days=1))
    return ["%04d-%02d" % (prev.year, prev.month), "%04d-%02d" % (d.year, d.month)]


def _s3_key(uri, bucket):
    if uri.startswith("s3://"):
        b, _, k = uri[5:].partition("/")
        if b != bucket:
            raise RuntimeError("the export manifest names another bucket")
        return k
    return uri


def ingest_cur_file(body, agg, check_time=lambda: None, detail=None):
    """Stream one gzipped CSV of the export into agg {(hour, dims...): usd}; returns the newest hour with time usage.
    check_time() is called every 10,000 rows and raises when the invocation is running out of time.

    detail, when given, collects the raw/ rows the aggregates drop, bounded by what was billed rather than by line:
    a time-billed charge per resource-hour (resource id, region, CI job id, usage type) and every other charge per
    hour, service, line type, account and region (no resource id: storage and requests would be one row per object)."""
    newest = None
    with gzip.GzipFile(fileobj=body) as gz:
        reader = csv.DictReader(io.TextIOWrapper(gz, encoding="utf-8", newline=""))
        for i, r in enumerate(reader):
            if i % 10000 == 0:
                check_time()
            t = parse_time(r.get("line_item_usage_start_date"))
            try:
                usd = float(r.get("line_item_unblended_cost") or 0)
            except ValueError:
                continue
            if t is None or usd == 0:
                continue
            hour = floor(t, HOUR)
            tags = _cur_tags(r.get("resource_tags"))
            unit = r.get("pricing_unit") or ""
            timed = bool(TIME_UNIT.search(unit)) and (r.get("line_item_line_item_type") or "Usage") in (
                "Usage", "DiscountedUsage", "SavingsPlanCoveredUsage")
            account = r.get("line_item_usage_account_name") or r.get("line_item_usage_account_id") or ""
            service = r.get("line_item_product_code") or "AWS"
            if timed:
                name = str(tags.get("name") or "")
                kind, user, project, _ = classify_box(name, tags, "")
                if kind == "other":
                    kind = (r.get("line_item_usage_type") or "").split(":")[0][-40:]
                box = name or (r.get("line_item_resource_id") or "")[-60:]
                k = (hour, service, kind, project, user, box, account, "time")
                if service == "AmazonEC2" and (newest is None or hour > newest):
                    newest = hour
            else:
                k = (hour, service, r.get("line_item_line_item_type") or "", str(tags.get("project") or ""), "", "", account, "other")
            agg[k] = agg.get(k, 0.0) + usd
            if detail is not None:
                region = r.get("product_region_code") or ""
                if timed:
                    dk = k + (region, r.get("line_item_resource_id") or "", str(tags.get("jobid") or ""),
                              (r.get("line_item_usage_type") or "")[:60])
                else:
                    dk = k + (region, "", "", "")
                detail[dk] = detail.get(dk, 0.0) + usd
    return newest


def cur_raw_rows(detail, period, etag):
    """The raw/ rows of one export read: one per detail key, tagged with the billing period and the manifest's ETag."""
    out = []
    for (hour, *dims), usd in detail.items():
        d = dict(zip(DIMS, dims[:len(DIMS)]))
        region, resource, job, usage_type = dims[len(DIMS):]
        out.append(row("aws-cur", "billed", usd, hour, hour + HOUR, d["service"], d["kind"], project=d["project"],
                       user=d["user"], box=d["box"], account=d["account"], metered=d["metered"], region=region,
                       resource=resource, run=job, usage_type=usage_type, cur_period=period, cur_etag=etag))
    return out


def _cur_manifest(s3, bucket, prefix):
    """(key, etag) of the period's manifest, or None before the first delivery. AWS's pages name it both Manifest.json
    and <export-name>-Manifest.json, so the period's metadata directory is listed for either (not its subdirectories)."""
    found, token = [], None
    for _ in range(MAX_PAGES):
        kw = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kw["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kw)
        for o in resp.get("Contents") or []:
            rest = o["Key"][len(prefix):]
            if "/" not in rest and rest.endswith("Manifest.json"):
                found.append(o)
        token = resp.get("NextContinuationToken")
        if not token:
            break
    if not found:
        return None
    newest = max(found, key=lambda o: parse_time(o.get("LastModified")) or 0)
    return newest["Key"], newest.get("ETag")


def aws_cur(ctx):
    res = Result(mechanism="CUR 2.0 Data Export in this bucket, read when its Manifest.json changes (billed, hourly; replaces the period)",
                 basis="billed")
    s3, bucket = ctx.deps.s3, env("BUCKET")
    prefix = "%s/%s" % (env("CUR_PREFIX", "cur"), env("CUR_EXPORT_NAME", "spend-crawl"))
    # A copy, committed with the result: if any read fails, no fingerprint is recorded and every period is read again.
    seen = {k: dict(v) for k, v in (ctx.state.get("cur") or {}).items() if isinstance(v, dict)}
    res.extra_state["cur"] = seen
    replace, delivered, changed = {}, [], []
    reserve = float(env("CUR_RESERVE_SECONDS", "120"))

    def check_time():
        # Stop the export read (the source fails, nothing of it is recorded) while there is still time to write
        # every other source's rows, the state and the rollup. The next crawl reads the export again.
        if ctx.time_left() < reserve:
            raise RuntimeError("export read stopped with under %d s of the invocation left" % reserve)

    for period in _cur_periods(ctx.end):
        found = _cur_manifest(s3, bucket, "%s/metadata/BILLING_PERIOD=%s/" % (prefix, period))
        if found is None:
            continue
        mkey, etag = found
        delivered.append(period)
        if (seen.get(period) or {}).get("etag") == etag:
            continue
        manifest = json.loads(s3.get_object(Bucket=bucket, Key=mkey)["Body"].read())
        agg, detail, newest = {}, {}, None
        for uri in manifest.get("dataFiles") or []:
            check_time()
            body = s3.get_object(Bucket=bucket, Key=_s3_key(uri, bucket))["Body"]
            n = ingest_cur_file(body, agg, check_time, detail)
            if n is not None and (newest is None or n > newest):
                newest = n
        # Written to raw/ only here, when this manifest is read: once per export fingerprint. Each read is the whole
        # period again (AWS refreshes it in place), so the newest cur_etag of a period supersedes its earlier ones.
        res.raw.extend(cur_raw_rows(detail, period, etag))
        y, m = (int(x) for x in period.split("-"))
        p0 = calendar.timegm((y, m, 1, 0, 0, 0))
        p1 = calendar.timegm((y + (m == 12), m % 12 + 1, 1, 0, 0, 0))
        hours = {}
        for h in range(int(p0), int(min(p1, ctx.end + HOUR)), HOUR):
            if h >= ctx.end - KEEP_HOURS * HOUR:
                hours[key_minute(h)] = []
        for (h, *dims), usd in agg.items():
            k = key_minute(h)
            if k in hours:
                hours[k].append(dict(zip(DIMS, dims), usd=usd, source="aws-cur", basis="billed"))
        replace.update(hours)
        seen[period] = {"etag": etag, "newest_ec2_hour": newest, "read_at": ctx.end}
        changed.append(period)
    if not delivered:
        # AWS delivers the first export within 24 hours of creation. Past 48 hours of waiting it is an error: the run
        # fails (the Errors alarm) and SourceUp reads 0, so an export that never arrives does not wait silently.
        since = ctx.state.get("cur_waiting_since") or ctx.end
        res.extra_state["cur_waiting_since"] = since
        if ctx.end - since > float(env("CUR_WAIT_HOURS", "48")) * HOUR:
            raise RuntimeError("the export has delivered no manifest in %d hours" % ((ctx.end - since) // HOUR))
        res.status, res.detail = "waiting", "the export has not delivered a manifest yet (AWS: within 24 hours of creation)"
        return res
    res.extra_state["cur_waiting_since"] = None
    res.replace_hours = replace
    newest = [v.get("newest_ec2_hour") for v in seen.values() if isinstance(v, dict) and v.get("newest_ec2_hour")]
    settle = float(env("CUR_SETTLE_HOURS", "6")) * HOUR
    res.extra_state["cur_through"] = (max(newest) - settle) if newest else None
    res.detail = ("read %s" % ", ".join(changed)) if changed else "unchanged"
    return res


# The export is read last: it is the one slow read, and it stops itself while the others' rows can still be written.
SOURCES = (("run-cloud", run_cloud), ("browserbase", browserbase), ("deepseek", deepseek), ("scrapingdog", scrapingdog),
           ("github", github), ("exa", exa), ("cloudflare-browser-run", cloudflare_browser_run),
           ("aws-estimate", aws_estimate), ("aws-cur", aws_cur))
# Accrued over each crawl's window (counter deltas and the estimate): the burn rate and the quarter-hour view.
REALTIME = ("run-cloud", "browserbase", "deepseek", "scrapingdog", "aws-estimate")
# Hourly-only sources, split evenly into their four quarters in the 24-hour view.
HOURLY = ("cloudflare-browser-run",)


# ------------------------------------------------------------------ state

def new_state():
    return {"version": 1, "last_end": None, "source_end": {}, "cur_waiting_since": None, "meters": {}, "hours": {}, "quarters": {}, "days": {}, "cur": {},
            "prices": {}, "cur_through": None, "last_burn": None}


def dims_key(r):
    return "\x1f".join(str(r.get(d, "")) for d in DIMS)


FOLD = "(other)"


def _is_fold(r):
    return r.get("service") == FOLD and r.get("box") == FOLD


def merge_rows(bucket, source, rows, replace=False):
    """bucket[source] = aggregated rows (dims + usd), capped at ROWS_PER_BUCKET with the rest folded into (other)."""
    acc = {}
    for r in ([] if replace else bucket.get(source, [])) + list(rows):  # summed by key, existing rows included
        k = dims_key(r)
        if k in acc:
            acc[k]["usd"] += r["usd"]
        else:
            acc[k] = {d: r.get(d, "") for d in DIMS}
            acc[k]["usd"] = r["usd"]
    # The fold rows ("(other)", one per billing category, so the cap never moves a non-time charge into time spend)
    # are never ranked with the others: overflow is always ADDED to the existing fold of its category.
    folds = {r.get("metered") or "time": r for r in acc.values() if _is_fold(r)}
    ordinary = sorted((r for r in acc.values() if not _is_fold(r)), key=lambda r: -abs(r["usd"]))
    keep = ROWS_PER_BUCKET - 2
    if len(ordinary) + len(folds) > ROWS_PER_BUCKET:
        for r in ordinary[keep:]:
            m = r.get("metered") or "time"
            fold = folds.setdefault(m, {"service": FOLD, "kind": "", "project": "", "user": "", "box": FOLD,
                                        "account": "", "metered": m, "usd": 0.0})
            fold["usd"] += r["usd"]
        ordinary = ordinary[:keep]
    rows = ordinary + [folds[m] for m in sorted(folds)]
    for r in rows:
        r["usd"] = round(r["usd"], 6)
    if rows:
        bucket[source] = rows
    else:
        bucket.pop(source, None)


def apply_result(state, name, res):
    if res.meters is not None:
        state.setdefault("meters", {})[name] = res.meters
    for r in res.add:
        for q, frac in spread(r["start"], r["end"]):
            part = dict(r, usd=r["usd"] * frac)
            merge_rows(state["quarters"].setdefault(key_minute(q), {}), name, [part])
            merge_rows(state["hours"].setdefault(key_minute(floor(q, HOUR)), {}), name, [part])
    if res.replace_hours is not None:
        for h, rows in res.replace_hours.items():
            merge_rows(state["hours"].setdefault(h, {}), name, rows, replace=True)
    if res.replace_days is not None:
        for d, rows in res.replace_days.items():
            merge_rows(state["days"].setdefault(d, {}), name, rows, replace=True)
    state.update(res.extra_state)


def prune(state, now):
    for table, keep in (("hours", now - KEEP_HOURS * HOUR), ("quarters", now - KEEP_QUARTERS * QUARTER),
                        ("days", now - KEEP_DAYS * DAY)):
        for k in [k for k, v in state[table].items() if from_key(k) < keep or not v]:
            del state[table][k]


# ------------------------------------------------------------------ rollup

def _hour_rows(state, h_key):
    """The rows that count for an hour: the export where it has settled, else the estimate (never both)."""
    through = state.get("cur_through")
    h = from_key(h_key)
    settled = through is not None and h <= through
    out = []
    for src, rows in (state["hours"].get(h_key) or {}).items():
        if src == "aws-cur" and not settled:
            continue
        if src == "aws-estimate" and settled:
            continue
        out.extend(dict(r, source=src) for r in rows)
    return out


def _quarter_rows(state, q):
    """A quarter's rows: real-time sources as accrued; an hourly-only source's hour split evenly into its 4 quarters."""
    through = state.get("cur_through")
    h = floor(q, HOUR)
    settled = through is not None and h <= through
    out = []
    for src, rows in (state["quarters"].get(key_minute(q)) or {}).items():
        if src == "aws-estimate" and settled:
            continue
        out.extend(dict(r, source=src) for r in rows)
    hour_rows = state["hours"].get(key_minute(h)) or {}
    for src in HOURLY + (("aws-cur",) if settled else ()):
        for r in hour_rows.get(src, []):
            out.append(dict(r, source=src, usd=r["usd"] / 4.0))
    return out


def _series(points, dim):
    """{value: [usd per point]} for the TOP_N values of a dimension over the view, the rest as "other"."""
    totals = {}
    for rows in points:
        for r in rows:
            if r.get("metered") == "time":
                totals[r.get(dim) or "(none)"] = totals.get(r.get(dim) or "(none)", 0.0) + r["usd"]
    top = [k for k, _ in sorted(totals.items(), key=lambda kv: -kv[1])[:TOP_N]]
    series = {k: [0.0] * len(points) for k in top}
    if len(totals) > TOP_N:
        series["other"] = [0.0] * len(points)
    for i, rows in enumerate(points):
        for r in rows:
            if r.get("metered") != "time":
                continue
            k = r.get(dim) or "(none)"
            series[k if k in top else "other"][i] += r["usd"]
    return {k: [round(v, 4) for v in vs] for k, vs in series.items()}


def _top(points):
    acc = {}
    for rows in points:
        for r in rows:
            if r.get("metered") != "time":
                continue
            k = (r.get("service", ""), r.get("kind", ""), r.get("project", ""), r.get("user", ""), r.get("box", ""))
            acc[k] = acc.get(k, 0.0) + r["usd"]
    best = sorted(acc.items(), key=lambda kv: -kv[1])[:TOP_ROWS]
    return [dict(zip(("service", "kind", "project", "user", "box"), k), usd=round(v, 4)) for k, v in best]


def _view(step, starts, points):
    return {
        "step": step,
        "start": iso(starts[0]),
        "points": len(points),
        "total": [round(sum(r["usd"] for r in rows if r.get("metered") == "time"), 4) for rows in points],
        "not_time_billed": [round(sum(r["usd"] for r in rows if r.get("metered") != "time"), 4) for rows in points],
        "basis_estimate": [round(sum(r["usd"] for r in rows if r.get("source") == "aws-estimate"), 4) for rows in points],
        "series": {dim: _series(points, dim) for dim in ("service", "project", "user", "kind")},
        "top": _top(points),
    }


def build_rollup(state, now, sources):
    # Each view ends with the bucket holding the last second crawled, not one that has only just begun.
    last = now - 1
    q_now, h_now, d_now = floor(last, QUARTER), floor(last, HOUR), floor(last, DAY)
    q_starts = [q_now - QUARTER * i for i in range(95, -1, -1)]
    h_starts = [h_now - HOUR * i for i in range(167, -1, -1)]
    d_starts = [d_now - DAY * i for i in range(29, -1, -1)]
    day_points = [_quarter_rows(state, q) for q in q_starts]
    week_points = [_hour_rows(state, key_minute(h)) for h in h_starts]
    month_points = []
    for d in d_starts:
        rows = []
        for h in range(int(d), int(d + DAY), HOUR):
            rows.extend(_hour_rows(state, key_minute(h)))
        for src, rs in (state["days"].get(key_day(d)) or {}).items():
            rows.extend(dict(r, source=src) for r in rs)
        month_points.append(rows)
    week_daily = month_points[-7:]
    return {
        "schema": ROLLUP_SCHEMA,
        "generated_at": iso(now),
        "currency": "USD",
        "sources": sources,
        "aws_billed_through": iso(state["cur_through"]) if state.get("cur_through") else None,
        "aws_note": ("AWS hours up to aws_billed_through are the organization-wide billed export (every account, every "
                     "service); later hours are an estimate of this account's EC2 instances only, so a step at "
                     "aws_billed_through is expected and is not a change in spending."),
        "burn": state.get("last_burn"),
        "views": {
            "day": dict(_view("15m", q_starts, day_points),
                        note="hourly-only sources (aws-cur, cloudflare-browser-run) are split evenly into their four quarters; GitHub and Exa are daily, see week_daily/month"),
            "week": dict(_view("1h", h_starts, week_points), note="hourly sources only; GitHub and Exa are daily, see week_daily"),
            "week_daily": _view("1d", d_starts[-7:], week_daily),
            "month": _view("1d", d_starts, month_points),
        },
    }


# ------------------------------------------------------------------ AWS plumbing and the run

class Deps:
    def __init__(self, s3=None, sm=None, cw=None, pricing=None, ec2=None, transport=None, now=None):
        self.s3, self.sm, self.cw, self.pricing = s3, sm, cw, pricing
        self._ec2, self.transport, self._now = ec2, transport or urllib_transport, now

    @classmethod
    def real(cls):
        import boto3  # in the Lambda runtime; the offline tests pass fakes
        clients = {}
        return cls(s3=boto3.client("s3"), sm=boto3.client("secretsmanager"), cw=boto3.client("cloudwatch"),
                   pricing=boto3.client("pricing", region_name="us-east-1"),
                   ec2=lambda r: clients.setdefault(r, boto3.client("ec2", region_name=r)))

    def ec2(self, region):
        return self._ec2(region)

    def now(self):
        return self._now() if self._now else time.time()


STATE_KEY = "state/state.json.gz"
ROLLUP_KEY = "rollup/latest.json"


def load_state(s3, bucket):
    try:
        body = s3.get_object(Bucket=bucket, Key=STATE_KEY)["Body"].read()
    except Exception as exc:
        code = (getattr(exc, "response", {}) or {}).get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404"):
            return new_state()
        raise
    state = json.loads(gzip.decompress(body))
    for k, v in new_state().items():
        state.setdefault(k, v)
    return state


def put(s3, bucket, key, data, gz=False, content_type="application/json"):
    body = redact(data).encode()
    if gz:
        body = gzip.compress(body)
    s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type,
                  **({"ContentEncoding": "gzip"} if gz and not key.endswith(".gz") else {}))


def publish(cw, namespace, window, results, burn_by_service):
    data = [{"MetricName": "SpendUSD", "Value": round(sum(burn_by_service.values()), 6), "Unit": "None"}]
    for service, usd in burn_by_service.items():
        data.append({"MetricName": "SpendUSD", "Dimensions": [{"Name": "Service", "Value": service}],
                     "Value": round(usd, 6), "Unit": "None"})
    for name, res in results.items():
        data.append({"MetricName": "SourceUp", "Dimensions": [{"Name": "Source", "Value": name}],
                     "Value": 1.0 if res.status in ("ok", "waiting") else 0.0, "Unit": "None"})
        if res.active is not None:
            data.append({"MetricName": "ActiveUnits", "Dimensions": [{"Name": "Source", "Value": name}],
                         "Value": float(res.active), "Unit": "Count"})
    for i in range(0, len(data), 20):
        cw.put_metric_data(Namespace=namespace, MetricData=data[i:i + 20])


def error_detail(exc):
    """What a failed source reports in the rollup, which the dashboard's key can read. An AWS error is its class and
    code only: its message names role ARNs and the account id. The crawler's own errors carry their (redacted) text."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return "%s %s" % (exc.__class__.__name__, (response.get("Error") or {}).get("Code") or "")
    return redact("%s: %s" % (exc.__class__.__name__, exc))[:300]


def lambda_handler(event, context, deps=None):
    event = event or {}
    dry_run = bool(event.get("dry_run"))
    _SECRETS.clear()
    deps = deps or Deps.real()
    bucket = env("BUCKET")
    now = deps.now()
    state = load_state(deps.s3, bucket)
    last = state.get("last_end")
    # Each source's window starts at its own last SUCCESSFUL crawl: a source that failed keeps its counters at the old
    # reading, so on recovery its delta and its attribution window cover the same span (and the others do not replay).
    ends = state.setdefault("source_end", {})

    def window_start(name):
        prev = ends.get(name) or last
        return max(prev, now - MAX_WINDOW) if prev else now - QUARTER

    results, errors, starts = {}, [], {}
    for name, fn in SOURCES:
        ctx = Ctx(deps, state, window_start(name), now, context)
        starts[name] = ctx.start
        try:
            res = fn(ctx)
        except Exception as exc:  # report, carry on with the others, fail the run at the end
            res = Result(status="error", detail=error_detail(exc))
            errors.append("%s: %s" % (name, res.detail))
        results[name] = res
        emit({"source": name, "status": res.status, "basis": res.basis, "rows": len(res.add) + len(res.raw),
              "usd": round(sum(r["usd"] for r in res.add), 6), "detail": res.detail})

    burn_by_service, per_hour = {}, 0.0
    for name in REALTIME:
        usd = sum(r["usd"] for r in results[name].add)
        per_hour += usd / (max(now - starts[name], 1.0) / HOUR)  # each source over its own window
        for r in results[name].add:
            burn_by_service[r["service"]] = burn_by_service.get(r["service"], 0.0) + r["usd"]
    start = min(starts[name] for name in REALTIME)
    burn = {"window_start": iso(start), "window_end": iso(now), "usd": round(sum(burn_by_service.values()), 6),
            "usd_per_hour": round(per_hour, 6),
            "by_service": {k: round(v, 6) for k, v in sorted(burn_by_service.items())}}
    sources = {name: {"status": r.status, "basis": r.basis, "mechanism": r.mechanism, "detail": r.detail}
               for name, r in results.items()}

    if dry_run:
        return json.loads(redact(json.dumps({"dry_run": True, "burn": burn, "sources": sources,
                                             "rows": [r for res in results.values() for r in res.add + res.raw][:200]},
                                            default=str)))

    for name, res in results.items():
        if res.status != "error":
            apply_result(state, name, res)
            ends[name] = now
    state["last_end"] = now
    state["last_burn"] = burn
    prune(state, now)

    raw_rows = [dict(r, crawl=iso(now)) for res in results.values() for r in res.add + res.raw]
    if raw_rows:
        put(deps.s3, bucket, "raw/date=%s/%sZ.jsonl.gz" % (key_day(now), time.strftime("%H%M%S", time.gmtime(now))),
            "\n".join(json.dumps(r, sort_keys=True, default=str) for r in raw_rows) + "\n", gz=True,
            content_type="application/x-ndjson")
    put(deps.s3, bucket, STATE_KEY, json.dumps(state, separators=(",", ":"), default=str), gz=True)
    put(deps.s3, bucket, ROLLUP_KEY, json.dumps(build_rollup(state, now, sources), separators=(",", ":")))
    try:
        publish(deps.cw, env("METRIC_NAMESPACE", "Spend"), (start, now), results, burn_by_service)
    except Exception as exc:
        errors.append("put_metric_data: %s" % exc.__class__.__name__)

    emit({"summary": True, "window": [iso(start), iso(now)], "burn_usd": burn["usd"], "errors": len(errors),
          "sources": {k: v["status"] for k, v in sources.items()}})
    if errors:
        raise RuntimeError(redact("%d source(s) failed: %s" % (len(errors), "; ".join(errors))))
    return {"window": [iso(start), iso(now)], "burn": burn, "sources": {k: v["status"] for k, v in sources.items()}}
