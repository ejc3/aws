#!/usr/bin/env python3
"""The merge queue's bypass of dolphin-labs' `main-pr-required` ruleset: take it off on trial, or put it back.

    scripts/dolphin-labs-main-bypass.py off                          # what would change; writes nothing
    scripts/dolphin-labs-main-bypass.py off --apply --for 60m --issue N   # off, watched, and back by itself unless it proved good
    scripts/dolphin-labs-main-bypass.py settle --issue N             # puts it back if a trial died; for the watch, any time
    scripts/dolphin-labs-main-bypass.py on --apply                   # puts it back now

Run it on the jumpbox as someone who administers dolphin-labs (`gh`'s own sign-in). N is an issue of ejc3/aws.

The trial. Once a minute it looks at the queue's batches. It puts the bypass back at once when a batch has had its four
checks green for over 10 minutes and has not landed, when an alarm for a CI controller that is down has an open issue,
when `put it back` is commented on the issue from the repository owner's account, when GitHub could not be read for 10
minutes, or when somebody else has put it back already. When the time is up it leaves the bypass off only if at least
three batches have landed since with their four checks green. However it ends, a crash or a signal included, anything but
that puts the bypass back. The owner and their agents share that account and need not be told apart: the comment only
brings back what was there before.

If the whole process dies (a kill, a reboot), `settle` puts the bypass back: whenever it is off, and the trial's comment
on the issue says neither `kept` nor `running` with a sign of life from the last 15 minutes.

It sends the bypass list alone, so no rule can change with it, and reads everything back. `off` refuses a list with anybody
else on it: that is somebody's decision, not this script's to drop. `on` adds the queue's App whatever else is there, for
it is run when something is wrong already. The ruleset is not in Terraform on purpose: dolphin-labs' tools/ci-controller-rollback.sh writes it
in an emergency, and the next apply here would undo that.
"""
import argparse
import datetime
import json
import re
import signal
import subprocess
import sys
import time

LIMIT = 60  # A call that hangs is one that failed.
REPOSITORY = "repos/dolphin-labs-hq/dolphin-labs"
ISSUES = "repos/ejc3/aws/issues"
NAME = "main-pr-required"
# `gh api /apps/dolphin-labs-merge-queue -q .id`; "pull_request": it may only merge a pull request past the rules.
QUEUE = {"actor_id": 5944557, "actor_type": "Integration", "bypass_mode": "pull_request"}
# Without these on main, taking the bypass off would hold the queue to nothing.
CHECKS = ("dolphin / unit", "review decision", "head review", "preflight / checks")
CONTROLLER, ACTIONS = 6200637, 15368
# What GitHub takes back; the rest of its answer (id, dates, links) it only gives.
FIELDS = ("name", "target", "enforcement", "conditions", "rules", "bypass_actors")

LOOK = 60
# Of 60 batches of 23 and 24 December the slowest landed 261 seconds after its last check was green.
STUCK = 10 * 60
BLIND = 10 * 60
NEEDED = 3
SAY = 5 * 60
DEAD = 15 * 60
ALARMS = {"dolphin-ci-controller-down", "dolphin-ci-controller-silent"}
# What one look costs of GitHub's 5,000 points an hour for GraphQL, measured.
POINTS = 18
WORD = "put it back"
MARK = "<!-- dolphin-labs-main-bypass: {} -->"

# Not `checkName` on the suites as well: for a job of GitHub Actions with a slash in its name GitHub then lists none.
CHECK = """%s: checkRuns(first: 10, filterBy: {checkName: "%s", checkType: ALL}) { nodes { databaseId conclusion completedAt } }"""
BATCH = f"""number state mergedAt headRefName author {{ login }}
      commits(last: 1) {{ nodes {{ commit {{ status {{ context(name: "{CHECKS[2]}") {{ state createdAt }} }}
        controller: checkSuites(first: 5, filterBy: {{appId: {CONTROLLER}}}) {{ nodes {{
          {CHECK % ("unit", CHECKS[0])}
          {CHECK % ("decision", CHECKS[1])} }} }}
        actions: checkSuites(first: 30, filterBy: {{appId: {ACTIONS}}}) {{ nodes {{
          {CHECK % ("preflight", CHECKS[3])} }} }} }} }} }}"""
