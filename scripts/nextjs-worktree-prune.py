#!/usr/bin/env python3
"""Retire finished linked worktrees of one account, reversibly.

A worktree goes only when every check in Scan holds, first when it is listed
and again at the moment of removal: its commits are on GitHub now (asked, not
read from local refs), nothing in it is uncommitted, stashed or half done, no
open pull request, process, session or marker uses it, and nothing in it was
touched for the idle time. Its ignored files (all but provable build output)
and any commits only its reflog knows go into an archive that is read back
first. It is then renamed out of reach, checked once more, and only then
deleted. Anything unknown keeps it. `restore` beside the archives undoes it.

--explain lists every worktree with the reason it would stay or go, and removes
nothing. The build pass (--builds, --clean-builds) deletes only ignored
node_modules, .next and target directories of idle worktrees.
"""
import argparse
import collections
import contextlib
import dataclasses
import datetime
import email.utils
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
RANK_SECONDS = 240
# The ranking budget's clock; Git and gh timeouts use time.monotonic directly.
clock = time.monotonic
COMMAND_OWNER = None
OPERATIONS = ("rebase-merge", "rebase-apply", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
              "BISECT_START", "BISECT_LOG")
# The build-output pass (--builds, --clean-builds). Only these directory names,
# at most this many levels below a linked worktree's root, are ever removed.
# Each must also hold something only its tool writes; a folder somebody named "target" is not build output.
BUILD_SIGNS = {
    "node_modules": {".modules.yaml", ".package-lock.json", ".yarn-integrity", ".yarn-state.yml", ".pnpm", ".bin"},
    ".next": {"BUILD_ID", "build-manifest.json", "cache", "server", "dev", "trace"},
    "target": {"CACHEDIR.TAG", ".rustc_info.json"},
}
BUILD_NAMES = frozenset(BUILD_SIGNS)
BUILD_DEPTH = 3
IDLE_SECONDS = 7 * 86400
BUILD_SECONDS = 150
DELETE_SECONDS = 60
WALK_LIMIT = 1_000_000
CURSOR = re.compile(r"([0-9]{1,19}):([0-9a-f]{64})")
# The time of a reflog line: "<old> <new> <name> <email> <seconds> <zone>\t<message>".
REFLOG_TIME = re.compile(rb"> ([0-9]{1,12}) [+-][0-9]{4}\t")
# Retirement. A worktree unused for less than this is never retired; a caller may ask for longer.
RETIRE_IDLE_SECONDS = 7 * 86400
ARCHIVE_DIR = Path(".local/share/worktree-archive")
ARCHIVE_LIMIT = 1024**3
ARCHIVE_SPACE = 4 * 1024**3
ARCHIVE_TOTAL = 20 * 1024**3
PACK_LIMIT = 64 * 1024**2
ARCHIVE_KEEP_SECONDS = 90 * 86400
ARCHIVE_NAME = re.compile(r"[A-Za-z0-9._-]{1,200}-[0-9a-f]{8}-[0-9a-f]{12}-[0-9]{8}T[0-9]{6}Z\.tar\.gz")
ARCHIVE_SECONDS = 120
REMOVE_SECONDS = 90
REMOTE_LIMIT = 32 * 1024**2
LOG_LIMIT = 4 * 1024**2
# Below ARCHIVE_DIR: worktrees renamed out of reach, each with a <id>.json state file.
HOLDING = ".removing"
# Any cleaner of this account's worktrees takes this lock (flock) while it removes.
LOCK = Path(".cache/worktree-cleanup.lock")
OTHER_CLEANER = (b"retire-worktrees.sh", b"--apply")
# Where agents and people put linked worktrees: a worktree must be a direct child of one of these.
KNOWN_ROOTS = (".", "src", "projects", "worktrees", "wt", ".cache/*-wt")
REPO_ROOTS = (".claude/worktrees", ".codex/worktrees")
# Agents' records of what they did. JSON lines are read by entry, without tool output (a listing
# prints every name). Any other store has no entries to date or tell apart, so while it is still
# being written, a name anywhere in it keeps the worktree.
SESSION_ROOTS = (".claude/projects", ".codex/sessions", ".gemini/antigravity-cli/conversations",
                 ".local/share/opencode")
CLAIM_FILES = (".config/systemd/user", ".claude/settings.json", ".claude/hooks")
LINK_DIRS = (".local/bin", "bin", ".claude/skills", ".claude/hooks", ".agents/skills", ".config/systemd/user")
PRINTED = "tool-results"  # Claude Code saves long tool output in a folder of this name
CRONTAB = "/usr/bin/crontab"
# Prints the folders a person prompted a session in, or marked, in the last 30 days: the ones boot reopens.
ACTIVE_DIRS = "/usr/local/bin/agent-active-dirs"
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
    "recent": "Git used it since the idle cutoff",
    "touched": "a file in it was written since the idle cutoff",
    "operation": "a merge, rebase, bisect or Git lock is unfinished",
    "stashed": "a stash was made from it",
    "repository": "a repository setting this job does not handle",
    "remote": "GitHub could not be asked about its commits",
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


