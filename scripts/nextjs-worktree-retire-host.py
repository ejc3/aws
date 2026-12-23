#!/usr/bin/python3 -I
"""Plan a bounded cleanup in global age order without running Git as root."""
import argparse
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time

CONFIG = Path("/etc/nextjs-ct/config.json")
# Installed beside this file, in /usr/local/lib/nextjs-worktree-prune.
WORKER = Path(__file__).resolve().with_name("worker.py")
PROC = Path("/proc")
ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
TOKEN = re.compile(r"[0-9a-f]{64}\Z")
MAX_OUTPUT = 64 * 1024
MAX_CANDIDATES = 512
COMMAND_SECONDS = 600
USER_PATH = "/usr/local/bin:/usr/bin:/bin"
MAX_HOST_PIDS = 8192
MAX_HOST_LINKS = 65536
# No worker call starts after this many seconds of the run; one call takes at
# most COMMAND_SECONDS + 10, which keeps the whole run inside the unit's
# 45-minute TimeoutStartSec.
RUN_SECONDS = 30 * 60
# A file named for each account whose watch has yet to be started again. Until it is, that account counts as busy.
OWED = Path("/var/lib/nextjs-worktree-prune/watch-to-restart")
# At most this many worktrees of one account go in one run, whatever the scan says:
# a wrong clock or a wrong check stays small, and each removal can be undone.
MAX_REMOVALS = 20
TIDY_KEYS = {"deleted", "restored", "finished", "held", "stranded"}
REASON = re.compile(r"[a-z-]{1,20}\Z")
BUILD_KEYS = {"status", "worktrees", "dirs", "bytes", "failed", "next"}
BUILD_COUNTS = ("worktrees", "dirs", "bytes", "failed")
CURSOR = re.compile(r"[0-9]{1,19}:[0-9a-f]{64}\Z")


@dataclass(frozen=True, order=True)
class Candidate:
    age_ns: int
    account: str
    token: str


def pressured():
    # The host and the ID-mapped account homes share this disk.
    fs = os.statvfs("/home")
    return (fs.f_blocks > 0 and fs.f_bavail * 10 <= fs.f_blocks
            or fs.f_bavail * fs.f_frsize < 20 * 1024**3
            or fs.f_files > 0 and fs.f_favail * 10 <= fs.f_files)


