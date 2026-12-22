#!/usr/bin/env python3
"""Retire finished linked worktrees of one account, reversibly.

A worktree goes only when every check in Scan holds: its commits are on GitHub
now (asked, not read from local refs), nothing in it is uncommitted, stashed or
half done, no open pull request, process, session or marker uses it, and
nothing in it was touched for the idle time. Anything unknown keeps it.

It goes in steps, each undone by the next run if this one dies:
  1. what Git would not bring back goes into an archive that is read back, and
     local refs keep every commit it names;
  2. it is locked, renamed out of reach and checked again (state "held");
  3. three days later, if nothing has touched, named or needed it, it is checked
     once more and deleted (state "deleting"). Otherwise it goes back.
`restore` beside the archives undoes either step.

--explain lists every worktree with the reason it would stay or go, and removes
nothing. The build pass (--builds, --clean-builds) deletes only ignored
node_modules, .next and target directories of idle worktrees nobody claims.
"""
import argparse
import collections
import contextlib
import dataclasses
import datetime
import email.utils
import errno
import fcntl
import fnmatch
import gzip
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import signal
import stat
import subprocess
import sys
import syslog
import tarfile
import tempfile
import time
import traceback


SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
NAME = re.compile(r"[A-Za-z0-9._-]{1,200}")
TOKEN = re.compile(r"[0-9a-f]{64}")
ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
GITHUB = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?")
PUBLISHED = Path("/var/lib/ndev/instances")
PROC = Path("/proc")
TIMEOUT = 10
OUTPUT_LIMIT = 2 * 1024**2
LIST_LIMIT = 512
RANK_SECONDS = 420
# The ranking budget's clock; Git and gh timeouts use time.monotonic directly.
clock = time.monotonic
COMMAND_OWNER = None
OPERATIONS = ("rebase-merge", "rebase-apply", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
              "BISECT_START", "BISECT_LOG")
# The build-output pass (--builds, --clean-builds). Only these directory names,
# at most this many levels below a linked worktree's root, are ever removed.
# What each tool itself writes at the top of its directory. A directory without any of `signs` is not
# build output; an entry that is not the tool's own is somebody's file, and is kept like any other.
BUILD_SIGNS = {
    "node_modules": {".modules.yaml", ".package-lock.json", ".yarn-integrity", ".yarn-state.yml", ".pnpm", ".bin"},
    ".next": {"BUILD_ID", "build-manifest.json", "cache", "server", "dev", "trace"},
    "target": {"CACHEDIR.TAG", ".rustc_info.json"},
}
BUILD_OWN = {
    "node_modules": re.compile(r"\.(?:bin|pnpm|modules\.yaml|package-lock\.json|yarn-integrity|yarn-state\.yml|cache|vite"
                               r"|vite-temp|package-map\.json|pnpm-workspace-state(?:-v[0-9]+)?\.json)"),
    ".next": re.compile(r"BUILD_ID|cache|server|static|dev|types|trace|trace-build|build|diagnostics|standalone|lock"
                        r"|package\.json|export-marker\.json|images-manifest\.json|required-server-files\.(?:js|json)"
                        r"|turbopack|[a-z-]+-manifest\.json|prerender-manifest\.js|next-[a-z-]+\.js\.nft\.json"
                        r"|\.(?:tsbuildinfo|previewinfo|rscinfo)"),
    "target": re.compile(r"CACHEDIR\.TAG|\.rustc_info\.json|\.rustdoc_fingerprint\.json|\.cargo-lock"
                         r"|\.future-incompat-report\.json|doc|package"),
}
PROFILE_SIGNS = (".cargo-lock", ".fingerprint")
TRIPLE = re.compile(r"[a-z0-9_]+-[a-z0-9_.-]+")
CARGO_FILE = re.compile(r"CACHEDIR\.TAG|\.cargo-lock|\.cargo-.*|.*\.(?:d|rlib|rmeta|a|so|dylib|dll|lib|pdb|exe|wasm|dwp)")
BUILD_NAMES = frozenset(BUILD_SIGNS)
BUILD_DEPTH = 3
IDLE_SECONDS = 7 * 86400
BUILD_SECONDS = 150
DELETE_SECONDS = 60
WALK_LIMIT = 1_000_000
CURSOR = re.compile(r"([0-9]{1,19}):([0-9a-f]{64})")
# The time of a reflog line: "<old> <new> <name> <email> <seconds> <zone>\t<message>".
REFLOG_TIME = re.compile(rb"> ([0-9]{1,12}) [+-][0-9]{4}(?:\t|$)")
ARCHIVE_DIR = Path(".local/share/worktree-archive")
ARCHIVE_LIMIT = 1024**3
ARCHIVE_SPACE = 4 * 1024**3
ARCHIVE_TOTAL = 20 * 1024**3
PIN_LIMIT = 2000
ARCHIVE_KEEP_SECONDS = 90 * 86400
ARCHIVE_NAME = re.compile(r"[A-Za-z0-9._-]{1,200}-[0-9a-f]{8}-[0-9a-f]{12}-[0-9]{8}T[0-9]{6}Z\.tar\.gz")
ARCHIVE_SECONDS = 120
REMOVE_SECONDS = 240
HOLD_SECONDS = 3 * 86400
REMOTE_LIMIT = 32 * 1024**2
LOG_LIMIT = 4 * 1024**2
# Below ARCHIVE_DIR: worktrees renamed out of reach, each with a <id>.json state file and a <id>.names
# inventory; and build directories on their way out, with a state file each.
HOLDING = ".removing"
BUILDS = ".builds"
WATCH = ".quiet.json"  # since when each worktree has been seen with no process in it
WATCH_GAP = 6000  # over an hour without a look: what ran meanwhile is unknown
LOCK_REASON = "worktree-prune: retired; undo with ~/.local/share/worktree-archive/restore"
RESTORING = "being restored: "  # and the archive's name: the reason `restore` locks what it builds with
# Local refs that keep a retired worktree's commits for as long as its archive.
PINS = "refs/worktree-archive/"
# Any cleaner of this account's worktrees takes this lock (flock) while it removes.
LOCK = Path(".cache/worktree-cleanup.lock")
OTHER_CLEANER = (b"retire-worktrees.sh", b"--apply")
# Where agents and people put linked worktrees: a worktree must be a direct child of one of these.
KNOWN_ROOTS = (".", "src", "projects", "worktrees", "wt", ".cache/*-wt")
REPO_ROOTS = (".claude/worktrees", ".codex/worktrees")
# Agents' records of what they did. JSON lines are read by entry, without tool output (a listing
# prints every name). Any other store has no entries to date or tell apart, so while it is still
# being written, a name anywhere in it keeps the worktree.
SESSION_ROOTS = (".claude/projects", ".codex/sessions", ".codex/archived_sessions", ".gemini/antigravity-cli/conversations",
                 ".local/share/opencode")
# Settings and scripts: any mention keeps a worktree, whatever its date.
CLAIM_FILES = (".config/systemd/user", ".claude/settings.json", ".claude/hooks", ".claude.json", ".codex/config.toml",
               ".codex/hooks.json", ".gitconfig", ".ssh/config", ".profile", ".bashrc", ".bash_profile", ".bash_aliases",
               ".zshrc", ".zshenv", ".zprofile", ".local/bin", "bin")
LINK_DIRS = (".local/bin", "bin", ".claude/skills", ".claude/hooks", ".agents/skills", ".config/systemd/user")
LINK_DEPTH = 4
PRINTED = "tool-results"  # Claude Code saves long tool output in a folder of this name
CRONTAB = "/usr/bin/crontab"
CRON_SPOOL = Path("/var/spool/cron/crontabs")
# Prints the folders a person prompted a session in, or marked, in the last 30 days: the ones boot reopens.
ACTIVE_DIRS = "/usr/local/bin/agent-active-dirs"
SETTING_LIMIT = 4 * 1024**2
SESSION_FILES = 50_000
STORE_LIMIT = 512 * 1024**2
CLOCK_SKEW = 600
CLOCK_WRONG = "this clock and GitHub's disagree"
REASONS = {
    "outside": "not directly in a known worktree folder",
    "identity": "not a plain linked worktree of its repository, or on another disk",
    "locked": "locked by git worktree lock, bare, or its folder is missing",
    "marker": "marked for interactive use",
    "nested": "holds another checkout",
    "default": "has the default branch checked out",
    "busy": "used by a process, mount, link or published site",
    "claimed": "named by a session, cron job or service since the idle cutoff",
    "listed": "named in a conversation database still in use, where use and a mere listing look alike",
    "recent": "Git used it, or it was put back, since the idle cutoff",
    "touched": "a file in it was written since the idle cutoff",
    "watched": "nothing else keeps it, but it has not been watched without a process for the idle time yet",
    "operation": "a merge, rebase, bisect or Git lock is unfinished",
    "stashed": "a stash was made from it",
    "repository": "a repository or worktree setting this job does not handle",
    "remote": "GitHub could not be asked about its commits, or its origin is a fork",
    "open-pr": "part of an open pull request",
    "unpushed": "its commit is not on GitHub",
    "dirty": "uncommitted, untracked or hidden changes",
    "archive": "ignored files that cannot be archived whole",
    "unknown": "a check failed or did not finish",
}
# File times are wall-clock times, so the idle cutoff is too.
wall = time.time


class NotIdle(Exception):
    """Something about a worktree could not be proven; keep it. The message is a REASONS key, never a path."""

    def reason(self):
        return str(self) if str(self) in REASONS else "unknown"


class Incomplete(Exception):
    """A fixed diagnostic for the account journal. Keep paths and command output out of these messages."""


def pressure(home):
    usage = os.statvfs(home)
    return (usage.f_bavail * usage.f_frsize < 20 * 1024**3
            or (usage.f_blocks and usage.f_bavail * 10 <= usage.f_blocks)
            or (usage.f_files and usage.f_favail * 10 <= usage.f_files))


def under(path, parent):
    return path == parent or parent in path.parents


def overlaps(a, b):
    return under(a, b) or under(b, a)


def owned(path, uid, device):
    """Do not follow a checkout through symlinks or onto another filesystem."""
    try:
        info = path.lstat()
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == uid
                and info.st_dev == device and path.resolve(strict=True) == path)
    except (OSError, RuntimeError):
        return False