def run(home, argv, timeout=TIMEOUT, *, limit=None, data=None, ok=(0,), env=None):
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
                block = os.read(p.stdout.fileno(), min(65536, limit - len(out) + 1))
                if not block:
                    break
                if len(block) + len(out) > limit:
                    raise Incomplete("command output exceeded limit")
                out.extend(block)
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
                      "-c", "core.untrackedCache=false", *args], timeout, **options)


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
    """True when every commit reachable from `commits` is reachable from `tips` (objects missing here prove nothing)."""
    for commit in commits:
        # --ignore-missing would also drop an unknown starting commit and prove it reached.
        if git(home, repo, "cat-file", "-e", commit + "^{commit}") is None:
            return False
    lines = "".join([f"{c}\n" for c in commits] + [f"^{t}\n" for t in tips])
    left = git(home, repo, "rev-list", "--max-count=1", "--ignore-missing", "--stdin", data=lines.encode(), timeout=30)
    return left == b""


def reflog_commits(admin, uid, device):
    """Every commit this worktree's HEAD has named."""
    _, text = bounded_file(admin / "logs/HEAD", LOG_LIMIT, uid, device)
    found = {sha for line in text.splitlines() for sha in line.split(" ", 2)[:2]}
    if not all(SHA.fullmatch(sha) for sha in found):
        raise NotIdle("unknown")
    return {sha for sha in found if sha.strip("0")}


def unpublished_pack(home, repo, commits, tips):
    """A pack of what only this worktree's reflog still reaches (amended or dropped commits), or None."""
    lines = "".join([f"{c}\n" for c in sorted(commits)] + [f"^{t}\n" for t in tips])
    objects = git(home, repo, "rev-list", "--objects", "--ignore-missing", "--stdin", data=lines.encode(),
                  timeout=30, limit=REMOTE_LIMIT)
    if objects is None:
        raise NotIdle("archive")
    if not objects:
        return None
    pack = git(home, repo, "pack-objects", "--stdout", "-q", data=objects, timeout=60, limit=PACK_LIMIT)
    # A pack ends in the SHA-1 (or SHA-256) of everything before it.
    if not pack or not any(pack.endswith(h(pack[:-h().digest_size]).digest()) for h in (hashlib.sha1, hashlib.sha256)):
        raise NotIdle("archive")
    return pack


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


def expire_archives(home, uid, device):
    """Delete this cleaner's own archives older than ARCHIVE_KEEP_SECONDS; returns how many.

    Also half-written ones a killed run left (their worktree was never touched), after a day.
    """
    cutoff = wall() - ARCHIVE_KEEP_SECONDS
    deleted = 0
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
                        if (ARCHIVE_NAME.fullmatch(name) and stat.S_ISREG(info.st_mode) and info.st_uid == uid
                                and info.st_dev == device
                                and info.st_mtime < (wall() - 86400 if part else cutoff)):
                            os.unlink(entry.name, dir_fd=sub)
                            deleted += 1
                finally:
                    os.close(sub)
        finally:
            os.close(root)
    return deleted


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


def is_build(name, parent_fd):
    """A directory with a build tool's own name that also holds what that tool leaves there, or nothing."""
    if name not in BUILD_NAMES:
        return False
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    try:
        held = set(os.listdir(fd))
    finally:
        os.close(fd)
    return not held or bool(held & BUILD_SIGNS[name])


def ignored_entries(root_fd, roots, uid, device, end):
    """Yield (relative path, stat, parent fd, name) for every entry the archive keeps.

    A root is_build proves to be build output (Git ignores the whole directory)
    is not kept, but it is still searched, bounded, for a repository inside. Raises NotIdle for a repository anywhere,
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

    for rel in roots:
        pfd = open_below(root_fd, rel.parts[:-1])
        try:
            info = os.stat(rel.name, dir_fd=pfd, follow_symlinks=False)
            check(info)
            build = stat.S_ISDIR(info.st_mode) and is_build(rel.name, pfd)
            if not build:
                yield rel, info, pfd, rel.name
            if not stat.S_ISDIR(info.st_mode):
                continue
            for top, dirs, files, dfd in os.fwalk(rel.name, dir_fd=pfd, follow_symlinks=False, onerror=fail):
                if ".git" in dirs or ".git" in files:
                    raise NotIdle("archive")  # a repository inside is not ours to pack or delete
                here = rel.parent / top
                for name in dirs + files:
                    entry = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    check(entry)
                    if not build:
                        yield here / name, entry, dfd, name
        finally:
            os.close(pfd)


def fingerprint(root_fd, roots, uid, device, end):
    # ctime too: any write changes it, and unlike mtime it cannot be set back.
    return {os.fspath(rel): (stat.S_IFMT(info.st_mode), info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                             info.st_ino)
            for rel, info, _, _ in ignored_entries(root_fd, roots, uid, device, end)}


def archive_ignored(home, uid, device, repo, path, head, ignored, end, about=(), extras=()):
    """Pack the worktree's ignored files into a verified archive; build output is left out.

    Returns (archive path, the fingerprint of the ignored files it holds).
    `about` goes into the manifest and `extras` (name: bytes) beside it. Raises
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
            return _archive(home, uid, device, repo, path, head, roots, root_fd, end, dict(about), dict(extras))
        finally:
            os.close(root_fd)


def archive_bytes(home):
    return sum(f.lstat().st_size for f in (home / ARCHIVE_DIR).glob("*/*.tar.gz"))


