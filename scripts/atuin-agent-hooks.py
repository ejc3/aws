"""Strip Atuin's Claude Code and Codex hooks and disable Atuin thread capture.

Atuin's installer (setup.atuin.sh, since Atuin v18.14.0) adds shell-history hooks to
Claude Code and Codex whenever it finds ~/.claude or ~/.codex, and Atuin enables
`[threads] capture = true` in ~/.config/atuin/config.toml. On boxes running heavy
Claude Code and Codex sessions, those hooks and thread capture recorded hundreds of
thousands of multi-KB agent Bash tool calls (99.9%+ of history.db), bloating
~/.local/share/atuin to ~9 GiB per user (`history.db`, `records.db`, `threads.db`) and
ballooning `atuin daemon` past 800 MiB RAM+swap so interactive shell search stalled.

This script runs right after setup.atuin.sh in the shared shell setup:
- Removes every `atuin hook claude-code` entry from ~/.claude/settings.json and every
  `atuin hook codex` entry from ~/.codex/hooks.json, preserving all other hooks,
  matchers, settings, symlinks, and permissions.
- Sets `[threads] capture = false` in ~/.config/atuin/config.toml (creating a minimal
  0600 file if Atuin is installed and no config.toml exists yet), preserving all other
  settings, comments, symlinks, and permissions.

Idempotent. Run as the user whose home directory it is:

    python3 atuin-agent-hooks.py [HOME]
"""
import json
import os
import re
import sys
import tempfile

AGENTS = ((".claude/settings.json", "claude-code"), (".codex/hooks.json", "codex"))
ATUIN_CONFIG = ".config/atuin/config.toml"
HOOK = re.compile(r"^(?:\S*/)?atuin hook (claude-code|codex)$")
SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
CAPTURE_RE = re.compile(r"^(\s*)capture\s*=\s*([^\s#]+)(\s*(?:#.*)?)$")


def strip_hooks(doc, agent):
    """Remove Atuin's hooks for `agent` from doc, in place. Returns True if doc changed."""
    hooks = doc.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        result = []
        for entry in entries:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if not isinstance(inner, list):
                result.append(entry)
                continue
            new_inner = []
            for hook in inner:
                command = hook.get("command") if isinstance(hook, dict) else None
                match = HOOK.match(command) if isinstance(command, str) else None
                if match is not None and match.group(1) == agent:
                    changed = True
                else:
                    new_inner.append(hook)
            if new_inner:
                result.append(dict(entry, hooks=new_inner))
            else:
                changed = True
        if result:
            hooks[event] = result
        elif entries:
            del hooks[event]
            changed = True
    return changed


def disable_thread_capture(text):
    """Ensure `[threads]` has `capture = false` in config.toml text.

    Returns (new_text, changed).
    """
    lines = text.splitlines(keepends=True)
    in_threads = False
    saw_threads = False
    threads_insert_at = None
    saw_capture = False
    changed = False
    out = []

    for line in lines:
        sec = SECTION_RE.match(line)
        if sec:
            if in_threads and not saw_capture:
                out.insert(threads_insert_at, "capture = false\n")
                changed = True
            in_threads = sec.group(1).strip() == "threads"
            out.append(line)
            if in_threads:
                saw_threads = True
                saw_capture = False
                threads_insert_at = len(out)
            continue
        if in_threads:
            cap = CAPTURE_RE.match(line)
            if cap:
                saw_capture = True
                if cap.group(2).lower() != "false":
                    eol = "\n" if line.endswith("\n") else ""
                    line = f"{cap.group(1)}capture = false{cap.group(3).rstrip(chr(10))}{eol}"
                    changed = True
        out.append(line)

    if in_threads and not saw_capture:
        if out and not out[-1].endswith("\n"):
            out[-1] = out[-1] + "\n"
        out.insert(threads_insert_at, "capture = false\n")
        changed = True
    elif not saw_threads:
        prefix = ""
        if out:
            if not out[-1].endswith("\n"):
                out[-1] = out[-1] + "\n"
            if out[-1].strip() != "":
                prefix = "\n"
        out.append(prefix + "[threads]\ncapture = false\n")
        changed = True

    return "".join(out), changed


def write_text(path, content, default_mode=0o600):
    """Replace the file atomically, keeping its permission bits and symlink target."""
    target = os.path.realpath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    mode = os.stat(target).st_mode & 0o7777 if os.path.exists(target) else default_mode
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".atuin-hooks-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv):
    home = argv[1] if len(argv) > 1 else os.path.expanduser("~")
    for relative, agent in AGENTS:
        path = os.path.join(home, relative)
        try:
            with open(path) as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and strip_hooks(doc, agent):
            write_text(path, json.dumps(doc, indent=2) + "\n")
            print("atuin agent hooks: stripped " + relative)

    cfg_path = os.path.join(home, ATUIN_CONFIG)
    atuin_bin = os.path.join(home, ".atuin", "bin", "atuin")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path) as fh:
                original = fh.read()
        except OSError:
            original = None
        if original is not None:
            updated, changed = disable_thread_capture(original)
            if changed:
                write_text(cfg_path, updated)
                print("atuin agent hooks: disabled thread capture in " + ATUIN_CONFIG)
    elif os.access(atuin_bin, os.X_OK):
        write_text(cfg_path, "[threads]\ncapture = false\n", default_mode=0o600)
        print("atuin agent hooks: created " + ATUIN_CONFIG + " with thread capture disabled")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
