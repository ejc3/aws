#!/usr/bin/env python3
"""codex-seed-thread [--from FILE] [<dir> ...]

Installed as /usr/local/bin/codex-seed-thread by codex-remote-control.tf, and run at boot for
every folder the boot launcher opened a tmux window for (fcvm-codex-seed.service on the metal
boxes, codex-seed@<user>.service on nextjs-dev). --from reads one folder per line.

Make sure the running Codex app-server (the remote-control daemon) has a thread whose cwd is
each <dir>, so the repository shows up in the Codex app. A directory that already has one is
left alone. Otherwise a thread is started there and seeded with ONE message, through
`codex app-server proxy` -- the same daemon and protocol the phone app uses, so the thread is an
interactive (app-listed) session, unlike `codex exec`, whose sessions the app does not list.

The welcome turn runs read-only with approvals off, then the seeder restores the settings
the daemon chose for this repository. Codex persists turn overrides as thread defaults.
"""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
import tempfile
import time
import uuid

CODEX = os.environ.get("CODEX_BIN") or os.path.expanduser("~/.local/bin/codex")
SEED = ("This thread was opened automatically so this repository appears in Codex. "
        "Reply with one short line saying you are ready, and take no other action.")
TURN_TIMEOUT = 300
ORIGINATOR = "fcvm_codex_seed"
WELCOME_POLICY = {"type": "readOnly", "networkAccess": False}


