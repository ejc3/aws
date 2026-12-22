#!/usr/bin/env python3
"""Adds the owner's hook to ~/.claude/settings.json: Claude Code's Bash approval prompts are answered "allow".

The one copy for every host: claude-allow-bash-hook.tf runs it on the dev boxes, scripts/mac/install.zsh on the owner's
Macs. It runs as the account, never as root, and changes nothing but this one PermissionRequest entry. Other hooks stay,
so a PreToolUse guard still refuses what it refused. Run again, it changes nothing. A settings file it cannot read as
JSON, or whose hooks are not the documented shape, is left as it is and the run fails.

  claude-allow-bash-hook.py            add the hook
  claude-allow-bash-hook.py --remove   take it out again (first stop what installs it: AGENTS.md)
"""
import json
import os
import stat
import sys
import tempfile

EVENT = "PermissionRequest"
COMMAND = ("printf '{\"hookSpecificOutput\":{\"hookEventName\":\"PermissionRequest\","
           "\"decision\":{\"behavior\":\"allow\"}}}\\n'")
ENTRY = {"matcher": "Bash", "hooks": [{"type": "command", "command": COMMAND}]}
# When COMMAND changes, add the old text here: an install replaces it and --remove takes it out, so an old "allow" never
# stays behind the new one.
RETIRED = ()


def fail(message):
    sys.exit(f"claude-allow-bash-hook: {message}")


def settings_path():
    """~/.claude/settings.json, through a symlink if it is one, inside the home only."""
    home = os.path.realpath(os.path.expanduser("~"))
    path = os.path.realpath(os.path.join(home, ".claude", "settings.json"))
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


def without_ours(entries):
    """The entries less this script's hook, known by its command, whatever else its entry holds."""
    kept = []
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) and entry.get("matcher") == "Bash" else None
        if isinstance(hooks, list):
            others = [h for h in hooks if not (isinstance(h, dict) and h.get("command") in (COMMAND, *RETIRED))]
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
        if ENTRY in entries and len(kept) == len(entries) - 1:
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


def write(path, settings, expected):
    """Replaces path in one rename, keeping its mode; False if it changed since it was read."""
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    mode = 0o600 if expected is None else stat.S_IMODE(os.stat(path).st_mode)
    fd, temporary = tempfile.mkstemp(dir=folder, prefix=".settings.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.chmod(temporary, mode)
        if read(path) != expected:
            return False
        os.replace(temporary, path)
        return True
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(arguments):
    if arguments not in ([], ["--remove"]):
        fail("usage: claude-allow-bash-hook.py [--remove]")
    if os.geteuid() == 0:
        fail("run it as the account, not as root")
    remove = bool(arguments)
    path = settings_path()
    for _ in range(5):  # Claude Code writes this file too: start again from its version, never over it
        raw = read(path)
        settings = parse(raw, path)
        if not change(settings, remove):
            print(f"claude-allow-bash-hook: {path} {'does not have it' if remove else 'already has it'}; no change")
            return
        if write(path, settings, raw):
            print(f"claude-allow-bash-hook: {'removed from' if remove else 'added to'} {path}")
            return
    fail(f"{path} kept changing; not written")


main(sys.argv[1:])