def run(home, argv, timeout=TIMEOUT, *, limit=None, data=None, ok=(0,), env=None, each=None):
    """Its output, or None if it failed. With `each`, that gets the output line by line, and the limit is one line's."""
    # Git and gh may use the account's own credentials, never inherited AWS or Git
    # routing variables. Do not put repository stderr, URLs or API bodies in logs.
    env = {
        **(env or {}),
        "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": (env or {}).get("GIT_ALLOW_PROTOCOL", ""),
        "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
    }
    credentials = {}
    if os.geteuid() == 0:
        if COMMAND_OWNER is None:
            raise Incomplete("refusing to run repository commands as root")
        uid, gid = COMMAND_OWNER
        if uid <= 0 or gid <= 0:
            raise Incomplete("invalid command owner")
        credentials = {"user": uid, "group": gid, "extra_groups": []}
    limit = OUTPUT_LIMIT if limit is None else limit
    source = subprocess.DEVNULL
    if data is not None:
        source = tempfile.TemporaryFile()
        source.write(data)
        source.seek(0)
    try:
        p = subprocess.Popen(argv, cwd=home, env=env, stdin=source,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                             **credentials)
    except OSError:
        return None
    finally:
        if data is not None:
            source.close()
    out = bytearray()
    end = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as poll:
            poll.register(p.stdout, selectors.EVENT_READ)
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0 or not poll.select(remaining):
                    raise Incomplete("command timed out")
                block = os.read(p.stdout.fileno(), 65536)
                if not block:
                    break
                out.extend(block)
                if each and b"\n" in block:
                    *lines, rest = bytes(out).split(b"\n")
                    out = bytearray(rest)
                    for line in lines:
                        each(line)
                if len(out) > limit:
                    raise Incomplete("command output exceeded limit")
        try:
            status = p.wait(timeout=max(0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise Incomplete("command timed out") from None
        return bytes(out) if status in ok else None
    except BaseException:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
        raise
    finally:
        p.stdout.close()


def git(home, repo, *args, timeout=TIMEOUT, **options):
    # Settings that could hide a change from git status are fixed here, over the repository's own.
    return run(home, ["/usr/bin/git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
                      "-c", "core.fsmonitor=false", "-c", "core.ignoreStat=false", "-c", "core.fileMode=true",
                      "-c", "core.trustctime=true", "-c", "core.checkStat=default",
                      "-c", "core.untrackedCache=false", "-c", "core.ignoreCase=false",
                      "-c", "core.precomposeUnicode=false", "-c", "core.symlinks=true", *args], timeout, **options)


def roots(home, uid, device):
    # Match how interactive checkouts are laid out, plus the usual projects folder.
    for directory in (home, home / "src", home / "projects"):
        if not owned(directory, uid, device):
            continue
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index == 2048:
                    raise Incomplete("repository discovery exceeded limit")
                root = Path(entry.path)
                if entry.is_dir(follow_symlinks=False) and owned(root, uid, device):
                    if owned(root / ".git", uid, device):
                        yield root


def worktrees(home, repo):
    raw = git(home, repo, "worktree", "list", "--porcelain", "-z")
    if raw is None:
        raise Incomplete("unable to enumerate linked worktrees")
    records = [dict(line.partition(" ")[::2] for line in os.fsdecode(row).split("\0"))
               for row in raw.rstrip(b"\0").split(b"\0\0") if row]
    # The first record is the primary checkout. Refuse an unexpected primary.
    if not records or records[0].get("worktree") != str(repo):
        raise Incomplete("unexpected primary checkout")
    if any("worktree" not in record for record in records):
        raise Incomplete("invalid linked worktree metadata")
    return records[1:]


class Remote:
    """What GitHub has for one repository now: every branch and pull request head, and what is open."""

    def __init__(self, home, origin):
        # Outside any repository and without the account's Git settings, so nothing can
        # redirect the address. Costs none of the account's API budget.
        raw = run(home, ["/usr/bin/git", "-c", "credential.helper=", "-c",
                         "credential.helper=!/usr/bin/gh auth git-credential", "ls-remote", "--symref",
                         remote_url(origin), "HEAD", "refs/heads/*", "refs/pull/*/head"],
                  timeout=60, limit=REMOTE_LIMIT, env={"GIT_ALLOW_PROTOCOL": "https", "GIT_CONFIG_NOSYSTEM": "1",
                                                       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_DIR": "/dev/null"})
        if raw is None:
            raise NotIdle("remote")
        self.refs, self.default = {}, None
        for line in os.fsdecode(raw).splitlines():
            value, _, name = line.partition("\t")
            if value.startswith("ref: ") and name == "HEAD":
                self.default = value[5:]
            elif SHA.fullmatch(value) and name.startswith(("refs/heads/", "refs/pull/")):
                self.refs[name] = value
        if self.default not in self.refs:
            raise NotIdle("remote")
        self.tips = frozenset(self.refs.values())
        # A fork's pull requests are open in another repository, which this does not read.
        info = run(home, ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{origin}",
                          "--jq", ".fork"])
        if info != b"false\n":
            raise NotIdle("remote")
        self.open = []
        for page in range(1, 11):
            raw = run(home, ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET", "--include",
                             f"repos/{origin}/pulls?state=open&per_page=100&page={page}"], timeout=30, limit=REMOTE_LIMIT)
            if raw is None:
                raise NotIdle("remote")
            head, _, body = raw.replace(b"\r\n", b"\n").partition(b"\n\n")
            check_clock(head)
            try:
                pulls = json.loads(body)
                self.open += [(pull["head"]["ref"], pull["head"]["sha"]) for pull in pulls]
            except (ValueError, KeyError, TypeError):
                raise NotIdle("remote") from None
            if len(pulls) < 100:
                return
        raise NotIdle("remote")  # more open pull requests than this reads

    def name(self, sha):
        return next((ref for ref, tip in self.refs.items() if tip == sha), None)


def remote_url(origin):
    return f"https://github.com/{origin}.git"


def clock_agrees(home):
    """False when GitHub cannot be asked (then nothing goes); raises Incomplete when the clocks differ."""
    try:
        headers = run(home, ["/usr/bin/gh", "api", "--hostname", "github.com", "--include", "rate_limit"], timeout=30)
    except Incomplete:
        headers = None  # no answer in time
    if headers is None:
        return False
    check_clock(headers)
    return True


def check_clock(headers):
    """Every idle time rests on this machine's clock, so compare it with GitHub's before trusting it."""
    stamp = re.search(rb"(?im)^date: (.+)$", headers)
    try:
        there = email.utils.parsedate_to_datetime(stamp[1].decode()).timestamp()
    except (TypeError, ValueError):
        raise Incomplete(CLOCK_WRONG) from None
    if abs(there - time.time()) > CLOCK_SKEW:
        raise Incomplete(CLOCK_WRONG)


def reached(home, repo, commits, tips):
    """Whether every commit reachable from `commits` is reachable from `tips`; None when Git could not tell.

    A commit missing here is not reached, and a missing tip reaches nothing.
    """
    for commit in commits:
        # --ignore-missing would also drop an unknown starting commit and prove it reached.
        if git(home, repo, "cat-file", "-e", commit + "^{commit}") is None:
            return False
    lines = "".join([f"{c}\n" for c in commits] + [f"^{t}\n" for t in tips])
    left = git(home, repo, "rev-list", "--max-count=1", "--ignore-missing", "--stdin", data=lines.encode(), timeout=30)
    return None if left is None else left == b""


def present(home, repo, objects):
    """Which of these objects the clone has."""
    out = git(home, repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", timeout=60, limit=REMOTE_LIMIT,
              data="".join(f"{o}\n" for o in objects).encode())
    if out is None:
        raise NotIdle("unknown")
    return {row.split(" ")[0] for row in out.decode().splitlines() if not row.endswith(" missing")}


def admin_state(admin, uid, device):
    """({relative path: bytes}, digest) of the worktree's own Git directory.

    The digest covers every entry but the two `git worktree` itself rewrites
    when it moves or locks one. The index is in the digest and not in the files:
    it equals HEAD, or the worktree would not be clean.
    """
    files, digest = {}, hashlib.sha256()

    def fail(error):
        raise NotIdle("unknown") from error

    with as_owner():
        for top, dirs, names in os.walk(admin, onerror=fail):
            dirs.sort()
            for name in sorted((*dirs, *names)):
                path = Path(top, name)
                relative = os.fspath(path.relative_to(admin))
                info = path.lstat()
                if relative in ("gitdir", "locked"):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    digest.update(json.dumps([relative, info.st_mode]).encode())
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_dev != device:
                    raise NotIdle("operation")
                digest.update(json.dumps([relative, info.st_mode, info.st_size, info.st_ino, info.st_mtime_ns,
                                          info.st_ctime_ns]).encode())
                if relative != "index":
                    files[relative] = os.fsencode(bounded_file(path, REMOTE_LIMIT, uid, device, raw=True)[1])
    return files, digest.hexdigest()


def named_objects(files):
    """Every object the worktree's own Git files name: HEAD, its reflog, ORIG_HEAD, a saved ref of any name."""
    return {word.decode() for name, data in files.items() if name != "FETCH_HEAD"
            for word in re.findall(rb"(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-f])", data) if word.strip(b"0")}


def pin(home, repo, name, objects):
    """Keep these objects in the clone, whatever happens to GitHub's branches, until the archive expires."""
    objects = sorted(present(home, repo, objects))
    if len(objects) > PIN_LIMIT:
        raise NotIdle("archive")
    orders = "".join(f"create {PINS}{name}/{o} {o}\n" for o in objects)
    if git(home, repo, "update-ref", "--stdin", data=orders.encode(), timeout=60) is None:
        raise NotIdle("archive")
    if not set(objects) <= pins(home, repo, name):
        raise NotIdle("archive")
    return objects


def pins(home, repo, name):
    out = git(home, repo, "for-each-ref", "--format=%(objectname)", f"{PINS}{name}/")
    if out is None:
        raise NotIdle("unknown")
    return set(out.decode().split())


def unpin(home, repo, name):
    orders = "".join(f"delete {PINS}{name}/{o}\n" for o in pins(home, repo, name))
    if orders:
        git(home, repo, "update-ref", "--stdin", data=orders.encode(), timeout=60)


@contextlib.contextmanager
def as_owner():
    """Run file work as the account, not root: read only what it may read, create only its own files.

    A no-op when the worker is not root. Supplementary groups are narrowed to
    the account's group for the duration and restored afterwards.
    """
    if os.geteuid() != 0:
        yield
        return
    uid, gid = COMMAND_OWNER
    groups = os.getgroups()
    os.setgroups([gid])
    os.setegid(gid)
    os.seteuid(uid)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)
        os.setgroups(groups)


def archive_dir_fd(home, uid, device, *parts):
    """Open ~/ARCHIVE_DIR[/parts], creating each level 0700, one component at a time by fd.

    No name is followed through a symlink. Call inside as_owner(), so a created
    directory belongs to the account with no chown.
    """
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in (*ARCHIVE_DIR.parts, *parts):
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=fd)
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
            info = os.fstat(fd)
            if info.st_uid != uid or info.st_dev != device:
                raise Incomplete("unsafe archive directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def expire_archives(home, uid, device, needed=()):
    """Delete this cleaner's own archives older than ARCHIVE_KEEP_SECONDS; returns how many.

    Also half-written ones a killed run left (their worktree was never touched), after a day.
    Never one in `needed`: its worktree is still held.
    """
    cutoff = wall() - ARCHIVE_KEEP_SECONDS
    gone = []
    with as_owner():
        try:
            root = archive_dir_fd(home, uid, device)
        except (OSError, Incomplete):
            return 0
        try:
            for repo_dir in os.scandir(root):
                if not repo_dir.is_dir(follow_symlinks=False):
                    continue
                try:
                    sub = os.open(repo_dir.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  dir_fd=root)
                except OSError:
                    continue
                try:
                    info = os.fstat(sub)
                    if info.st_uid != uid or info.st_dev != device:
                        continue  # not this cleaner's directory (another owner, a mount)
                    for entry in os.scandir(sub):
                        info = entry.stat(follow_symlinks=False)
                        part = entry.name.startswith(".") and entry.name.endswith(".part")
                        name = entry.name[1:].removesuffix(".part") if part else entry.name
                        if (ARCHIVE_NAME.fullmatch(name) and name not in needed and stat.S_ISREG(info.st_mode) and info.st_uid == uid
                                and info.st_dev == device
                                and info.st_mtime < (wall() - 86400 if part else cutoff)):
                            gone.append((Path(repo_dir.name, entry.name), name.removesuffix(".tar.gz")))
                finally:
                    os.close(sub)
        finally:
            os.close(root)
    # The refs first: an archive left without them expires again, refs left without one would stay for good.
    for repo in roots(home, uid, device) if gone else ():
        for _, name in gone:
            unpin(home, repo, name)
    with as_owner():
        for file, _ in gone:
            fd = archive_dir_fd(home, uid, device, file.parent.name)
            try:
                os.unlink(file.name, dir_fd=fd)
            finally:
                os.close(fd)
    return len(gone)


def open_below(root_fd, parts):
    """Open a directory below root_fd one component at a time, never through a symlink."""
    fd = os.dup(root_fd)
    try:
        for part in parts:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


class Hashing:
    """A read-only stream that hashes what tarfile copies out of it."""

    def __init__(self, stream):
        self.stream, self.digest = stream, hashlib.sha256()

    def read(self, size=-1):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def build_extras(name, parent_fd):
    """None unless this is a build tool's own directory; else the entries in it that are not the tool's."""
    if name not in BUILD_NAMES:
        return None
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    try:
        held = sorted(os.listdir(fd))
        if not held:
            return []
        if not BUILD_SIGNS[name] & set(held):
            return None
        extras = [entry for entry in held if not BUILD_OWN[name].fullmatch(entry) and not tool_folder(name, entry, fd)]
        if name == "target":
            # A file loose among a profile's programs and libraries that is neither.
            triples = [entry for entry in held if TRIPLE.fullmatch(entry) and entry not in extras]
            for profile in (*held, *triples, *(f"{t}/{p}" for t in triples for p in ("debug", "release"))):
                if profile in triples or holds(fd, profile, *PROFILE_SIGNS):
                    if not os.path.isdir(f"/proc/self/fd/{fd}/{profile}"):
                        continue
                    for entry in sorted(os.listdir(f"/proc/self/fd/{fd}/{profile}")):
                        info = os.stat(f"{profile}/{entry}", dir_fd=fd, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode) and not info.st_mode & 0o111 and not CARGO_FILE.fullmatch(entry):
                            extras.append(f"{profile}/{entry}")
        return extras
    finally:
        os.close(fd)


def tool_folder(name, entry, fd):
    """An installed package (a folder with a package.json, or a link to one), or a Cargo profile or target triple."""
    info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
    if name == "node_modules" and stat.S_ISLNK(info.st_mode):
        return True
    if not stat.S_ISDIR(info.st_mode):
        return False

    if name == "node_modules" and entry.startswith("@"):
        scope = os.listdir(f"/proc/self/fd/{fd}/{entry}")
        return all(os.path.islink(f"/proc/self/fd/{fd}/{entry}/{p}") or holds(fd, f"{entry}/{p}", "package.json") for p in scope)
    if name == "node_modules":
        return holds(fd, entry, "package.json")
    return name == "target" and (holds(fd, entry, *PROFILE_SIGNS) or bool(TRIPLE.fullmatch(entry)) and any(
        holds(fd, f"{entry}/{profile}", *PROFILE_SIGNS) for profile in ("debug", "release")))


def holds(fd, path, *words):
    return any(os.path.lexists(f"/proc/self/fd/{fd}/{path}/{word}") for word in words)


def ignored_entries(root_fd, roots, uid, device, end):
    """Yield (relative path, stat, parent fd, name) for every entry the archive keeps.

    Of a root that is a build tool's own directory (Git ignores all of it) only the
    entries that are not the tool's are kept, but all of it is still searched,
    bounded, for a repository inside. Raises NotIdle for a repository anywhere,
    another filesystem, a file the account does not own, or a walk too large.
    """
    entries = 0

    def fail(error):
        raise NotIdle("archive") from error

    def check(info):
        nonlocal entries
        entries += 1
        if entries > WALK_LIMIT:
            raise NotIdle("archive")
        if clock() >= end:
            raise Incomplete("archive timed out")
        if info.st_dev != device or info.st_uid != uid:
            raise NotIdle("archive")  # another filesystem, or a file this account does not own

    def walk(rel, keep):
        pfd = open_below(root_fd, rel.parts[:-1])
        try:
            info = os.stat(rel.name, dir_fd=pfd, follow_symlinks=False)
            check(info)
            if keep:
                yield rel, info, pfd, rel.name
            if not stat.S_ISDIR(info.st_mode):
                return
            for top, dirs, files, dfd in os.fwalk(rel.name, dir_fd=pfd, follow_symlinks=False, onerror=fail):
                if ".git" in dirs or ".git" in files:
                    raise NotIdle("archive")  # a repository inside is not ours to pack or delete
                here = rel.parent / top
                for name in dirs + files:
                    entry = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    check(entry)
                    if keep:
                        yield here / name, entry, dfd, name
        finally:
            os.close(pfd)

    for rel in roots:
        pfd = open_below(root_fd, rel.parts[:-1])
        try:
            folder = stat.S_ISDIR(os.stat(rel.name, dir_fd=pfd, follow_symlinks=False).st_mode)
            extras = build_extras(rel.name, pfd) if folder else None
        finally:
            os.close(pfd)
        yield from walk(rel, extras is None)
        for name in extras or ():
            yield from walk(rel / name, True)


def fingerprint(root_fd, roots, uid, device, end):
    # ctime too: any write changes it, and unlike mtime it cannot be set back.
    return {os.fspath(rel): (stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                             info.st_ino)
            for rel, info, _, _ in ignored_entries(root_fd, roots, uid, device, end)}


def archive_ignored(home, uid, device, repo, path, head, ignored, end, about=(), extras=(), shape=()):
    """Pack the worktree's ignored files into a verified archive; build output is left out.

    Returns (archive path, its SHA-256). `about` goes into the manifest, `extras`
    (name: bytes) beside it, and `shape` is every directory as (path, mode,
    mtime): Git keeps neither an empty directory nor a directory's mode. Raises
    NotIdle (keep the worktree) for anything it cannot copy faithfully: a nested
    repository (also inside build output), another filesystem, a file the
    account does not own, more than ARCHIVE_LIMIT bytes, too little free space,
    a file that changes while it is read or after it is archived, or an archive
    whose gzip stream or member contents do not read back exactly. Runs as the
    account. Symlinks are stored as links; sockets, FIFOs and devices are listed
    in the manifest as not archived.
    """
    roots = []
    for relative in ignored:
        rel = Path(relative)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise NotIdle("archive")
        roots.append(rel)
    with as_owner():
        root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            return _archive(home, uid, device, repo, path, head, roots, root_fd, end, dict(about), dict(extras), shape)
        finally:
            os.close(root_fd)


def archive_bytes(home):
    return sum(f.lstat().st_size for f in (home / ARCHIVE_DIR).glob("*/*.tar.gz"))


def room(home, size):
    """There is space, by every bound, for an archive of this many bytes."""
    usage = os.statvfs(home)
    if (size > ARCHIVE_LIMIT or archive_bytes(home) + size > ARCHIVE_TOTAL
            or usage.f_bavail * usage.f_frsize < ARCHIVE_SPACE):
        raise NotIdle("archive")


def file_sha256(stream):
    digest = hashlib.sha256()
    while block := stream.read(1 << 20):
        digest.update(block)
    return digest.hexdigest()


def _archive(home, uid, device, repo, path, head, roots, root_fd, end, about, extras, shape):
    before = fingerprint(root_fd, roots, uid, device, end)
    room(home, sum(entry[1] for entry in before.values() if entry[0] == stat.S_IFREG))
    folder = re.sub(r"[^A-Za-z0-9._-]", "_", repo.name)[:200]
    dfd = archive_dir_fd(home, uid, device, folder)
    try:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(wall()))
        where = hashlib.sha256(os.fsencode(path)).hexdigest()[:8]
        name = re.sub(r"[^A-Za-z0-9._-]", "_", path.name)[:200] + f"-{where}-{head[:12]}-{stamp}.tar.gz"
        part = "." + name + ".part"
        expected, skipped = {}, []
        copied = 0
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, "wb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as zipped, \
                        tarfile.open(fileobj=zipped, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                    top = tarfile.TarInfo("worktree")
                    top.type, top.mode = tarfile.DIRTYPE, stat.S_IMODE(os.fstat(root_fd).st_mode)
                    tar.addfile(top)
                    for relative, mode, mtime in shape:
                        member = tarfile.TarInfo(os.fspath(Path("worktree") / relative))
                        member.type, member.mode, member.mtime = tarfile.DIRTYPE, mode, mtime
                        tar.addfile(member)
                        expected[member.name] = (member.type, 0, "", None)
                    for name_, content in extras.items():
                        member = tarfile.TarInfo(name_)
                        member.size, member.mode = len(content), 0o600
                        tar.addfile(member, io.BytesIO(content))
                        expected[name_] = (member.type, member.size, "", hashlib.sha256(content).hexdigest())
                    for rel, info, dir_fd, entry_name in ignored_entries(root_fd, roots, uid, device, end):
                        member = tarfile.TarInfo(os.fspath(Path("worktree") / rel))
                        member.mode, member.mtime = stat.S_IMODE(info.st_mode), int(info.st_mtime)
                        digest = None
                        if stat.S_ISDIR(info.st_mode):
                            member.type = tarfile.DIRTYPE
                            tar.addfile(member)
                        elif stat.S_ISLNK(info.st_mode):
                            member.type = tarfile.SYMTYPE
                            member.linkname = os.readlink(entry_name, dir_fd=dir_fd)
                            tar.addfile(member)
                        elif stat.S_ISREG(info.st_mode):
                            src = os.open(entry_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                          dir_fd=dir_fd)
                            with os.fdopen(src, "rb") as stream:
                                now = os.fstat(stream.fileno())
                                if any(a.startswith("user.") for a in os.listxattr(stream.fileno())):
                                    raise NotIdle("archive")  # the archive would not bring these back
                                if (now.st_ino, now.st_size, now.st_mtime_ns) != (info.st_ino, info.st_size,
                                                                                  info.st_mtime_ns):
                                    raise NotIdle("archive")  # replaced or written since it was listed
                                member.size = now.st_size
                                copied += now.st_size
                                if copied > ARCHIVE_LIMIT:
                                    raise NotIdle("archive")  # grew past the limit since it was listed
                                reader = Hashing(stream)
                                tar.addfile(member, reader)
                                if os.fstat(stream.fileno()).st_mtime_ns != now.st_mtime_ns:
                                    raise NotIdle("archive")  # written to while being read
                                digest = reader.digest.hexdigest()
                        else:
                            skipped.append(os.fspath(rel))
                            continue
                        expected[member.name] = (member.type, member.size, member.linkname, digest)
                    manifest = json.dumps({"worktree": str(path), "repository": str(repo), "head": head,
                                           "archived_at": stamp, **about, "members": len(expected),
                                           "not_archived": skipped}, indent=1).encode()
                    info = tarfile.TarInfo("MANIFEST.json")
                    info.size = len(manifest)
                    tar.addfile(info, io.BytesIO(manifest))
                raw.flush()
                os.fsync(raw.fileno())
                # What it came to, with its headers and Git files, not only what was estimated.
                size = os.fstat(raw.fileno()).st_size
                room(home, size)
            # Read it all back through gzip to its end (CRC and length trailer) and
            # compare every member's type, size, link target and content hash.
            check = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            seen = {}
            with os.fdopen(os.dup(check), "rb") as raw:
                whole = file_sha256(raw)
            os.lseek(check, 0, os.SEEK_SET)
            with os.fdopen(check, "rb") as raw, gzip.GzipFile(fileobj=raw, mode="rb") as unzipped:
                with tarfile.open(fileobj=unzipped, mode="r|") as tar:
                    for member in tar:
                        digest = None
                        if member.isfile():
                            h = hashlib.sha256()
                            stream = tar.extractfile(member)
                            while block := stream.read(1 << 20):
                                h.update(block)
                                if clock() >= end:
                                    raise Incomplete("archive check timed out")
                            digest = h.hexdigest()
                        seen[member.name] = (member.type, member.size, member.linkname, digest)
                while unzipped.read(1 << 20):
                    pass  # reaching EOF makes gzip verify its trailer
            if "MANIFEST.json" not in seen or any(seen.get(k) != v for k, v in expected.items()):
                raise NotIdle("archive")
            # Anything changed or added since it was listed would be lost: keep the tree.
            if fingerprint(root_fd, roots, uid, device, end) != before:
                raise NotIdle("archive")
            # Publish without replacing: an existing archive of that name is never overwritten.
            os.link(part, name, src_dir_fd=dfd, dst_dir_fd=dfd)
            os.unlink(part, dir_fd=dfd)
            os.fsync(dfd)
        except (BaseException, gzip.BadGzipFile, EOFError, tarfile.TarError) as error:
            with contextlib.suppress(OSError):
                os.unlink(part, dir_fd=dfd)
            if isinstance(error, (gzip.BadGzipFile, EOFError, tarfile.TarError, FileExistsError)):
                raise NotIdle("archive") from error
            raise
        return home / ARCHIVE_DIR / folder / name, whole
    finally:
        os.close(dfd)