class Proxy:
    """JSON-RPC to the running daemon. `codex app-server proxy` bridges stdio to the daemon's
    control socket, which speaks WebSocket: one JSON message per text frame (a plain line of
    JSON gets no answer). Client frames are masked, as RFC 6455 requires."""

    def __init__(self):
        self.p = subprocess.Popen([CODEX, "app-server", "proxy"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.fd = self.p.stdout.fileno()
        self.pending = b""
        self.next_id = 0
        key = base64.b64encode(os.urandom(16)).decode()
        self.p.stdin.write(("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                            "Sec-WebSocket-Version: 13\r\n\r\n" % key).encode())
        self.p.stdin.flush()
        head = self._until(b"\r\n\r\n", 30)
        if not head.startswith(b"HTTP/1.1 101"):
            raise RuntimeError("app-server proxy refused the WebSocket upgrade: %r" % head[:80])

    def _fill(self, timeout):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return False
        chunk = os.read(self.fd, 65536)
        if not chunk:
            raise RuntimeError("app-server proxy closed: %s" % self.p.stderr.read()[-500:])
        self.pending += chunk
        return True

    def _until(self, marker, timeout):
        deadline = time.monotonic() + timeout
        while marker not in self.pending:
            if not self._fill(max(0.0, deadline - time.monotonic())) and time.monotonic() >= deadline:
                raise TimeoutError("no WebSocket handshake from the app-server")
        head, self.pending = self.pending.split(marker, 1)
        return head

    def _take(self, n, deadline):
        while len(self.pending) < n:
            if not self._fill(max(0.0, deadline - time.monotonic())) and time.monotonic() >= deadline:
                return None
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def _frame(self, opcode, payload):
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.p.stdin.write(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        self.p.stdin.flush()

    def send(self, msg):
        self._frame(0x1, json.dumps(msg).encode())

    def read(self, timeout):
        """One whole message, or None if nothing complete arrived within `timeout`."""
        deadline = time.monotonic() + timeout
        parts = []
        while True:
            h = self._take(2, deadline)
            if h is None:
                if parts:
                    raise TimeoutError("a WebSocket message stopped arriving mid-way")
                return None
            fin, opcode, n = h[0] & 0x80, h[0] & 0x0F, h[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2, deadline + 30))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8, deadline + 30))[0]
            payload = self._take(n, deadline + 30) if n else b""
            if opcode == 0x8:
                raise RuntimeError("app-server closed the connection")
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            parts.append(payload)
            if fin:
                return json.loads(b"".join(parts))

    def request(self, method, params, timeout=60):
        self.next_id += 1
        rid = self.next_id
        self.send({"id": rid, "method": method, "params": params})
        msg = self.wait(lambda m: m.get("id") == rid and "method" not in m, timeout)
        if "error" in msg:
            raise RuntimeError("%s failed: %s" % (method, msg["error"]))
        if "result" not in msg:
            raise RuntimeError("%s returned no result" % method)
        return msg["result"]

    def wait(self, pred, timeout):
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out waiting on the app-server")
            msg = self.read(left)
            if msg is None:
                continue
            if "method" in msg and "id" in msg:
                # A server->client request (an approval): not expected read-only with approvals
                # off. Decline rather than leave the turn hanging.
                self.send({"id": msg["id"], "result": {"decision": "decline"}})
                continue
            if pred(msg):
                return msg

    def close(self):
        try:
            self._frame(0x8, b"")
            self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


def thread_defaults(started):
    approval = started["approvalPolicy"]
    profile = started.get("activePermissionProfile")
    if profile is not None:
        # A named profile can contain rules its coarse sandbox representation cannot express.
        return {"approvalPolicy": approval, "permissions": profile["id"]}
    return {"approvalPolicy": approval, "sandboxPolicy": started["sandbox"]}


def record_pending(path, pending):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(pending, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def restore(px, tid, settings):
    result = px.request("thread/settings/update", {"threadId": tid, **settings})
    if not isinstance(result, dict):
        raise RuntimeError("thread/settings/update did not confirm restoration for %s" % tid)


def finish_welcome(px, cwd, path, pending):
    tid = pending["threadId"]
    current = px.request("thread/resume", {"threadId": tid})
    thread = current["thread"]
    # The shared daemon can report another connected client as originator. The thread
    # ID plus the unique user-message ID below identify the welcome we actually sent.
    if thread["id"] != tid or thread["cwd"] != cwd:
        raise RuntimeError("cannot verify ownership of welcome thread %s" % tid)
    turns = thread["turns"]
    if thread["status"]["type"] == "active" or any(t["status"] == "inProgress" for t in turns):
        raise RuntimeError("thread %s has an active turn; will retry permission restoration" % tid)
    # Only restore if the one user message is the one we submitted and its policy is still
    # in effect. A human may have used the thread or chosen different permissions meanwhile.
    if len(turns) == 1:
        users = [i.get("clientId") for i in turns[0]["items"] if i["type"] == "userMessage"]
        if (users == [pending["clientUserMessageId"]] and current.get("activePermissionProfile") is None
                and current["approvalPolicy"] == "never" and current["sandbox"] == WELCOME_POLICY):
            restore(px, tid, pending["settings"])
    path.unlink()


def recover(px, cwd, path):
    """Repair only the visible thread our interrupted invocation recorded for this repository."""
    pending = json.loads(path.read_text())
    tid = pending["threadId"]
    page = px.request("thread/list", {"cwd": cwd, "limit": 1, "includedThreadIds": [tid]})
    for thread in page["data"]:
        if thread["id"] == tid and thread.get("cwd") == cwd:
            finish_welcome(px, cwd, path, pending)
            return
    # Before its first turn the thread is invisible. Normal seeding below covers that crash
    # without reopening an archived thread or changing any other thread.
    path.unlink()


def seed(px, cwd):
    cwd = os.path.realpath(cwd)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "codex-seed-thread"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    stem = hashlib.sha256(os.fsencode(cwd)).hexdigest()
    with open(os.open(state / (stem + ".lock"), os.O_RDWR | os.O_CREAT, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = state / (stem + ".json")
        if path.exists():
            recover(px, cwd, path)
        if px.request("thread/list", {"cwd": cwd, "limit": 1})["data"]:
            print("codex-seed-thread: %s already has a thread" % cwd)
            return
        seed_new(px, cwd, path)


def seed_new(px, cwd, path):
    started = px.request("thread/start", {"cwd": cwd})
    tid = started["thread"]["id"]
    pending = {"threadId": tid, "settings": thread_defaults(started), "clientUserMessageId": str(uuid.uuid4())}
    record_pending(path, pending)
    try:
        turn = px.request("turn/start", {"threadId": tid, "clientUserMessageId": pending["clientUserMessageId"],
                                        "input": [{"type": "text", "text": SEED}],
                                        "approvalPolicy": "never", "sandboxPolicy": WELCOME_POLICY})["turn"]
        done = px.wait(lambda m: m.get("method") == "turn/completed"
                       and (m.get("params") or {}).get("threadId") == tid
                       and ((m["params"].get("turn") or {}).get("id") == turn["id"]), TURN_TIMEOUT)
        status = done["params"]["turn"]["status"]
        if status != "completed":
            raise RuntimeError("welcome turn for %s ended with %s" % (tid, status))
    finally:
        # Even a failed model turn can leave its sandbox on the thread. A lost RPC reply leaves
        # the marker in place so the next invocation can check what the daemon actually saved.
        finish_welcome(px, cwd, path, pending)
    try:
        px.request("thread/name/set", {"threadId": tid, "name": os.path.basename(cwd)})
    except Exception as e:  # a name is cosmetic
        print("codex-seed-thread: could not name %s: %s" % (tid, e))
    print("codex-seed-thread: %s seeded thread %s (turn %s)" % (cwd, tid, status))


def main(argv):
    dirs = []
    while argv:
        a = argv.pop(0)
        if a == "--from":
            with open(argv.pop(0)) as f:
                dirs += [line.strip() for line in f if line.strip() and not line.startswith("#")]
        else:
            dirs.append(a)
    missing = [d for d in dirs if not os.path.isdir(d)]
    for d in missing:
        print("codex-seed-thread: %s is not a directory, skipped" % d, file=sys.stderr)
    dirs = [d for d in dict.fromkeys(dirs) if d not in missing]
    if not dirs:
        print("codex-seed-thread: nothing to seed")
        return 0
    px = Proxy()
    try:
        px.request("initialize", {"clientInfo": {"name": ORIGINATOR, "title": "fcvm boot seed", "version": "1"},
                                  "capabilities": {"experimentalApi": True}})
        px.send({"method": "initialized"})
        failed = 0
        for d in dirs:
            try:
                seed(px, d)
            except Exception as e:
                failed += 1
                print("codex-seed-thread: %s: %s" % (d, e), file=sys.stderr)
        return 1 if failed else 0
    finally:
        px.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
