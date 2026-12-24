"""family-outside: does Family answer, on the public path a person's phone takes? (family-outside.tf)

Runs every minute, once from a network with IPv4 and once from one with IPv6 only. For each target it looks the host up,
connects over exactly that kind of address, checks the certificate, and compares the answer. One line of log for each
target carries the metric Answered (1 or 0, CloudWatch's embedded metric format) and, for a 0, what was wrong.

The API also says whether its database's access rules are as they were set (databaseRules: ok, differs or unknown). An
answer adds RulesUnclear and, when the API can tell, RulesDiffer, each 1 or 0. No answer adds neither: Answered tells of that.
It says the same way whether its sweep of what is due for deletion runs (sweep: ok, starting or late): SweepLate, 1 or 0.
And whether a replication slot is left unread (replicationSlots): SlotUnread, 1 or 0, once the API says the word.
And the API's word on visitor addresses (visitorAddress): VisitorAddressBad, 1 unless it is on or off.
Every connection that gets as far as a checked certificate adds CertificateDays, the whole days it has left.

The identity service's /health is behind Cloudflare Access: its target carries the token's headers, which go to that host
alone (a redirect is never followed) and are never logged. It is healthy at 200; at 503 the log says which words are not
ok. Its answer also says whether it keeps a promise about deleted people: PromiseLate, 1 or 0 (index late or failed, or
dates failed), though the service still answers. DatesWaiting, 1 while the birth dates are not opened (waiting or failed). And whether a household whose access was ended is still open at Family
(householdClosing): HouseholdOpen, 1 or 0. And whether a case waits for a person, or the job that carries out deletions stands still (endingWaits,
ending): EndingWaits, 0, 1 or 2.

It signs in nowhere else. A run that fails altogether writes no metric, and the alarms count a missing minute as a failed one.
"""

import http.client
import ipaddress
import json
import os
import socket
import ssl
import time

PATIENCE = 8  # seconds for each step; a phone's person has given up long before
KINDS = {"IPv4": socket.AF_INET, "IPv6": socket.AF_INET6}
HEALTH_WORDS = ("directory", "wrapping", "locks", "finding", "index", "dates", "clock")  # the identity service's /health


