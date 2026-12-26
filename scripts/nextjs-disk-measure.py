#!/usr/bin/env python3
"""What fills the containerized Next.js box's root volume, by account and kind. Reads only.

Run as root on the host (nextjs-disk-measure.tf installs it, daily and once at install). It prints sizes, writes them to
/var/lib/nextjs-disk-measure/last.json and publishes them to CloudWatch as CWAgent disk_bytes{account, kind}. It
deletes, moves and changes nothing else.

An account's files are reported by size and kind only, never by name. Names of the host's own folders are printed two
levels deep, and not at all below /tmp, /var/tmp, /home, /root, /srv, /mnt, /media and /opt.

Kinds of an account: node_modules, rust-target, next-build, buck-out, git, cache, ai-transcripts, other. worktrees-idle-7d is
counted again, over them: linked Git worktrees in which no source file changed for 7 days. Rows "in:<place>" say where
an account's bytes are (home, container-root, tmp, ndev).
"""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

GIB = 1024**3
BIG = 5 * GIB
IDLE = 7 * 86400
OPAQUE = ("tmp", "home", "root", "srv", "mnt", "media", "opt")
BUILT_DIRS = {"node_modules": "node_modules", ".git": "git", ".next": "next-build", "buck-out": "buck-out"}
HELD_DIRS = {".cache": "cache", ".gemini": "ai-transcripts"}
KIND_PATHS = ((".claude", "projects"), (".codex", "sessions"), (".local", "share", "opencode"))


def place(parts):
    """(account, location, how many leading parts the location takes) of a path below the root."""
    if len(parts) >= 2 and parts[0] == "home":
        return parts[1], "home", 2
    if len(parts) >= 4 and parts[:3] == ("var", "lib", "machines"):
        return parts[3], "container-root", 4
    if len(parts) >= 5 and parts[:3] == ("var", "lib", "nextjs-ct") and parts[3] in ("tmp", "ndev"):
        return parts[4], parts[3], 5
    if parts[:3] == ("var", "lib", "nextjs-ct"):
        return "host", "nextjs-ct", 3
    if parts and parts[0] in ("swapfile", "swap.img"):
        return "host", "swap", 1
    if parts[:3] == ("var", "log", "journal"):
        return "host", "journal", 3
    if parts[:2] == ("var", "log"):
        return "host", "var-log", 2
    return "host", "system", 0


def kind_of(parent_kind, parts, path):
    """The kind of everything in the directory at `parts`. What a build or Git makes stays what it is wherever it is;
    a cache or a transcript folder is only that until one of those is inside it, as in work trees kept under ~/.cache."""
    if parent_kind not in ("other", "cache", "ai-transcripts"):
        return parent_kind
    name = parts[-1]
    if name in BUILT_DIRS:
        return BUILT_DIRS[name]
    if name == "target" and any(os.path.exists(os.path.join(path, m)) for m in ("CACHEDIR.TAG", ".rustc_info.json")):
        return "rust-target"
    if parent_kind != "other":
        return parent_kind
    if name in HELD_DIRS:
        return HELD_DIRS[name]
    if any(tuple(parts[-len(tail) :]) == tail for tail in KIND_PATHS):
        return "ai-transcripts"
    return "other"


def linked_worktree(git_file):
    """A linked worktree's .git file points into the repository's worktrees/; a submodule's into modules/."""
    try:
        with open(git_file, "rb") as handle:
            line = handle.read(4096)
    except OSError:
        return False
    return line.startswith(b"gitdir: ") and b"/worktrees/" in line


def measure(root, now):
    """Walks the root's filesystem once. Follows no link and crosses into no other filesystem."""
    device = os.lstat(root).st_dev
    rows, places, host_dirs = {}, {}, {}
    trees, seen_dirs, seen_links = [], set(), set()
    errors = 0
    total = 0
    todo = [(root, (), "other", None)]
    while todo:
        path, parts, kind, tree = todo.pop()
        try:
            entries = list(os.scandir(path))
        except OSError:
            errors += 1
            continue
        if parts and any(e.name == ".git" and e.is_file(follow_symlinks=False) and linked_worktree(e.path) for e in entries):
            account, _, _ = place(parts)
            if account != "host":
                tree = {"account": account, "bytes": 0, "newest": 0.0, "depth": len(parts)}
                trees.append(tree)
        for entry in entries:
            try:
                at = entry.stat(follow_symlinks=False)
            except OSError:
                errors += 1
                continue
            if at.st_dev != device:
                continue
            child = parts + (entry.name,)
            is_dir = stat.S_ISDIR(at.st_mode)
            if is_dir:
                if (at.st_dev, at.st_ino) in seen_dirs:
                    continue
                seen_dirs.add((at.st_dev, at.st_ino))
            elif at.st_nlink > 1:
                if at.st_ino in seen_links:
                    continue
                seen_links.add(at.st_ino)
            size = at.st_blocks * 512
            account, location, depth = place(child)
            inner = kind_of(kind, child[depth:], entry.path) if is_dir and account != "host" and len(child) > depth else kind
            total += size
            if account == "host":
                rows[("host", location)] = rows.get(("host", location), 0) + size
                if location == "system":
                    # /var/tmp is two deep by itself: its own names stop there.
                    keep = 1 if child[0] in OPAQUE else 2
                    name = "/" + "/".join(child[:keep])
                    host_dirs[name] = host_dirs.get(name, 0) + size
            else:
                rows[(account, inner)] = rows.get((account, inner), 0) + size
                places[(account, location)] = places.get((account, location), 0) + size
            if tree is not None:
                tree["bytes"] += size
                # Freshness is judged from inside the worktree, wherever it lives: only what a build or a tool writes there
                # does not count.
                built = {"node_modules", "target", ".next", "buck-out", ".git"}
                if not is_dir and not built.intersection(child[tree["depth"] :]):
                    tree["newest"] = max(tree["newest"], at.st_mtime)
            if is_dir:
                todo.append((entry.path, child, inner, tree))
    for tree in trees:
        if tree["newest"] < now - IDLE:
            key = (tree["account"], "worktrees-idle-7d")
            rows[key] = rows.get(key, 0) + tree["bytes"]
    for (account, location), size in places.items():
        rows[(account, f"in:{location}")] = size
    big = {name: size for name, size in host_dirs.items() if size >= BIG}
    return {"rows": rows, "big": big, "total": total, "errors": errors, "device": device}