SEEN = """query { repository(owner: "dolphin-labs-hq", name: "dolphin-labs") {
  refs(refPrefix: "refs/heads/merge-queue/", first: 30) { pageInfo { hasNextPage } nodes {
    associatedPullRequests(first: 1, states: OPEN) { nodes { %s } } } }
  pullRequests(last: 10, states: MERGED, orderBy: {field: UPDATED_AT, direction: ASC}) { nodes { %s } }
  issues(first: 50, states: OPEN, labels: ["alert"], orderBy: {field: CREATED_AT, direction: DESC}) { nodes { title } } } }""" % (BATCH, BATCH)


class Refused(Exception):
    pass


class Unsettled(Refused):
    """Something was sent, or has to be: this is never said to be `refused`, which means that nothing was changed."""


class Ended(BaseException):
    """A signal: not an error, and nothing may swallow it."""


def gh(*args, body=None):
    said = f"gh api {' '.join(args)[:120]}"
    try:
        done = subprocess.run(["gh", "api", *args], input=json.dumps(body) if body else None, text=True, capture_output=True, timeout=LIMIT)
        if done.returncode:
            raise Refused(f"{said}: {done.stderr.strip()[:300]}")
        return json.loads(done.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as problem:
        raise Refused(f"{said}: {type(problem).__name__} {str(problem)[:200]}") from problem


def tell(text, to=None):
    """Nobody listening any more is no reason to stop."""
    try:
        print(text, file=to or sys.stdout, flush=True)
    except (OSError, ValueError):
        pass


# --- the ruleset -----------------------------------------------------------------------


def read():
    listed = gh(f"{REPOSITORY}/rulesets?includes_parents=false&per_page=100")
    found = [one["id"] for one in listed if one["name"] == NAME]
    if len(found) != 1:
        raise Refused(f"expected one ruleset named {NAME}, found {len(found)}")
    path = f"{REPOSITORY}/rulesets/{found[0]}"
    live = gh(path)
    if "bypass_actors" not in live:
        raise Refused("GitHub does not show the bypass list to this account: it does not administer the repository")
    return path, {field: live[field] for field in FIELDS}


def is_queue(actor):
    """In whatever mode: one that may always go past the rules is no less a bypass."""
    return all(actor.get(key) == QUEUE[key] for key in ("actor_id", "actor_type"))


def others(ruleset):
    return [actor for actor in ruleset["bypass_actors"] if not is_queue(actor)]


def state_of(ruleset):
    """`off`, `on`, or None for the queue in another mode than it had: neither."""
    queue = [actor for actor in ruleset["bypass_actors"] if is_queue(actor)]
    if not queue:
        return "off"
    return "on" if [actor.get("bypass_mode") for actor in queue] == [QUEUE["bypass_mode"]] else None


def is_off():
    return state_of(read()[1]) == "off"


def may_go(ruleset):
    """Refuses to take the bypass off a ruleset that would then hold the queue to less than meant, or let others past."""
    if others(ruleset):
        raise Refused(f"others may bypass {NAME} too, and this script knows nothing of them: {json.dumps(others(ruleset))}")
    if ruleset["enforcement"] != "active":
        raise Refused(f"{NAME} is {ruleset['enforcement']}, not active")
    if ruleset["target"] != "branch" or "~DEFAULT_BRANCH" not in ruleset["conditions"]["ref_name"]["include"]:
        raise Refused(f"{NAME} is not about the default branch any more")
    required = {
        check["context"]
        for rule in ruleset["rules"]
        if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    }
    if set(CHECKS) - required:
        raise Refused(f"main does not require {', '.join(sorted(set(CHECKS) - required))}")


def change(bypass, write=True):
    """Makes the bypass `on` or `off`, and says what it did."""
    path, before = read()
    if bypass == "off":
        may_go(before)
    if state_of(before) == bypass:
        return f"the queue's bypass is already {bypass}; nothing to do"
    wanted = others(before) + [QUEUE] if bypass == "on" else []
    if not write:
        return f"bypass_actors {json.dumps(before['bypass_actors'])} -> {json.dumps(wanted)}; nothing written, add --apply"
    try:
        gh("-X", "PUT", path, "--input", "-", body={"bypass_actors": wanted})
        live = read()[1]
    except Refused as problem:
        raise Unsettled(f"THE CHANGE WAS SENT, and whether GitHub made it is not known: run this again without --apply to see. {problem}") from problem
    if state_of(live) != bypass:
        raise Unsettled(f"THE CHANGE WAS SENT, but GitHub still answers bypass_actors {json.dumps(live['bypass_actors'])}")
    changed = ", ".join(field for field in FIELDS if field != "bypass_actors" and live[field] != before[field])
    rest = f"LOOK AT IT: meanwhile something else changed in {changed}" if changed else "everything else as it was"
    return f"written and read back: the queue's bypass is {bypass}, {rest}"


# --- the trial -------------------------------------------------------------------------


def seconds(stamp):
    return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def clock(at):
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%H:%M")


def green_since(commit):
    """When the last of a commit's four checks turned green, or None."""
    status = (commit["status"] or {}).get("context")
    if not status or status["state"] != "SUCCESS":
        return None
    at = [seconds(status["createdAt"])]
    for by, alias in (("controller", "unit"), ("controller", "decision"), ("actions", "preflight")):
        runs = [run for suite in commit[by]["nodes"] for run in suite[alias]["nodes"]]
        # Each try to land marks the batch ready, which starts a preflight that skips itself. It says nothing new, and must
        # not start the ten minutes again.
        said = [run for run in runs if run["conclusion"] not in ("SKIPPED", "NEUTRAL")]
        if alias == "preflight":
            said = [run for run in said if run["conclusion"]]
        newest = max(said or runs, key=lambda run: run["databaseId"], default=None)
        if not newest or newest["conclusion"] not in ("SUCCESS", "SKIPPED", "NEUTRAL"):
            return None
        at.append(seconds(newest["completedAt"]))
    return max(at)


def look(since, issue):
    """What there is to see: `(landed, waiting, why)`. `landed` the batches merged since with their four checks green,
    `waiting` those that are green and open with the time since when, `why` a reason to put the bypass back, or None."""
    answer = gh("graphql", "--input", "-", body={"query": SEEN})
    if answer.get("errors"):
        raise Refused(f"GitHub's answer has errors: {json.dumps(answer['errors'])[:300]}")
    seen = answer["data"]["repository"]
    if seen["refs"]["pageInfo"]["hasNextPage"]:
        raise Refused("there are over 30 branches of the queue's: not every batch can be seen")

    def batches(pulls):
        for one in pulls:
            if (one["author"] or {}).get("login") != "dolphin-labs-merge-queue" or not one["headRefName"].startswith("merge-queue/batch-"):
                continue
            green = green_since(one["commits"]["nodes"][0]["commit"])
            if green:
                yield one, green

    merged = batches(seen["pullRequests"]["nodes"])
    landed = {one["number"] for one, _ in merged if seconds(one["mergedAt"]) > since}
    opened = batches(pull for ref in seen["refs"]["nodes"] for pull in ref["associatedPullRequests"]["nodes"])
    # What it waited before the change says nothing about the change.
    waiting = {one["number"]: max(green, since) for one, green in opened}
    why = None
    ringing = ALARMS & {one["title"] for one in seen["issues"]["nodes"]}
    if ringing:
        why = f"the alarm {min(ringing)} has an open issue"
    stamp = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for one in gh(f"{ISSUES}/{issue}/comments?since={stamp}&per_page=100"):
        said = one["body"].strip().lower().rstrip(".!")
        if one["author_association"] == "OWNER" and said == WORD and seconds(one["created_at"]) > since:
            why = f"a comment here asked for it at {clock(seconds(one['created_at']))} UTC"
    return landed, waiting, why


class Note:
    """The trial's one comment on the issue: what a person reads, and what `settle` goes by."""

    def __init__(self, issue):
        self.issue, self.path = issue, None

    def write(self, state, text):
        body = {"body": f"{MARK.format(state)}\n{text}"}
        if self.path:
            gh("-X", "PATCH", self.path, "--input", "-", body=body)
            return
        made = gh("-X", "POST", f"{ISSUES}/{self.issue}/comments", "--input", "-", body=body)
        self.path = f"{ISSUES}/comments/{made['id']}"
        if made["author_association"] != "OWNER":
            raise Refused("`settle` reads the owner's comments only, and this account is not ejc3's: nothing was changed")

    def attempt(self, state, text, tries=1):
        """Whether it was written. The note never stands in the way of the ruleset."""
        for _ in range(tries):
            try:
                self.write(state, text)
                return True
            except Exception as problem:
                tell(f"the note on the issue was not written: {type(problem).__name__} {problem}", sys.stderr)
            if tries > 1:
                time.sleep(30)
        return False


def put_back(tries=60):
    """Until it is back. Only GitHub being away, or an account that may not, can keep it from that, and then a person has to know."""
    for _ in range(tries):
        try:
            return change("on")
        except Exception as problem:
            tell(f"NOT BACK YET: {type(problem).__name__} {problem}", sys.stderr)
        time.sleep(30)
    raise Unsettled(f"THE BYPASS COULD NOT BE PUT BACK in {tries // 2} minutes: do it by hand, {NAME} in dolphin-labs' settings")


def watched(since, until, issue, note):
    """Looks until there is an answer: `(kept, why)`."""
    landed, seen_at, said_at, first = set(), since, since, {}
    while True:
        now = time.time()
        try:
            if not is_off():
                return False, "it was put back by somebody or something else, so what landed since proves nothing"
            new, waiting, why = look(since, issue)
            seen_at = now
            landed |= new
            # Each try to land may have a check judged and dated anew. What counts is when it was first seen green in one go.
            first = {n: min(green, first.get(n, green)) for n, green in waiting.items()}
        except Exception as problem:  # A form of GitHub's answer that nobody thought of is no reason to stop looking.
            tell(f"could not look: {type(problem).__name__} {problem}", sys.stderr)
            why = None
            if now - seen_at > BLIND:
                return False, "GitHub could not be read for 10 minutes"
        numbers = ", ".join(f"dolphin-labs-hq/dolphin-labs#{n}" for n in sorted(landed)) or "none"
        stuck = [n for n, green in first.items() if now - green > STUCK]
        if why:
            return False, why
        if stuck:
            return False, f"batch dolphin-labs-hq/dolphin-labs#{stuck[0]} has had its four checks green for over 10 minutes and has not landed"
        # A look that failed decides nothing, and neither does one with a batch still on its way in from before the end.
        if now >= until and seen_at == now and not any(green < until for green in first.values()):
            enough = len(landed) >= NEEDED
            return enough, f"{len(landed)} batches landed with their four checks green ({numbers}), {NEEDED} are needed"
        tell(f"{clock(now)} landed: {len(landed)}, green and open: {len(first)}")
        if now - said_at >= SAY:
            said_at = now
            note.attempt("running", f"The bypass is off since {clock(since)} UTC, on trial until {clock(until)}. Last look at {clock(now)}; landed since: {numbers}.")
        time.sleep(LOOK)


def trial(minutes, issue):
    signals = signal.SIGTERM, signal.SIGINT, signal.SIGHUP

    def ended(number, _frame):
        # One is enough: a second must not cut short what puts it back.
        for each in signals:
            signal.signal(each, signal.SIG_IGN)
        raise Ended(signal.Signals(number).name)

    before = read()[1]
    may_go(before)
    if state_of(before) == "off":
        raise Refused("the bypass is off already: is another trial running? `settle` says so")
    if latest(issue)[0] == "running":
        raise Refused(f"the last note on #{issue} says that a trial is running: `settle` first")
    left = gh("rate_limit")["resources"]["graphql"]["remaining"]
    if left < 2 * POINTS * min(minutes, 60):
        raise Refused(f"this account has {left} of GitHub's points left this hour, too few to watch with: wait for the next")
    note = Note(issue)
    since = time.time()
    until = since + minutes * 60
    kept, why = False, "it ended before its first look"
    try:
        try:
            for each in signals:
                signal.signal(each, ended)
            # Before the change, so that a process that dies right after it is noticed.
            note.write("running", f"The bypass comes off now, {clock(since)} UTC, on trial until {clock(until)}. It goes back by itself unless the trial succeeds.")
            tell(change("off"))
            kept, why = watched(since, until, issue, note)
        except (Exception, Ended) as problem:
            kept, why = False, f"the trial was cut short: {type(problem).__name__} {problem}"
            if note.path is None:
                raise Refused(f"nothing was changed: {why}") from problem
        finally:
            for each in signals:
                signal.signal(each, signal.SIG_IGN)
    finally:
        # Of its own, so that a signal in the lines above can't skip it.
        if note.path and not kept:
            tell(put_back())
    said = "**The bypass stays off.**" if kept else "**The bypass is back as it was.**"
    written = note.attempt("kept" if kept else "back", f"{said} {clock(since)} to {clock(time.time())} UTC: {why}.", tries=20)
    tell(f"{'kept off' if kept else 'put back'}: {why}")
    if kept and not written:
        raise Unsettled("THE TRIAL SUCCEEDED, but its note could not be written: `settle` will put the bypass back")
    return kept


def latest(issue):
    """The state in the newest of the trials' notes, and when it was written: `(None, 0)` without one."""
    found = (None, 0)
    for page in range(1, 11):
        comments = gh(f"{ISSUES}/{issue}/comments?per_page=100&page={page}")
        for one in comments:
            marked = re.match(re.escape(MARK).replace(r"\{\}", r"(\w+)"), one["body"])
            if marked and one["author_association"] == "OWNER":
                found = (marked[1], seconds(one["updated_at"]))
        if len(comments) < 100:
            break
    return found


def settle(issue):
    state, at = latest(issue)
    off = is_off()
    if state == "running" and time.time() - at < DEAD:
        return f"a trial is running and wrote at {clock(at)} UTC: nothing to do"
    if state == "kept" or state != "running" and not off:
        return f"no trial is running (the last one: {state or 'none yet'}), the bypass is {'off' if off else 'on'}: nothing to do"
    # Whoever took it off, and whatever became of the note: nobody has said that it proved good.
    done = put_back(tries=4)
    last = f"The trial had not written since {clock(at)} UTC, so it counts as dead." if state == "running" else "It was off, and no trial here had shown that it may be."
    Note(issue).attempt("back", f"**The bypass is back as it was.** {last}")
    return done


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", choices=("on", "off", "settle"))
    parser.add_argument("--apply", action="store_true", help="write it; without this it only says what would change")
    parser.add_argument("--for", dest="minutes", metavar="60m", help="how long the trial is, 10m to 240m")
    parser.add_argument("--issue", type=int, help="the issue of ejc3/aws that the trial is written to")
    args = parser.parse_args()
    if args.what == "settle":
        if not args.issue:
            parser.error("settle needs --issue")
        print(settle(args.issue))
        return 0
    if args.what == "on" or not args.apply:
        print(change(args.what, write=args.apply))
        return 0
    minutes = re.fullmatch(r"(\d+)m", args.minutes or "")
    if not minutes or not 10 <= int(minutes[1]) <= 240 or not args.issue:
        parser.error("off --apply needs --for 60m (10m to 240m) and --issue: it is only taken off on trial")
    return 0 if trial(int(minutes[1]), args.issue) else 3


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Unsettled as problem:
        sys.exit(str(problem))
    except Refused as problem:
        sys.exit(f"refused: {problem}")
