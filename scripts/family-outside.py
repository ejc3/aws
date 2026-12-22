"""family-outside: does Family answer, on the public path a person's phone takes? (family-outside.tf)

Runs every minute, once from a network with IPv4 and once from one with IPv6 only. For each target it looks the host up,
connects over exactly that kind of address, checks the certificate, and compares the answer. One line of log for each
target carries the metric Answered (1 or 0, CloudWatch's embedded metric format) and, for a 0, what was wrong.

It reads two public addresses, signs in nowhere and holds no secret. A run that fails altogether writes no metric, and
the alarms count a missing minute as a failed one.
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


def ask(target, network):
    """What is wrong with this target over this network, or None."""
    found = socket.getaddrinfo(target["host"], 443, KINDS[network], socket.SOCK_STREAM)
    with socket.socket(KINDS[network], socket.SOCK_STREAM) as plain:
        plain.settimeout(PATIENCE)
        plain.connect(found[0][4])
        # Over "IPv6" to ::ffff:a.b.c.d is IPv4 in disguise, and says nothing about IPv6.
        peer = ipaddress.ip_address(plain.getpeername()[0])
        if network == "IPv6" and peer.ipv4_mapped:
            return "the address is IPv4 written as IPv6"
        with ssl.create_default_context().wrap_socket(plain, server_hostname=target["host"]) as secure:
            connection = http.client.HTTPConnection(target["host"])
            connection.sock = secure
            connection.request("GET", target["path"], headers={"User-Agent": "uptime-check", "Connection": "close"})
            answer = connection.getresponse()
            body = answer.read(65536)
    if answer.status != target["status"]:
        return f"status {answer.status}, not {target['status']}"
    try:
        said = json.loads(body)
    except ValueError:
        said = None
    if not isinstance(said, dict):
        return "the answer is not JSON"
    wrong = [key for key, value in target["says"].items() if said.get(key) != value]
    return f"the answer's {', '.join(wrong)} is not as expected" if wrong else None


def handler(event, context=None):
    network = os.environ["NETWORK"]
    for target in json.loads(os.environ["TARGETS"]):
        try:
            wrong = ask(target, network)
        except Exception as error:  # refused, timed out, no address, a bad certificate: all "it does not answer"
            wrong = f"{type(error).__name__}: {error}"
        print(json.dumps({
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": "FamilyOutside",
                    "Dimensions": [["Site", "Service", "Network"]],
                    "Metrics": [{"Name": "Answered"}],
                }],
            },
            "Site": target["site"],
            "Service": target["service"],
            "Network": network,
            "Answered": 0 if wrong else 1,
            **({"Wrong": wrong} if wrong else {}),
        }))
