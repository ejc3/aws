"""Offline checks for scripts/atuin-agent-hooks.py, using the hook shapes Atuin writes."""
import copy
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

spec = importlib.util.spec_from_file_location("atuin_agent_hooks", Path(__file__).with_name("atuin-agent-hooks.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

BIN = "/home/colton/.atuin/bin/atuin"
EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")


def codex_doc(command, copies=1):
    return {"hooks": {event: [{"hooks": [{"command": command, "type": "command"}], "matcher": "^Bash$"}
                              for _ in range(copies)] for event in EVENTS}}


class StripHooksTests(unittest.TestCase):
    def test_removes_bare_absolute_and_duplicate_hooks(self):
        doc = codex_doc(BIN + " hook codex", copies=3)
        for event in EVENTS:
            doc["hooks"][event].append({"hooks": [{"command": "atuin hook codex", "type": "command"}],
                                        "matcher": "^Bash$"})
        self.assertTrue(module.strip_hooks(doc, "codex"))
        self.assertEqual(doc, {"hooks": {}})

    def test_stripping_twice_changes_nothing_the_second_time(self):
        doc = codex_doc("atuin hook codex", copies=2)
        self.assertTrue(module.strip_hooks(doc, "codex"))
        snapshot = copy.deepcopy(doc)
        self.assertFalse(module.strip_hooks(doc, "codex"))
        self.assertEqual(doc, snapshot)

    def test_other_hooks_settings_and_matchers_are_preserved(self):
        doc = {"model": "opus", "permissions": {"allow": ["Bash"]}, "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "atuin hook claude-code"},
                                              {"type": "command", "command": "/usr/local/bin/audit"}]},
                {"matcher": "Edit", "hooks": [{"type": "command", "command": "prettier --check"}]},
                {"matcher": "Bash", "hooks": [{"type": "command", "command": BIN + " hook claude-code"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "notify-done"}]}]}}
        self.assertTrue(module.strip_hooks(doc, "claude-code"))
        self.assertEqual(doc["model"], "opus")
        self.assertEqual(doc["permissions"], {"allow": ["Bash"]})
        self.assertEqual(doc["hooks"]["PreToolUse"], [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/local/bin/audit"}]},
            {"matcher": "Edit", "hooks": [{"type": "command", "command": "prettier --check"}]}])
        self.assertEqual(doc["hooks"]["Stop"], [{"hooks": [{"type": "command", "command": "notify-done"}]}])

    def test_another_agents_hook_and_unusual_shapes_are_left_alone(self):
        doc = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "atuin hook codex"}]},
                                        "not-an-object", {"hooks": "not-a-list"}],
                         "Empty": [], "Odd": "not-a-list"}}
        snapshot = copy.deepcopy(doc)
        self.assertFalse(module.strip_hooks(doc, "claude-code"))
        self.assertEqual(doc, snapshot)
        self.assertFalse(module.strip_hooks({"hooks": {}}, "codex"))
        self.assertFalse(module.strip_hooks({"model": "opus"}, "codex"))