def lone_zombie(proc, inode):
    # Linux has released a zombie's files and cwd. A zombie leader can still
    # have live threads, and a reused PID no longer describes the failed scan.
    try:
        lines = (proc / "status").read_bytes().splitlines()
        fields = dict(line.split(b":", 1) for line in lines if b":" in line)
        return (fields.get(b"State", b"").strip() == b"Z (zombie)"
                and fields.get(b"Threads", b"").strip() == b"1" and proc.stat().st_ino == inode)
    except OSError:
        return False


def exited(proc, inode):
    """It has gone, or goes within a second: its mounts are given up a moment before it counts as a zombie."""
    for _ in range(50):
        if lone_zombie(proc, inode) or not proc.exists():
            return True
        time.sleep(0.02)
    return False


def mounts_of(proc):
    """[(mountpoint, major:minor, path inside that filesystem)] of a process, deepest mountpoint first."""
    rows = []
    for line in (proc / "mountinfo").read_text().splitlines():
        fields = line.split()
        root, point = (re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), f) for f in fields[3:5])
        rows.append((Path(point), fields[2], Path(root)))
    return sorted(rows, key=lambda row: -len(row[0].parts))


def on_disk(path, mounts):
    """(major:minor, path inside that filesystem) of a path seen through these mounts."""
    for point, device, root in mounts:
        if under(path, point):
            return device, root / path.relative_to(point)
    return None


def seen_at(path, mounts, home, ours):
    """Where this account sees a path that these mounts name (a sandbox's /work, say), if under home."""
    there, here = on_disk(path, mounts), on_disk(home, ours)
    if there and here and there[0] == here[0] and under(there[1], here[1]):
        return home / there[1].relative_to(here[1])
    return None


def protected_paths(home, uid, inspect_all=False, names=(), unreadable=None, alone=True):
    """(paths in use, reserved paths) from every process, mount and ndev registration.

    A process uses its working directory, root, executable, open files, mapped
    files, sockets, any path its environment spells out and any worktree its
    command line names. `names` are the worktrees to look for. Production inspects every UID and stops at a process it
    cannot read; --explain, which is not root, collects those in `unreadable`.
    """
    reserved = set()
    active = set()
    # Mounts can share st_dev (bind mounts); protect the mountpoint itself as
    # well as parents that Git would otherwise recurse into during removal.
    ours = mounts_of(PROC / "self")
    for path, _, _ in ours:
        if path != home and under(path, home):
            reserved.add(path)
    try:
        namespace = os.readlink(PROC / "self/ns/mnt")
    except FileNotFoundError:
        namespace = None  # a fixture
    foreign = {}
    spelled = [(os.fsencode(name), name) for name in names]
    words = {os.fsencode(name.name) for name in names}
    # A second mount of something under home, wherever it is: a path through it is a path under home.
    elsewhere = [seen for point, _, _ in ours if not under(home, point)
                 for seen in [seen_at(point, ours, home, ours)] if seen and seen != point]
    active.update(elsewhere)
    with contextlib.suppress(FileNotFoundError):
        for line in (PROC / "net/unix").read_bytes().splitlines():
            path = Path(os.fsdecode(line.split(None, 7)[-1]))
            if path.is_absolute() and under(path, home):
                active.add(path)

    def use(target, mounts):
        target = Path(target.removesuffix(" (deleted)"))
        if not target.is_absolute():
            return
        if under(target, home):
            active.add(target)
        if mounts is not None:
            seen = seen_at(target, mounts, home, ours)
            if seen:
                active.add(seen)

    with os.scandir(PROC) as processes:
        for entry in processes:
            if not entry.name.isdecimal() or int(entry.name) == os.getpid():
                continue
            proc = Path(entry.path)
            try:
                if not inspect_all:
                    with (proc / "status").open() as status:
                        owner = next((line.split()[1:3] for line in status if line.startswith("Uid:")), [])
                    if str(uid) not in owner:
                        continue
                try:
                    with os.scandir(proc / "fd") as descriptors:
                        links = (proc / "cwd", proc / "root", proc / "exe", *(Path(e.path) for e in descriptors))
                except PermissionError:
                    if lone_zombie(proc, entry.inode()):
                        continue
                    if unreadable is None:
                        raise
                    unreadable.append(entry.name)
                    continue
                mounts = ours if elsewhere else None
                with contextlib.suppress(FileNotFoundError):
                    theirs = os.readlink(proc / "ns/mnt")
                    if theirs != namespace:
                        if theirs not in foreign:
                            try:
                                foreign[theirs] = mounts_of(proc)
                            except OSError as error:
                                if error.errno == errno.EINVAL and exited(proc, entry.inode()):
                                    continue
                                raise
                            # A directory bound into a container is in use even before anything opens it.
                            for point, _, _ in foreign[theirs]:
                                seen = seen_at(point, foreign[theirs], home, ours)
                                if seen and seen != home:
                                    active.add(seen)
                        mounts = foreign[theirs]
                for link in links:
                    try:
                        use(os.readlink(link), mounts)
                    except FileNotFoundError:
                        continue
                with contextlib.suppress(FileNotFoundError), (proc / "maps").open("rb") as maps:
                    for line in maps:
                        fields = line.rstrip(b"\n").split(None, 5)
                        if len(fields) == 6 and fields[5].startswith(b"/"):
                            use(os.fsdecode(fields[5]), mounts)
                with contextlib.suppress(FileNotFoundError):
                    argv = (proc / "cmdline").read_bytes()
                    if alone and all(word in argv for word in OTHER_CLEANER):
                        raise Incomplete("another worktree cleaner is running")
                    said_there = named_in(argv, words)
                    active.update(name for name in names if os.fsencode(name.name) in said_there)
                with contextlib.suppress(FileNotFoundError):
                    environment = (proc / "environ").read_bytes()
                    for spelling, name in spelled:
                        if spelling in environment and re.search(re.escape(spelling) + rb"(?![A-Za-z0-9._-])", environment):
                            active.add(name)
            except (FileNotFoundError, ProcessLookupError):
                continue  # The process or descriptor exited during inspection.

    # Keep published worktrees even when the site's service is currently idle.
    try:
        if PUBLISHED.resolve(strict=True) != PUBLISHED:
            raise OSError("unsafe publishing directory")
        with os.scandir(PUBLISHED) as entries:
            for entry in entries:
                if not entry.name.endswith(".env"):
                    continue
                _, text = bounded_file(Path(entry.path), 65536)
                directory = [line[4:] for line in text.splitlines()
                             if line.startswith("DIR=")]
                if len(directory) != 1 or not Path(directory[0]).is_absolute():
                    raise OSError("invalid publishing record")
                path = Path(directory[0]).resolve()
                if under(path, home):
                    reserved.add(path)
    except FileNotFoundError:
        if PUBLISHED.exists() or PUBLISHED.is_symlink():
            raise
    return active, reserved


