#!/usr/bin/env python3
"""Boot-time Codex seeding: every folder that gets a tmux window also gets a Codex thread.

The seeder (scripts/codex-seed-thread.py) is run for real against a fake `codex` whose
`app-server proxy` speaks the same thing the real daemon does over the proxy: a WebSocket
upgrade, then one JSON-RPC message per text frame. Nothing here touches a real daemon or model.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEEDER = ROOT / "scripts" / "codex-seed-thread.py"
CLAUDE_RC = (ROOT / "claude-remote-control.tf").read_text()
CODEX_RC = (ROOT / "codex-remote-control.tf").read_text()
NEXTJS = (ROOT / "nextjs-user-data.tf").read_text()

# The fake daemon. Threads live in a JSON file: {cwd: [thread ids]}.
FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, struct, sys
state_path = os.environ["FAKE_STATE"]
log = open(os.environ["FAKE_LOG"], "a")
if sys.argv[1:3] != ["app-server", "proxy"] or os.environ.get("FAKE_DOWN"):
    sys.exit(1)
rd, wr = sys.stdin.buffer, sys.stdout.buffer
head = b""
while b"\r\n\r\n" not in head:
    c = rd.read(1)
    if not c:
        sys.exit(0)
    head += c
assert b"Upgrade: websocket" in head
wr.write(b"HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: Upgrade\r\n\r\n"); wr.flush()

def recv():
    h = rd.read(2)
    if len(h) < 2:
        return None
    op, n = h[0] & 0x0F, h[1] & 0x7F
    assert h[1] & 0x80, "client frames must be masked"
    if n == 126: n = struct.unpack(">H", rd.read(2))[0]
    elif n == 127: n = struct.unpack(">Q", rd.read(8))[0]
    mask = rd.read(4)
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(rd.read(n)))
    return None if op == 0x8 else json.loads(data)

def send(msg):
    data = json.dumps(msg).encode()
    n = len(data)
    head = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + struct.pack(">H", n))
    wr.write(head + data); wr.flush()

threads = json.load(open(state_path)) if os.path.exists(state_path) else {}
settings_path = state_path + ".settings"
settings = json.load(open(settings_path)) if os.path.exists(settings_path) else {}
origin = os.environ.get("FAKE_THREAD_ORIGIN", "fcvm_codex_seed")

def summary(cwd, tid):
    return {"id": tid, "cwd": cwd, "originator": origin, "source": "vscode", "preview": "",
            "status": {"type": "idle"}, "turns": settings.get(tid, {}).get("turns", [])}

def save_settings():
    with open(settings_path, "w") as f:
        json.dump(settings, f)

while True:
    m = recv()
    if m is None:
        break
    method = m.get("method")
    log.write(method + " " + json.dumps(m.get("params", {})) + "\n"); log.flush()
    if "id" not in m:
        continue
    p = m.get("params") or {}
    if method == "initialize":
        experimental = p.get("capabilities", {}).get("experimentalApi", False)
        send({"id": m["id"], "result": {"userAgent": "fake"}})
    elif method == "thread/list":
        items = [summary(p["cwd"], t) for t in threads.get(p["cwd"], [])
                 if t in p.get("includedThreadIds", threads[p["cwd"]])]
        send({"id": m["id"], "result": {"data": items}})
    elif method == "thread/start":
        tid = "t%d" % (sum(len(v) for v in threads.values()) + 1)
        threads.setdefault(p["cwd"], []).append(tid)
        json.dump(threads, open(state_path, "w"))
        settings[tid] = {"sandbox": {"type": "dangerFullAccess"}, "approvalPolicy": "on-request",
                         "activePermissionProfile": json.loads(os.environ.get("FAKE_PROFILE", "null"))}
        save_settings()
        send({"id": m["id"], "result": {"thread": summary(p["cwd"], tid), **settings[tid]}})
    elif method == "thread/resume":
        tid = p["threadId"]
        cwd = next(c for c, ids in threads.items() if tid in ids)
        send({"id": m["id"], "result": {"thread": summary(cwd, tid), **settings[tid]}})
    elif method == "thread/turns/list":
        send({"id": m["id"], "result": {"data": settings[p["threadId"]].get("turns", []), "nextCursor": None}})
    elif method == "thread/settings/update":
        assert experimental
        if os.environ.get("FAKE_FAIL_RESTORE"):
            send({"id": m["id"], "error": {"message": "simulated failed settings update"}})
            continue
        cfg = settings[p["threadId"]]
        cfg["approvalPolicy"] = p["approvalPolicy"]
        if "permissions" in p:
            assert "sandboxPolicy" not in p
            cfg["activePermissionProfile"] = {"id": p["permissions"]}
        else:
            cfg["sandbox"] = p["sandboxPolicy"]
        save_settings()
        send({"id": m["id"], "result": {}})
    elif method == "turn/start":
        assert p.get("sandboxPolicy", {}).get("type") == "readOnly"
        assert p.get("approvalPolicy") == "never"
        status = os.environ.get("FAKE_STATUS", "completed")
        items = [{"type": "userMessage", "id": "message-1", "clientId": p["clientUserMessageId"],
                  "content": p["input"]}]
        settings[p["threadId"]].update(sandbox=p["sandboxPolicy"], approvalPolicy=p["approvalPolicy"],
                                       activePermissionProfile=None,
                                       turns=[{"id": "u1", "status": status, "items": items}])
        if os.environ.get("FAKE_OPERATOR_CHANGE"):
            settings[p["threadId"]].update(approvalPolicy="on-request", activePermissionProfile={"id": "my-restrictions"})
        save_settings()
        send({"id": m["id"], "result": {"turn": {"id": "u1", "status": "inProgress"}}})
        send({"method": "turn/started", "params": {"threadId": p["threadId"]}})
        send({"method": "turn/completed", "params": {"threadId": p["threadId"], "turn": {"id": "u1", "status": os.environ.get("FAKE_STATUS", "completed")}}})
    else:
        send({"id": m["id"], "result": {}})
'''


class SeederTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-codex-seed."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.codex = self.tmp / "codex"
        self.codex.write_text(FAKE_CODEX)
        self.codex.chmod(0o755)
        self.state, self.log = self.tmp / "threads.json", self.tmp / "log"
        self.log.touch()
        self.a, self.b = self.tmp / "repo-a", self.tmp / "repo-b"
        self.a.mkdir()
        self.b.mkdir()

    def run_seeder(self, *args, down=False, **overrides):
        env = dict(os.environ, CODEX_BIN=str(self.codex), FAKE_STATE=str(self.state), FAKE_LOG=str(self.log),
                   XDG_STATE_HOME=str(self.tmp / "state"), **overrides)
        if down:
            env["FAKE_DOWN"] = "1"
        return subprocess.run(["python3", str(SEEDER), *args], capture_output=True, text=True, env=env, timeout=60)

    def threads(self):
        return json.loads(self.state.read_text()) if self.state.exists() else {}

    def test_each_folder_gets_one_thread_with_one_seed_message(self):
        proc = self.run_seeder(str(self.a), str(self.b))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(self.threads()), sorted([str(self.a), str(self.b)]))
        log = self.log.read_text()
        self.assertEqual(log.count("turn/start "), 2)
        starts = [json.loads(l.split(" ", 1)[1]) for l in log.splitlines() if l.startswith("thread/start ")]
        self.assertEqual(starts, [{"cwd": str(self.a)}, {"cwd": str(self.b)}])
        actual = json.loads(Path(str(self.state) + ".settings").read_text())
        for settings in actual.values():
            self.assertEqual(settings["sandbox"], {"type": "dangerFullAccess"})
            self.assertEqual(settings["approvalPolicy"], "on-request")

    def test_restore_named_permissions_without_flattening_project_rules(self):
        proc = self.run_seeder(str(self.a), FAKE_PROFILE='{"id": "project-tools", "extends": ":workspace"}')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        updates = [json.loads(l.split(" ", 1)[1]) for l in self.log.read_text().splitlines()
                   if l.startswith("thread/settings/update ")]
        self.assertEqual(updates, [{"threadId": "t1", "permissions": "project-tools", "approvalPolicy": "on-request"}])

    def test_failed_restore_retries_same_thread_without_another_welcome_turn(self):
        failed = self.run_seeder(str(self.a), FAKE_FAIL_RESTORE="true")
        self.assertNotEqual(failed.returncode, 0)
        proc = self.run_seeder(str(self.a))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.threads(), {str(self.a): ["t1"]})
        self.assertEqual(self.log.read_text().count("turn/start "), 1)
        actual = json.loads(Path(str(self.state) + ".settings").read_text())["t1"]
        self.assertEqual(actual["sandbox"], {"type": "dangerFullAccess"})
        self.assertEqual(actual["approvalPolicy"], "on-request")

    def test_retry_waits_for_the_same_welcome_to_finish(self):
        self.assertNotEqual(self.run_seeder(str(self.a), FAKE_FAIL_RESTORE="true").returncode, 0)
        path = Path(str(self.state) + ".settings")
        actual = json.loads(path.read_text())
        actual["t1"]["turns"][0]["status"] = "inProgress"
        path.write_text(json.dumps(actual))
        self.log.write_text("")
        waiting = self.run_seeder(str(self.a))
        self.assertNotEqual(waiting.returncode, 0)
        self.assertNotIn("thread/settings/update ", self.log.read_text())
        actual["t1"]["turns"][0]["status"] = "completed"
        path.write_text(json.dumps(actual))
        done = self.run_seeder(str(self.a))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(path.read_text())["t1"]["sandbox"], {"type": "dangerFullAccess"})
        self.assertNotIn("turn/start ", self.log.read_text())

    def test_retry_leaves_a_replacement_user_turn_alone(self):
        self.assertNotEqual(self.run_seeder(str(self.a), FAKE_FAIL_RESTORE="true").returncode, 0)
        path = Path(str(self.state) + ".settings")
        actual = json.loads(path.read_text())
        actual["t1"]["turns"][0]["items"][0]["clientId"] = "user-turn"
        path.write_text(json.dumps(actual))
        self.log.write_text("")
        self.assertEqual(self.run_seeder(str(self.a)).returncode, 0)
        self.assertEqual(json.loads(path.read_text()), actual)
        self.assertNotIn("thread/settings/update ", self.log.read_text())

    def test_failed_welcome_still_restores_configured_permissions(self):
        failed = self.run_seeder(str(self.a), FAKE_STATUS="failed")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("failed", failed.stderr)
        actual = json.loads(Path(str(self.state) + ".settings").read_text())["t1"]
        self.assertEqual(actual["sandbox"], {"type": "dangerFullAccess"})
        self.assertEqual(actual["approvalPolicy"], "on-request")

    def test_preserves_permissions_changed_while_the_welcome_is_running(self):
        proc = self.run_seeder(str(self.a), FAKE_OPERATOR_CHANGE="true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        actual = json.loads(Path(str(self.state) + ".settings").read_text())["t1"]
        self.assertEqual(actual["activePermissionProfile"], {"id": "my-restrictions"})
        self.assertEqual(actual["approvalPolicy"], "on-request")
        self.assertNotIn("thread/settings/update ", self.log.read_text())

    def test_shared_daemon_client_name_can_differ_on_creation_and_recovery(self):
        # Remote control can persist another connected client's name on our own thread.
        failed = self.run_seeder(str(self.a), FAKE_FAIL_RESTORE="true", FAKE_THREAD_ORIGIN="phone")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("simulated failed settings update", failed.stderr)
        proc = self.run_seeder(str(self.a), FAKE_THREAD_ORIGIN="desktop")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.log.read_text().count("turn/start "), 1)
        actual = json.loads(Path(str(self.state) + ".settings").read_text())["t1"]
        self.assertEqual(actual["sandbox"], {"type": "dangerFullAccess"})
        self.assertEqual(actual["approvalPolicy"], "on-request")

    def test_retry_preserves_a_permission_changed_by_the_user(self):
        failed = self.run_seeder(str(self.a), FAKE_FAIL_RESTORE="true")
        self.assertNotEqual(failed.returncode, 0)
        path = Path(str(self.state) + ".settings")
        actual = json.loads(path.read_text())
        actual["t1"]["approvalPolicy"] = "on-request"
        path.write_text(json.dumps(actual))
        self.log.write_text("")
        self.assertEqual(self.run_seeder(str(self.a)).returncode, 0)
        self.assertEqual(json.loads(path.read_text()), actual)
        self.assertNotIn("thread/settings/update ", self.log.read_text())

    def test_a_folder_that_already_has_a_thread_is_left_alone(self):
        self.state.write_text(json.dumps({str(self.a): ["existing"]}))
        proc = self.run_seeder(str(self.a), str(self.b))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.threads()[str(self.a)], ["existing"])
        self.assertEqual(len(self.threads()[str(self.b)]), 1)
        self.assertIn("already has a thread", proc.stdout)

    def test_a_second_run_seeds_nothing(self):
        self.run_seeder(str(self.a))
        self.log.write_text("")
        proc = self.run_seeder(str(self.a))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("thread/start", self.log.read_text())

    def test_from_file_skips_missing_folders_and_comments(self):
        lst = self.tmp / "dirs"
        lst.write_text("# boot list\n%s\n\n%s\n%s\n" % (self.a, self.tmp / "gone", self.a))
        proc = self.run_seeder("--from", str(lst))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(list(self.threads()), [str(self.a)], "a duplicate line must not seed twice")
        self.assertIn("is not a directory, skipped", proc.stderr)

    def test_an_unreachable_daemon_fails_loudly(self):
        proc = self.run_seeder(str(self.a), down=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.threads(), {})


class WiringTests(unittest.TestCase):
    def test_both_boxes_install_the_same_seeder(self):
        self.assertIn('${file("${path.module}/scripts/codex-seed-thread.py")}', CODEX_RC)
        self.assertIn("${local.codex_seed_thread_install}", CLAUDE_RC)
        self.assertIn("${local.codex_seed_thread_install}", NEXTJS)

    def test_fcvm_seeds_exactly_the_folders_its_launcher_opened(self):
        self.assertIn('cp "$REPOS" "$STATE/repos"', CLAUDE_RC)
        unit = CLAUDE_RC.split("cat > /etc/systemd/system/fcvm-codex-seed.service <<'UNIT'", 1)[1].split("\nUNIT\n", 1)[0]
        self.assertIn("After=fcvm-claude-rc.service codex-rc@ubuntu.service", unit)
        self.assertIn("--from /home/ubuntu/.local/state/fcvm-claude/repos", unit)
        self.assertIn("codex login status", unit, "skip cleanly while Codex is not logged in")
        self.assertIn("systemctl start --no-block fcvm-codex-seed.service", CLAUDE_RC)
        timer = CLAUDE_RC.split("cat > /etc/systemd/system/fcvm-codex-seed.timer <<'TIMER'", 1)[1].split("\nTIMER\n", 1)[0]
        self.assertIn("OnUnitInactiveSec=15min", timer, "a boot while logged out must retry, not wait for a reboot")
        self.assertIn("systemctl enable --now fcvm-codex-seed.timer", CLAUDE_RC)
        self.assertIn("RemainAfterExit=yes", unit, "without it the timer would re-run a successful seed forever")

    def test_nextjs_seeds_only_ejc3_colton_and_connor(self):
        self.assertIn('nextjs_codex_seed_users = ["colton", "connor", "colin", "ejc3"]', NEXTJS)
        self.assertNotIn("skevh", NEXTJS.split("nextjs_codex_seed_users =", 1)[1].split("\n", 1)[0])
        self.assertIn('case " ${join(" ", local.nextjs_codex_seed_users)} " in *" $u "*)', NEXTJS)
        unit = NEXTJS.split("cat > /etc/systemd/system/codex-seed@.service <<'UNIT'", 1)[1].split("\nUNIT\n", 1)[0]
        self.assertIn("After=claude-rc@%i.service codex-rc@%i.service", unit)
        self.assertIn("--from /home/%i/.local/state/agents-start/dirs", unit)
        self.assertIn("User=%i", unit)

    def test_agents_start_records_every_folder_it_opens(self):
        start = NEXTJS.split("cat > /usr/local/bin/agents-start <<'AGENTS'", 1)[1].split("\nAGENTS\n", 1)[0]
        self.assertIn("printf '%s\\n' \"$WORKDIR\" > \"$DIRS_NEW\"", start)
        self.assertIn("printf '%s\\n' \"$XD\" >> \"$DIRS_NEW\"", start)
        self.assertIn('mv -f "$DIRS_NEW" "$DIRS_STATE/dirs"', start)


if __name__ == "__main__":
    unittest.main(buffer=True)
