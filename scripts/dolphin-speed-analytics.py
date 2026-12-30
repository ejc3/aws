#!/usr/bin/env python3
"""One-way management-account exporter for Dolphin/Speed Cloudflare metrics (ejc3/aws#1783).

Cloudflare's Account Analytics Read permission group also authorizes account-wide Zero Trust
Gateway, WARP, Access and Audit Log datasets in this shared Cloudflare account. Rather than
placing an account-wide analytics token in the Dolphin AWS account or opening a reverse trust
path into the management account, this hourly Lambda keeps the read-only token in the
management account, runs one static aggregate GraphQL query for dolphin-labs-prod and
gamesworthwatching.com, and pushes only the aggregate metrics into CloudWatch namespace
Dolphin/Speed in the Dolphin account.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import re
import urllib.error
import urllib.request

CF_GRAPHQL = "https://api.cloudflare.com/client/v4/graphql"
WINDOW_HOURS = 4
MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_WORKER = "dolphin-labs-prod"
DEFAULT_RUM_HOST = "gamesworthwatching.com"
DEFAULT_NAMESPACE = "Dolphin/Speed"
DEFAULT_REGION = "us-west-1"

PAGE_PATHS = (
    ("/", "home"),
    ("/nfl", "nfl"),
    ("/nba", "nba"),
    ("/college", "college"),
    ("/nhl", "nhl"),
    ("/nfl/standings", "standings"),
    ("/your-teams", "your-teams"),
    ("/nfl/news", "news"),
)
PATH_TO_PAGE = dict(PAGE_PATHS)

# Static query string with typed GraphQL variables only (no interpolation).
QUERY = (
    "query($a:Time!,$b:Time!,$acc:string!,$worker:string!,$host:string!,$paths:[string!]){"
    "viewer{accounts(filter:{accountTag:$acc}){"
    "worker:workersInvocationsAdaptive(limit:1,filter:{scriptName:$worker,datetime_geq:$a,datetime_lt:$b}){"
    "sum{requests} quantiles{cpuTimeP50 cpuTimeP99 wallTimeP50 wallTimeP90 wallTimeP99}}"
    "pages:rumPerformanceEventsAdaptiveGroups(limit:50,filter:{datetime_geq:$a,datetime_lt:$b,requestHost:$host,requestPath_in:$paths}){"
    "count dimensions{requestPath} quantiles{firstContentfulPaintP50 firstContentfulPaintP90}}"
    'team:rumPerformanceEventsAdaptiveGroups(limit:1,filter:{datetime_geq:$a,datetime_lt:$b,requestHost:$host,requestPath_like:"/team/%"}){'
    "count quantiles{firstContentfulPaintP50 firstContentfulPaintP90}}"
    'game:rumPerformanceEventsAdaptiveGroups(limit:1,filter:{datetime_geq:$a,datetime_lt:$b,requestHost:$host,requestPath_like:"/game/%"}){'
    "count quantiles{firstContentfulPaintP50 firstContentfulPaintP90}}"
    "}}}"
)

WORKER_QUANTILE_METRICS = (
    ("cpuTimeP50", "WorkerCpuP50Ms"),
    ("cpuTimeP99", "WorkerCpuP99Ms"),
    ("wallTimeP50", "WorkerWallP50Ms"),
    ("wallTimeP90", "WorkerWallP90Ms"),
    ("wallTimeP99", "WorkerWallP99Ms"),
)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _get_token(secret_id):
    # Read fresh on each hourly invocation so secret rotation takes effect immediately.
    import boto3

    client = boto3.client("secretsmanager")
    token = client.get_secret_value(SecretId=secret_id)["SecretString"].strip()
    if not token:
        raise RuntimeError("Cloudflare token secret is empty")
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
            raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Cloudflare GraphQL HTTP {err.code}") from None
    except urllib.error.URLError as err:
        raise RuntimeError(f"Cloudflare GraphQL network error: {err.reason}") from None
    except (TimeoutError, OSError) as err:
        raise RuntimeError(f"Cloudflare GraphQL read error: {type(err).__name__}") from None
    if len(raw_bytes) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Cloudflare GraphQL response too large")
    try:
        raw = raw_bytes.decode("utf-8")
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("Cloudflare GraphQL returned non-JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError("Cloudflare GraphQL returned unexpected response")
    if data.get("errors"):
        codes = []
        for entry in data["errors"][:3]:
            if isinstance(entry, dict):
                ext = entry.get("extensions")
                code = (ext.get("code") if isinstance(ext, dict) else None) or entry.get("message") or "error"
            else:
                code = str(entry)
            codes.append(str(code)[:80])
        raise RuntimeError("Cloudflare GraphQL errors: " + "; ".join(codes))
    accounts = ((data.get("data") or {}).get("viewer") or {}).get("accounts")
    if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
        raise RuntimeError("Cloudflare GraphQL did not return the account")
    return accounts[0]


def _fcp_metrics(page_name, row, timestamp):
    if not isinstance(row, dict):
        return []
    count = row.get("count")
    if not _is_number(count) or count <= 0:
        return []
    quantiles = row.get("quantiles")
    if not isinstance(quantiles, dict):
        return []
    dims = [{"Name": "Page", "Value": page_name}]
    out = []
    for cf_key, metric_name in (
        ("firstContentfulPaintP50", "VisitorFcpP50Ms"),
        ("firstContentfulPaintP90", "VisitorFcpP90Ms"),
    ):
        val = quantiles.get(cf_key)
        if _is_number(val) and val >= 0:
            out.append({
                "MetricName": metric_name,
                "Dimensions": dims,
                "Timestamp": timestamp,
                "Value": round(val / 1000),
                "Unit": "Milliseconds",
            })
    return out


def build_metrics(account_data, *, worker_name, timestamp):
    metrics = []
    pages = account_data.get("pages")
    if isinstance(pages, list):
        for row in pages:
            if not isinstance(row, dict):
                continue
            dims = row.get("dimensions")
            path = dims.get("requestPath") if isinstance(dims, dict) else None
            page_name = PATH_TO_PAGE.get(path)
            if page_name:
                metrics.extend(_fcp_metrics(page_name, row, timestamp))

    for alias in ("team", "game"):
        rows = account_data.get(alias)
        if isinstance(rows, list) and rows:
            metrics.extend(_fcp_metrics(alias, rows[0], timestamp))

    worker_rows = account_data.get("worker")
    if isinstance(worker_rows, list) and worker_rows and isinstance(worker_rows[0], dict):
        row = worker_rows[0]
        dims = [{"Name": "Worker", "Value": worker_name}]
        summary = row.get("sum")
        if isinstance(summary, dict) and _is_number(summary.get("requests")) and summary["requests"] >= 0:
            metrics.append({
                "MetricName": "WorkerRequests",
                "Dimensions": dims,
                "Timestamp": timestamp,
                "Value": summary["requests"],
                "Unit": "Count",
            })
        quantiles = row.get("quantiles")
        if isinstance(quantiles, dict):
            for cf_key, metric_name in WORKER_QUANTILE_METRICS:
                val = quantiles.get(cf_key)
                if _is_number(val) and val >= 0:
                    metrics.append({
                        "MetricName": metric_name,
                        "Dimensions": dims,
                        "Timestamp": timestamp,
                        "Value": round(val / 1000),
                        "Unit": "Milliseconds",
                    })
    return metrics


def _put_metrics(role_arn, region, namespace, metric_data):
    import boto3

    sts = boto3.client("sts")
    creds = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName="dolphin-speed-analytics",
        DurationSeconds=900,
    )["Credentials"]
    cw = boto3.client(
        "cloudwatch",
        region_name=region,
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
    )
    for start in range(0, len(metric_data), 100):
        cw.put_metric_data(Namespace=namespace, MetricData=metric_data[start : start + 100])


def handle(event=None, *, get_token=None, post_graphql=None, put_metrics=None, env=None, now=None):
    cfg = os.environ if env is None else env
    account_id = (cfg.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", account_id):
        raise RuntimeError("CLOUDFLARE_ACCOUNT_ID is not configured")
    secret_id = (cfg.get("CLOUDFLARE_TOKEN_SECRET") or "cloudflare-observability-token").strip()
    worker_name = (cfg.get("WORKER_NAME") or DEFAULT_WORKER).strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", worker_name):
        raise RuntimeError("WORKER_NAME is invalid")
    rum_host = (cfg.get("RUM_HOST") or DEFAULT_RUM_HOST).strip()
    if not re.fullmatch(r"[a-z0-9.-]{1,128}", rum_host):
        raise RuntimeError("RUM_HOST is invalid")
    role_arn = (cfg.get("METRIC_WRITER_ROLE_ARN") or "").strip()
    if not re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/dolphin-speed-metrics-writer", role_arn):
        raise RuntimeError("METRIC_WRITER_ROLE_ARN is invalid")
    namespace = (cfg.get("METRIC_NAMESPACE") or DEFAULT_NAMESPACE).strip()
    if namespace != DEFAULT_NAMESPACE:
        raise RuntimeError("METRIC_NAMESPACE must be Dolphin/Speed")
    region = (cfg.get("METRIC_REGION") or DEFAULT_REGION).strip()
    if not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]+", region):
        raise RuntimeError("METRIC_REGION is invalid")

    dry_run = isinstance(event, dict) and bool(event.get("dry_run"))
    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    t_from = (ref - timedelta(hours=WINDOW_HOURS)).isoformat().replace("+00:00", "Z")
    t_to = ref.isoformat().replace("+00:00", "Z")

    token = (get_token or _get_token)(secret_id)
    variables = {
        "a": t_from,
        "b": t_to,
        "acc": account_id,
        "worker": worker_name,
        "host": rum_host,
        "paths": [p for p, _ in PAGE_PATHS],
    }
    account_data = (post_graphql or _post_graphql)(token, {"query": QUERY, "variables": variables})
    metrics = build_metrics(account_data, worker_name=worker_name, timestamp=ref)
    if metrics and not dry_run:
        (put_metrics or _put_metrics)(role_arn, region, namespace, metrics)

    return {
        "dry_run": dry_run,
        "from": t_from,
        "to": t_to,
        "metrics": len(metrics),
        "published": 0 if dry_run else len(metrics),
    }


def lambda_handler(event, _context):
    return handle(event)