def protected(path, paths):
    active, reserved = paths
    return any(under(p, path) for p in active) or any(overlaps(p, path) for p in reserved)


def bounded_file(path, limit, uid=None, device=None, raw=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or (uid is not None and info.st_uid != uid)
                or (device is not None and info.st_dev != device) or info.st_size > limit):
            raise OSError("invalid metadata file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise OSError("metadata exceeded limit")
    return info, os.fsdecode(data) if raw else os.fsdecode(data).rstrip("\n")


def identity(repo, path, head, uid, device):
    """Read the registered gitfile directly for cheap, stable re-identification."""
    gitfile = path / ".git"
    try:
        if not owned(path, uid, device):
            return None
        info, content = bounded_file(gitfile, 8192, uid, device)
        if not content.startswith("gitdir: ") or "\n" in content:
            return None
        admin = (path / content[8:]).resolve(strict=True)
        if admin.parent != repo / ".git/worktrees" or not owned(admin, uid, device):
            return None
        _, backref = bounded_file(admin / "gitdir", 8192, uid, device)
        if (admin / backref).resolve(strict=True) != gitfile:
            return None
        root_stat, admin_stat = path.stat(), admin.stat()
        dates = [root_stat.st_mtime_ns, info.st_mtime_ns]
        for file in (admin / "HEAD", admin / "logs/HEAD"):
            try:
                stamp = file.lstat()
            except FileNotFoundError:
                if file.name == "HEAD" and file.parent == admin:
                    return None
                continue
            if not stat.S_ISREG(stamp.st_mode) or stamp.st_uid != uid:
                return None
            dates.append(stamp.st_mtime_ns)
        age = max(dates)
        key = json.dumps([str(repo), str(path), head, age, root_stat.st_ino, info.st_ino, admin_stat.st_ino])
        return admin, age, hashlib.sha256(key.encode()).hexdigest()
    except (OSError, RuntimeError, ValueError):
        return None


def clean(home, path, head, directory, held=False):
    """The checkout's ignored paths, relative, as Git reports them; raises NotIdle if anything else is there."""
    actual = git(home, path, "rev-parse", "--verify", "HEAD")
    if actual is None or os.fsdecode(actual).strip() != head:
        raise NotIdle("unknown")
    settled(directory, held)
    if git(home, path, "rev-parse", "--show-toplevel") != os.fsencode(path) + b"\n":
        raise NotIdle("repository")
    status = git(home, path, "status", "--porcelain=v1", "-z", "--untracked-files=normal",
                 "--ignored=matching", "--ignore-submodules=none", timeout=30)
    if status is None:
        raise NotIdle("unknown")
    ignored = []
    for row in status.split(b"\0"):
        if not row:
            continue
        if not row.startswith(b"!! "):
            raise NotIdle("dirty")
        ignored.append(os.fsdecode(row[3:]).rstrip("/"))
    # Git status can hide edits to assume-unchanged or skip-worktree files.
    index = git(home, path, "ls-files", "-v", "-z", limit=REMOTE_LIMIT)
    if index is None or not all(e.startswith(b"H ") for e in index.split(b"\0") if e):
        raise NotIdle("dirty")
    return ignored


def ours(admin):
    """The worktree is locked by this job."""
    try:
        return bounded_file(admin / "locked", 8192)[1] == LOCK_REASON
    except OSError:
        return False


def settled(admin, held=False):
    """Nothing half done, marked or locked (but by this job) in the worktree's Git directory."""
    if os.path.lexists(admin / "claude-interactive"):
        raise NotIdle("marker")
    if os.path.lexists(admin / "locked") and not (held and ours(admin)):
        raise NotIdle("locked")
    if os.path.lexists(admin / "config.worktree"):
        raise NotIdle("repository")  # it can point Git at another folder or hide files (core.worktree, sparse checkout)
    # Submodules, and refs only this worktree has (refs/bisect, refs/worktree), would go with it.
    private = admin / "refs"
    if (not stat.S_ISREG((admin / "index").lstat().st_mode) or any(admin.glob("*.lock"))
            or any(os.path.lexists(admin / name) for name in (*OPERATIONS, "modules"))
            or private.is_dir() and any(not d.is_dir() for d in private.rglob("*"))):
        raise NotIdle("operation")


def local_repo_ok(home, repo):
    # Partial clones can lazily fetch missing objects under pressure.
    settings = git(home, repo, "config", "--null", "--list")
    return (settings is not None and not re.search(
        rb"(?:^|\0)(?:extensions\.partialclone|core\.worktree|remote\.[^\n]*\.promisor)\n", settings.lower())
        and not any(os.path.lexists(repo / ".git" / f) for f in ("info/grafts", "shallow", "objects/info/alternates")))


def known_place(home, repo, path):
    """A direct child of a folder agents or people keep worktrees in, with a name every record spells one way."""
    parent = path.parent
    if path in (home, repo) or path.name.startswith(".") or not NAME.fullmatch(path.name):
        return False
    if any(parent == repo / root for root in REPO_ROOTS):
        return True
    for root in KNOWN_ROOTS:
        base, _, last = root.rpartition("/")
        if parent == home / root or "*" in last and parent.parent == home / base and fnmatch.fnmatch(parent.name, last):
            return True
    return False


def entry_key(here, name, info):
    """Eight bytes for one entry, unchanged while others beside or below it are deleted."""
    row = [here, name, info.st_mode, info.st_ino]
    if not stat.S_ISDIR(info.st_mode):
        row += [info.st_size, info.st_mtime_ns]
    return hashlib.blake2b(json.dumps(row).encode(), digest_size=8).digest()


def seal(path, uid, device, end, cutoff_ns=None, names=None):
    """(digest, bytes) of everything in a worktree but its own .git file.

    The digest changes with any name, type, mode, size, inode, write or metadata
    change. Raises NotIdle for another checkout inside, another disk, another
    owner, an unreadable directory or, with a cutoff, anything written since.
    `names`, a list, receives an entry_key for each entry.
    """
    digest, size, entries = hashlib.sha256(), 0, 0

    def fail(error):
        raise NotIdle("unknown") from error

    for top, dirs, files, fd in os.fwalk(os.fspath(path), follow_symlinks=False, onerror=fail):
        dirs.sort()
        root = top == os.fspath(path)
        relative = Path(top).relative_to(path)
        here = os.fspath(relative)
        linked_store = bool(BUILD_NAMES & set(relative.parts))
        if "HEAD" in files and "objects" in dirs and "refs" in dirs:
            raise NotIdle("nested")  # a bare repository
        for name in sorted((*dirs, *files)):
            if name == ".git":
                if root:
                    continue
                raise NotIdle("nested")
            entries += 1
            if entries > WALK_LIMIT:
                raise NotIdle("unknown")
            if clock() >= end:
                raise Incomplete("worktree walk timed out")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if info.st_dev != device or info.st_uid != uid:
                raise NotIdle("identity")
            if stat.S_ISDIR(info.st_mode) and info.st_mode & 0o700 != 0o700:
                raise NotIdle("archive")  # its owner could not delete what is in it, and would be left with half
            # ctime catches a write whose mtime was set back, or a file moved in with an old one. A package
            # store's file, hard-linked into node_modules, gets a new one whenever any of its links changes.
            changed = 0 if info.st_nlink > 1 and linked_store or stat.S_ISDIR(info.st_mode) else info.st_ctime_ns
            if cutoff_ns is not None and max(info.st_mtime_ns, changed) >= cutoff_ns:
                raise NotIdle("touched")
            if stat.S_ISDIR(info.st_mode) or info.st_nlink == 1:
                size += info.st_blocks * 512
            digest.update(json.dumps([here, name, info.st_mode, info.st_size, info.st_ino, info.st_mtime_ns,
                                      changed]).encode())
            if names is not None:
                names.append(entry_key(here, name, info))
    return digest.hexdigest(), size


def against_commit(home, path, head, ignored, uid, device, end):
    """Compare the folder with the commit byte for byte, without git status or its filters and settings.

    Returns (files whose raw bytes a fresh checkout would not give back, every
    directory as (path, mode, mtime)). Raises NotIdle for a file the commit does
    not have, one it has that is missing, or anything that is not a file or link.
    """
    listing = git(home, path, "ls-tree", "-r", "-z", "--full-tree", head, timeout=30, limit=REMOTE_LIMIT)
    if listing is None:
        raise NotIdle("unknown")
    wanted = {}
    for row in filter(None, listing.split(b"\0")):
        about, _, name = row.partition(b"\t")
        mode, kind, sha = about.split(b" ")
        if kind != b"blob":
            raise NotIdle("repository")  # a submodule
        wanted[os.fsdecode(name)] = (mode, sha.decode())
    skip, altered, folders = set(ignored), [], []

    def fail(error):
        raise NotIdle("unknown") from error

    with as_owner():
        for top, dirs, files, fd in os.fwalk(os.fspath(path), follow_symlinks=False, onerror=fail):
            here = Path(top).relative_to(path)
            descend = []
            for name in (*dirs, *files):
                relative = os.fspath(here / name)
                if relative == ".git" or relative in skip:
                    continue
                if clock() >= end:
                    raise Incomplete("comparing with the commit timed out")
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    folders.append((relative, stat.S_IMODE(info.st_mode), int(info.st_mtime)))
                    descend.append(name)
                    continue
                mode, sha = wanted.pop(relative, (None, None))
                if mode is None or stat.S_ISLNK(info.st_mode) != (mode == b"120000"):
                    raise NotIdle("dirty")
                if stat.S_ISLNK(info.st_mode):
                    data = os.fsencode(os.readlink(name, dir_fd=fd))
                elif stat.S_ISREG(info.st_mode):
                    data = None
                else:
                    raise NotIdle("dirty")
                digest = hashlib.sha1(usedforsecurity=False) if len(sha) == 40 else hashlib.sha256()
                digest.update(b"blob %d\0" % info.st_size)
                if data is None:
                    source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
                    with os.fdopen(source, "rb") as stream:
                        while block := stream.read(1 << 20):
                            digest.update(block)
                        extra = any(a.startswith("user.") for a in os.listxattr(stream.fileno()))
                else:
                    digest.update(data)
                    extra = False
                # A private file stays private when it comes back, so its mode is kept too.
                if extra or digest.hexdigest() != sha or data is None and not info.st_mode & 0o077:
                    altered.append(relative)
            dirs[:] = descend
    if wanted:
        raise NotIdle("dirty")
    return altered, folders


def said(entry):
    """Every string in a session record but what tools printed back; a person's answers count as said."""
    if isinstance(entry, dict):
        if str(entry.get("type", "")).endswith(("tool_result", "_output")):
            return
        for key, value in entry.items():
            if key == "toolUseResult":
                value = value.get("answers") if isinstance(value, dict) else None
            yield str(key)
            yield from said(value)
    elif isinstance(entry, list):
        for value in entry:
            yield from said(value)
    elif isinstance(entry, str):
        yield entry


def spoken(entry):
    return "\n".join(said(entry)).encode("utf-8", "surrogatepass")


def tool_calls(entry):
    """{id: call} of the tool calls in one Claude Code record."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return {block["id"]: block for block in content if isinstance(block, dict)
            and block.get("type") == "tool_use" and isinstance(block.get("id"), str)} if isinstance(content, list) else {}


ESCAPES = re.compile(rb"\\+(?:u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2}|.)|%[0-9A-Fa-f]{2}", re.DOTALL)


def named_in(data, names):
    """Which of these names stand as whole words in the data, as written or with its escapes taken out."""
    found = set()
    for text in {data, ESCAPES.sub(b" ", data)}:
        for word in set(re.findall(rb"[A-Za-z0-9._-]+", text)):
            found |= {word, word.strip(b"."), word.strip(b"-")} & names
    return found


def closed(path):
    """The account cannot use it, not even through a group or an access list, which as_owner() leaves out."""
    try:
        info, user = os.stat(path), pwd.getpwuid(os.geteuid())
        return not (info.st_mode & 0o070 and info.st_gid in os.getgrouplist(user.pw_name, user.pw_gid)
                    or "system.posix_acl_access" in os.listxattr(path)
                    or any(os.access(path, way, effective_ids=True) for way in (os.R_OK, os.X_OK)))
    except (OSError, KeyError):
        return False


def crontab(home, uid):
    """The account's cron jobs. Raises Incomplete unless they were read or there are positively none."""
    if os.geteuid() == 0:
        # crontab(1) is setgid, which the service's NoNewPrivileges takes away: it would fail as if there were none.
        try:
            return os.fsencode(bounded_file(CRON_SPOOL / pwd.getpwuid(uid).pw_name, OUTPUT_LIMIT)[1])
        except FileNotFoundError:
            return b""
    if not os.path.exists(CRONTAB):
        return b""
    out = run(home, ["/bin/sh", "-c", 'exec 2>&1; "$0" -l || echo "@failed"', CRONTAB])
    if out is None or out.endswith(b"@failed\n") and not out.startswith(b"no crontab for "):
        raise Incomplete("the crontab could not be read")
    return out


def claims(home, uid, device, wanted, since):
    """{name: reason} for the worktree names an agent's record, cron job, service or setting holds since then.

    An agent usually works in a worktree with one command at a time and no
    process left in it, so its own record is the only sign that it is there.
    Raises Incomplete when a record cannot be read: then nothing is unclaimed.
    """
    names = {os.fsencode(name) for name in wanted}
    if not names:
        return {}
    recent, settings = [], []

    def fail(error):
        if not isinstance(error, FileNotFoundError) and not (group is settings and closed(error.filename)):
            raise Incomplete("session records could not be read") from error

    with as_owner():
        for group, places in ((recent, SESSION_ROOTS), (settings, CLAIM_FILES)):
            for place in places:
                place = home / place
                found = [place] if place.is_file() else (
                    Path(top, name) for top, dirs, files in os.walk(place, onerror=fail) for name in (*dirs, *files)
                    if PRINTED not in Path(top).parts)
                for file in found:
                    try:
                        info = file.stat()
                    except (FileNotFoundError, OSError) as error:
                        if file.is_symlink():
                            continue  # leads nowhere
                        fail(error)
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if file.is_symlink() and group is recent:
                            raise Incomplete("session records lie behind a symbolic link")
                        continue
                    if group is settings and info.st_size > SETTING_LIMIT and file.name != ".claude.json":
                        continue  # a program, not a script
                    if group is settings and closed(file):
                        continue  # nothing the account runs can use it
                    if stat.S_ISREG(info.st_mode) and (group is settings or info.st_mtime >= since):
                        group.append((file, info.st_mtime))
                    if len(group) > SESSION_FILES:
                        raise Incomplete("too many session records")
    needles = [word for name in sorted(names) for word in ("-e", os.fsdecode(name))]

    def grep(options, files, limit=None, each=None):
        out = run(home, ["/usr/bin/grep", "-a", "-F", *options, *needles, "--", *files],
                  timeout=RANK_SECONDS / 2, limit=limit, ok=(0, 1), each=each)
        if out is not None:
            return out
        # A record may be deleted or replaced while this runs; one that is still there must be readable.
        if len(files) > 1:
            return b"".join(grep(options, [file], limit) for file in files)
        if os.path.lexists(files[0]):
            raise Incomplete("session records could not be searched")
        return b""

    found, listed = named_in(crontab(home, uid), names), set()
    changed = dict(recent)
    hits = []
    for group in (recent, settings):
        files = [os.fspath(f) for f, _ in group]
        for start in range(0, len(files), 500):
            hits += grep(["-l", "-Z"], files[start:start + 500]).split(b"\0")[:-1]
    for hit in map(os.fsdecode, hits):
        if Path(hit) not in changed:
            found |= named_in(grep(["-h"], [hit], STORE_LIMIT), names)
            continue
        if not hit.endswith(".jsonl"):
            # A database: no entry to date or tell apart, so any mention counts.
            listed |= set(grep(["-o", "-h"], [hit], REMOTE_LIMIT).split(b"\n")) & names
            continue
        dated, copies = set(), {}

        def read(line):
            # Line by line: one session's record can be gigabytes.
            if not names - found:
                return
            entry = None
            try:
                entry = json.loads(line)
                calls = tool_calls(entry)
                if entry["type"] == "api-request-blob":
                    # Claude Code's undated second copy of a message. What an agent did is also in a dated
                    # entry of the same file, which holds the same name; a call that is not counts below.
                    copies.update((call, named_in(spoken(block), names)) for call, block in calls.items())
                    return
                dated.update(calls)
                own = entry["snapshot"] if entry["type"] == "file-history-snapshot" else entry
                stamp = datetime.datetime.fromisoformat(own["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError, AttributeError):
                stamp = changed.get(Path(hit), since)
            if stamp >= since:
                found.update(named_in(line if entry is None else spoken(entry), names))

        try:
            read(grep(["-h"], [hit], STORE_LIMIT, read))
        except Incomplete:
            # Too long to read entry by entry in time: every name in it counts, whatever its date.
            grep(["-o", "-h"], [hit], STORE_LIMIT, lambda name: found.update({name} & names))
        for call in copies.keys() - dated:
            found |= copies[call]
    return {os.fsdecode(n): "claimed" if n in found else "listed" for n in found | listed}


def session_folders(home):
    if not os.path.exists(ACTIVE_DIRS):
        return []
    out = run(home, [ACTIVE_DIRS], timeout=RANK_SECONDS / 2)
    if out is None:
        raise Incomplete("session folders could not be listed")
    return [Path(os.fsdecode(line)) for line in out.splitlines()]


def links_into(home, places):
    """[(place the link is in, where it leads)]: links in the home, in tool folders and near the top of checkouts."""
    found = []

    def fail(error):
        # A folder closed to the account, such as a container's database, holds no link it could follow either.
        if not isinstance(error, (FileNotFoundError, NotADirectoryError)) and not closed(error.filename):
            raise Incomplete("links could not be read") from error

    with as_owner():
        for place, depth in [(home, 1), *((home / d, 2) for d in LINK_DIRS), *((p, LINK_DEPTH) for p in places)]:
            for top, dirs, files in os.walk(place, onerror=fail):
                for name in (*dirs, *files):
                    link = Path(top, name)
                    if link.is_symlink():
                        target = Path(os.path.realpath(link))
                        if under(target, home):
                            found.append((place, target))
                below = len(Path(top).relative_to(place).parts) + 1 < depth
                dirs[:] = [d for d in dirs if below and d not in BUILD_NAMES and d != ".git" and Path(top, d) not in places]
    return found


@dataclasses.dataclass(frozen=True)
class Tree:
    repo: Path
    path: Path
    head: str
    branch: str
    admin: Path
    age: int = 0
    token: str = ""


class Scan:
    """Every linked worktree of the account, and the checks one must pass to be retired.

    The same checks list a worktree, decide its removal, and explain it.
    """

    def __init__(self, home, uid, *, inspect_all=False, unreadable=None):
        self.home, self.uid, self.inspect_all, self.unreadable = home, uid, inspect_all, unreadable
        self.device = home.stat().st_dev
        if not owned(home, uid, self.device):
            raise OSError("unsafe home")
        # The clock first: the cutoff, and so every idle time, is reckoned from it.
        self.clock_ok = clock_agrees(home)
        self.started, self.ticks = wall(), clock()
        self.cutoff = self.started - IDLE_SECONDS - CLOCK_SKEW
        self.end = self.ticks + RANK_SECONDS
        self.repos = list(dict.fromkeys(roots(home, uid, self.device)))
        self.trees, self.kept, self.places = [], [], set(self.repos)
        self.remotes, self.settings, self.origins = {}, {}, {}
        self.returned = {row["worktree"] for row in journal_rows(home, uid, self.device)
                         if row.get("outcome") == "restored" and row.get("at", 0) >= self.cutoff}
        holding = home / ARCHIVE_DIR / HOLDING
        for repo in self.repos:
            if clock() >= self.end:
                raise Incomplete("repository discovery timed out")
            for record in worktrees(home, repo):
                path = Path(record["worktree"])
                if path.parent == holding:
                    continue  # tidy() has these
                if len(self.places) > 4096:
                    raise Incomplete("worktree discovery exceeded limit")
                self.places.add(Path(os.path.realpath(path)))
                try:
                    self.trees.append(self.tree(repo, path, record))
                except NotIdle as kept:
                    self.kept.append((path, kept.reason()))
        self.look([tree.path for tree in self.trees])

    def look(self, names, links=True):
        """Read afresh what may be using a worktree."""
        self.paths = protected_paths(self.home, self.uid, self.inspect_all, names, self.unreadable)
        if links:
            self.links = links_into(self.home, self.places)

    def tree(self, repo, path, record):
        head = record.get("HEAD", "")
        if not under(path, self.home) or not known_place(self.home, repo, path):
            raise NotIdle("outside")
        if {"bare", "locked", "prunable"} & record.keys():
            raise NotIdle("locked")
        info = identity(repo, path, head, self.uid, self.device) if SHA.fullmatch(head) else None
        if not info:
            raise NotIdle("identity")
        return Tree(repo, path, head, record.get("branch", "").removeprefix("refs/heads/"), *info)

    def same_clock(self):
        """The clock has not been set since the scan began."""
        if abs((wall() - self.started) - (clock() - self.ticks)) > 60:
            raise Incomplete(CLOCK_WRONG)

    def remote(self, repo):
        if repo not in self.settings:
            url = git(self.home, repo, "remote", "get-url", "origin")
            match = GITHUB.fullmatch(os.fsdecode(url).strip()) if url else None
            self.origins[repo] = match[1].lower() if match else None
            self.settings[repo] = local_repo_ok(self.home, repo)
        if not self.settings[repo]:
            raise NotIdle("repository")
        origin = self.origins[repo]
        if not origin or not self.clock_ok:
            raise NotIdle("remote")
        if origin not in self.remotes:
            try:
                self.remotes[origin] = Remote(self.home, origin)
            except (NotIdle, Incomplete) as error:
                if str(error) == CLOCK_WRONG:
                    raise
                self.remotes[origin] = None
        if self.remotes[origin] is None:
            raise NotIdle("remote")
        return self.remotes[origin]

    def unused(self, tree, *also):
        """No process, mount, published site or link of another checkout is in it, by any of its paths."""
        for path in (tree.path, *also):
            if (protected(path, self.paths)
                    or any(under(target, path) and place not in (tree.path, *also) for place, target in self.links)):
                raise NotIdle("busy")

    def check(self, tree):
        """Everything but the files: cheap, so it runs first and for every worktree."""
        if any(p != tree.path and under(p, tree.path) for p in self.places):
            raise NotIdle("nested")
        self.unused(tree)
        settled(tree.admin)
        if (str(tree.path) in self.returned
                or git_idle(self.home, tree.path, tree.admin, self.uid, self.device, int(self.cutoff * 1e9)) is None):
            raise NotIdle("recent")
        self.published(tree, tree.path)

    def published(self, tree, path, final=False):
        """HEAD is on GitHub, no open pull request has it, and no stash was made from it."""
        remote = self.remote(tree.repo)
        if "refs/heads/" + tree.branch == remote.default:
            raise NotIdle("default")
        names = {tree.branch}
        upstream = git(self.home, path, "for-each-ref", "--format=%(upstream:lstrip=3)",
                       "refs/heads/" + (tree.branch or "HEAD"))
        if upstream is None:
            raise NotIdle("unknown")
        names = (names | {os.fsdecode(upstream).strip()}) - {""}
        opened = {sha for _, sha in remote.open}
        if tree.head in opened or any(ref in names for ref, _ in remote.open):
            raise NotIdle("open-pr")
        if tree.head not in remote.tips and not reached(self.home, tree.repo, [tree.head], remote.tips):
            raise NotIdle("unpushed")
        landed = reached(self.home, tree.repo, [tree.head], [remote.refs[remote.default]])
        waiting = False if landed else reached(self.home, tree.repo, [tree.head], opened)
        if landed is None or waiting is None:
            raise NotIdle("unknown")
        if waiting:
            raise NotIdle("open-pr")
        if not landed:
            # An open pull request whose head this clone never fetched could still contain it. That is
            # one API call for each worktree, so it is asked only about one that is about to go.
            if final and opened - present(self.home, tree.repo, opened):
                pulls = run(self.home, ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET",
                                        f"repos/{self.origins[tree.repo]}/commits/{tree.head}/pulls?per_page=100",
                                        "--jq", ".[].state"], timeout=30)
                if pulls is None:
                    raise NotIdle("remote")
                if b"open" in pulls.split():
                    raise NotIdle("open-pr")
        stashes = git(self.home, tree.repo, "stash", "list", "--format=%P%x09%gs")
        if stashes is None:
            raise NotIdle("unknown")
        _, log = bounded_file(tree.admin / "logs/HEAD", LOG_LIMIT, self.uid, self.device)
        history = {sha for line in log.splitlines() for sha in line.split(" ", 2)[:2]} | {tree.head}
        for line in os.fsdecode(stashes).splitlines():
            parents, _, subject = line.partition("\t")
            if parents.split(" ")[0] in history or tree.branch and f"n {tree.branch}: " in subject:
                raise NotIdle("stashed")

    def files(self, tree, path):
        """Its files hold nothing Git would lose but archivable ignored ones: (ignored paths, seal, bytes)."""
        ignored = clean(self.home, path, tree.head, tree.admin)
        with as_owner():
            digest, size = seal(path, self.uid, self.device, clock() + ARCHIVE_SECONDS, int(self.cutoff * 1e9))
            root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                kept = fingerprint(root_fd, [Path(i) for i in ignored], self.uid, self.device, clock() + ARCHIVE_SECONDS)
            finally:
                os.close(root_fd)
        room(self.home, sum(entry[1] for entry in kept.values() if entry[0] == stat.S_IFREG))
        return ignored, digest, size

    def claimed(self, names, since):
        """{name: reason}, counting folders where a person has a session."""
        found = claims(self.home, self.uid, self.device, {path.name for path in names}, since)
        if names:
            folders = session_folders(self.home)
            found |= {path.name: "claimed" for path in names if any(under(f, path) for f in folders)}
        return found

    def watched(self, tree):
        """The hourly looks have seen no process in it for the whole idle time."""
        since = quiet_since(self.home, self.uid, self.device, tree.path)
        return since is not None and since <= self.cutoff

    def finished(self, token=None):
        """Yield (tree, None, bytes) for each worktree that passes every check, (tree, reason, 0) for the others."""
        waiting = []
        for tree in sorted(self.trees, key=lambda t: (t.age, t.path)):
            if token and tree.token != token:
                continue
            try:
                if clock() >= self.end:
                    raise NotIdle("unknown")
                self.check(tree)
                waiting.append(tree)
            except (NotIdle, Incomplete, OSError) as kept:
                if str(kept) == CLOCK_WRONG:
                    raise
                yield tree, kept.reason() if isinstance(kept, NotIdle) else "unknown", 0
        claimed = self.claimed([t.path for t in waiting], self.cutoff)
        for tree in waiting:
            try:
                if tree.path.name in claimed:
                    raise NotIdle(claimed[tree.path.name])
                if clock() >= self.end:
                    raise NotIdle("unknown")
                size = self.files(tree, tree.path)[2]
                yield tree, None if self.watched(tree) else "watched", size
            except (NotIdle, Incomplete, OSError) as kept:
                yield tree, kept.reason() if isinstance(kept, NotIdle) else "unknown", 0


def listing(home, uid, *, inspect_all=False):
    """What --list answers: tokens to remove, oldest first, and how many worktrees stay for each reason.

    The names stay in the account: next.txt there says what goes next, for a person to read first.
    """
    scan = Scan(home, uid, inspect_all=inspect_all)
    candidates, kept = [], collections.Counter(reason for _, reason in scan.kept)
    lines = [f"{time.strftime('%F %TZ', time.gmtime(scan.started))}: what this cleaner would take next (go), "
             "and what it still has to watch for the idle time first (wait)"]
    for tree, reason, size in scan.finished():
        if reason in (None, "watched"):
            lines.append(f"{'wait' if reason else 'go'}\t{size / 1024**2:.0f} MiB\t{tree.head}\t{tree.path}")
        if reason:
            kept[reason] += 1
        elif len(candidates) < LIST_LIMIT:
            candidates.append({"token": tree.token, "age_ns": tree.age})
    write_file(home, uid, scan.device, "next.txt", os.fsencode("\n".join(lines) + "\n"), 0o600)
    return {"candidates": candidates, "kept": dict(kept)}


@contextlib.contextmanager
def cleanup_lock(home):
    """Held while anything is removed, so two cleaners of one account never work at once."""
    with as_owner():
        (home / LOCK.parent).mkdir(exist_ok=True)
        fd = os.open(home / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Incomplete("another worktree cleaner is running") from None
        if not os.path.samestat(os.fstat(fd), os.stat(home / LOCK, follow_symlinks=False)):
            raise Incomplete("the cleaners' lock file was replaced")
        yield
    finally:
        os.close(fd)


def write_file(home, uid, device, name, data, mode, *parts):
    """Replace one file under the archive directory atomically, as the account."""
    with as_owner():
        fd = archive_dir_fd(home, uid, device, *parts)
        try:
            temporary = f".{name}.new"
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=fd)
            out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=fd)
            with os.fdopen(out, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            os.close(fd)


def journal(home, uid, device, state, outcome):
    """One line per step in removals.jsonl beside the archives: what `restore` reads."""
    line = json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(wall())), "at": wall(),
                       "outcome": outcome, **{key: state[key] for key in JOURNALED}})
    with as_owner():
        fd = archive_dir_fd(home, uid, device)
        try:
            log = os.open("removals.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=fd)
            with os.fdopen(log, "wb") as stream:
                # A new line first: one a crash cut short spoils only itself.
                stream.write(b"\n" + line.encode() + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)


JOURNALED = ("worktree", "repository", "branch", "commit", "github_ref", "archive", "archive_sha256", "held")


def journal_rows(home, uid, device):
    try:
        with as_owner():
            _, text = bounded_file(home / ARCHIVE_DIR / "removals.jsonl", REMOTE_LIMIT, uid, device)
    except FileNotFoundError:
        return []
    rows = []
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            row = json.loads(line)
            if isinstance(row, dict) and isinstance(row.get("worktree"), str) and isinstance(row.get("at", 0), (int, float)):
                rows.append(row)
    return rows


def write_state(home, uid, device, record, /, **changes):
    record.update(changes)
    write_file(home, uid, device, record["id"] + ".json", json.dumps(record).encode(), 0o600, HOLDING)


def forget(home, uid, device, name, folder=HOLDING):
    with as_owner():
        fd = archive_dir_fd(home, uid, device, folder)
        try:
            for suffix in (".names", ".json"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name + suffix, dir_fd=fd)
        finally:
            os.close(fd)


def put_back(home, uid, device, state):
    """Undo the rename. True once Git knows the worktree at its old place again; never over anything there."""
    held, path = Path(state["held"]), Path(state["worktree"])
    if os.path.lexists(held):
        with as_owner():
            if os.path.lexists(path):
                return False
            try:
                os.rename(held, path)
            except OSError:
                return False
    if not os.path.lexists(path):
        return False
    git(home, state["repository"], "worktree", "repair", "--", str(path))
    info = identity(Path(state["repository"]), path, state["commit"], uid, device)
    if not info or str(info[0]) != state["admin"] or inode(path)[1] != state["inode"]:
        return False
    if ours(info[0]):
        git(home, state["repository"], "worktree", "unlock", "--", str(path))
    return not ours(info[0])


def retire(home, uid, token, *, inspect_all=False):
    """Check one listed worktree again, archive it, move it out of reach, and check it there."""
    scan = Scan(home, uid, inspect_all=inspect_all)
    device = scan.device
    answer = next(((tree, reason) for tree, reason, _ in scan.finished(token)), None)
    if answer is None:
        return {"status": "skipped", "reason": "identity"}  # moved, committed to or gone since it was listed
    tree, reason = answer
    if reason:
        return {"status": "skipped", "reason": reason}
    path, repo = tree.path, tree.repo
    archive = state = None
    try:
        scan.published(tree, path, final=True)
        remote = scan.remote(repo)
        root = inode(path)
        kept, admin_digest = admin_state(tree.admin, uid, device)
        ignored, before, _ = scan.files(tree, path)
        altered, shape = against_commit(home, path, tree.head, ignored, uid, device, clock() + ARCHIVE_SECONDS)
        archive, whole = archive_ignored(
            home, uid, device, repo, path, tree.head, [*ignored, *altered], clock() + ARCHIVE_SECONDS,
            {"branch": tree.branch, "github_ref": remote.name(tree.head)},
            {"git/" + name: data for name, data in kept.items()}, shape)
        name = archive.name.removesuffix(".tar.gz")
        held = home / ARCHIVE_DIR / HOLDING / name
        state = {"id": name, "state": "moving", "worktree": str(path), "repository": str(repo), "branch": tree.branch,
                 "commit": tree.head, "github_ref": remote.name(tree.head), "archive": str(archive),
                 "archive_sha256": whole, "held": str(held), "inode": root[1], "admin": str(tree.admin),
                 "seal": before, "admin_digest": admin_digest}
        write_file(home, uid, device, "restore", RESTORE.encode(), 0o700)
        write_state(home, uid, device, state)
        pin(home, repo, name, named_objects(kept) | {tree.head})
        scan.same_clock()
        # Locked, so that no `git worktree prune` or other cleaner drops Git's record of it from here on.
        # -f -f moves a locked worktree; Git still refuses one with submodules or a place that is taken.
        if (os.path.lexists(held) or git(home, repo, "worktree", "lock", "--reason", LOCK_REASON, "--", str(path)) is None
                or git(home, repo, "worktree", "move", "-f", "-f", "--", str(path), str(held), timeout=30) is None):
            raise NotIdle("unknown")
        # Nobody can now reach it by the name they know, and whoever already had it open shows up in /proc.
        names = recheck(scan, tree, state, scan.started)
        write_file(home, uid, device, name + ".names", b"".join(names), 0o600, HOLDING)
        journal(home, uid, device, state, "held")
        # The watch goes on under its new name, without a gap.
        at, quiet = watch_note(home, uid, device)
        note_watch(home, uid, device, at, {**quiet, str(held): scan.started})
        # From when the records were last read, so that nothing said since is missed.
        write_state(home, uid, device, state, state="held", since=scan.started)
        return {"status": "held"}
    except (NotIdle, Incomplete, OSError, ValueError) as kept:
        reason = kept.reason() if isinstance(kept, NotIdle) else "unknown"
        if state and not put_back(home, uid, device, state):
            return {"status": "declined", "reason": reason}  # tidy() tries again
        if state:
            with contextlib.suppress(NotIdle, Incomplete, OSError):
                # It rests for the idle time now, instead of being moved away and back every hour.
                journal(home, uid, device, state, "restored")
            with contextlib.suppress(NotIdle, Incomplete, OSError):
                unpin(home, repo, state["id"])
                forget(home, uid, device, state["id"])
        if archive:
            with as_owner(), contextlib.suppress(OSError):
                archive.unlink()  # the worktree itself is still there
        return {"status": "skipped", "reason": reason}


def recheck(scan, tree, state, since):
    """Every check again on the renamed worktree, against GitHub and /proc as they are now.

    What decides, both when it is moved and when it is deleted. Returns the
    inventory of its entries.
    """
    home, uid, device, held = scan.home, scan.uid, scan.device, Path(state["held"])
    records = {r["worktree"]: r for r in worktrees(home, tree.repo)}
    record = records.get(str(held), {})
    now = identity(tree.repo, held, tree.head, uid, device)
    if (not now or now[0] != tree.admin or inode(held)[1] != state["inode"] or record.get("HEAD") != tree.head
            or record.get("branch", "").removeprefix("refs/heads/") != tree.branch
            or "prunable" in record or os.path.lexists(tree.path)):
        raise NotIdle("identity")
    scan.same_clock()
    scan.look([tree.path, held])
    scan.unused(tree, held)
    scan.remotes.clear()
    scan.published(tree, held, final=True)
    claimed = scan.claimed([tree.path, held], since)
    if claimed:
        raise NotIdle(min(claimed.values()))
    clean(home, held, tree.head, tree.admin, held=True)
    names = []
    with as_owner():
        after, _ = seal(held, uid, device, clock() + ARCHIVE_SECONDS, names=names)
    if after != state["seal"]:
        raise NotIdle("touched")
    if admin_state(tree.admin, uid, device)[1] != state["admin_digest"]:
        raise NotIdle("operation")
    # A process that started another and left while the first look was under way shows up in a second.
    scan.look([tree.path, held], links=False)
    scan.unused(tree, held)
    return names


def states(folder, uid, device):
    """(state files as dicts, how many things are in the folder that this job did not put there)."""
    if not owned(folder, uid, device):
        return [], 0
    entries = [e for e in sorted(os.listdir(folder)) if not e.startswith(".")]
    known, strange = [], 0
    for entry in entries:
        stem = entry.removesuffix(".json").removesuffix(".names")
        if stem + ".json" not in entries:
            strange += 1
        if not entry.endswith(".json"):
            continue
        try:
            state = json.loads(bounded_file(folder / entry, 65536, uid, device)[1])
            if state["id"] != stem or Path(state["held"]) != folder / stem:
                raise ValueError
            known.append(state)
        except (OSError, ValueError, KeyError, TypeError):
            strange += 1
    return known, strange


def tidy(home, uid, *, inspect_all=False):
    """Delete what has been held long enough, put back what may not go, finish or undo an interrupted run."""
    device = home.stat().st_dev
    if not owned(home, uid, device):
        raise OSError("unsafe home")
    done = dict.fromkeys(("deleted", "restored", "finished", "held", "stranded"), 0)
    known, done["stranded"] = states(home / ARCHIVE_DIR / HOLDING, uid, device)
    end = clock() + RANK_SECONDS
    scan = None
    for state in known:
        try:
            due = state["state"] == "held" and wall() - state["since"] >= HOLD_SECONDS
            if clock() >= end:
                outcome = "held"
            elif state["state"] == "held" and not due and os.path.lexists(state["held"]):
                outcome = "held"
            elif due and os.path.lexists(state["held"]):
                scan = scan or Scan(home, uid, inspect_all=inspect_all)
                outcome = "held" if not scan.clock_ok else finish(scan, state)
            elif not any(map(os.path.lexists, (state["held"], state["worktree"], state["admin"]))):
                outcome = "finished"  # somebody has removed it, and Git's record of it, since
            elif state["state"] == "deleting":
                outcome = resume(home, uid, device, state, inspect_all)
            else:
                outcome = "restored" if put_back(home, uid, device, state) else "stranded"
            if outcome in ("restored", "finished"):
                journal(home, uid, device, state, "restored" if outcome == "restored" else "removed")
                forget(home, uid, device, state["id"])
        except (NotIdle, Incomplete, OSError, ValueError, KeyError, TypeError):
            outcome = "stranded"
        done[outcome] += 1
    with contextlib.suppress(NotIdle, Incomplete, OSError):
        settle_restores(home, uid, device)
    known, strange = states(home / ARCHIVE_DIR / BUILDS, uid, device)
    done["stranded"] += strange
    for state in known:
        try:
            done["stranded"] += not tidy_build(home, uid, device, state, inspect_all)
        except (Incomplete, OSError, KeyError, TypeError):
            done["stranded"] += 1
    if clock_agrees(home):
        # By name, so that an unreadable state file keeps its archive too.
        holding = home / ARCHIVE_DIR / HOLDING
        needed = {re.sub(r"\.(?:json|names)$", "", e) + ".tar.gz" for e in (os.listdir(holding) if holding.is_dir() else ())}
        done["deleted"] = expire_archives(home, uid, device, needed)
    return done


def watch(home, uid, *, inspect_all=False):
    """Note since when no process has been seen in each worktree; every run does this first.

    A reboot ends every process at once, however unfinished the work, so /proc alone proves nothing.
    """
    device = home.stat().st_dev
    _, quiet = watch_note(home, uid, device)
    forget_watch(home)  # a look that fails may have missed somebody
    paths = [Path(record["worktree"]) for repo in roots(home, uid, device) for record in worktrees(home, repo)]
    in_use = protected_paths(home, uid, inspect_all, paths, alone=False)
    clock_agrees(home)  # raises if they disagree; GitHub out of reach says nothing about who is here
    now = wall()
    note_watch(home, uid, device, now, {str(p): quiet.get(str(p), now) for p in paths if not protected(p, in_use)})


def note_watch(home, uid, device, at, quiet):
    write_file(home, uid, device, WATCH, json.dumps({"at": at, "quiet": quiet}).encode(), 0o600)


def forget_watch(home):
    with as_owner(), contextlib.suppress(FileNotFoundError):
        (home / ARCHIVE_DIR / WATCH).unlink()


def watch_note(home, uid, device):
    """(when the last look was, {worktree: since when none has seen a process in it})."""
    try:
        record = json.loads(bounded_file(home / ARCHIVE_DIR / WATCH, LOG_LIMIT, uid, device)[1])
        if 0 <= wall() - record["at"] <= WATCH_GAP:
            return record["at"], {path: float(since) for path, since in record["quiet"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return 0, {}


def quiet_since(home, uid, device, path):
    """When the unbroken watch over this worktree began, or None."""
    return watch_note(home, uid, device)[1].get(str(path))


def settle_restores(home, uid, device):
    """Unlock a worktree that `restore` had already moved into place when it was killed."""
    places = {Path(row["held"]).name: Path(row["worktree"]) for row in journal_rows(home, uid, device) if "held" in row}
    for repo in roots(home, uid, device):
        for record in worktrees(home, repo):
            reason = record.get("locked", "")
            place = places.get(reason.removeprefix(RESTORING))
            if not reason.startswith(RESTORING) or place is None or not (place / ".git").is_file():
                continue  # not moved yet: running `restore` again builds it anew
            admin = Path(bounded_file(place / ".git", 8192, uid, device)[1].removeprefix("gitdir: "))
            if (bounded_file(admin / "locked", 8192, uid, device)[1] == reason
                    and git(home, repo, "worktree", "repair", "--", str(place)) is not None):
                git(home, repo, "worktree", "unlock", "--", str(place))


def finish(scan, state):
    """Delete a worktree held for its time, if every check still holds; otherwise put it back."""
    home, uid, device = scan.home, scan.uid, scan.device
    tree = Tree(Path(state["repository"]), Path(state["worktree"]), state["commit"], state["branch"], Path(state["admin"]))
    held = Path(state["held"])
    try:
        verify_archive(home, uid, device, state)
        since = quiet_since(home, uid, device, held)
        if since is None or since > state["since"]:
            raise NotIdle("busy")  # somebody was in it while it was held, or nobody looked
        recheck(scan, tree, state, state["since"])
        # On record before it is true, so that `restore` can always find it.
        journal(home, uid, device, state, "deleting")
        write_state(home, uid, device, state, state="deleting")
    except (NotIdle, Incomplete, OSError, ValueError) as kept:
        # A check that could not be made says nothing about the worktree: it stays held, and is tried again.
        if not isinstance(kept, NotIdle) or kept.reason() in ("remote", "unknown"):
            return "held"
        return "restored" if put_back(home, uid, device, state) else "stranded"
    git(home, tree.repo, "worktree", "unlock", "--", str(held))
    try:
        # The last thing before it goes: nothing in it, or in Git's record of it, has changed since it was sealed,
        # before a last look at the processes and after it.
        for last in (False, True):
            with as_owner():
                now, _ = seal(held, uid, device, clock() + ARCHIVE_SECONDS)
            if now != state["seal"] or admin_state(tree.admin, uid, device)[1] != state["admin_digest"]:
                raise NotIdle("touched")
            if not last:
                scan.look([tree.path, held], links=False)
                scan.unused(tree, held)
        # Not forced: Git makes its own check that nothing is modified or untracked.
        git(home, tree.repo, "worktree", "remove", "--", str(held), timeout=REMOVE_SECONDS)
    except (NotIdle, OSError):
        return "restored" if put_back(home, uid, device, state) else "stranded"
    except Incomplete:
        return "held"  # cut short; the next run goes on
    return resume(home, uid, device, state, scan.inspect_all)


def verify_archive(home, uid, device, state):
    """The archive is there, unchanged, and the clone still has every object it was pinned for."""
    with as_owner():
        try:
            fd = os.open(state["archive"], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            raise NotIdle("archive") from None
        with os.fdopen(fd, "rb") as stream:
            whole = file_sha256(stream)
    pinned = pins(home, state["repository"], state["id"])
    if whole != state["archive_sha256"] or state["commit"] not in pinned or present(home, state["repository"], pinned) != pinned:
        raise NotIdle("archive")


def resume(home, uid, device, state, inspect_all):
    """After a deletion was decided: done, refused by Git (then it goes back), or cut short (then it goes on)."""
    held, path, admin = Path(state["held"]), Path(state["worktree"]), Path(state["admin"])
    ours_to_drop = os.path.lexists(held)
    if ours_to_drop:
        if not owned(held, uid, device) or inode(held)[1] != state["inode"]:
            return "stranded"
        names = []
        with as_owner():
            now, _ = seal(held, uid, device, clock() + ARCHIVE_SECONDS, names=names)
            inventory = (home / ARCHIVE_DIR / HOLDING / (state["id"] + ".names")).read_bytes()
        had = {inventory[i:i + 8] for i in range(0, len(inventory), 8)}
        if now == state["seal"] and os.path.lexists(held / ".git"):
            return "restored" if put_back(home, uid, device, state) else "stranded"
        # Partly deleted. Go on only if what is left is what was there, Git's record of it too, and nobody is
        # in it. (Git deletes the folder first and its record last.)
        if (not set(names) <= had or admin_state(admin, uid, device)[1] != state["admin_digest"]
                or protected(held, protected_paths(home, uid, inspect_all, [held]))):
            return "stranded"
        verify_archive(home, uid, device, state)
        if not delete_tree(home, held):
            return "held"
    if admin.exists():
        # Only Git's record of the folder just deleted: one moved back by hand is live again.
        with contextlib.suppress(FileNotFoundError):
            _, link = bounded_file(path / ".git", 8192, uid, device)
            if link == f"gitdir: {admin}":
                return "restored" if put_back(home, uid, device, state) else "stranded"
        if admin.parent != Path(state["repository"]) / ".git/worktrees" or not owned(admin, uid, device):
            return "stranded"
        # Whatever else that record has come to name is kept as well.
        known = present(home, state["repository"], named_objects(admin_state(admin, uid, device)[0]))
        extra = known - pins(home, state["repository"], state["id"])
        if extra:
            pin(home, state["repository"], state["id"], extra)
        if (admin / "gitdir").exists():
            if (admin / bounded_file(admin / "gitdir", 8192, uid, device)[1]).parent != held:
                return "stranded"
            if not ours_to_drop:
                # The folder was already gone: deleted by the last run, or moved by somebody, and then this is
                # its record: it lets go of the branch, and stays, locked against a prune.
                git(home, state["repository"], f"--git-dir={admin}", "update-ref", "--no-deref", "HEAD", state["commit"])
                git(home, state["repository"], "worktree", "lock", "--", str(held))
                return "finished"
            git(home, state["repository"], "worktree", "remove", "--force", "--force", "--", str(held))
        else:
            delete_tree(home, admin)  # Git was cut short in deleting this record itself
        if admin.exists():
            return "stranded"
    return "finished"


def delete_tree(home, path):
    try:
        return run(home, ["/usr/bin/rm", "-rf", "--one-file-system", "--", os.fspath(path)],
                   timeout=REMOVE_SECONDS) is not None
    except Incomplete:
        return False


def explain(home, uid, *, inspect_all=False):
    """Print every worktree with its fate, then the folders no cleaner touches. For the account's own eyes."""
    unreadable = None if inspect_all else []
    scan = Scan(home, uid, inspect_all=inspect_all, unreadable=unreadable)
    totals = collections.Counter(reason for _, reason in scan.kept)
    for path, reason in scan.kept:
        print(f"keep\t{path}\t{REASONS[reason]}")
    going = freed = 0
    for tree, reason, size in scan.finished():
        if reason == "watched":
            totals[reason] += 1
            print(f"wait\t{tree.path}\t{size / 1024**2:.0f} MiB\t{tree.head}\t{REASONS[reason]}")
        elif reason:
            totals[reason] += 1
            print(f"keep\t{tree.path}\t{REASONS[reason]}")
        else:
            going += 1
            freed += size
            ref = scan.remote(tree.repo).name(tree.head) or "inside a branch or pull request on GitHub"
            print(f"retire\t{tree.path}\t{size / 1024**2:.0f} MiB\t{tree.head}\t{ref}")
    for state in states(home / ARCHIVE_DIR / HOLDING, uid, scan.device)[0]:
        print(f"held\t{state['worktree']}\tretired; `restore` puts it back as it was")
    for folder in sorted({p.parent for p in scan.places} - {home, home / "src", home / "projects", home / ".cache"}):
        if not known_place(home, home, folder / "x"):
            continue
        for path in sorted(folder.iterdir()):
            if path.is_dir() and not path.is_symlink() and not any(overlaps(path, p) for p in scan.places):
                print(f"list\t{path}\tnot a worktree; never removed")
    print(f"\n{going} worktrees would go ({freed / 1024**3:.1f} GiB); {sum(totals.values())} stay:")
    for reason, count in totals.most_common():
        print(f"{count:6}  {REASONS[reason]}")
    if unreadable:
        print(f"Not root: {len(unreadable)} processes could not be inspected, so a real run may keep more.")


RESTORE = r'''#!/usr/bin/python3 -I
"""restore WORKTREE-PATH | ARCHIVE: put back a worktree the cleaner retired, as it was.

With no argument, list what can be restored. The archive stays until it expires.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time

here = Path(__file__).resolve().parent
(here.parents[2] / ".cache").mkdir(exist_ok=True)
lock = open(here.parents[2] / ".cache/worktree-cleanup.lock", "a")
gone = {}
for line in (here / "removals.jsonl").read_text(errors="replace").splitlines():
    try:
        row = json.loads(line)
        gone.pop(row["archive"], None)
        if row["outcome"] != "restored":
            gone[row["archive"]] = row
    except (ValueError, KeyError, TypeError):
        pass  # a line a crash cut short
if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
    for row in gone.values():
        kept = "whole" if os.path.lexists(row["held"]) else "archived"
        if kept == "whole" or os.path.exists(row["archive"]):
            print(row["time"], row["commit"][:12], kept, row["worktree"], row["archive"], sep="  ")
    sys.exit(0)
wanted = os.path.abspath(os.path.expanduser(sys.argv[1]))
row = next((r for r in reversed(gone.values()) if wanted in (r["worktree"], r["archive"])), None)
if not row and wanted.endswith(".tar.gz") and os.path.exists(wanted):
    with tarfile.open(wanted) as tar:
        about = json.load(tar.extractfile("MANIFEST.json"))
    row = {"worktree": about["worktree"], "repository": about["repository"], "commit": about["head"],
           "branch": about["branch"], "archive": wanted, "archive_sha256": None,
           "held": str(here / ".removing" / Path(wanted).name.removesuffix(".tar.gz"))}
if not row:
    sys.exit("restore: nothing retired by that name")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("restore: the cleaner is running; try again in a few minutes")
path, commit, branch, held = row["worktree"], row["commit"], row["branch"], Path(row["held"])
note = held.with_name(held.name + ".json")
if os.path.lexists(path):
    sys.exit(f"restore: {path} exists; move it aside first")
listed = subprocess.run(["git", "-C", row["repository"], "worktree", "list", "--porcelain", "-z"], capture_output=True,
                        text=True, errors="surrogateescape", check=True).stdout
if f"worktree {path}" in listed.split("\0"):
    sys.exit(f"restore: Git still has another worktree at {path}; if you moved it, run `git worktree repair` where it is")


def git(*args, **options):
    return subprocess.run(["git", "-C", row["repository"], *args], **options)


def quiet(*args):
    return git(*args, capture_output=True, text=True)


def drop_state():
    for file in (held.with_name(held.name + ".names"), note):
        file.unlink(missing_ok=True)


def set_aside(folder):
    """What an interrupted run left goes aside, not away: somebody may have worked there.

    It stays a worktree, with its index and reflog, and only lets go of the branch. If somebody has moved it,
    Git's record of it stays locked: a prune would take what is only staged there.
    """
    for link in Path(row["repository"], ".git/worktrees").glob("*/gitdir"):
        if Path(os.fsdecode(link.read_bytes()).rstrip("\n")).parent != folder:
            continue
        record = link.parent
        head = quiet(f"--git-dir={record}", "rev-parse", "-q", "--verify", "HEAD^{commit}").stdout.strip()
        if head:
            git(f"--git-dir={record}", "update-ref", "--no-deref", "HEAD", head, check=True)
        if folder.is_dir() and not (folder / ".git").exists():
            (folder / ".git").write_text(f"gitdir: {record}\n")
        if not (record / "locked").exists():  # its deletion began with an unlock
            git("worktree", "lock", "--", str(folder), check=True)
    left = here / ".left"
    asides = left.glob(folder.name + "-*")  # if it is gone: a restore killed after this rename left it there
    if os.path.lexists(folder):
        asides = [left / f"{folder.name}-{time.time_ns()}"]
        left.mkdir(mode=0o700, exist_ok=True)
        os.rename(folder, asides[0])
    for aside in asides:
        done = quiet("worktree", "repair", "--", str(aside))
        if done.returncode or not done.stdout + done.stderr:
            continue  # Git knew where it is
        quiet("worktree", "unlock", "--", str(aside))
        print(f"restore: what an interrupted run left is in {aside}; `git worktree remove` it when you have looked")


def finish(message):
    entry = {**row, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "at": time.time(), "outcome": "restored"}
    with open(here / "removals.jsonl", "a") as log:
        log.write("\n" + json.dumps(entry) + "\n")
        log.flush()
        os.fsync(log.fileno())
    drop_state()
    print(message)
    sys.exit(0)


state = json.loads(note.read_text())["state"] if note.exists() else None
if os.path.lexists(held) and state in ("moving", "held"):
    os.rename(held, path)
    git("worktree", "repair", "--", path, check=True)
    quiet("worktree", "unlock", "--", path)
    subprocess.run(["git", "-C", path, "status", "--short"], check=True)
    finish(f"restored {path}, whole")
with open(row["archive"], "rb") as stream:
    digest = hashlib.sha256()
    while block := stream.read(1 << 20):
        digest.update(block)
if row["archive_sha256"] not in (None, digest.hexdigest()):
    sys.exit("restore: the archive has changed since it was written; nothing was touched")
if quiet("cat-file", "-e", commit + "^{commit}").returncode:
    git("fetch", "--no-tags", "origin", commit, check=True)
# Its deletion was cut short, or somebody has removed the folder.
set_aside(held)
drop_state()
# Built out of sight and moved into place whole, so that a restore cut short is never taken for a finished one.
building = here / ".restoring" / f"{held.name}-{time.time_ns()}"
building.parent.mkdir(mode=0o700, exist_ok=True)
for old in building.parent.glob(held.name + "-*"):
    set_aside(old)
tip = quiet("rev-parse", "-q", "--verify", "refs/heads/" + branch).stdout.strip() if branch else None
if branch and not tip:
    added = git("worktree", "add", "-b", branch, "--", str(building), commit).returncode == 0
else:
    added = bool(branch) and tip == commit and git("worktree", "add", "--", str(building), branch).returncode == 0
if not added:
    if branch:
        print(f"restore: branch {branch} has moved or is checked out elsewhere; HEAD is detached at the old commit")
    git("worktree", "add", "--detach", "--", str(building), commit, check=True)
git("worktree", "lock", "--reason", "being restored: " + held.name, "--", str(building), check=True)
subprocess.run(["tar", "-xzpf", row["archive"], "-C", building, "--strip-components=1", "worktree"], check=True)
admin = Path(subprocess.run(["git", "-C", building, "rev-parse", "--absolute-git-dir"], capture_output=True, text=True,
                            check=True).stdout.rstrip("\n"))
with tarfile.open(row["archive"]) as tar:
    for member in tar:
        name = member.name.removeprefix("git/")
        if name == member.name or name in ("HEAD", "commondir"):
            continue
        data = tar.extractfile(member).read()
        if name == "logs/HEAD":
            data += (admin / name).read_bytes()
        (admin / name).parent.mkdir(parents=True, exist_ok=True)
        (admin / name).write_bytes(data)
Path(path).parent.mkdir(parents=True, exist_ok=True)
git("worktree", "move", "-f", "-f", "--", str(building), path, check=True)
git("worktree", "unlock", "--", path, check=True)
finish(f"restored {path} at {commit[:12]}; build output (node_modules, .next, target) needs a fresh build")
'''


def git_idle(home, path, admin, uid, device, cutoff):
    """When the worktree was last used by Git, if that predates the cutoff.

    The newer of HEAD's commit time and the newest HEAD reflog entry (a
    commit, checkout, reset or rebase), in nanoseconds. Not file times of
    HEAD or index: any `git status` rewrites the index, so they record reads.
    None for anything else: a missing or unusual file, a lock, an operation in
    progress, a lock on the worktree or an interactive marker of any age.
    """
    try:
        if (any(os.path.lexists(admin / name) for name in ("claude-interactive", "locked", *OPERATIONS))
                or any(admin.glob("*.lock"))):
            return None
        for name in ("HEAD", "logs/HEAD"):
            info = (admin / name).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_dev != device:
                return None
        lines = os.fsencode(bounded_file(admin / "logs/HEAD", LOG_LIMIT, uid, device)[1]).splitlines()
    except OSError:
        return None
    used = [REFLOG_TIME.search(line) for line in lines]
    commit = git(home, path, "show", "-s", "--format=%ct", "HEAD")
    if not used or not all(used) or commit is None or not commit.strip().isdigit():
        return None
    # Git rewrites `gitdir` when a worktree is moved, or repaired after a move.
    newest = max((admin / "gitdir").lstat().st_mtime_ns, *(int(t) * 10**9 for t in (commit, *(e[1] for e in used))))
    return newest if newest < cutoff else None


def build_ignored(home, path, relative):
    """Git ignores this directory in the worktree and tracks nothing inside it."""
    # check-ignore takes paths, not pathspecs (it refuses literal magic); a
    # pattern-like parent name at worst reads as not ignored, which keeps it.
    # check-ignore skips tracked paths, not tracked files below an ignored
    # directory, so ls-files (literal) must also find nothing there.
    name = os.fspath(relative)
    return (git(home, path, "check-ignore", "-q", "--", name) == b""
            and git(home, path, "--literal-pathspecs", "ls-files", "-z", "--", name) == b"")


def survey(home, path, uid, device, cutoff, end, verified=(), ask=None):
    """List a worktree's removable build directories, proving every other file idle.

    Returns [(relative path, (st_dev, st_ino))]. Raises NotIdle when a file
    outside those directories was modified since the cutoff, a directory below
    the root holds a .git entry (a nested clone answers ignore questions for
    itself, not the outer worktree), the tree crosses a filesystem or cannot be
    read, and Incomplete when the time budget runs out. Reads metadata only
    and follows no symlink. A recheck passes the first survey's result as
    verified: those directories, at the same inode, are not asked about again,
    except ask, the one about to be removed.
    """
    found = []
    entries = 0

    def fail(error):
        raise NotIdle from error

    for top, directories, files, fd in os.fwalk(os.fspath(path), follow_symlinks=False, onerror=fail):
        depth = len(Path(top).relative_to(path).parts)
        descend = []
        for name, listed_dir in itertools.chain(((d, True) for d in directories), ((f, False) for f in files)):
            entries += 1
            if entries > WALK_LIMIT:
                raise NotIdle
            if clock() >= end:
                raise Incomplete("build survey timed out")
            if name == ".git" and depth:
                raise NotIdle
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError as error:
                raise NotIdle from error
            if info.st_dev != device:
                raise NotIdle
            if stat.S_ISDIR(info.st_mode):
                if not listed_dir:
                    raise NotIdle  # replaced while listing
                relative = Path(top, name).relative_to(path)
                key = (relative, (info.st_dev, info.st_ino))
                if (name in BUILD_NAMES and depth < BUILD_DEPTH and info.st_uid == uid and build_extras(name, fd) == []
                        and (key in verified and relative != ask or build_ignored(home, path, relative))):
                    found.append(key)
                else:
                    descend.append(name)
            # Any other entry, a symlink included, is a file that must be idle.
            # Not ctime: removing or adding any hard link to a file changes it.
            elif info.st_mtime_ns >= cutoff:
                raise NotIdle
        directories[:] = descend
    return found


def reraise(error):
    raise error


def measure(directory, device, end, cutoff):
    """Bytes removing a directory frees: entries with no other hard link.

    None if unsure, including a .git entry anywhere inside (a repository) or a write since the cutoff.
    """
    try:
        info = directory.lstat()
        total = info.st_blocks * 512
        for _, directories, files, fd in os.fwalk(os.fspath(directory), follow_symlinks=False, onerror=reraise):
            if "HEAD" in files and "objects" in directories and "refs" in directories:
                return None  # a bare repository
            for name in itertools.chain(directories, files):
                if clock() >= end:
                    raise Incomplete("build measurement timed out")
                if name == ".git":
                    return None
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (entry.st_dev != device or entry.st_mtime_ns >= cutoff
                        or stat.S_ISDIR(entry.st_mode) and entry.st_mode & 0o700 != 0o700):
                    return None
                # A pnpm store file is hard-linked into node_modules; removing the link frees nothing.
                if stat.S_ISDIR(entry.st_mode) or entry.st_nlink == 1:
                    total += entry.st_blocks * 512
    except OSError:
        return None
    return total


def inode(path):
    info = path.lstat()
    return info.st_dev, info.st_ino


def remove_build(scan, tree, directory, expected, cutoff):
    """Rename a build directory away whole, look at it and for its users once more, then delete it.

    The rename means a build never finds half a node_modules. A run that dies
    before the decision is undone by tidy(), one after it is finished.
    """
    home, uid, device = scan.home, scan.uid, scan.device
    name = hashlib.sha256(os.fsencode(directory)).hexdigest()[:16] + f"-{time.time_ns()}"
    held = home / ARCHIVE_DIR / BUILDS / name
    state = {"id": name, "state": "moving", "held": str(held), "place": str(directory), "inode": expected[1]}

    def save():
        write_file(home, uid, device, name + ".json", json.dumps(state).encode(), 0o600, BUILDS)

    save()
    try:
        with as_owner():
            os.rename(directory, held)
    except OSError:
        forget(home, uid, device, name, BUILDS)
        return False
    try:
        scan.look([tree.path, held])
        scan.unused(tree, held)
        if inode(held) != expected or measure(held, device, clock() + DELETE_SECONDS, cutoff) is None:
            raise NotIdle("touched")
    except (NotIdle, Incomplete, OSError):
        tidy_build(home, uid, device, state, scan.inspect_all)
        return False
    state["state"] = "deleting"
    save()
    return tidy_build(home, uid, device, state, scan.inspect_all)


def tidy_build(home, uid, device, state, inspect_all):
    """Put an undecided build directory back; delete a decided one. False while it is still there."""
    held, place = Path(state["held"]), Path(state["place"])
    if os.path.lexists(held):
        if state["state"] == "deleting":
            if protected(held, protected_paths(home, uid, inspect_all, [held])) or not delete_tree(home, held):
                return False
        else:
            with as_owner():
                if os.path.lexists(place) or not place.parent.is_dir():
                    return False
                os.rename(held, place)
    forget(home, uid, device, state["id"], BUILDS)
    return True


def builds(home, uid, apply, after=None, *, inspect_all=False):
    """One time-boxed pass over idle linked worktrees nobody claims, oldest first.

    Ranks worktrees by Git use (git_idle), then reports (or, with apply,
    removes) their ignored node_modules, .next and target directories.
    Returns counts and a cursor only, never a path.
    """
    result = {"status": "healthy", "worktrees": 0, "dirs": 0, "bytes": 0, "failed": 0, "next": None}
    if not pressure(home):
        return result
    scan = Scan(home, uid, inspect_all=inspect_all)
    result["status"] = "done"
    if not scan.clock_ok:
        return result
    device = scan.device
    cutoff = int(scan.cutoff * 1e9)
    candidates = []
    for tree in scan.trees:
        try:
            if any(p != tree.path and under(p, tree.path) for p in scan.places):
                continue
            scan.unused(tree)
        except NotIdle:
            continue
        if not scan.watched(tree):
            continue
        age = git_idle(home, tree.path, tree.admin, uid, device, cutoff)
        if age is not None:
            key = (age, hashlib.sha256(os.fsencode(tree.path)).hexdigest())
            if after is None or key > after:
                candidates.append((key, tree))
    candidates.sort(key=lambda row: row[0])
    claimed = scan.claimed([tree.path for _, tree in candidates], cutoff / 1e9)
    # The budget is for the surveys: the scan above takes as long as it takes.
    end = clock() + BUILD_SECONDS
    for key, tree in candidates:
        path, admin = tree.path, tree.admin
        # Always take one candidate, so every pass advances the cursor.
        if result["next"] is not None and clock() >= end:
            result["status"] = "more"
            break
        if apply and not pressure(home):
            result["status"] = "healthy"
            break
        result["next"] = "%d:%s" % key
        if path.name in claimed:
            continue
        try:
            found = survey(home, path, uid, device, cutoff, end)
        except (NotIdle, Incomplete):
            continue
        counted = freed = 0
        stop = False
        for relative, expected in found:
            directory = path / relative
            if clock() >= end + DELETE_SECONDS:
                stop = True
                break
            try:
                size = measure(directory, device, end + DELETE_SECONDS, cutoff)
                if size is None:
                    continue
                # Survey again just before: the same real, ignored, untracked directory by inode; every
                # other file still idle; no nested clone; the worktree's Git use unchanged; nobody in it.
                try:
                    current = survey(home, path, uid, device, cutoff, end + DELETE_SECONDS, found, relative)
                    if ((relative, expected) not in current or not owned(directory, uid, device)
                            or git_idle(home, path, admin, uid, device, cutoff) != key[0]):
                        break
                    scan.look([path])
                    scan.unused(tree)
                    scan.same_clock()
                except (NotIdle, OSError):
                    break
                if apply and not remove_build(scan, tree, directory, expected, cutoff):
                    result["failed"] += 1
                    continue
            except Incomplete:
                result["failed"] += int(apply)
                stop = True
                break
            counted += 1
            freed += size
        if counted:
            result["worktrees"] += 1
            result["dirs"] += counted
            result["bytes"] += freed
        if stop:
            result["status"] = "more"
            break
    return result


def main():
    global COMMAND_OWNER
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", metavar="ACCOUNT", help="inspect every process, run Git as this account")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="list worktrees that may go, without removing anything")
    mode.add_argument("--explain", action="store_true",
                      help="print every worktree and why it would go or stay, without removing anything")
    mode.add_argument("--remove", metavar="TOKEN", help="check one listed worktree again and move it out of reach")
    mode.add_argument("--builds", action="store_true",
                      help="count idle worktrees' ignored build output without removing anything")
    mode.add_argument("--clean-builds", action="store_true",
                      help="remove idle worktrees' ignored build output while the disk is pressured")
    parser.add_argument("--after", metavar="CURSOR", help="continue a build pass after this cursor")
    mode.add_argument("--watch", action="store_true", help="note in which worktrees no process is")
    mode.add_argument("--unwatch", action="store_true", help="start that watch again")
    mode.add_argument("--tidy", action="store_true",
                      help="delete what has been held for its time; put back or finish what a run left;"
                           " delete archives older than 90 days")
    args = parser.parse_args()
    if not any((args.list, args.explain, args.remove, args.builds, args.clean_builds, args.tidy, args.watch, args.unwatch)):
        parser.error("choose a mode; --explain removes nothing")
    if args.remove and not TOKEN.fullmatch(args.remove):
        parser.error("invalid worktree token")
    after = None
    if args.after is not None:
        match = CURSOR.fullmatch(args.after)
        if not match or not (args.builds or args.clean_builds):
            parser.error("--after takes a cursor from a build pass")
        after = (int(match[1]), match[2])
    root = os.geteuid() == 0
    if root != bool(args.owner) or (root and not ACCOUNT.fullmatch(args.owner)):
        parser.error("a valid --owner is required as root and permitted only as root")
    try:
        entry = pwd.getpwnam(args.owner) if root else pwd.getpwuid(os.geteuid())
        uid, home = entry.pw_uid, Path(entry.pw_dir)
        if home == Path("/home") or not under(home, Path("/home")):
            raise OSError("home must be under /home")
        if root:
            if (uid <= 0 or entry.pw_gid <= 0 or entry.pw_name != args.owner
                    or entry.pw_dir != "/home/" + args.owner):
                raise OSError("invalid owner")
            COMMAND_OWNER = (uid, entry.pw_gid)
        if args.explain:
            explain(home, uid, inspect_all=root)
            return 0
        if args.list:
            result = listing(home, uid, inspect_all=root)
        elif args.watch or args.unwatch:
            result = {}
            forget_watch(home) if args.unwatch else watch(home, uid, inspect_all=root)
        elif args.builds:
            result = builds(home, uid, False, after, inspect_all=root)
        else:
            with cleanup_lock(home):
                if args.tidy:
                    result = tidy(home, uid, inspect_all=root)
                elif args.clean_builds:
                    result = builds(home, uid, True, after, inspect_all=root)
                else:
                    result = retire(home, uid, args.remove, inspect_all=root)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, Incomplete, NotIdle) as error:
        if not args.remove:
            # The host discards container stderr. Keep diagnostics in this account's journal;
            # OS errors may contain paths, so record only errno and our own source locations.
            reason = (str(error) if type(error) is Incomplete else "") or type(error).__name__
            if isinstance(error, OSError) and error.errno is not None:
                reason += f" errno={error.errno}"
            stages = " > ".join(f"{frame.f_code.co_name}:{line}" for frame, line in
                                traceback.walk_tb(error.__traceback__) if frame.f_globals is globals())
            syslog.openlog("nextjs-worktree-prune-worker")
            syslog.syslog(syslog.LOG_WARNING, f"Account listing failed: {reason} ({stages})")
            print("worktree-prune: unable to rank account completely", file=sys.stderr)
            return 1
        result = {"status": "skipped", "reason": "unknown"}
    finally:
        COMMAND_OWNER = None
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