def managed_accounts():
    with CONFIG.open("rb") as f:
        data = f.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("managed account configuration is too large")
    accounts = json.loads(data)["users"]
    if (not isinstance(accounts, dict) or not accounts or len(accounts) > 64
            or "ubuntu" in accounts or not all(ACCOUNT.fullmatch(a) for a in accounts)):
        raise ValueError("invalid managed account list")
    # Get an authoritative machine list first: a machine manager failure is
    # not evidence that configured accounts are offline.
    listing = subprocess.run(
        ["/usr/bin/machinectl", "list", "--no-legend", "--no-pager"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
    )
    present = {row.split()[0].decode() for row in listing.stdout.splitlines() if row.split()}
    running = ["ubuntu"]
    for account in sorted(accounts):
        if account not in present:
            print(f"nextjs-worktree-prune: {account} is offline; skipped")
            continue
        state = subprocess.run(
            ["/usr/bin/machinectl", "show", account, "-p", "State", "--value"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
        )
        if state.stdout.strip() == b"running":
            running.append(account)
        else:
            print(f"nextjs-worktree-prune: {account} is not running; skipped")
    return running


def worker_command(account, args):
    if not ACCOUNT.fullmatch(account):
        raise ValueError("invalid worker account")
    python = ["/usr/bin/python3", "-I", "-", "--owner", account, *args]
    if account == "ubuntu":
        return python
    # Run the inspector as root inside this machine so it can see other UIDs'
    # live process metadata. The worker drops UID/GID before any Git command.
    # Host root does not traverse the container's mutable filesystem.
    return ["/usr/bin/systemd-run", f"--machine={account}",
            "--wait", "--pipe", "--collect", "--service-type=exec", "--quiet", "--no-ask-password",
            "--nice=15", "--property=IOSchedulingClass=idle", "--property=NoNewPrivileges=yes",
            f"--property=RuntimeMaxSec={COMMAND_SECONDS}s", f"--working-directory=/home/{account}",
            f"--setenv=HOME=/home/{account}", f"--setenv=PATH={USER_PATH}", *python]


def query_worker(account, *args):
    """Bound stdout from the account; do not treat it as trusted host commands."""
    end = time.monotonic() + COMMAND_SECONDS + 10
    data = bytearray()
    with WORKER.open("rb") as script, subprocess.Popen(
        worker_command(account, args), stdin=script, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd="/",
    ) as child:
        assert child.stdout is not None
        try:
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0 or not select.select([child.stdout], [], [], remaining)[0]:
                    raise TimeoutError("account worker timed out")
                block = os.read(child.stdout.fileno(), min(8192, MAX_OUTPUT + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
                if len(data) > MAX_OUTPUT:
                    raise ValueError("account worker output exceeded its bound")
            if child.wait(timeout=max(0, end - time.monotonic())):
                raise AccountWorkerFailed("account worker failed")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
            raise
    return json.loads(data)


def candidates_from(account, answer):
    if not isinstance(answer, dict) or answer.keys() != {"candidates", "kept"}:
        raise ValueError(f"invalid worktree list from {account}")
    rows = answer["candidates"]
    if not isinstance(rows, list) or len(rows) > MAX_CANDIDATES:
        raise ValueError(f"invalid worktree list size from {account}")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"token", "age_ns"}:
            raise ValueError(f"invalid worktree record from {account}")
        token, age = row["token"], row["age_ns"]
        if (not isinstance(token, str) or not TOKEN.fullmatch(token) or token in seen
                or type(age) is not int or not 0 <= age < 2**63):
            raise ValueError(f"invalid worktree identity or age from {account}")
        seen.add(token)
        result.append(Candidate(age, account, token))
    return result


def host_busy_accounts(accounts):
    """Preserve container homes in use by a process outside the container."""
    targets = set(accounts) - {"ubuntu"}
    if not targets:
        return set()
    namespace = os.readlink(PROC / "self/ns/pid")
    busy = set()
    pids = links = 0

    def check(link):
        nonlocal links
        links += 1
        if links > MAX_HOST_LINKS:
            raise ValueError("host process descriptors exceed scan bound")
        try:
            target = os.readlink(link)
        except (FileNotFoundError, ProcessLookupError):
            return
        use(target)

    def use(target):
        if target.startswith("/home/"):
            account, _, suffix = target[6:].partition("/")
            if account in targets and suffix:
                busy.add(account)

    with os.scandir(PROC) as processes:
        for entry in processes:
            if not entry.name.isdecimal():
                continue
            pids += 1
            if pids > MAX_HOST_PIDS:
                raise ValueError("host processes exceed scan bound")
            proc = Path(entry.path)
            try:
                if os.readlink(proc / "ns/pid") != namespace:
                    continue
                for name in ("cwd", "exe", "root"):
                    check(proc / name)
                with contextlib.suppress(FileNotFoundError), (proc / "maps").open("rb") as maps:
                    for line in maps:
                        mapped = line.rstrip(b"\n").split(None, 5)[5:]
                        if mapped and mapped[0].startswith(b"/home/"):
                            use(os.fsdecode(mapped[0]))
                with os.scandir(proc / "fd") as descriptors:
                    for fd in descriptors:
                        check(fd.path)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if busy == targets:
                break
    return busy


class AccountWorkerFailed(ValueError):
    """The account worker could not complete its own check."""


class IncompleteAccounts(Exception):
    """These accounts were preserved because their lists could not be verified."""


def print_kept(account, kept):
    """Why worktrees stay, as counts: the first thing to read when the disk fills anyway."""
    if (not isinstance(kept, dict) or len(kept) > 64
            or not all(isinstance(r, str) and REASON.fullmatch(r) and type(n) is int and 0 <= n < 2**31
                       for r, n in kept.items())):
        raise ValueError(f"invalid reasons from {account}")
    reasons = ", ".join(f"{r} {n}" for r, n in sorted(kept.items(), key=lambda row: (-row[1], row[0])))
    print(f"nextjs-worktree-prune: {account} keeps {sum(kept.values())} worktrees: {reasons or 'none'}")


def clean(accounts, query, proceed, apply, busy_accounts, limit=MAX_REMOVALS):
    busy = busy_accounts(accounts)
    for account in sorted(busy):
        print(f"nextjs-worktree-prune: preserving {account}; host process in home")
    # Collect a complete list per account before removing anything. A failed
    # account stays untouched; order the successfully ranked accounts together.
    candidates = []
    incomplete = []
    for account in accounts:
        if account in busy:
            continue
        try:
            answer = query(account, "--list")
            found = candidates_from(account, answer)
            print_kept(account, answer["kept"])
            candidates.extend(found)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            print(f"nextjs-worktree-prune: preserving {account}; listing failed ({type(error).__name__})")
            incomplete.append(account)
    candidates.sort()
    retired = dict.fromkeys(accounts, 0)
    for candidate in candidates:
        account = candidate.account
        if not apply:
            print(f"nextjs-worktree-prune: eligible {account} age_ns={candidate.age_ns}")
            continue
        if not proceed():
            break
        if retired[account] >= limit:
            continue
        if busy_accounts([account]):
            print(f"nextjs-worktree-prune: preserving {account}; host process in home")
            continue
        result = query(account, "--remove", candidate.token)
        reason = result.get("reason", "") if isinstance(result, dict) else None
        if (not isinstance(result, dict) or not result.keys() <= {"status", "reason"}
                or result.get("status") not in ("held", "skipped", "declined")
                or reason and not (isinstance(reason, str) and REASON.fullmatch(reason))):
            raise ValueError(f"invalid removal result from {account}")
        print(f"nextjs-worktree-prune: {account} {result['status']} {reason} age_ns={candidate.age_ns}")
        # One that was moved and could not go back counts too: the limit is on what is touched.
        retired[account] += result["status"] != "skipped"
    total = sum(retired.values())
    print(f"nextjs-worktree-prune: {len(candidates)} eligible, {total} retired, {len(incomplete)} accounts not ranked")
    if incomplete:
        raise IncompleteAccounts(*incomplete)
    return total


def tidy(account, query):
    """Delete what was retired three days ago, put back what is wanted again, expire archives."""
    answer = query(account, "--tidy")
    if (not isinstance(answer, dict) or answer.keys() != TIDY_KEYS
            or not all(type(n) is int and 0 <= n < 2**31 for n in answer.values())):
        raise ValueError(f"invalid tidy result from {account}")
    if any(answer.values()):
        print(f"nextjs-worktree-prune: {account} " + ", ".join(f"{k} {n}" for k, n in sorted(answer.items())))


def clean_builds(account, query, pressure, apply, deadline, clock=time.monotonic):
    """One account's idle worktrees' ignored build output, oldest first.

    Each worker call is one bounded pass that rechecks pressure between
    worktrees; a cursor carries the next call on. Without apply it only counts.
    """
    mode = "--clean-builds" if apply else "--builds"
    totals = dict.fromkeys(BUILD_COUNTS, 0)
    cursor, outcome = None, "done"
    while True:
        if apply and not pressure():
            outcome = "healthy"
            break
        if clock() >= deadline:
            outcome = "out of time"
            break
        answer = query(account, mode, *(("--after", cursor) if cursor else ()))
        if (not isinstance(answer, dict) or answer.keys() != BUILD_KEYS
                or answer["status"] not in ("healthy", "done", "more")
                or not all(type(answer[key]) is int and 0 <= answer[key] < 2**63 for key in BUILD_COUNTS)
                or not (answer["next"] is None
                        or isinstance(answer["next"], str) and CURSOR.fullmatch(answer["next"]))):
            raise ValueError(f"invalid build cleanup result from {account}")
        for key in BUILD_COUNTS:
            totals[key] += answer[key]
        outcome = answer["status"]
        if outcome != "more":
            break
        if answer["next"] is None or answer["next"] == cursor:
            raise ValueError("build cleanup made no progress")
        cursor = answer["next"]
    verb = "removed" if apply else "removable"
    print(f"nextjs-worktree-prune: {account} build output {outcome}: {totals['worktrees']} worktrees, "
          f"{totals['dirs']} directories, {totals['bytes']} bytes ({totals['bytes'] / 1024**3:.1f} GiB) "
          f"{verb}, {totals['failed']} directories not removed")
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="do the hourly work; without it, only list")
    parser.add_argument("--removals-approved", choices=("yes", "no"), default="no",
                        help="yes only once a person has read the lists and agreed; until then nothing is ever removed")
    parser.add_argument("--only", metavar="ACCOUNT", help="this account alone, for a first run")
    parser.add_argument("--limit", type=int, default=MAX_REMOVALS, choices=range(1, MAX_REMOVALS + 1),
                        metavar=f"1-{MAX_REMOVALS}", help="retire at most this many worktrees of each account")
    args = parser.parse_args()
    if os.geteuid():
        parser.exit(2, "nextjs-worktree-prune: run the host driver as root\n")
    start = time.monotonic()
    # The one switch for everything that moves or deletes: worktrees, build output, old archives.
    removing = args.apply and args.removals_approved == "yes"
    try:
        # The installed entry point acquires the lock before loading this file.
        # Worktrees go steadily, a few an hour, so the disk need not fill first. Build
        # output, which somebody then has to rebuild, goes only under pressure.
        accounts = managed_accounts()
        if args.only:
            if args.only not in accounts:
                raise ValueError("no such running account")
            accounts = [args.only]
        incomplete = set()

        def proceed():
            return time.monotonic() < start + RUN_SECONDS

        def query(account, *argv):
            if not proceed():
                raise TimeoutError("no time left in this run")
            return query_worker(account, *argv)

        def busy_accounts(names):
            """Host processes come and go unseen by the worker's hourly watch, so it starts again after one."""
            found = host_busy_accounts(names)
            if not args.apply:
                return found
            for account in sorted(found):
                try:  # first, so that neither a failure nor the end of this run forgets it
                    OWED.mkdir(mode=0o700, parents=True, exist_ok=True)
                    (OWED / account).touch()
                except OSError as error:  # a full disk, say: the restart itself needs no room
                    print(f"nextjs-worktree-prune: {account}'s restart not noted ({type(error).__name__})")
            found |= {account for account in names if (OWED / account).exists()}
            for account in sorted(found - incomplete):
                try:
                    query(account, "--unwatch")
                    (OWED / account).unlink(missing_ok=True)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    print(f"nextjs-worktree-prune: {account}'s watch not restarted ({type(error).__name__})")
                    incomplete.add(account)
            return found | incomplete & set(names)

        # The looks first, for every account: an hour without one starts an account's watch again.
        # Then nothing may stay half done, or held past its time.
        for step in (("look", lambda account: query(account, "--watch")), *(
                (("tidy", lambda account: tidy(account, query)),) if removing else ())) if args.apply else ():
            for account in accounts:
                try:
                    if account not in incomplete and not busy_accounts([account]):
                        step[1](account)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    print(f"nextjs-worktree-prune: {account} {step[0]} failed ({type(error).__name__})")
                    incomplete.add(account)

        ready = [account for account in accounts if account not in incomplete]
        try:
            clean(ready, query, proceed, removing, busy_accounts, args.limit)
        except IncompleteAccounts as error:
            incomplete.update(error.args)
        if args.apply and not removing:
            print("nextjs-worktree-prune: nothing is removed until a person approves removals; each account's list is in "
                  "~/.local/share/worktree-archive/next.txt")
        for account in accounts:
            if account in incomplete or not pressured() or busy_accounts([account]):
                continue
            try:
                clean_builds(account, query, pressured, removing, start + RUN_SECONDS)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"nextjs-worktree-prune: {account} build output not cleaned ({type(error).__name__})")
                incomplete.add(account)
        if incomplete:
            raise IncompleteAccounts(*incomplete)
    except IncompleteAccounts:
        parser.exit(1, "nextjs-worktree-prune: cleanup incomplete; see account results above\n")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        # Never echo command output, repository paths or container-controlled text.
        parser.exit(1, f"nextjs-worktree-prune: stopped ({type(e).__name__})\n")


if __name__ == "__main__":
    main()
