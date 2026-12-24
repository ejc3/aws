"""Keep only Family's own mail out of all that is sent to the test inbox (main.tf).

SES asks this before it stores a message, and waits for the answer. A message goes on only when it is from Family's
sender and passes DMARC for that sender's domain (relaxed alignment counts a signature of any name under the same
organisation's domain). Anything else, anything unreadable, headers SES has cut short and any mistake here stops it. Nothing of a message is logged, only what was decided.
"""
import os
from email.utils import getaddresses


def ours(record, sender):
    mail, receipt = record["ses"]["mail"], record["ses"]["receipt"]
    # One From line with one address in it: DMARC speaks for the domain of that line and no other.
    lines = mail["commonHeaders"]["from"]
    named = [h for h in mail["headers"] if h["name"].lower() == "from"]
    addresses = [address.lower() for _, address in getaddresses(lines)]
    return (
        receipt["dmarcVerdict"]["status"] == "PASS"
        and receipt["virusVerdict"]["status"] == "PASS"
        # Cut off, a second From line could be out of sight. Missing counts as cut off.
        and mail.get("headersTruncated") in (False, "false")
        and len(named) == 1
        and addresses == [sender.lower()]
    )


def handler(event, _context=None):
    keep = False
    try:
        [record] = event["Records"]
        keep = ours(record, os.environ["SENDER"])
    except Exception as error:  # noqa: BLE001 - an answer that is not a stop would let the message in
        print(f"stopped: could not read the message ({type(error).__name__})")
    else:
        print("kept" if keep else "stopped: not from Family's sender")
    return {"disposition": "CONTINUE" if keep else "STOP_RULE_SET"}
