#!/usr/bin/env python3
"""Installs the owner's Claude Code hook that answers Bash approval prompts (what it decides: claude-allow-bash-hook.pl).

The one installer for every host: claude-allow-bash-hook.tf runs it on the dev boxes, scripts/mac/install.zsh on the
owner's Macs. It runs as the account, never as root. It copies the hook beside this file to ~/.claude/hooks and points one
PermissionRequest entry in ~/.claude/settings.json at it, in place of any earlier version of the owner's hook. Everything
else in the file stays, so a PreToolUse guard still refuses what it refused. Run again, it changes nothing. A settings
file it cannot read as JSON, or whose hooks are not the documented shape, is left as it is and the run fails; so is one on
a machine where the hook does not answer.

  claude-allow-bash-hook.py            install the hook
  claude-allow-bash-hook.py --remove   take it out again (first stop what installs it: AGENTS.md)
"""
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile

EVENT = "PermissionRequest"
NAME = "claude-allow-bash-hook.pl"
COMMAND = f'/usr/bin/perl "$HOME/.claude/hooks/{NAME}"'
# After 30 seconds Claude Code gives up on the hook and asks as usual.
ENTRY = {"matcher": "Bash", "hooks": [{"type": "command", "command": COMMAND, "timeout": 30}]}
# The commands installed by hand on 2026-12-22, by the sha256 of their text. Each would answer beside this one.
RETIRED = {
    "5af516e922253d9a53af09c54eb924cc87cbca20ad1117c411e59861f2262994",  # allows everything
    "2add89d0391aae7891beeb714912b8d0b687f52b22f3fe2849dd17793b79e677",  # silent for any delete
    "26f5ab68c4e1f59b7049ed606bd3eefef1331090322005e68d6e373f7b17e8df",  # refuses a wipe, in one line of shell
}


def fail(message):
    sys.exit(f"claude-allow-bash-hook: {message}")


def in_home(*names):
    """A path under ~/.claude, through a symlink if it is one, inside the home only."""
    home = os.path.realpath(os.path.expanduser("~"))
    path = os.path.realpath(os.path.join(home, ".claude", *names))
    if not path.startswith(home + os.sep):
        fail(f"{path} is outside {home}; not writing")
    return path


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def parse(raw, path):
    if raw is None:
        return {}
    try:
        settings = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        fail(f"{path} is not valid JSON ({e}); left as it is")
    hooks = settings.get("hooks", {}) if isinstance(settings, dict) else None
    if not isinstance(hooks, dict) or not isinstance(hooks.get(EVENT, []), list):
        fail(f"{path} does not hold hooks in the documented shape; left as it is")
    return settings


def ours(hook):
    command = hook.get("command") if isinstance(hook, dict) else None
    return isinstance(command, str) and (
        command == COMMAND or hashlib.sha256(command.encode("utf-8", "replace")).hexdigest() in RETIRED)


def without_ours(entries):
    """The entries less this script's hook, known by its command, whatever else its entry holds."""
    kept = []
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) and entry.get("matcher") == "Bash" else None
        if isinstance(hooks, list):
            others = [h for h in hooks if not ours(h)]
            if len(others) < len(hooks):
                if others:
                    kept.append({**entry, "hooks": others})
                continue
        kept.append(entry)
    return kept


def change(settings, remove):
    """Edits settings in place; True when there is something to write."""
    entries = settings.get("hooks", {}).get(EVENT, [])
    kept = without_ours(entries)
    if not remove:
        if ENTRY in entries and kept == [e for e in entries if e != ENTRY] and entries.count(ENTRY) == 1:
            return False
        settings.setdefault("hooks", {})[EVENT] = kept + [ENTRY]
        return True
    if kept == entries:
        return False
    if kept:
        settings["hooks"][EVENT] = kept
    else:
        del settings["hooks"][EVENT]
        if not settings["hooks"]:
            del settings["hooks"]
    return True


def write(path, text, expected):
    """Replaces path in one rename, keeping its mode; False if it changed since it was read."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    mode = 0o600 if expected is None else stat.S_IMODE(os.stat(path).st_mode)
    fd, temporary = tempfile.mkstemp(dir=folder, prefix=".claude-allow-bash-hook.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary, mode)
        if read(path) != expected:
            return False
        os.replace(temporary, path)
        return True
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def check(hook):
    """The hook must answer on this machine before anything points at it. Nothing is run but the hook."""
    for command, behavior in (("ls", "allow"), ("rm -rf ~", "deny")):
        request = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"})
        answer = subprocess.run(["/usr/bin/perl", "-e", hook.decode("utf-8")], input=request, capture_output=True, text=True)
        if f'"behavior":"{behavior}"' not in answer.stdout:
            fail(f"the hook does not answer here; nothing changed ({answer.stderr.strip() or 'no error'})")


def main(arguments):
    if arguments not in ([], ["--remove"]):
        fail("usage: claude-allow-bash-hook.py [--remove]")
    if os.geteuid() == 0:
        fail("run it as the account, not as root")
    remove = bool(arguments)
    path, installed = in_home("settings.json"), in_home("hooks", NAME)
    for _ in range(5):  # Claude Code writes the settings too: start again from its version, never over it
        raw = read(path)
        settings = parse(raw, path)
        changed = change(settings, remove)
        if not remove:  # the hook first, so the settings never point at a file that is not there
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), NAME), "rb") as f:
                hook = f.read()
            there = read(installed)
            if there != hook:
                check(hook)
                os.makedirs(in_home(), mode=0o700, exist_ok=True)
                if not write(installed, hook, there):
                    continue
                print(f"claude-allow-bash-hook: wrote {installed}")
        if changed and not write(path, (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), raw):
            continue
        if remove and os.path.exists(installed):
            os.unlink(installed)
        done = ("removed from" if remove else "added to") if changed else ("not in" if remove else "already in")
        print(f"claude-allow-bash-hook: {done} {path}")
        return
    fail(f"{path} kept changing; not written")


main(sys.argv[1:])