def _archive(home, uid, device, repo, path, head, roots, root_fd, end, about, extras):
    before = fingerprint(root_fd, roots, uid, device, end)
    size = sum(entry[1] for entry in before.values() if entry[0] == stat.S_IFREG)
    if size > ARCHIVE_LIMIT or archive_bytes(home) + size > ARCHIVE_TOTAL:
        raise NotIdle("archive")
    usage = os.statvfs(home)
    if usage.f_bavail * usage.f_frsize < ARCHIVE_SPACE:
        raise NotIdle("archive")  # too little room to write an archive safely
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
            # Read it all back through gzip to its end (CRC and length trailer) and
            # compare every member's type, size, link target and content hash.
            check = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            seen = {}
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
        return home / ARCHIVE_DIR / folder / name, before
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
    """Where this account sees a path another mount namespace names (a sandbox's /work, say), if under home."""
    there, here = on_disk(path, mounts), on_disk(home, ours)
    if there and here and there[0] == here[0] and under(there[1], here[1]):
        return home / there[1].relative_to(here[1])
    return None


def protected_paths(home, uid, inspect_all=False, names=(), unreadable=None):
    """(paths in use, reserved paths) from every process, mount and ndev registration.

    A process uses its working directory, root, executable, open files, mapped
    files and any path its command line spells out. `names` are the worktrees to
    look for there. Production inspects every UID and stops at a process it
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
                mounts = None
                with contextlib.suppress(FileNotFoundError):
                    theirs = os.readlink(proc / "ns/mnt")
                    if theirs != namespace:
                        if theirs not in foreign:
                            foreign[theirs] = mounts_of(proc)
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
                    if all(word in argv for word in OTHER_CLEANER):
                        raise Incomplete("another worktree cleaner is running")
                    for spelling, name in spelled:
                        if re.search(re.escape(spelling) + rb"(?![A-Za-z0-9._-])", argv):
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


def bounded_file(path, limit, uid=None, device=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or (uid is not None and info.st_uid != uid)
                or (device is not None and info.st_dev != device) or info.st_size > limit):
            raise OSError("invalid metadata file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise OSError("metadata exceeded limit")
    return info, os.fsdecode(data).rstrip("\n")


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


def clean(home, path, head, directory):
    """The checkout's ignored paths, relative, as Git reports them; raises NotIdle if anything else is there."""
    actual = git(home, path, "rev-parse", "--verify", "HEAD")
    if actual is None or os.fsdecode(actual).strip() != head:
        raise NotIdle("unknown")
    settled(directory)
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


def settled(admin):
    """Nothing half done, locked or marked in the worktree's Git directory."""
    if os.path.lexists(admin / "claude-interactive"):
        raise NotIdle("marker")
    if os.path.lexists(admin / "locked"):
        raise NotIdle("locked")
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
        rb"(?:^|\0)(?:extensions\.partialclone|remote\.[^\n]*\.promisor)\n", settings.lower())
        and not (repo / ".git/info/grafts").exists())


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


def seal(path, uid, device, end, cutoff_ns=None):
    """(digest, bytes) of everything in a worktree but its own .git file.

    The digest changes with any name, type, mode, size, inode, write or metadata
    change. Raises NotIdle for another checkout inside, another disk, another
    owner, an unreadable directory or, with a cutoff, anything written since.
    """
    digest, size, entries = hashlib.sha256(), 0, 0

    def fail(error):
        raise NotIdle("unknown") from error

    for top, dirs, files, fd in os.fwalk(os.fspath(path), follow_symlinks=False, onerror=fail):
        dirs.sort()
        root = top == os.fspath(path)
        here = os.fspath(Path(top).relative_to(path))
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
            # ctime catches a write whose mtime was set back, or a file moved in with an old one. A file
            # with other hard links (a pnpm store's) gets a new ctime whenever any of them changes.
            written = info.st_mtime_ns
            if info.st_nlink == 1 and stat.S_ISREG(info.st_mode):
                written = max(written, info.st_ctime_ns)
            if cutoff_ns is not None and written >= cutoff_ns:
                raise NotIdle("touched")
            if stat.S_ISDIR(info.st_mode) or info.st_nlink == 1:
                size += info.st_blocks * 512
            digest.update(json.dumps([here, name, info.st_mode, info.st_size, info.st_ino, info.st_mtime_ns,
                                      info.st_ctime_ns if info.st_nlink == 1 else 0]).encode())
    return digest.hexdigest(), size


def said(entry):
    """A session record without what tools printed back."""
    if isinstance(entry, dict):
        if str(entry.get("type", "")).endswith(("tool_result", "_output")):
            return None
        return {key: said(value) for key, value in entry.items() if key != "toolUseResult"}
    if isinstance(entry, list):
        return [said(value) for value in entry]
    return entry