def account_of_process(proc, pid):
    try:
        with open(os.path.join(proc, pid, "cgroup"), encoding="utf-8") as handle:
            found = re.search(r"systemd-nspawn@([\w-]+)\.service|machine-([\w-]+)\.scope", handle.read())
    except OSError:
        return "host"
    return (found[1] or found[2]) if found else "host"


def deleted_open(device, proc="/proc"):
    """Bytes held by files that are deleted and still open, by the account of the process."""
    sizes, seen = {}, set()
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            handles = os.listdir(os.path.join(proc, pid, "fd"))
        except OSError:
            continue
        for handle in handles:
            link = os.path.join(proc, pid, "fd", handle)
            try:
                if not os.readlink(link).endswith(" (deleted)"):
                    continue
                at = os.stat(link)
            except OSError:
                continue
            if at.st_dev != device or not stat.S_ISREG(at.st_mode) or at.st_ino in seen:
                continue
            seen.add(at.st_ino)
            account = account_of_process(proc, pid)
            sizes[account] = sizes.get(account, 0) + at.st_blocks * 512
    return sizes


def table(report):
    lines = ["account\tkind\tGiB"]
    for (account, kind), size in sorted(report["rows"].items(), key=lambda item: (item[0][0], -item[1])):
        lines.append(f"{account}\t{kind}\t{size / GIB:.1f}")
    for name, size in sorted(report["big"].items(), key=lambda item: -item[1]):
        lines.append(f"host\t{name}\t{size / GIB:.1f}")
    lines.append(f"all files walked\t\t{report['total'] / GIB:.1f}")
    lines.append(f"entries that could not be read\t\t{report['errors']}")
    return "\n".join(lines)


def metric_data(report, instance):
    rows = list(report["rows"].items()) + [(("host", name), size) for name, size in report["big"].items()]
    return [
        {
            "MetricName": "disk_bytes",
            "Dimensions": [
                {"Name": "InstanceId", "Value": instance},
                {"Name": "account", "Value": account},
                {"Name": "kind", "Value": kind},
            ],
            "Value": size,
            "Unit": "Bytes",
        }
        for (account, kind), size in rows
    ]


def instance_id():
    base = "http://169.254.169.254/latest/"
    token = urllib.request.urlopen(
        urllib.request.Request(base + "api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}), timeout=5
    ).read().decode()
    return urllib.request.urlopen(
        urllib.request.Request(base + "meta-data/instance-id", headers={"X-aws-ec2-metadata-token": token}), timeout=5
    ).read().decode()


def publish(data, region):
    for start in range(0, len(data), 500):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as handle:
            json.dump(data[start : start + 500], handle)
            handle.flush()
            subprocess.run(
                ["aws", "cloudwatch", "put-metric-data", "--region", region, "--namespace", "CWAgent",
                 "--metric-data", f"file://{handle.name}"],
                check=True,
            )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default="/")
    parser.add_argument("--region", default="us-west-1")
    parser.add_argument("--report", default="/var/lib/nextjs-disk-measure/last.json")
    parser.add_argument("--no-publish", action="store_true")
    args = parser.parse_args(argv)
    started = time.time()
    report = measure(args.root, started)
    for account, size in deleted_open(report["device"]).items():
        report["rows"][(account, "deleted-still-open")] = size
    print(table(report))
    print(f"took {(time.time() - started) / 60:.0f} min")
    os.makedirs(os.path.dirname(args.report), exist_ok=True)
    with open(args.report + ".new", "w", encoding="utf-8") as handle:
        json.dump(
            {"at": int(started), "total": report["total"], "errors": report["errors"], "big": report["big"],
             "rows": [[account, kind, size] for (account, kind), size in sorted(report["rows"].items())]},
            handle,
        )
    os.replace(args.report + ".new", args.report)
    if not args.no_publish:
        publish(metric_data(report, instance_id()), args.region)
    return 0


if __name__ == "__main__":
    sys.exit(main())