def ask(target, network, found):
    """What is wrong with this target over this network, or None; and what it said. The certificate's days go in found."""
    places = socket.getaddrinfo(target["host"], 443, KINDS[network], socket.SOCK_STREAM)
    with socket.socket(KINDS[network], socket.SOCK_STREAM) as plain:
        plain.settimeout(PATIENCE)
        plain.connect(places[0][4])
        # Over "IPv6" to ::ffff:a.b.c.d is IPv4 in disguise, and says nothing about IPv6.
        peer = ipaddress.ip_address(plain.getpeername()[0])
        if network == "IPv6" and peer.ipv4_mapped:
            return "the address is IPv4 written as IPv6", {}
        with ssl.create_default_context().wrap_socket(plain, server_hostname=target["host"]) as secure:
            ends = ssl.cert_time_to_seconds(secure.getpeercert()["notAfter"])
            found["CertificateDays"] = int((ends - time.time()) // 86400)
            connection = http.client.HTTPConnection(target["host"])
            connection.sock = secure
            connection.request("GET", target["path"], headers={"User-Agent": "uptime-check", "Connection": "close",
                                                              **target.get("headers", {})})
            answer = connection.getresponse()
            body = answer.read(65536)
    try:
        said = json.loads(body)
    except ValueError:
        said = None
    if answer.status != target["status"]:
        words = said if target.get("promises") and isinstance(said, dict) else {}
        unwell = ", ".join(f"{key}={str(words[key])[:20]}" for key in HEALTH_WORDS if words.get(key, "ok") not in ("ok", "off", "waiting"))
        return f"status {answer.status}, not {target['status']}" + (f" ({unwell})" if unwell else ""), {}
    if not isinstance(said, dict):
        return "the answer is not JSON", {}
    wrong = [key for key, value in target["says"].items() if said.get(key) != value]
    return (f"the answer's {', '.join(wrong)} is not as expected" if wrong else None), said


def rules(said):
    """The metrics for what the API said of its database's access rules."""
    state = said.get("databaseRules")
    if state in ("ok", "differs"):
        return {"RulesUnclear": 0, "RulesDiffer": int(state == "differs")}
    # Any other word, or none, means that nobody could look; "off" from an API that is on too. That says nothing about
    # whether they differ, so a restart gives no all-clear.
    return {"RulesUnclear": 1}


def sweep(said):
    """The metric for what the API said of its deletion sweep."""
    state = said.get("sweep")
    # Just started, it has not swept yet: neither late nor all clear.
    return {} if state == "starting" else {"SweepLate": int(state != "ok")}


def promises(said):
    """The metric for what the identity service says of deleted people's fingerprints and dates."""
    # Birth dates not opened yet: Family is refused meanwhile, and the service says "failed" only after some minutes.
    return {"PromiseLate": int(said.get("index") in ("late", "failed") or said.get("dates") == "failed"),
            "DatesWaiting": int(said.get("dates") in ("waiting", "failed"))}  # "waiting" turns into "failed": no all-clear


def closing(said, expected):
    """The metric for households whose access was ended and that Family has not closed (the identity service's word)."""
    state = said.get("householdClosing")
    if state in ("ok", "late", "failed"):
        return {"HouseholdOpen": int(state != "ok")}
    # "off" (Family's key is not set), no field, or a word nobody knows: bad once the key is meant to be set. Before
    # that, "off" says nothing is waiting, and clears an alarm.
    if expected:
        return {"HouseholdOpen": 1}
    return {"HouseholdOpen": 0} if state == "off" else {}


def waits(said, live, off_is_wrong):
    """The metric for a case that waits for a person, and for the job that carries out deletions: 0 all well, 1 something waits, 2 the job stands
    still or nobody can tell. `live`: the version that says endingWaits is there, so an answer without it is a fault. `off_is_wrong`: from when
    real people can delete something, so the job has to be on."""
    word, job = said.get("endingWaits"), said.get("ending")
    if "endingWaits" not in said and not live:
        return {}
    known = {"off": 2 if off_is_wrong else 0, "ok": 0, "long": 1, "stopped": 2}
    state = known.get(word, 2) if isinstance(word, str) else 2
    # the job's own word: off, ok, waiting and overdue are fine, late and failed aren't, and neither is one that nobody knows
    return {"EndingWaits": state if job in (None, "off", "ok", "waiting", "overdue") else 2}


_headers = {}


def access(name):
    """The Access token's two headers. In the parameter store, not in this function's settings, and read again after ten minutes, so that a
    renewed one is taken. Over the address that has IPv6 as well: one of the two functions has no other way out."""
    at, held = _headers.get(name, (None, None))
    if at is not None and time.monotonic() - at <= 600:
        return held
    try:
        import boto3
        from botocore.config import Config

        store = boto3.client("ssm", config=Config(use_dualstack_endpoint=True, connect_timeout=PATIENCE, read_timeout=PATIENCE, retries={"total_max_attempts": 2}))
        held = json.loads(store.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"])
        _headers[name] = (time.monotonic(), held)
    except Exception:
        if held is None:
            raise  # and one that is held may still be good
    return held


def slots(said):
    """The metric for a replication slot nobody reads (replicationSlots: ok, unused or unknown)."""
    if "replicationSlots" not in said:  # not every API that is live says it yet (dolphin-labs #8861)
        return {}
    return {"SlotUnread": int(said["replicationSlots"] != "ok")}


def visitors(said):
    """The metric for the API's word on the visitor addresses the website sends it (visitorAddress)."""
    if "visitorAddress" not in said:  # an API from before the word
        return {}
    # "checking" lasts seconds after a start; the alarm's many readings tell one that stays.
    return {"VisitorAddressBad": int(said["visitorAddress"] not in ("on", "off"))}


def handler(event, context=None):
    network = os.environ["NETWORK"]
    for target in json.loads(os.environ["TARGETS"]):
        found = {}
        try:
            if target.get("access"):
                target["headers"] = access(target["access"])
            wrong, said = ask(target, network, found)
            if wrong and target.get("access") and wrong.startswith(("status 302", "status 401", "status 403")):
                _headers.pop(target["access"], None)  # perhaps it was renewed: the next minute reads it again
            if not wrong and target.get("rules"):
                found.update(**rules(said), **sweep(said), **slots(said), **visitors(said))
            if target.get("promises"):
                if not wrong:
                    found.update(**promises(said), **closing(said, target.get("closing", False)),
                                 **waits(said, target.get("waits_live", False), target.get("off_is_wrong", False)))
        except Exception as error:  # refused, timed out, no address, a bad certificate: all "it does not answer"
            # An error about a header would quote it, and the token is one.
            wrong = f"{type(error).__name__}: {error}" if not target.get("access") else type(error).__name__
        print(json.dumps({
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": "FamilyOutside",
                    "Dimensions": [["Site", "Service", "Network"]],
                    "Metrics": [{"Name": "Answered"}],
                }] + ([{  # the same database whichever network asked
                    "Namespace": "FamilyOutside",
                    "Dimensions": [["Site"]],
                    "Metrics": [{"Name": name} for name in found],
                }] if found else []),
            },
            "Site": target["site"],
            "Service": target["service"],
            "Network": network,
            "Answered": 0 if wrong else 1,
            **found,
            **({"Wrong": wrong} if wrong else {}),
        }))