class ThreadCaptureTests(unittest.TestCase):
    def test_flips_capture_true_to_false_and_is_idempotent(self):
        src = 'search_mode = "daemon-fuzzy"\n\n[threads]\ncapture = true\n'
        out, changed = module.disable_thread_capture(src)
        self.assertTrue(changed)
        self.assertEqual(out, 'search_mode = "daemon-fuzzy"\n\n[threads]\ncapture = false\n')
        out2, changed2 = module.disable_thread_capture(out)
        self.assertFalse(changed2)
        self.assertEqual(out2, out)

    def test_adds_capture_false_when_threads_section_only_has_comments_or_is_empty(self):
        src = "[ui]\n# x\n\n[threads]\n# capture = true\n\n[other]\nkey = 1\n"
        out, changed = module.disable_thread_capture(src)
        self.assertTrue(changed)
        self.assertEqual(out, "[ui]\n# x\n\n[threads]\ncapture = false\n# capture = true\n\n[other]\nkey = 1\n")
        self.assertEqual(module.disable_thread_capture(out)[1], False)

    def test_appends_threads_section_when_missing(self):
        src = 'enter_accept = true\n'
        out, changed = module.disable_thread_capture(src)
        self.assertTrue(changed)
        self.assertEqual(out, 'enter_accept = true\n\n[threads]\ncapture = false\n')
        self.assertEqual(module.disable_thread_capture(out)[1], False)

    def test_handles_missing_trailing_newline_and_preserves_inline_comment(self):
        src = "[threads]\ncapture = true # default"
        out, changed = module.disable_thread_capture(src)
        self.assertTrue(changed)
        self.assertEqual(out, "[threads]\ncapture = false # default")
        self.assertEqual(module.disable_thread_capture(out)[1], False)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(os.path.join(self.home, ".codex"))

    def write(self, relative, content, mode=0o600):
        path = os.path.join(self.home, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(content)
        os.chmod(path, mode)
        return path

    def binary(self):
        return self.write(".atuin/bin/atuin", "#!/bin/sh\n", 0o755)

    def run_main(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(module.main(["atuin-agent-hooks.py", self.home]), 0)
        return out.getvalue()

    def test_strips_both_agent_configs_and_disables_thread_capture_keeping_permissions(self):
        self.binary()
        settings = self.write(".claude/settings.json", json.dumps({"model": "opus", "hooks": {
            "PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "atuin hook claude-code"}]}]}}))
        hooks = self.write(".codex/hooks.json", json.dumps(codex_doc("atuin hook codex", copies=4)), 0o644)
        cfg = self.write(".config/atuin/config.toml", "[daemon]\nenabled = true\n\n[threads]\ncapture = true\n", 0o640)
        output = self.run_main()
        self.assertIn("stripped .claude/settings.json", output)
        self.assertIn("stripped .codex/hooks.json", output)
        self.assertIn("disabled thread capture in .config/atuin/config.toml", output)
        self.assertEqual(json.load(open(settings)), {"model": "opus", "hooks": {}})
        self.assertEqual(json.load(open(hooks)), {"hooks": {}})
        self.assertIn("[threads]\ncapture = false\n", open(cfg).read())
        self.assertEqual(stat.S_IMODE(os.stat(settings).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(hooks).st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o640)
        self.assertEqual(self.run_main(), "")

    def test_creates_config_with_thread_capture_disabled_when_atuin_installed_without_config(self):
        self.binary()
        output = self.run_main()
        self.assertIn("created .config/atuin/config.toml", output)
        cfg = os.path.join(self.home, ".config/atuin/config.toml")
        self.assertEqual(open(cfg).read(), "[threads]\ncapture = false\n")
        self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)
        self.assertEqual(self.run_main(), "")

    def test_a_symlinked_config_keeps_the_link_and_updates_its_target(self):
        self.binary()
        target = self.write("dotfiles/claude-settings.json", json.dumps({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "atuin hook claude-code"}]}]}}))
        link = os.path.join(self.home, ".claude", "settings.json")
        os.symlink(target, link)
        cfg_target = self.write("dotfiles/atuin.toml", "[threads]\ncapture = true\n")
        os.makedirs(os.path.join(self.home, ".config", "atuin"), exist_ok=True)
        cfg_link = os.path.join(self.home, ".config", "atuin", "config.toml")
        os.symlink(cfg_target, cfg_link)
        self.run_main()
        self.assertTrue(os.path.islink(link))
        self.assertEqual(os.readlink(link), target)
        self.assertEqual(json.load(open(target)), {"hooks": {}})
        self.assertTrue(os.path.islink(cfg_link))
        self.assertEqual(os.readlink(cfg_link), cfg_target)
        self.assertEqual(open(cfg_target).read(), "[threads]\ncapture = false\n")

    def test_missing_or_malformed_configs_are_skipped_untouched(self):
        broken = self.write(".codex/hooks.json", "{not json")
        self.assertEqual(self.run_main(), "")
        self.assertEqual(open(broken).read(), "{not json")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config/atuin/config.toml")))


if __name__ == "__main__":
    unittest.main(buffer=True)
