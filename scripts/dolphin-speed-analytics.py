#!/usr/bin/env python3
"""Read-only management-account proxy for dolphin-reconcile's speed check (ejc3/aws#1783).

Cloudflare's Account Analytics Read permission group also authorizes account-wide Zero Trust
Gateway, WARP, Access and Audit Log datasets in this shared Cloudflare account. Rather than
placing an account-wide analytics token in the Dolphin AWS account, this Lambda keeps the
token in the management account and executes only two hardcoded aggregate GraphQL queries:
  - query == "worker": workersInvocationsAdaptive for scriptName == WORKER_NAME
  - query == "rum":    rumPerformanceEventsAdaptiveGroups for requestHost == RUM_HOST
"""
from datetime import datetime, timedelta, timezone
import json
import os
import re
import urllib.error
import urllib.request

CF_GRAPHQL = "https://api.cloudflare.com/client/v4/graphql"
ISO_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")
PATH_RE = re.compile(r"^/[A-Za-z0-9/_.-]{0,128}$")
MAX_SPAN = timedelta(hours=24)
MAX_LOOKBACK = timedelta(days=35)
MAX_FUTURE = timedelta(minutes=5)
MAX_PATHS = 100
DEFAULT_WORKER = "dolphin-labs-prod"
DEFAULT_RUM_HOST = "gamesworthwatching.com"

_TOKEN_CACHE = None


def _worker_query(worker_name):
    # Static literal filter value validated against strict identifier regex.
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", worker_name):
        raise ValueError("invalid WORKER_NAME")
    return (
        'query($a:Time!,$b:Time!,$acc:String!){viewer{accounts(filter:{accountTag:$acc}){'
        f'workersInvocationsAdaptive(limit:1,filter:{{scriptName:"{worker_name}",datetime_geq:$a,datetime_lt:$b}}){{'
        'sum{requests} quantiles{cpuTimeP50 cpuTimeP99 wallTimeP50 wallTimeP90 wallTimeP99}}}}}'
    )


def _rum_query(rum_host):
    if not re.fullmatch(r"[a-z0-9.-]{1,128}", rum_host):
        raise ValueError("invalid RUM_HOST")
    return (
        'query($a:Time!,$b:Time!,$acc:String!,$paths:[string!]){viewer{accounts(filter:{accountTag:$acc}){'
        f'rumPerformanceEventsAdaptiveGroups(limit:100,filter:{{datetime_geq:$a,datetime_lt:$b,requestHost:"{rum_host}",requestPath_in:$paths}}){{'
        'count dimensions{requestPath} quantiles{firstContentfulPaintP50 firstContentfulPaintP90}}}}}'
    )


def _parse_utc(value, name):
    if not isinstance(value, str) or not ISO_UTC.fullmatch(value):
        raise ValueError(f"{name} must be an ISO-8601 UTC timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate_event(event, now=None):
    if not isinstance(event, dict):
        raise ValueError("event must be a JSON object")
    query = event.get("query")
    if query not in ("worker", "rum"):
        raise ValueError("query must be 'worker' or 'rum'")
    allowed_keys = {"query", "from", "to"} if query == "worker" else {"query", "from", "to", "paths"}
    extra = sorted(set(event) - allowed_keys)
    if extra:
        raise ValueError(f"unexpected keys: {', '.join(extra)}")
    t_from = _parse_utc(event.get("from"), "from")
    t_to = _parse_utc(event.get("to"), "to")
    if t_from >= t_to:
        raise ValueError("from must be strictly before to")
    if t_to - t_from > MAX_SPAN:
        raise ValueError("window exceeds 24 hours")
    ref = now or datetime.now(timezone.utc)
    if t_from < ref - MAX_LOOKBACK:
        raise ValueError("from is older than 35 days")
    if t_to > ref + MAX_FUTURE:
        raise ValueError("to is too far in the future")
    out = {"query": query, "from": event["from"], "to": event["to"]}
    if query == "rum":
        paths = event.get("paths")
        if not isinstance(paths, list) or not (1 <= len(paths) <= MAX_PATHS):
            raise ValueError("paths must be a list of 1 to 100 paths")
        clean = []
        for p in paths:
            if not isinstance(p, str) or not PATH_RE.fullmatch(p) or ".." in p.split("/"):
                raise ValueError("invalid path in paths")
            clean.append(p)
        out["paths"] = clean
    return out


def _get_token(secret_id):
    global _TOKEN_CACHE
    if _TOKEN_CACHE:
        return _TOKEN_CACHE
    import boto3

    client = boto3.client("secretsmanager")
    token = client.get_secret_value(SecretId=secret_id)["SecretString"].strip()
    if not token:
        raise RuntimeError("Cloudflare token secret is empty")
    _TOKEN_CACHE = token
    return token


def _post_graphql(token, payload, timeout=20):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        CF_GRAPHQL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "dolphin-speed-analytics/1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Cloudflare GraphQL HTTP {err.code}") from None
    except urllib.error.URLError as err:
        raise RuntimeError(f"Cloudflare GraphQL network error: {err.reason}") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise RuntimeError("Cloudflare GraphQL returned non-JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("Cloudflare GraphQL returned unexpected response")
    if data.get("errors"):
        codes = [
            ((e or {}).get("extensions") or {}).get("code") or (e or {}).get("message") or "error"
            for e in data["errors"][:3]
        ]
        raise RuntimeError("Cloudflare GraphQL errors: " + "; ".join(str(c)[:80] for c in codes))
    accounts = ((data.get("data") or {}).get("viewer") or {}).get("accounts")
    if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
        raise RuntimeError("Cloudflare GraphQL did not return the account")
    return accounts[0]


def handle(event, *, get_token=None, post_graphql=None, env=None, now=None):
    req = validate_event(event, now=now)
    cfg = os.environ if env is None else env
    account_id = (cfg.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", account_id):
        raise RuntimeError("CLOUDFLARE_ACCOUNT_ID is not configured")
    secret_id = (cfg.get("CLOUDFLARE_TOKEN_SECRET") or "cloudflare-observability-token").strip()
    worker_name = (cfg.get("WORKER_NAME") or DEFAULT_WORKER).strip()
    rum_host = (cfg.get("RUM_HOST") or DEFAULT_RUM_HOST).strip()

    token = (get_token or _get_token)(secret_id)
    variables = {"a": req["from"], "b": req["to"], "acc": account_id}
    if req["query"] == "worker":
        gql = _worker_query(worker_name)
        field = "workersInvocationsAdaptive"
    else:
        gql = _rum_query(rum_host)
        variables["paths"] = req["paths"]
        field = "rumPerformanceEventsAdaptiveGroups"

    account_data = (post_graphql or _post_graphql)(token, {"query": gql, "variables": variables})
    rows = account_data.get(field)
    if not isinstance(rows, list):
        raise RuntimeError(f"Cloudflare GraphQL missing {field}")
    return {field: rows}


def lambda_handler(event, _context):
    return handle(event)