def tool_calls(entry):
    """{id: bytes} of the tool calls in one Claude Code record."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return {block["id"]: json.dumps(block).encode() for block in content if isinstance(block, dict)
            and block.get("type") == "tool_use" and isinstance(block.get("id"), str)} if isinstance(content, list) else {}


def named_in(data, names):
    found = set()
    for word in re.findall(rb"[A-Za-z0-9._-]+", data):
        found |= {word, word.rstrip(b".")} & names
    return found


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
        if not isinstance(error, FileNotFoundError):
            raise Incomplete("session records could not be read") from error

    with as_owner():
        for group, places in ((recent, SESSION_ROOTS), (settings, CLAIM_FILES)):
            for place in places:
                place = home / place
                found = [place] if place.is_file() else (
                    Path(top, name) for top, _, files in os.walk(place, onerror=fail) for name in files
                    if PRINTED not in Path(top).parts)
                for file in found:
                    try:
                        info = file.lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and (group is settings or info.st_mtime >= since):
                        group.append((file, info.st_mtime))
                    if len(group) > SESSION_FILES:
                        raise Incomplete("too many session records")
    needles = [word for name in sorted(names) for word in ("-e", os.fsdecode(name))]

    def grep(options, files, limit=None):
        out = run(home, ["/usr/bin/grep", "-a", "-F", *options, *needles, "--", *files],
                  timeout=RANK_SECONDS / 2, limit=limit, ok=(0, 1))
        if out is not None:
            return out
        # A record may be deleted or replaced while this runs; one that is still there must be readable.
        if len(files) > 1:
            return b"".join(grep(options, [file], limit) for file in files)
        if os.path.lexists(files[0]):
            raise Incomplete("session records could not be searched")
        return b""

    found, listed = set(), set()
    crontab = run(home, [CRONTAB, "-l"], ok=(0, 1)) if os.path.exists(CRONTAB) else b""
    if crontab is None:
        raise Incomplete("the crontab could not be read")
    found |= named_in(crontab, names)
    changed = dict(recent)
    lists = [[os.fspath(f) for f, _ in group] for group in (recent, settings)]
    hits = []
    for files in lists:
        for start in range(0, len(files), 500):
            hits += grep(["-l", "-Z"], files[start:start + 500]).split(b"\0")[:-1]
    for hit in map(os.fsdecode, hits):
        if not hit.endswith(".jsonl"):
            (found if Path(hit) not in changed else listed).update(set(grep(["-o", "-h"], [hit], REMOTE_LIMIT).split(b"\n")) & names)
            continue
        dated, copies = set(), {}
        for line in filter(None, grep(["-h"], [hit], STORE_LIMIT).split(b"\n")):
            entry = None
            try:
                entry = json.loads(line)
                calls = tool_calls(entry)
                if entry["type"] == "api-request-blob":
                    # Claude Code's undated second copy of a message. What an agent did is also in a dated
                    # entry of the same file, which holds the same name; a call that is not counts below.
                    copies.update(calls)
                    continue
                dated |= calls.keys()
                stamp = datetime.datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError, AttributeError):
                stamp = changed.get(Path(hit), since)
                entry = os.fsdecode(line) if entry is None else entry
            if stamp >= since:
                found |= named_in(json.dumps(said(entry)).encode(), names)
        for call in copies.keys() - dated:
            found |= named_in(copies[call], names)
    return {os.fsdecode(n): "claimed" if n in found else "listed" for n in found | listed}


def session_folders(home):
    if not os.path.exists(ACTIVE_DIRS):
        return []
    out = run(home, [ACTIVE_DIRS], timeout=RANK_SECONDS / 2)
    if out is None:
        raise Incomplete("session folders could not be listed")
    return [Path(os.fsdecode(line)) for line in out.splitlines()]


def links_into(home, places):
    """[(place the link is in, where it leads)] for links in tool folders and near the top of each checkout."""
    found = []
    with as_owner():
        for place in places:
            for top, dirs, files in os.walk(place):
                if len(Path(top).relative_to(place).parts) >= 2:
                    dirs[:] = []
                for name in (*dirs, *files):
                    link = Path(top, name)
                    if link.is_symlink():
                        target = Path(os.path.realpath(link))
                        if under(target, home) and not under(target, place):
                            found.append((place, target))
                dirs[:] = [d for d in dirs if d not in BUILD_NAMES and d != ".git"]
    return found


@dataclasses.dataclass(frozen=True)
class Tree:
    repo: Path
    path: Path
    head: str
    branch: str
    admin: Path
    age: int
    token: str


class Scan:
    """Every linked worktree of the account, and the checks one must pass to be retired.

    The same checks list a worktree, decide its removal, and explain it.
    """

    def __init__(self, home, uid, idle=RETIRE_IDLE_SECONDS, *, inspect_all=False, unreadable=None):
        self.home, self.uid, self.inspect_all, self.unreadable = home, uid, inspect_all, unreadable
        self.device = home.stat().st_dev
        if not owned(home, uid, self.device):
            raise OSError("unsafe home")
        self.started = wall()
        self.cutoff = self.started - max(idle, RETIRE_IDLE_SECONDS)
        self.end = clock() + RANK_SECONDS
        self.repos = list(dict.fromkeys(roots(home, uid, self.device)))
        self.trees, self.kept, self.places = [], [], set(self.repos)
        self.remotes, self.settings, self.origins = {}, {}, {}
        for repo in self.repos:
            if clock() >= self.end:
                raise Incomplete("repository discovery timed out")
            for record in worktrees(home, repo):
                path = Path(record["worktree"])
                if len(self.places) > 4096:
                    raise Incomplete("worktree discovery exceeded limit")
                self.places.add(Path(os.path.realpath(path)))
                try:
                    self.trees.append(self.tree(repo, path, record))
                except NotIdle as kept:
                    self.kept.append((path, kept.reason()))
        self.paths = self.in_use([tree.path for tree in self.trees])
        self.links = links_into(home, [home / d for d in LINK_DIRS] + sorted(self.places))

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

    def in_use(self, names):
        return protected_paths(self.home, self.uid, self.inspect_all, names, self.unreadable)

    def remote(self, repo):
        if repo not in self.settings:
            url = git(self.home, repo, "remote", "get-url", "origin")
            match = GITHUB.fullmatch(os.fsdecode(url).strip()) if url else None
            self.origins[repo] = match[1].lower() if match else None
            self.settings[repo] = local_repo_ok(self.home, repo)
        if not self.settings[repo]:
            raise NotIdle("repository")
        origin = self.origins[repo]
        if not origin:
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

    def check(self, tree):
        """Everything but the files: cheap, so it runs first and for every worktree."""
        if any(p != tree.path and under(p, tree.path) for p in self.places):
            raise NotIdle("nested")
        if (protected(tree.path, self.paths)
                or any(under(target, tree.path) and place != tree.path for place, target in self.links)):
            raise NotIdle("busy")
        settled(tree.admin)
        if git_idle(self.home, tree.path, tree.admin, self.uid, self.device, int(self.cutoff * 1e9)) is None:
            raise NotIdle("recent")
        self.published(tree, tree.path)

    def published(self, tree, path):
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
        if (tree.head in opened or any(ref in names for ref, _ in remote.open)
                or not reached(self.home, tree.repo, [tree.head], [remote.refs[remote.default]])
                and reached(self.home, tree.repo, [tree.head], opened)):
            raise NotIdle("open-pr")
        if tree.head not in remote.tips and not reached(self.home, tree.repo, [tree.head], remote.tips):
            raise NotIdle("unpushed")
        stashes = git(self.home, tree.repo, "stash", "list", "--format=%P%x09%gs")
        if stashes is None:
            raise NotIdle("unknown")
        history = reflog_commits(tree.admin, self.uid, self.device) | {tree.head}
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
        if sum(entry[1] for entry in kept.values() if entry[0] == stat.S_IFREG) > ARCHIVE_LIMIT:
            raise NotIdle("archive")
        return ignored, digest, size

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
        if not waiting:
            return
        folders = session_folders(self.home)
        claimed = claims(self.home, self.uid, self.device, {t.path.name for t in waiting}, self.cutoff)
        claimed |= {t.path.name: "claimed" for t in waiting if any(under(f, t.path) for f in folders)}
        for tree in waiting:
            try:
                if tree.path.name in claimed:
                    raise NotIdle(claimed[tree.path.name])
                if clock() >= self.end:
                    raise NotIdle("unknown")
                yield tree, None, self.files(tree, tree.path)[2]
            except (NotIdle, Incomplete, OSError) as kept:
                yield tree, kept.reason() if isinstance(kept, NotIdle) else "unknown", 0


def listing(home, uid, idle=RETIRE_IDLE_SECONDS, *, inspect_all=False):
    """What --list answers: tokens to remove, oldest first, and how many worktrees stay for each reason."""
    scan = Scan(home, uid, idle, inspect_all=inspect_all)
    candidates, kept = [], collections.Counter(reason for _, reason in scan.kept)
    for tree, reason, _ in scan.finished():
        if reason:
            kept[reason] += 1
        elif len(candidates) < LIST_LIMIT:
            candidates.append({"token": tree.token, "age_ns": tree.age})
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
    line = json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "outcome": outcome, **state})
    with as_owner():
        fd = archive_dir_fd(home, uid, device)
        try:
            log = os.open("removals.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                          0o600, dir_fd=fd)
            with os.fdopen(log, "wb") as stream:
                stream.write(line.encode() + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)


def forget(home, uid, device, name):
    with as_owner():
        fd = archive_dir_fd(home, uid, device, HOLDING)
        try:
            os.unlink(name + ".json", dir_fd=fd)
        finally:
            os.close(fd)


def put_back(home, state):
    """Undo the rename: the worktree is where it was, as it was. False when its place is taken."""
    held, path = Path(state["held"]), Path(state["worktree"])
    with as_owner():
        if os.path.lexists(path):
            return False
        try:
            os.rename(held, path)
        except OSError:
            return False
    git(home, state["repository"], "worktree", "repair", "--", str(path))
    return True


def retire(home, uid, token, idle=RETIRE_IDLE_SECONDS, *, inspect_all=False):
    """Check one listed worktree again, archive it, move it out of reach, check once more, delete it."""
    scan = Scan(home, uid, idle, inspect_all=inspect_all)
    device = scan.device
    answer = next(((tree, reason) for tree, reason, _ in scan.finished(token)), None)
    if answer is None:
        return {"status": "skipped", "reason": "identity"}  # moved, committed to or gone since it was listed
    tree, reason = answer
    if reason:
        return {"status": "skipped", "reason": reason}
    path, repo = tree.path, tree.repo
    archive = held = None
    try:
        remote = scan.remote(repo)
        ignored, before, _ = scan.files(tree, path)
        root = inode(path)
        # Commits only this worktree's reflog still names (amended, reset away) would go with it.
        history = reflog_commits(tree.admin, uid, device)
        extras = {"git/logs-HEAD": bounded_file(tree.admin / "logs/HEAD", LOG_LIMIT, uid, device)[1].encode() + b"\n"}
        pack = unpublished_pack(home, repo, history, remote.tips)
        if pack:
            extras["git/unpublished.pack"] = pack
        about = {"branch": tree.branch, "github_ref": remote.name(tree.head)}
        archive, _ = archive_ignored(home, uid, device, repo, path, tree.head, ignored, clock() + ARCHIVE_SECONDS,
                                     about, extras)
        name = archive.name.removesuffix(".tar.gz")
        held = home / ARCHIVE_DIR / HOLDING / name
        state = {"worktree": str(path), "repository": str(repo), "branch": tree.branch, "commit": tree.head,
                 "github_ref": about["github_ref"], "archive": str(archive), "held": str(held), "inode": root[1],
                 "state": "moving"}
        write_file(home, uid, device, "restore", RESTORE.encode(), 0o700)
        write_file(home, uid, device, name + ".json", json.dumps(state).encode(), 0o600, HOLDING)
        if os.path.lexists(held) or git(home, repo, "worktree", "move", "--", str(path), str(held), timeout=30) is None:
            raise NotIdle("unknown")
        # Nobody can now reach it by the name they know, and whoever already had it open shows
        # up in /proc. What is true here stays true, so this is the check that decides.
        recheck(scan, tree, held, root, ignored, before)
    except (NotIdle, Incomplete, OSError) as kept:
        if held and os.path.lexists(held) and not put_back(home, state):
            journal(home, uid, device, state, "stranded")
            return {"status": "declined", "reason": "unknown"}
        if held:
            with contextlib.suppress(OSError):
                forget(home, uid, device, name)
        if archive:
            with as_owner(), contextlib.suppress(OSError):
                archive.unlink()  # the worktree itself is still there
        return {"status": "skipped", "reason": kept.reason() if isinstance(kept, NotIdle) else "unknown"}
    state["state"], state["decided"] = "removing", time.time()
    write_file(home, uid, device, name + ".json", json.dumps(state).encode(), 0o600, HOLDING)
    journal(home, uid, device, state, "removing")
    # Not forced: Git makes its own check that nothing is modified or untracked. If this is
    # cut short, tidy() finishes it.
    try:
        done = git(home, repo, "worktree", "remove", "--", str(held), timeout=REMOVE_SECONDS) is not None
    except Incomplete:
        done = False
    if not done or os.path.lexists(held):
        return {"status": "declined", "reason": "unknown"}
    journal(home, uid, device, state, "removed")
    forget(home, uid, device, name)
    return {"status": "removed"}


def recheck(scan, tree, held, root, ignored, before):
    """Every check again on the renamed worktree, against GitHub and /proc as they are now."""
    home, uid, device = scan.home, scan.uid, scan.device
    records = {r["worktree"]: r for r in worktrees(home, tree.repo)}
    record = records.get(str(held), {})
    now = identity(tree.repo, held, tree.head, uid, device)
    if (not now or now[0] != tree.admin or inode(held) != root or record.get("HEAD") != tree.head
            or record.get("branch", "").removeprefix("refs/heads/") != tree.branch
            or {"locked", "prunable"} & record.keys() or os.path.lexists(tree.path)):
        raise NotIdle("identity")

    def unused():
        paths = scan.in_use([tree.path, held])
        if protected(held, paths) or protected(tree.path, paths):
            raise NotIdle("busy")

    unused()
    scan.remotes.clear()
    scan.published(tree, held)
    claimed = claims(home, uid, device, {tree.path.name}, scan.started)
    if claimed:
        raise NotIdle(claimed[tree.path.name])
    if clean(home, held, tree.head, tree.admin) != ignored:
        raise NotIdle("dirty")
    with as_owner():
        after, _ = seal(held, uid, device, clock() + ARCHIVE_SECONDS)
    if after != before:
        raise NotIdle("touched")
    # A process that started another and left while the first look was under way shows up in a second.
    unused()


def tidy(home, uid, *, inspect_all=False):
    """Finish or undo what an interrupted run left, and delete archives past their time."""
    device = home.stat().st_dev
    if not owned(home, uid, device):
        raise OSError("unsafe home")
    done = {"deleted": 0, "restored": 0, "finished": 0, "stranded": 0}
    # A clock that jumped ahead would make every archive look old.
    with contextlib.suppress(Incomplete):
        check_clock(run(home, ["/usr/bin/gh", "api", "--hostname", "github.com", "--include", "rate_limit"]) or b"")
        done["deleted"] = expire_archives(home, uid, device)
    folder = home / ARCHIVE_DIR / HOLDING
    if not owned(folder, uid, device):
        return done
    entries = sorted(os.listdir(folder))
    for entry in entries:
        path = folder / entry
        if entry.startswith("build-"):
            if owned(path, uid, device) and not protected(path, protected_paths(home, uid, inspect_all, [path])):
                done["stranded"] += not delete_tree(home, path)
            continue
        if not entry.endswith(".json") or entry.startswith("."):
            if entry + ".json" not in entries:
                done["stranded"] += not entry.startswith(".")
            continue
        try:
            _, text = bounded_file(path, 65536, uid, device)
            state = json.loads(text)
            held = Path(state["held"])
            if held != folder / entry.removesuffix(".json"):
                raise ValueError
            there = os.path.lexists(held)
            if state["state"] == "moving":
                if there and not put_back(home, state):
                    done["stranded"] += 1
                    continue
                archive = Path(state["archive"])
                if (archive.parent.parent == home / ARCHIVE_DIR and ARCHIVE_NAME.fullmatch(archive.name)
                        and owned(Path(state["worktree"]), uid, device)):
                    with as_owner(), contextlib.suppress(FileNotFoundError):
                        archive.unlink()  # a copy of what is back in its place
                done["restored"] += there
                journal(home, uid, device, state, "restored")
            else:
                if there:
                    if (not owned(held, uid, device) or inode(held)[1] != state["inode"]
                            or protected(held, protected_paths(home, uid, inspect_all, [held]))
                            or written_since(held, state["decided"])):
                        done["stranded"] += 1
                        continue
                    if not delete_tree(home, held):
                        continue  # the next run goes on
                # The folder is gone; this drops Git's record of it.
                git(home, state["repository"], "worktree", "remove", "--force", "--", str(held))
                done["finished"] += 1
                journal(home, uid, device, state, "removed")
            forget(home, uid, device, entry.removesuffix(".json"))
        except (OSError, ValueError, KeyError, TypeError):
            done["stranded"] += 1
    return done


def written_since(path, moment):
    """Any file (not directory: deleting changes those) written after a removal was decided."""
    for _, _, files, fd in os.fwalk(os.fspath(path), follow_symlinks=False, onerror=reraise):
        for name in files:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if max(info.st_mtime, info.st_ctime if info.st_nlink == 1 else 0) > moment:
                return True
    return False


def delete_tree(home, path):
    try:
        return run(home, ["/usr/bin/rm", "-rf", "--one-file-system", "--", os.fspath(path)],
                   timeout=REMOVE_SECONDS) is not None
    except Incomplete:
        return False


def explain(home, uid, idle=RETIRE_IDLE_SECONDS, *, inspect_all=False):
    """Print every worktree with its fate, then the folders no cleaner touches. For the account's own eyes."""
    unreadable = None if inspect_all else []
    scan = Scan(home, uid, idle, inspect_all=inspect_all, unreadable=unreadable)
    totals = collections.Counter(reason for _, reason in scan.kept)
    for path, reason in scan.kept:
        print(f"keep\t{path}\t{REASONS[reason]}")
    going = freed = 0
    for tree, reason, size in scan.finished():
        if reason:
            totals[reason] += 1
            print(f"keep\t{tree.path}\t{REASONS[reason]}")
        else:
            going += 1
            freed += size
            ref = scan.remote(tree.repo).name(tree.head) or "inside a branch or pull request on GitHub"
            print(f"retire\t{tree.path}\t{size / 1024**2:.0f} MiB\t{tree.head}\t{ref}")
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
"""restore WORKTREE-PATH | ARCHIVE: put back a worktree the cleaner retired, with its ignored files.

With no argument, list what can be restored. The archive stays.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

here = Path(__file__).resolve().parent
rows = [json.loads(line) for line in (here / "removals.jsonl").read_text().splitlines()]
gone = {row["archive"]: row for row in rows if row["outcome"] in ("removing", "removed", "stranded")}
if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
    for row in gone.values():
        if os.path.exists(row["archive"]):
            print(row["time"], row["commit"][:12], row["worktree"], row["archive"], sep="  ")
    sys.exit(0)
wanted = os.path.abspath(os.path.expanduser(sys.argv[1]))
row = next((r for r in reversed(gone.values()) if wanted in (r["worktree"], r["archive"])), None)
if not row:
    sys.exit("restore: nothing retired by that name")
path, commit, branch = row["worktree"], row["commit"], row["branch"]
if os.path.lexists(path):
    sys.exit(f"restore: {path} exists; move it aside first")
if os.path.lexists(row["held"]):
    sys.exit(f"restore: it was never deleted; it is at {row['held']}")


def git(*args, **options):
    return subprocess.run(["git", "-C", row["repository"], *args], **options)


if git("cat-file", "-e", commit + "^{commit}", stderr=subprocess.DEVNULL).returncode:
    git("fetch", "--no-tags", "origin", commit, check=True)
tip = git("rev-parse", "-q", "--verify", "refs/heads/" + branch, capture_output=True, text=True).stdout.strip()
if not (branch and tip == commit and git("worktree", "add", "--", path, branch).returncode == 0):
    if branch:
        print(f"restore: branch {branch} has moved or is checked out elsewhere; HEAD is detached at the old commit")
    git("worktree", "add", "--detach", "--", path, commit, check=True)
subprocess.run(["tar", "-xzpf", row["archive"], "-C", path, "--strip-components=1", "worktree"], check=True)
with tarfile.open(row["archive"]) as tar:
    kept = {m.name: tar.extractfile(m).read() for m in tar if m.name in ("git/unpublished.pack", "git/logs-HEAD")}
if "git/unpublished.pack" in kept:
    git("unpack-objects", "-q", input=kept["git/unpublished.pack"], check=True)
log = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD"],
                     capture_output=True, text=True, check=True).stdout.rstrip("\n")
now = Path(log).read_bytes()
Path(log).write_bytes(kept["git/logs-HEAD"] + now)
print(f"restored {path} at {commit[:12]}; build output (node_modules, .next, target) needs a fresh build")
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
        fd = os.open(admin / "logs/HEAD", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 4096))
            last = log.read(4096).rstrip(b"\n").rpartition(b"\n")[2]
    except OSError:
        return None
    reflog = REFLOG_TIME.search(last)
    commit = git(home, path, "show", "-s", "--format=%ct", "HEAD")
    if not reflog or commit is None or not commit.strip().isdigit():
        return None
    newest = max(int(reflog[1]), int(commit)) * 10**9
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
                if (name in BUILD_NAMES and depth < BUILD_DEPTH and info.st_uid == uid and is_build(name, fd)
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


def measure(directory, device, end):
    """Bytes removing a directory frees: entries with no other hard link.

    None if unsure, including a .git entry anywhere inside (a repository).
    """
    try:
        info = directory.lstat()
        total = info.st_blocks * 512
        for _, directories, files, fd in os.fwalk(os.fspath(directory), follow_symlinks=False, onerror=reraise):
            for name in itertools.chain(directories, files):
                if clock() >= end:
                    raise Incomplete("build measurement timed out")
                if name == ".git":
                    return None
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if entry.st_dev != device:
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


def remove_build(home, uid, device, directory, inspect_all):
    """Rename a build directory away whole, look for a process in it once more, then delete it.

    The rename means a build never finds half a node_modules. What rm cannot
    finish stays out of the worktree and tidy() tries again.
    """
    held = home / ARCHIVE_DIR / HOLDING / ("build-" + hashlib.sha256(os.fsencode(directory)).hexdigest()[:16]
                                           + f"-{time.time_ns()}")
    try:
        with as_owner():
            os.close(archive_dir_fd(home, uid, device, HOLDING))
            os.rename(directory, held)
        paths = protected_paths(home, uid, inspect_all, [directory])
        if protected(held, paths) or protected(directory, paths):
            with as_owner():
                if not os.path.lexists(directory):
                    os.rename(held, directory)
            return False
    except OSError:
        return False
    return delete_tree(home, held)


def builds(home, uid, apply, after=None, *, inspect_all=False):
    """One time-boxed pass over idle linked worktrees, oldest first.

    Ranks worktrees by Git use (git_idle), then reports (or, with apply,
    removes) their ignored node_modules, .next and target directories.
    Returns counts and a cursor only, never a path.
    """
    result = {"status": "healthy", "worktrees": 0, "dirs": 0, "bytes": 0, "failed": 0, "next": None}
    if not pressure(home):
        return result
    end = clock() + BUILD_SECONDS
    device = home.stat().st_dev
    if not owned(home, uid, device):
        raise OSError("unsafe home")
    cutoff = int((wall() - IDLE_SECONDS) * 1e9)
    directories = list(dict.fromkeys(roots(home, uid, device)))
    registered = set(directories)
    candidates = []
    for repo in directories:
        if clock() >= end:
            raise Incomplete("repository discovery timed out")
        # The first record, the main checkout, is never a candidate.
        for record in worktrees(home, repo):
            path = Path(record["worktree"])
            if path == home or not under(path, home):
                continue
            registered.add(path.resolve())
            if len(registered) > 4096:
                raise Incomplete("worktree discovery exceeded limit")
            if {"bare", "locked", "prunable"} & record.keys():
                continue
            # identity() proves a linked worktree: a .git file naming this repository's admin directory.
            info = identity(repo, path, record.get("HEAD", ""), uid, device)
            age = git_idle(home, path, info[0], uid, device, cutoff) if info else None
            if age is not None:
                key = (age, hashlib.sha256(os.fsencode(path)).hexdigest())
                if after is None or key > after:
                    candidates.append((key, path, info[0]))
    candidates.sort()
    paths = protected_paths(home, uid, inspect_all, [path for _, path, _ in candidates])
    result["status"] = "done"
    for key, path, admin in candidates:
        # Always take one candidate, so every pass advances the cursor.
        if result["next"] is not None and clock() >= end:
            result["status"] = "more"
            break
        if apply and not pressure(home):
            result["status"] = "healthy"
            break
        result["next"] = "%d:%s" % key
        if protected(path, paths) or any(p != path and under(p, path) for p in registered):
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
                size = measure(directory, device, end + DELETE_SECONDS)
                if size is None:
                    continue
                # The recheck is the last step before removal: survey again (the
                # same real, ignored, untracked directory by inode; every other
                # file still idle; no nested clone), the worktree's Git use
                # unchanged, and no process, mapping, mount or published site in it.
                try:
                    current = survey(home, path, uid, device, cutoff, end + DELETE_SECONDS, found, relative)
                    same = owned(directory, uid, device) and inode(directory) == expected
                except (NotIdle, OSError):
                    break
                if not ((relative, expected) in current and same
                        and git_idle(home, path, admin, uid, device, cutoff) == key[0]
                        and not protected(path, protected_paths(home, uid, inspect_all, [path]))):
                    break
                if apply and not remove_build(home, uid, device, directory, inspect_all):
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
    mode.add_argument("--remove", metavar="TOKEN", help="check one listed worktree again and retire it")
    mode.add_argument("--builds", action="store_true",
                      help="count idle worktrees' ignored build output without removing anything")
    mode.add_argument("--clean-builds", action="store_true",
                      help="remove idle worktrees' ignored build output while the disk is pressured")
    parser.add_argument("--after", metavar="CURSOR", help="continue a build pass after this cursor")
    mode.add_argument("--tidy", action="store_true",
                      help="finish or undo what an interrupted run left; delete archives older than 90 days")
    parser.add_argument("--idle-days", type=int, default=RETIRE_IDLE_SECONDS // 86400, metavar="N",
                        help="retire only worktrees unused for N days (default and least: 7)")
    args = parser.parse_args()
    if not any((args.list, args.explain, args.remove, args.builds, args.clean_builds, args.tidy)):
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
        idle = args.idle_days * 86400
        if args.explain:
            explain(home, uid, idle, inspect_all=root)
            return 0
        if args.list:
            result = listing(home, uid, idle, inspect_all=root)
        elif args.builds:
            result = builds(home, uid, False, after, inspect_all=root)
        else:
            with cleanup_lock(home):
                if args.tidy:
                    result = tidy(home, uid, inspect_all=root)
                elif args.clean_builds:
                    result = builds(home, uid, True, after, inspect_all=root)
                else:
                    result = retire(home, uid, args.remove, idle, inspect_all=root)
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
