#!/usr/bin/env python3
"""Exercise the real `ssh mac` / `ssh colton-mac` installer and OpenSSH's config parser without a live connection,
the Cloudflare and secrets wiring of both Macs, and the Mac-side connector setup script against stubbed ssh and aws."""

from pathlib import Path
import grp
import os
import plistlib
import pwd
import re
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "mac-ssh-client.tf").read_text()
TUNNEL = (ROOT / "macbook-ssh.tf").read_text()
COLTON = (ROOT / "colton-mac-ssh.tf").read_text()
COLIN_PC = (ROOT / "colin-pc-ssh.tf").read_text()
COLIN_MAC = (ROOT / "colin-mac-ssh.tf").read_text()
AIR = (ROOT / "air-ssh.tf").read_text()
MACRUN = (ROOT / "macrun-ssh.tf").read_text()
AIR_HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIH6WPhY+fY3rXS9ax+hrdB6VUDEOzjEhG4GYT15FCtS2"
COLIN_MAC_HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDGWKTmLcLRso4diFUNj+TKt/bMaEyRKCm1UWNCSDEmX"
COLIN_PC_HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILoueLCDZs2ZUj+FBJcE++RvLicN7v0rY9Nxvr9lEmp4"
CONNECTOR = ROOT / "scripts" / "mac-ssh-connector-setup.sh"
REMOTE_LOGIN_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAID1DlX7dlpsRWSQuPOHoiDxtiyZd7/W4I1toKoLi7zfL"
COLTON_HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHwu+CCNChdYQcpAVyCXMIkwoSP75e159hJk1a/tpOkO"
MINI_HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDYdgKiKL4C1d0sQT23eySkjw4xE9dTgmqpyIV7MQ7jY"


def mac_map():
    """local.mac_ssh_macs, read from the HCL."""
    body = re.search(r"\n  mac_ssh_macs = \{\n(.*?)\n  \}\n", SOURCE, re.S).group(1)
    macs = {}
    for alias, fields in re.findall(r"^    ([\w-]+) = \{\n(.*?)\n    \}", body, re.S | re.M):
        macs[alias] = {k: (v.strip('"') if v.startswith('"') else v == "true")
                       for k, v in re.findall(r"^\s+(\w+)\s*=\s*(\"[^\"]*\"|true|false)\s*$", fields, re.M)}
    return macs


def table():
    """mac_ssh_client_table, rendered the way the join in mac-ssh-client.tf renders it."""
    return "".join(f"{a} {m['hostname']} {m['user']} {m['host_key_alias']} {'yes' if m['make_key'] else 'no'} {m['host_key']}\n"
                   for a, m in mac_map().items())


SETUP = re.search(r"mac_ssh_client_setup = <<-MACSETUP\n(.*?)\nMACSETUP", SOURCE, re.S).group(1)
SETUP = SETUP.replace("${local.mac_ssh_client_table}", table()).replace("$${", "${")


class MacSshClient(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mac-ssh-client-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.ssh = self.home / ".ssh"
        self.ssh.mkdir(mode=0o700)
        self.config = self.ssh / "config"
        self.user = pwd.getpwuid(os.getuid()).pw_name
        self.group = grp.getgrgid(os.getgid()).gr_name
        # ssh expands ~ from the password database, not $HOME, so point the config's ~ at the temp home.
        self.setup = SETUP.replace("~/.ssh", str(self.ssh))
        self.chown = 'chown "$MAC_USER:$MAC_USER"', f'chown "{self.user}:{self.group}"'
        self.setup = self.setup.replace(*self.chown).replace(
            '-o "$MAC_USER" -g "$MAC_USER"', f'-o "{self.user}" -g "{self.group}"')
        # The test runs as the account already; root uses runuser to become it.
        self.setup = self.setup.replace('runuser -u "$MAC_USER" -- ', "")

    def install(self, secret="macbook-ssh-access", alias=None, check=True):
        env = dict(os.environ, MAC_USER=self.user, MAC_HOME=str(self.home), MAC_SECRET=secret)
        env.pop("MAC_ALIAS", None)
        script = "MAC_USER=$MAC_USER\nMAC_SECRET=$MAC_SECRET\n"
        if alias:
            script += f"MAC_ALIAS={alias}\n"
        result = subprocess.run(["bash", "-eu", "-c", script + self.setup], capture_output=True, text=True,
                                timeout=20, env=env)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def effective(self, alias):
        result = subprocess.run(["ssh", "-G", "-F", str(self.config), alias],
                                check=True, capture_output=True, text=True, timeout=5)
        return dict(line.split(" ", 1) for line in result.stdout.splitlines())

    def files(self):
        return {p.name: p.read_bytes() for p in self.ssh.iterdir()}

    def check_mac(self, secret="macbook-ssh-access"):
        mac = self.effective("mac")
        self.assertEqual((mac["hostname"], mac["port"]), ("macbook-ssh.cc-games.dev", "22"))
        self.assertIn("mac-access-proxy", mac["proxycommand"])
        self.assertEqual(mac["user"], "ejcampbell")
        self.assertEqual(mac["identityfile"], str(self.ssh / "to-mac"))
        self.assertEqual(mac["identitiesonly"], "yes")
        self.assertEqual(mac["hostkeyalias"], "ejs-macbook-pro-via-fcvm")
        self.assertEqual(mac["stricthostkeychecking"], "true")
        self.assertEqual(mac["userknownhostsfile"], str(self.ssh / "known_hosts.mac"))
        proxy = self.ssh / "mac-access-proxy"
        self.assertEqual(proxy.stat().st_mode & 0o777, 0o700)
        text = proxy.read_text()
        self.assertIn(f"--secret-id {secret} ", text, "each account reads its own service token")
        self.assertNotIn("@MAC_SECRET@", text)
        run = [l for l in text.splitlines() if "cloudflared access ssh" in l]
        self.assertEqual(len(run), 1)
        for flag in ("--secret", "--id", "--service-token"):
            self.assertNotIn(flag, run[0], "the token reaches cloudflared through its environment, never argv")
        # The old names are gone: ssh treats them as plain host names again.
        for old in ("macbook", "macbook-desktop"):
            config = self.effective(old)
            self.assertEqual(config["hostname"], old)
            self.assertNotIn("proxycommand", config)
            self.assertNotIn("proxyjump", config)
        known = (self.ssh / "known_hosts.mac").read_text().splitlines()
        self.assertEqual(known, [f"ejs-macbook-pro-via-fcvm ssh-ed25519 {REMOTE_LOGIN_KEY}"],
                         "only Remote Login's key is pinned")
        self.assertFalse((self.ssh / "to-mac").exists(), "EJ's key is never made by anything")

    def check_colton(self, secret="colton-mac-ssh-access-fcvm"):
        mac = self.effective("colton-mac")
        self.assertEqual((mac["hostname"], mac["port"], mac["user"]), ("colton-mac-ssh.cc-games.dev", "22", "colton"))
        self.assertIn(f"{self.ssh}/colton-mac-access-proxy", mac["proxycommand"])
        self.assertEqual(mac["identityfile"], str(self.ssh / "to-colton-mac"))
        self.assertEqual((mac["identitiesonly"], mac["hostkeyalias"], mac["stricthostkeychecking"]), ("yes", "colton-mac", "true"))
        self.assertEqual(mac["userknownhostsfile"], str(self.ssh / "known_hosts.colton-mac"))
        self.assertEqual((self.ssh / "known_hosts.colton-mac").read_text(), f"colton-mac {COLTON_HOST_KEY}\n")
        self.assertIn(f"--secret-id {secret} ", (self.ssh / "colton-mac-access-proxy").read_text())
        for name in ("config", "config.d-colton-mac", "known_hosts.colton-mac"):
            self.assertEqual((self.ssh / name).stat().st_mode & 0o777, 0o600, name)
        self.assertEqual((self.ssh / "colton-mac-access-proxy").stat().st_mode & 0o777, 0o700)

    def test_fresh_install_writes_one_alias(self):
        self.install()
        self.check_mac()
        for name in ("config", "config.d-mac", "known_hosts.mac"):
            self.assertEqual((self.ssh / name).stat().st_mode & 0o777, 0o600)
        managed = (self.ssh / "config.d-mac").read_text()
        self.assertEqual(re.findall(r"(?im)^\s*host\s+(.*)$", managed), ["mac"])
        # The installer's ~/.ssh is the temp home here (see setUp).
        self.assertEqual(self.config.read_text().splitlines()[0], f"Include {self.ssh}/config.d-mac")

    def test_an_unset_alias_is_mac_as_the_containers_snippet_relies_on(self):
        self.install(alias=None)
        self.check_mac()
        self.assertFalse((self.ssh / "config.d-colton-mac").exists())

    def test_each_account_gets_its_own_secret(self):
        self.install(secret="macbook-ssh-access-nextjs-ejc3")
        self.check_mac(secret="macbook-ssh-access-nextjs-ejc3")

    def test_migrates_fcvm_arms_old_files_and_stanzas(self):
        other = self.ssh / "config.d-devhop"
        other.write_text("Host fcvm-arm\n    HostName 203.0.113.10\n    User ubuntu\n")
        for old in ("config.d-mac-tunnels", "known_hosts.mac-tunnels", "macbook-access-proxy"):
            (self.ssh / old).write_text("old\n")
        original = (f"Include {self.ssh}/config.d-mac-tunnels\n\n"
                    f"Include {other}\n"
                    "Host *\n    User wrong-user\n"
                    "Host mac\n    Port 1111\n"
                    "Host macbook # old manual configuration\n    Port 9999\n"
                    "# GitHub runners\n"
                    "Host runner-host\n    HostName 192.0.2.1\n    Port 2200\n"
                    "\n"
                    "# The MacBook's desktop session, written by hand.\n"
                    "# Second line of its comment.\n"
                    "Host macbook-desktop\n    HostName 127.0.0.1\n    Port 22222\n    ProxyJump macbook\n"
                    "\n"
                    "# Keep me: the comment of the host after a retired one.\n"
                    "Host after-host\n    Port 2201\n")
        self.config.write_text(original)
        self.install()
        self.check_mac()
        for old in ("config.d-mac-tunnels", "known_hosts.mac-tunnels", "macbook-access-proxy"):
            self.assertFalse((self.ssh / old).exists(), old)
        self.assertEqual(self.effective("fcvm-arm")["hostname"], "203.0.113.10")
        self.assertEqual(self.effective("fcvm-arm")["user"], "ubuntu")
        self.assertEqual(self.effective("runner-host")["port"], "2200")
        self.assertEqual(self.effective("after-host")["port"], "2201")
        text = self.config.read_text()
        for gone in ("config.d-mac-tunnels", "Port 9999", "Port 1111", "Port 22222", "desktop session", "Second line"):
            self.assertNotIn(gone, text)
        for kept in ("# GitHub runners\nHost runner-host",
                     "# Keep me: the comment of the host after a retired one.\nHost after-host"):
            self.assertIn(kept, text)
        backups = [p for p in self.ssh.iterdir() if p.name.startswith("config.before-mac.")]
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), original)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
        before = self.files()
        self.install()
        self.assertEqual(self.files(), before, "a rerun changes nothing")

    def test_migrates_nextjs_ejc3s_hand_installed_aliases(self):
        (self.ssh / "config.d-macbook").write_text("Host macbook\n    Port 2222\n")
        self.config.write_text("Include config.d-mac\n\nHost mac\n    HostName 127.0.0.1\n    Port 2222\n")
        self.install(secret="macbook-ssh-access-nextjs-ejc3")
        self.check_mac(secret="macbook-ssh-access-nextjs-ejc3")
        self.assertFalse((self.ssh / "config.d-macbook").exists())
        self.assertNotIn("2222", self.config.read_text())
        self.assertNotIn("Include config.d-mac\n", self.config.read_text())

    def test_an_include_below_a_host_is_moved_to_the_top(self):
        self.config.write_text(f"Host *\n    User wrong-user\nInclude {self.ssh}/config.d-mac\n")
        self.install()
        self.assertEqual(self.config.read_text(), f"Include {self.ssh}/config.d-mac\n\nHost *\n    User wrong-user\n")
        self.check_mac()

    def test_a_users_forward_everything_default_does_not_reach_the_machines(self):
        # ssh's defaults are already no; what matters is an account's own `Host *` turning them on. The machine's block
        # comes first (its Include leads the config), and ssh takes the first value it reads.
        self.config.write_text("Host *\n    ForwardAgent yes\n    ForwardX11 yes\n")
        self.install()
        mac = self.effective("mac")
        self.assertEqual((mac["forwardagent"], mac["forwardx11"]), ("no", "no"))
        self.install(secret="colton-mac-ssh-access-fcvm", alias="colton-mac")
        colton = self.effective("colton-mac")
        self.assertEqual((colton["forwardagent"], colton["forwardx11"]), ("no", "no"))

    def test_colton_mac_makes_the_accounts_own_key_and_prints_only_its_public_half(self):
        result = self.install(secret="colton-mac-ssh-access-fcvm", alias="colton-mac")
        self.check_colton()
        key = self.ssh / "to-colton-mac"
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        public = (self.ssh / "to-colton-mac.pub").read_text().split()
        self.assertEqual(public[-3:], [self.user, "->", "colton-mac"])
        self.assertIn(" ".join(public[:2]), result.stdout)
        private = key.read_text()
        self.assertNotIn("PRIVATE KEY", result.stdout + result.stderr)
        self.assertNotIn(private.splitlines()[1], result.stdout + result.stderr)
        # An existing key is kept and not announced again.
        again = self.install(secret="colton-mac-ssh-access-fcvm", alias="colton-mac")
        self.assertEqual(key.read_text(), private)
        self.assertNotIn("made", again.stdout)

    def test_both_macs_on_one_account_settle_without_rewriting_each_other(self):
        (self.ssh / "config.d-devhop").write_text("Host fcvm-x86\n    HostName 192.0.2.10\n")
        self.config.write_text(f"Include {self.ssh}/config.d-devhop\n\n# runners\nHost runner-*\n    User ubuntu\n")
        self.install()
        self.install(secret="colton-mac-ssh-access-fcvm", alias="colton-mac")
        self.install()
        settled = self.files()
        self.install(secret="colton-mac-ssh-access-fcvm", alias="colton-mac")
        self.install()
        self.assertEqual(self.files(), settled, "neither installer rewrites the other's work")
        self.check_mac()
        self.check_colton()
        self.assertEqual(self.effective("fcvm-x86")["hostname"], "192.0.2.10")
        self.assertEqual(self.effective("runner-x")["user"], "ubuntu")
        self.assertEqual(len([p for p in self.ssh.iterdir() if p.name.startswith("config.before-mac.")]), 2)

    def test_colton_mac_takes_over_fcvm_arms_hand_installed_alias(self):
        # As set up by hand on 2026-10-19 for the temporary reverse tunnel.
        (self.ssh / "config.d-colton-mac").write_text("Host colton-mac\n    HostName 127.0.0.1\n    Port 2224\n")
        (self.ssh / "known_hosts.colton-mac").write_text(f"colton-mac {COLTON_HOST_KEY}\n")
        (self.ssh / "to-colton-mac").write_text("existing private key\n")
        original = (f"Include {self.ssh}/config.d-colton-mac\nInclude {self.ssh}/config.d-mac\n\n"
                    "Host runner-*\n    User ubuntu\n")
        self.config.write_text(original)
        self.install()
        self.install(secret="colton-mac-ssh-access-fcvm", alias="colton-mac")
        self.assertEqual(self.config.read_text(), original, "both Includes were already in place")
        self.check_colton()
        self.check_mac()
        self.assertEqual((self.ssh / "to-colton-mac").read_text(), "existing private key\n")

    def test_an_unknown_alias_fails_and_writes_nothing(self):
        result = self.install(alias="nobody-mac", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no Mac named 'nobody-mac'", result.stderr)
        self.assertEqual(self.files(), {})


class Wiring(unittest.TestCase):
    def test_the_map_pins_the_macs_the_mini_its_vms_and_colins_pc(self):
        macs = mac_map()
        self.assertEqual(sorted(macs), ["air", "ci-mac", "colin-mac", "colin-pc", "colton-mac", "mac", "macrun-06",
                                        "macrun-17", "mini", "skevh-mac"])
        self.assertEqual(macs["colin-mac"], {"hostname": "colin-mac-ssh.cc-games.dev", "user": "colincampbell",
                                             "host_key_alias": "colin-mac", "host_key": COLIN_MAC_HOST_KEY, "make_key": True})
        self.assertIn('colin_mac_ssh_hostname = "colin-mac-ssh.cc-games.dev"', COLIN_MAC)
        # The owner's MacBook Air logs in as the owner's own account, like `mac`, with a key made on each client.
        self.assertEqual(macs["air"], {"hostname": "air-ssh.cc-games.dev", "user": "ejcampbell",
                                       "host_key_alias": "air", "host_key": AIR_HOST_KEY, "make_key": True})
        self.assertIn('air_ssh_hostname = "air-ssh.cc-games.dev"', AIR)
        self.assertEqual(macs["mac"], {"hostname": "macbook-ssh.cc-games.dev", "user": "ejcampbell",
                                       "host_key_alias": "ejs-macbook-pro-via-fcvm",
                                       "host_key": f"ssh-ed25519 {REMOTE_LOGIN_KEY}", "make_key": False})
        self.assertEqual(macs["colton-mac"], {"hostname": "colton-mac-ssh.cc-games.dev", "user": "colton",
                                              "host_key_alias": "colton-mac", "host_key": COLTON_HOST_KEY, "make_key": True})
        self.assertIn('macbook_ssh_hostname = "macbook-ssh.cc-games.dev"', TUNNEL)
        self.assertIn('colton_mac_ssh_hostname = "colton-mac-ssh.cc-games.dev"', COLTON)
        self.assertEqual(macs["colin-pc"], {"hostname": "colin-pc-ssh.cc-games.dev", "user": "colin",
                                            "host_key_alias": "colin-pc", "host_key": COLIN_PC_HOST_KEY, "make_key": True})
        self.assertIn('colin_pc_ssh_hostname = "colin-pc-ssh.cc-games.dev"', COLIN_PC)
        self.assertEqual(macs["mini"], {"hostname": "mini-ssh.cc-games.dev", "user": "ejcampbell", "host_key_alias": "mini",
                                        "host_key": MINI_HOST_KEY, "make_key": True})
        self.assertIn('mini_ssh_hostname = "mini-ssh.cc-games.dev"', (ROOT / "mini-ssh.tf").read_text())
        # The mini's VMs log in as the guest's admin, through their own SSH routes (mac-vms.tf: "<vm>-mac-ssh.cc-games.dev").
        for vm in ("ci", "skevh"):
            self.assertEqual({k: macs[f"{vm}-mac"][k] for k in ("hostname", "user", "host_key_alias", "make_key")},
                             {"hostname": f"{vm}-mac-ssh.cc-games.dev", "user": "admin", "host_key_alias": f"{vm}-mac", "make_key": True})
            self.assertRegex(macs[f"{vm}-mac"]["host_key"], r"^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5[A-Za-z0-9+/]{48}$")
        self.assertIn('mac_ssh_pinned       = [for alias, m in local.mac_ssh_macs : alias if m.host_key != ""]', SOURCE)
        self.assertIn('mac_ssh_client_table = join("", [for alias, m in local.mac_ssh_macs : "${alias} ${m.hostname} '
                      '${m.user} ${m.host_key_alias} ${m.make_key ? "yes" : "no"} ${m.host_key}\\n" '
                      'if contains(local.mac_ssh_pinned, alias)])', SOURCE)

    def test_fcvm_arm_gets_the_macs_and_colins_pc_as_ubuntu_with_its_tokens_and_x86_does_not(self):
        source = (ROOT / "dev-user-data.tf").read_text()
        arm, x86 = source.split("  arm_user_data = <<-SCRIPT", 1)[1].split("  x86_user_data = <<-SCRIPT", 1)
        self.assertIn("\n${local.fcvm_mac_ssh_clients}\n", arm)
        self.assertNotIn("mac_ssh_client", x86)
        snippet = re.search(r"fcvm_mac_ssh_clients = <<-FCVMMACS\n(.*?)\nFCVMMACS", SOURCE, re.S).group(1)
        self.assertEqual(snippet, "${local.pc_bootstrap_account}\nMAC_USER=ubuntu\n${local.mac_cloudflared_install}\n"
                                  "install_mac_ssh_client() {\nMAC_ALIAS=\"$1\"\nMAC_SECRET=\"$2\"\n${local.mac_ssh_client_setup}\n}\n"
                                  "install_mac_ssh_client mac macbook-ssh-access\n"
                                  "install_mac_ssh_client colton-mac colton-mac-ssh-access-fcvm\n"
                                  "install_mac_ssh_client colin-pc colin-pc-ssh-access-fcvm\n"
                                  '%{if contains(local.mac_ssh_pinned, "colin-mac")~}\n'
                                  "install_mac_ssh_client colin-mac colin-mac-ssh-access-fcvm\n"
                                  "%{endif~}\n"
                                  '%{if contains(local.mac_ssh_pinned, "air")~}\n'
                                  "install_mac_ssh_client air air-ssh-access-fcvm\n"
                                  "%{endif~}\n"
                                  "%{for n in keys(local.macrun_ssh_units)~}\n"
                                  '%{if contains(local.mac_ssh_pinned, "macrun-${n}")~}\n'
                                  "install_mac_ssh_client macrun-${n} macrun-${n}-ssh-access-fcvm\n"
                                  "%{endif~}\n%{endfor~}\n"
                                  "install_mac_ssh_client mini mini-ssh-access-fcvm\n"
                                  "install_mac_ssh_client ci-mac mac-vm-ci-ssh-access-fcvm")
        # Rendered SSM association parameter must stay well below AWS SSM's 65,536-byte limit.
        rendered = (snippet.replace("${local.mac_ssh_client_setup}", SETUP)
                    .replace("${local.pc_bootstrap_account}", re.search(r"pc_bootstrap_account = <<-PCBOOT\n(.*?)\nPCBOOT", SOURCE, re.S).group(1))
                    .replace("${local.mac_cloudflared_install}", re.search(r"mac_cloudflared_install = <<-MACCFD\n(.*?)\nMACCFD", SOURCE, re.S).group(1)))
        self.assertLess(len(rendered.encode()), 25000, "fcvm_mac_ssh_clients must define the installer once to stay under SSM 64 KB")

    def test_a_daily_association_converges_the_running_fcvm_arm(self):
        assoc = SOURCE[SOURCE.index('resource "aws_ssm_association" "fcvm_mac_ssh_clients"'):]
        self.assertIn('schedule_expression = "rate(1 day)"', assoc)
        self.assertIn("values = [aws_instance.firecracker_dev[0].id]", assoc)
        commands = re.search(r'commands\s+= "(.*)"\n', assoc).group(1)
        self.assertIn("${local.fcvm_mac_ssh_clients}FCVMMACSSH", commands)
        self.assertIn('bash \\"$f\\" </dev/null', commands, "run by bash from a file, not by sh or from stdin")
        # Rendered with a stand-in snippet, the command runs under sh and reports the snippet's status.
        script = commands.encode().decode("unicode_escape").replace("${local.fcvm_mac_ssh_clients}", "echo ran; exit 3\n")
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout), (3, "ran\n"))

    def test_nextjs_dev_installs_mac_for_ejc3_only_and_colton_mac_for_colton_and_ejc3(self):
        source = (ROOT / "nextjs-user-data.tf").read_text()
        self.assertEqual(source.count("${local.mac_ssh_client_setup}"), 2)
        self.assertIn("if id ejc3 >/dev/null 2>&1; then\nMAC_USER=ejc3\nMAC_ALIAS=mac\nMAC_SECRET=macbook-ssh-access-nextjs-ejc3\n"
                      "${local.mac_cloudflared_install}\n${local.mac_ssh_client_setup}\nfi\n", source)
        self.assertIn('for MAC_USER in colton ejc3; do\nif id "$MAC_USER" >/dev/null 2>&1; then\nMAC_ALIAS=colton-mac\n'
                      'MAC_SECRET="colton-mac-ssh-access-nextjs-$MAC_USER"\nMAC_HOME="/home/$MAC_USER"\n'
                      "${local.mac_cloudflared_install}\n${local.mac_ssh_client_setup}\nfi\ndone\n", source)

    def test_the_connector_reads_the_nextjs_keys_from_the_containerized_box(self):
        # The containers' homes are on nextjs-ct, found by a tag it keeps through the cutover (its Name changes then).
        self.assertIn('Box = "nextjs-ct"', (ROOT / "nextjs-ct.tf").read_text())
        text = CONNECTOR.read_text()
        self.assertIn('--filters "Name=tag:$tag,Values=$val" Name=instance-state-name,Values=running', text)
        self.assertIn('running_instance "$REGION" Box nextjs-ct', text)
        self.assertIn('running_instance "$FCVM_REGION" Name fcvm-metal-arm', text)
        self.assertIn("FCVM_REGION=${FCVM_REGION:-us-east-2}", text)
        self.assertNotIn("tag:Name,Values=nextjs-dev", CONNECTOR.read_text())

    def test_the_containers_snippet_sets_user_alias_and_secret_per_call(self):
        # nextjs-ct (scripts/test-nextjs-ct-containers.py MacTests): provision runs it once per alias in users.<u>.macs.
        body = (ROOT / "nextjs-ct-user-data.tf").read_text().split("nextjs_ct_mac_ssh = <<-MACSSH\n", 1)[1].split("\nMACSSH\n", 1)[0]
        self.assertIn('MAC_USER="$1"\nMAC_ALIAS="$2"\nMAC_SECRET="$3"\n', body)
        self.assertIn('MAC_ALIAS="$${MAC_ALIAS:-mac}"', SOURCE)

    def test_the_pinned_cloudflared_is_checked_before_and_after_download(self):
        cfd = re.search(r"mac_cloudflared_install = <<-MACCFD\n(.*?)\nMACCFD", SOURCE, re.S).group(1)
        self.assertIn("${local.cloudflared_version}/cloudflared-linux-arm64", cfd)
        self.assertEqual(cfd.count("${local.cloudflared_sha256_linux_arm}"), 2)
        self.assertIn('"/home/$MAC_USER/.local/bin/cloudflared"', cfd)
        self.assertIn('PATH="$HOME/.local/bin:$PATH" exec cloudflared', SETUP)


class Cloudflare(unittest.TestCase):
    def test_the_route_ends_at_remote_login(self):
        services = re.findall(r'service\s*=\s*"(ssh://[^"]+)"', TUNNEL)
        self.assertEqual(services, ["ssh://127.0.0.1:22"])

    def test_access_admits_exactly_the_two_service_tokens_and_no_person(self):
        policy = re.search(r'resource "cloudflare_zero_trust_access_policy" "macbook_ssh_fcvm" \{(.*?)\n\}', TUNNEL, re.S).group(1)
        self.assertIn('decision         = "non_identity"', policy)
        tokens = re.findall(r"service_token = \{ token_id = cloudflare_zero_trust_access_service_token\.(\w+)\.id \}", policy)
        self.assertEqual(tokens, ["macbook_ssh_fcvm", "macbook_ssh_nextjs_ejc3"])
        self.assertNotRegex(policy, r"email|group|everyone|ip\s*=")

    def test_the_nextjs_token_is_readable_by_administration_and_nextjs_dev_only(self):
        readers = re.search(r"macbook_ssh_nextjs_readers = \[(.*?)\n  \]", TUNNEL, re.S).group(1)
        self.assertIn("aws_iam_role.nextjs_dev.arn", readers)
        self.assertNotIn("dev_server", readers)
        grant = re.search(r'resource "aws_iam_role_policy" "nextjs_dev_macbook_ssh" \{(.*?)\n\}', TUNNEL, re.S).group(1)
        self.assertIn("aws_secretsmanager_secret.macbook_ssh_access_nextjs_ejc3.arn", grant)
        self.assertNotIn("macbook_ssh_access.arn", grant)
        self.assertNotIn("macbook_ssh_tunnel", grant)


class ColtonCloudflare(unittest.TestCase):
    def resource(self, kind, name):
        return re.search(rf'resource "{kind}" "{name}" \{{(.*?)\n\}}', COLTON, re.S).group(1)

    def clients(self):
        body = re.search(r"colton_mac_ssh_clients = \{\n(.*?)\n  \}", COLTON, re.S).group(1)
        return {k: dict(re.findall(r'(\w+) = ("[^"]*"|[\w.]+)', v))
                for k, v in re.findall(r"^    ([\w-]+)\s+= \{ (.*) \}$", body, re.M)}

    def test_three_clients_each_with_its_own_token_and_secret(self):
        clients = self.clients()
        self.assertEqual(sorted(clients), ["fcvm", "nextjs-colton", "nextjs-ejc3"])
        self.assertEqual({k: (c["secret"], c["reader"]) for k, c in clients.items()}, {
            "fcvm": ('"colton-mac-ssh-access-fcvm"', "aws_iam_role.dev_server.arn"),
            "nextjs-colton": ('"colton-mac-ssh-access-nextjs-colton"', "aws_iam_role.nextjs_dev.arn"),
            "nextjs-ejc3": ('"colton-mac-ssh-access-nextjs-ejc3"', "aws_iam_role.nextjs_dev.arn"),
        })
        self.assertIn("for_each   = local.colton_mac_ssh_clients", self.resource("cloudflare_zero_trust_access_service_token", "colton_mac_ssh"))

    def test_the_route_ends_at_remote_login_and_the_connector_checks_access(self):
        config = self.resource("cloudflare_zero_trust_tunnel_cloudflared_config", "colton_mac_ssh")
        self.assertEqual(re.findall(r'service\s*=\s*"([^"]+)"', config), ["ssh://127.0.0.1:22", "http_status:404"])
        self.assertIn("required  = true", config)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.colton_mac_ssh.aud]", config)

    def test_access_admits_the_clients_tokens_and_the_owner(self):
        policy = self.resource("cloudflare_zero_trust_access_policy", "colton_mac_ssh_clients")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertIn("for k in sort(keys(local.colton_mac_ssh_clients)) : { service_token = { token_id = "
                      "cloudflare_zero_trust_access_service_token.colton_mac_ssh[k].id } }", policy)
        self.assertNotRegex(policy, r"email|group|everyone|ip\s*=")
        app = self.resource("cloudflare_zero_trust_access_application", "colton_mac_ssh")
        self.assertEqual(re.findall(r"id\s+= cloudflare_zero_trust_access_policy\.(\w+)\.id\n\s+precedence = (\d)", app),
                         [("browser_manager_owner", "1"), ("colton_mac_ssh_clients", "2")])
        self.assertIn("domain           = local.colton_mac_ssh_hostname", app)

    def test_the_connector_token_is_administration_only(self):
        admins = re.search(r"colton_mac_ssh_admins = \[(.*?)\n  \]", COLTON, re.S).group(1)
        self.assertNotIn("dev_server", admins)
        self.assertNotIn("nextjs_dev", admins)
        policy = self.resource("aws_secretsmanager_secret_policy", "colton_mac_ssh_tunnel")
        self.assertIn('"aws:PrincipalArn" = local.colton_mac_ssh_admins', policy)
        for grant in ("dev_server_colton_mac_ssh", "nextjs_dev_colton_mac_ssh"):
            self.assertNotIn("colton_mac_ssh_tunnel", self.resource("aws_iam_role_policy", grant))

    def test_each_access_secret_admits_administration_and_its_one_client(self):
        policy = self.resource("aws_secretsmanager_secret_policy", "colton_mac_ssh_access")
        self.assertIn('"aws:PrincipalArn" = concat(local.colton_mac_ssh_admins, [each.value.reader])', policy)
        fcvm = self.resource("aws_iam_role_policy", "dev_server_colton_mac_ssh")
        self.assertIn('Resource = aws_secretsmanager_secret.colton_mac_ssh_access["fcvm"].arn', fcvm)
        self.assertIn('"ec2:SourceInstanceARN" = local.fcvm_arm_active_instance_arn', fcvm)
        nextjs = self.resource("aws_iam_role_policy", "nextjs_dev_colton_mac_ssh")
        self.assertEqual(re.findall(r'colton_mac_ssh_access\["([\w-]+)"\]', nextjs), ["nextjs-colton", "nextjs-ejc3"])

    def test_the_dns_record_overrides_the_wildcard_for_the_tunnel(self):
        record = self.resource("cloudflare_dns_record", "colton_mac_ssh")
        self.assertIn("name    = local.colton_mac_ssh_hostname", record)
        self.assertIn('content = "${cloudflare_zero_trust_tunnel_cloudflared.colton_mac_ssh.id}.cfargotunnel.com"', record)


class ColinMacCloudflare(unittest.TestCase):
    def resource(self, kind, name):
        return re.search(rf'resource "{kind}" "{name}" \{{(.*?)\n\}}', COLIN_MAC, re.S).group(1)

    def clients(self):
        body = re.search(r"colin_mac_ssh_clients = \{\n(.*?)\n  \}", COLIN_MAC, re.S).group(1)
        return {k: dict(re.findall(r'(\w+) = ("[^"]*"|[\w.]+)', v))
                for k, v in re.findall(r"^    ([\w-]+)\s+= \{ (.*) \}$", body, re.M)}

    def test_three_clients_each_with_its_own_token_and_secret(self):
        clients = self.clients()
        self.assertEqual(sorted(clients), ["fcvm", "nextjs-colin", "nextjs-ejc3"])
        self.assertEqual({k: (c["secret"], c["reader"]) for k, c in clients.items()}, {
            "fcvm": ('"colin-mac-ssh-access-fcvm"', "aws_iam_role.dev_server.arn"),
            "nextjs-colin": ('"colin-mac-ssh-access-nextjs-colin"', "aws_iam_role.nextjs_dev.arn"),
            "nextjs-ejc3": ('"colin-mac-ssh-access-nextjs-ejc3"', "aws_iam_role.nextjs_dev.arn"),
        })
        self.assertIn("for_each   = local.colin_mac_ssh_clients", self.resource("cloudflare_zero_trust_access_service_token", "colin_mac_ssh"))

    def test_the_route_ends_at_remote_login_and_the_connector_checks_access(self):
        config = self.resource("cloudflare_zero_trust_tunnel_cloudflared_config", "colin_mac_ssh")
        self.assertEqual(re.findall(r'service\s*=\s*"([^"]+)"', config), ["ssh://127.0.0.1:22", "http_status:404"])
        self.assertIn("required  = true", config)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.colin_mac_ssh.aud]", config)

    def test_access_admits_the_clients_tokens_and_the_owner(self):
        policy = self.resource("cloudflare_zero_trust_access_policy", "colin_mac_ssh_clients")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertIn("for k in sort(keys(local.colin_mac_ssh_clients)) : { service_token = { token_id = "
                      "cloudflare_zero_trust_access_service_token.colin_mac_ssh[k].id } }", policy)
        self.assertNotRegex(policy, r"email|group|everyone|ip\s*=")
        app = self.resource("cloudflare_zero_trust_access_application", "colin_mac_ssh")
        self.assertEqual(re.findall(r"id\s+= cloudflare_zero_trust_access_policy\.(\w+)\.id\n\s+precedence = (\d)", app),
                         [("browser_manager_owner", "1"), ("colin_mac_ssh_clients", "2")])
        self.assertIn("domain           = local.colin_mac_ssh_hostname", app)

    def test_the_connector_token_is_administration_only(self):
        admins = re.search(r"colin_mac_ssh_admins = \[(.*?)\n  \]", COLIN_MAC, re.S).group(1)
        self.assertNotIn("dev_server", admins)
        self.assertNotIn("nextjs_dev", admins)
        policy = self.resource("aws_secretsmanager_secret_policy", "colin_mac_ssh_tunnel")
        self.assertIn('"aws:PrincipalArn" = local.colin_mac_ssh_admins', policy)
        self.assertNotIn("colin_mac_ssh_tunnel", self.resource("aws_iam_role_policy", "nextjs_dev_colin_mac_ssh"))
        self.assertNotIn("colin_mac_ssh_tunnel", (ROOT / "constellation-account.tf").read_text())

    def test_each_access_secret_admits_administration_and_its_one_client(self):
        policy = self.resource("aws_secretsmanager_secret_policy", "colin_mac_ssh_access")
        self.assertIn('"aws:PrincipalArn" = concat(local.colin_mac_ssh_admins, [each.value.reader])', policy)
        # fcvm-arm's read is a statement of assume-constellation-terraform, pinned to its instance (dev-server-role's
        # inline policies are near IAM's 10,240-character total, so no new policy of its own).
        self.assertNotIn('resource "aws_iam_role_policy" "dev_server_colin_mac_ssh"', COLIN_MAC)
        stmt = (ROOT / "constellation-account.tf").read_text().split('Sid    = "ReadTheMiniSshTokens"', 1)[1].split("}]", 1)[0]
        self.assertIn('aws_secretsmanager_secret.colin_mac_ssh_access["fcvm"].arn', stmt)
        self.assertIn('Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.constellation_applier_instance_arn } }', stmt)
        nextjs = self.resource("aws_iam_role_policy", "nextjs_dev_colin_mac_ssh")
        self.assertEqual(re.findall(r'colin_mac_ssh_access\["([\w-]+)"\]', nextjs), ["nextjs-colin", "nextjs-ejc3"])
        # The containers' grant lands only after every member's session policy denies the tokens it does not own.
        self.assertIn("depends_on = [aws_iam_policy.nextjs_ct_member]", nextjs)

    def test_the_dns_record_overrides_the_wildcard_for_the_tunnel(self):
        record = self.resource("cloudflare_dns_record", "colin_mac_ssh")
        self.assertIn("name    = local.colin_mac_ssh_hostname", record)
        self.assertIn('content = "${cloudflare_zero_trust_tunnel_cloudflared.colin_mac_ssh.id}.cfargotunnel.com"', record)




class AirCloudflare(unittest.TestCase):
    """The owner's MacBook Air (air-ssh.tf): Colin's Mac's shape, with the owner's two clients only."""

    def resource(self, kind, name):
        return re.search(rf'resource "{kind}" "{name}" \{{(.*?)\n\}}', AIR, re.S).group(1)

    def test_two_clients_each_with_its_own_token_and_secret(self):
        body = re.search(r"air_ssh_clients = \{\n(.*?)\n  \}", AIR, re.S).group(1)
        clients = {k: dict(re.findall(r'(\w+) = ("[^"]*"|[\w.]+)', v))
                   for k, v in re.findall(r"^    ([\w-]+)\s+= \{ (.*) \}$", body, re.M)}
        self.assertEqual({k: (c["secret"], c["reader"]) for k, c in clients.items()}, {
            "fcvm": ('"air-ssh-access-fcvm"', "aws_iam_role.dev_server.arn"),
            "nextjs-ejc3": ('"air-ssh-access-nextjs-ejc3"', "aws_iam_role.nextjs_dev.arn"),
        })
        # The owner's container token is denied to every member by the owner's one name pattern.
        owner_only = (ROOT / "nextjs-ct-user-data.tf").read_text()
        self.assertIn("secret:*-ssh-access-nextjs-ejc3-*", owner_only)
        self.assertTrue(clients["nextjs-ejc3"]["secret"].strip('"').endswith("-ssh-access-nextjs-ejc3"))

    def test_the_route_ends_at_remote_login_and_access_admits_only_the_tokens_and_the_owner(self):
        config = self.resource("cloudflare_zero_trust_tunnel_cloudflared_config", "air_ssh")
        self.assertEqual(re.findall(r'service\s*=\s*"([^"]+)"', config), ["ssh://127.0.0.1:22", "http_status:404"])
        self.assertIn("required  = true", config)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.air_ssh.aud]", config)
        policy = self.resource("cloudflare_zero_trust_access_policy", "air_ssh_clients")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertNotRegex(policy, r"email|group|everyone|ip\s*=")
        app = self.resource("cloudflare_zero_trust_access_application", "air_ssh")
        self.assertEqual(re.findall(r"id\s+= cloudflare_zero_trust_access_policy\.(\w+)\.id\n\s+precedence = (\d)", app),
                         [("browser_manager_owner", "1"), ("air_ssh_clients", "2")])

    def test_the_tokens_reach_only_administration_and_each_client(self):
        admins = re.search(r"air_ssh_admins = \[(.*?)\n  \]", AIR, re.S).group(1)
        self.assertNotIn("dev_server", admins)
        self.assertNotIn("nextjs_dev", admins)
        self.assertIn('"aws:PrincipalArn" = local.air_ssh_admins', self.resource("aws_secretsmanager_secret_policy", "air_ssh_tunnel"))
        nextjs = self.resource("aws_iam_role_policy", "nextjs_dev_air_ssh")
        self.assertEqual(re.findall(r'air_ssh_access\["([\w-]+)"\]', nextjs), ["nextjs-ejc3"])
        self.assertNotIn("air_ssh_tunnel", nextjs)
        self.assertIn("depends_on = [aws_iam_policy.nextjs_ct_member]", nextjs)
        stmt = (ROOT / "constellation-account.tf").read_text().split('Sid    = "ReadTheMiniSshTokens"', 1)[1].split("}]", 1)[0]
        self.assertIn('aws_secretsmanager_secret.air_ssh_access["fcvm"].arn', stmt)
        self.assertNotIn("air_ssh_tunnel", stmt)

    def test_the_connector_setup_knows_the_air_and_its_two_clients(self):
        text = CONNECTOR.read_text()
        block = text[text.index("  air)\n"):text.index("    ;;", text.index("  air)\n"))]
        self.assertIn("TUNNEL_SECRET=air-ssh-tunnel-token", block)
        self.assertIn('CLIENTS="fcvm:ubuntu nextjs:ejc3"', block)


class MacrunCloudflare(unittest.TestCase):
    """The leased MacRun Macs (macrun-ssh.tf): the Air's shape, once per Mac, with the owner's two clients only."""

    def resource(self, kind, name="macrun_ssh"):
        return re.search(rf'resource "{kind}" "{name}" \{{(.*?)\n\}}', MACRUN, re.S).group(1)

    def test_each_mac_has_its_own_route_and_the_client_map_names_it(self):
        units = dict(re.findall(r'"(\d+)" = "(macrun-unit-\d+)"', MACRUN.split("macrun_ssh_units = {", 1)[1].split("}", 1)[0]))
        self.assertEqual(units, {"06": "macrun-unit-06", "17": "macrun-unit-17"})
        macs = mac_map()
        for n in units:
            mac = macs[f"macrun-{n}"]
            self.assertEqual((mac["hostname"], mac["user"], mac["host_key_alias"], mac["make_key"]),
                             (f"macrun-{n}-ssh.cc-games.dev", "runner", f"macrun-{n}", True))
            self.assertRegex(mac["host_key"], r"^(ssh-ed25519 [A-Za-z0-9+/]{68})?$")
        self.assertIn('"macrun-${n}-ssh.cc-games.dev"', MACRUN)

    def test_the_route_ends_at_remote_login_and_access_admits_only_that_macs_tokens_and_the_owner(self):
        config = self.resource("cloudflare_zero_trust_tunnel_cloudflared_config")
        self.assertEqual(re.findall(r'service\s*=\s*"([^"]+)"', config), ["ssh://127.0.0.1:22", "http_status:404"])
        self.assertIn("required  = true", config)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.macrun_ssh[each.key].aud]", config)
        policy = self.resource("cloudflare_zero_trust_access_policy", "macrun_ssh_clients")
        self.assertIn('decision         = "non_identity"', policy)
        self.assertIn("if local.macrun_ssh_clients[k].unit == each.key", policy)
        self.assertNotRegex(policy, r"email|group|everyone|ip\s*=")
        app = self.resource("cloudflare_zero_trust_access_application")
        self.assertEqual(re.findall(r"id\s+= cloudflare_zero_trust_access_policy\.([\w.\[\]]+)\.id\n\s+precedence = (\d)", app),
                         [("browser_manager_owner", "1"), ("macrun_ssh_clients[each.key]", "2")])

    def test_the_tokens_reach_only_administration_and_each_client(self):
        readers = MACRUN.split("macrun_ssh_readers = {", 1)[1].split("\n  }\n", 1)[0]
        self.assertEqual(re.findall(r"([\w-]+)\s*= \{ reader = ([\w.]+)", readers),
                         [("fcvm", "aws_iam_role.dev_server.arn"), ("nextjs-ejc3", "aws_iam_role.nextjs_dev.arn")])
        # The owner's container token is denied to every member by the owner's one name pattern.
        self.assertIn("secret:*-ssh-access-nextjs-ejc3-*", (ROOT / "nextjs-ct-user-data.tf").read_text())
        self.assertIn('secret = "macrun-${n}-ssh-access-${box}"', MACRUN)
        admins = re.search(r"macrun_ssh_admins = \[(.*?)\n  \]", MACRUN, re.S).group(1)
        self.assertNotIn("dev_server", admins)
        self.assertNotIn("nextjs_dev", admins)
        self.assertIn('"aws:PrincipalArn" = local.macrun_ssh_admins', self.resource("aws_secretsmanager_secret_policy", "macrun_ssh_tunnel"))
        nextjs = self.resource("aws_iam_role_policy", "nextjs_dev_macrun_ssh")
        self.assertIn('if c.box == "nextjs-ejc3"]', nextjs)
        self.assertNotIn("macrun_ssh_tunnel", nextjs)
        self.assertIn("depends_on = [aws_iam_policy.nextjs_ct_member]", nextjs)
        stmt = (ROOT / "constellation-account.tf").read_text().split('Sid    = "ReadTheMiniSshTokens"', 1)[1].split("}, {", 1)[0]
        self.assertIn('aws_secretsmanager_secret.macrun_ssh_access[k].arn if c.box == "fcvm"', stmt)
        self.assertNotIn("macrun_ssh_tunnel", stmt)

    def test_the_connector_setup_knows_both_and_their_two_clients(self):
        text = CONNECTOR.read_text()
        block = text[text.index("  macrun-06 | macrun-17)\n"):text.index("    ;;", text.index("  macrun-06 | macrun-17)\n"))]
        self.assertIn("TUNNEL_SECRET=$ALIAS-ssh-tunnel-token", block)
        self.assertIn('CLIENTS="fcvm:ubuntu nextjs:ejc3"', block)
        self.assertIn('"macrun-${each.key}-ssh-tunnel-token"', MACRUN)


class ColinMacConnector(unittest.TestCase):
    def test_the_connector_setup_knows_colins_mac_and_its_three_clients(self):
        text = CONNECTOR.read_text()
        block = text[text.index("  colin-mac)\n"):text.index("    ;;", text.index("  colin-mac)\n"))]
        self.assertIn("TUNNEL_SECRET=colin-mac-ssh-tunnel-token", block)
        self.assertIn('CLIENTS="fcvm:ubuntu nextjs:colin nextjs:ejc3"', block)  # exactly colin-mac-ssh.tf's clients
        self.assertIn("LABEL=com.ccgames.colin-mac-ssh.cloudflared", block)
        self.assertIn('name                    = "colin-mac-ssh-tunnel-token"', COLIN_MAC)

class MacPoolDefault(unittest.TestCase):
    """scripts/claw-master-mac-setup.sh --default (owner, 2026-11-26): every Claude Code on the Mac uses the pool."""
    SCRIPT = ROOT / "scripts" / "claw-master-mac-setup.sh"

    def run_setup(self, *args):
        with tempfile.TemporaryDirectory() as home:
            # Stand-ins first on PATH: an ssh that resolves no address (so the script stops at fcvm-arm's address) and an
            # aws that fails, so no run of this test can reach a real box or account whatever the machine's ssh config.
            stub = Path(home) / "bin"
            stub.mkdir()
            for tool in ("ssh", "aws"):
                (stub / tool).write_text("#!/bin/sh\nexit 99\n")
                (stub / tool).chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "FCVM_HOST"}
            env.update(HOME=home, PATH=f"{stub}:{os.environ['PATH']}")
            return subprocess.run(["bash", str(self.SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)

    def test_default_is_the_only_option_and_is_parsed_before_anything_runs(self):
        for args in (("colin-mac", "--bogus"), ("colin-mac", "--default", "extra"), ("Colin-Mac",), ()):
            with self.subTest(args=args):
                r = self.run_setup(*args)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("usage: claw-master-mac-setup.sh ALIAS [--default]", r.stderr)
        for args in (("colin-mac",), ("colin-mac", "--default")):
            with self.subTest(args=args):
                r = self.run_setup(*args)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("no address for fcvm-metal-arm", r.stderr)  # past the arguments

    def test_default_runs_the_pinned_binarys_agent_install_against_the_open_listener(self):
        text = self.SCRIPT.read_text()
        step = text[text.index('if [ -n "$DEFAULT" ]; then'):]
        self.assertIn("AGENT_LISTEN=127.0.0.1:8445", text)
        self.assertIn('on_mac "PORT=$PORT LISTEN=$AGENT_LISTEN bash -s" <<\'DEFAULTMAC\'', step)
        self.assertIn('claw-master agent install --listen "$LISTEN" --open "127.0.0.1:$PORT" --ca "$D/ca.pem"', step)
        # It comes after the tunnel agent is loaded and the CA is installed, and never touches the Mac's login.
        self.assertLess(text.index("launchctl bootstrap \"gui/\\$uid\" \"\\$PLIST\""), text.index('if [ -n "$DEFAULT" ]; then'))
        self.assertNotIn("claude login", step)
        self.assertNotIn("--backup", step)

    def run_on_mac(self, tunnel, agent):
        """The script the Mac runs for --default, with curl, claw-master, plutil and sleep stubbed in ~/.local/bin."""
        text = self.SCRIPT.read_text()
        body = text.split("<<'DEFAULTMAC'\n", 1)[1].split("\nDEFAULTMAC\n", 1)[0]
        with tempfile.TemporaryDirectory() as home:
            bin_ = Path(home) / ".local" / "bin"
            bin_.mkdir(parents=True)
            log = Path(home) / "log"
            stubs = {
                # The tunnel check passes -x; the agent check passes the proxy only in the environment.
                "curl": f'printf "curl %s | HTTPS_PROXY=%s\\n" "$*" "${{HTTPS_PROXY:-}}" >> {log}\n'
                        f'case " $* " in *" -x "*) printf "%s" "{tunnel}";; *) printf "%s" "{agent}";; esac\n',
                "claw-master": f'printf "claw-master %s\\n" "$*" >> {log}\n',
                "plutil": 'printf "http://agent:s3cret-token@127.0.0.1:8445"\n',
                "sleep": ":\n",
            }
            for name, code in stubs.items():
                (bin_ / name).write_text("#!/bin/bash\n" + code)
                (bin_ / name).chmod(0o755)
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "PORT": "8444", "LISTEN": "127.0.0.1:8445"}
            r = subprocess.run(["bash", "-c", body], capture_output=True, text=True, env=env, timeout=30)
            return r, log.read_text() if log.exists() else ""

    def test_default_installs_only_after_the_tunnel_answers_and_keeps_the_token_off_argv(self):
        r, log = self.run_on_mac("200 401", "200 401")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = log.splitlines()
        self.assertIn("-x http://127.0.0.1:8444", lines[0])
        self.assertTrue(lines[1].startswith("claw-master agent install --listen 127.0.0.1:8445 --open 127.0.0.1:8444 --ca "), lines)
        # The agent check: the proxy (with its token) in curl's environment, never on its command line, never printed.
        self.assertTrue(lines[2].startswith("curl ") and "-x" not in lines[2].split(" | ")[0], lines)
        self.assertTrue(lines[2].endswith("HTTPS_PROXY=http://agent:s3cret-token@127.0.0.1:8445"), lines)
        self.assertNotIn("s3cret-token", "".join(l.split(" | ")[0] for l in lines))
        self.assertNotIn("s3cret-token", r.stdout + r.stderr)
        self.assertNotIn("uninstall", log)
        self.assertIn("through the agent: CONNECT and HTTP status 200 401", r.stdout)

    def test_default_never_installs_when_the_tunnel_does_not_answer(self):
        for tunnel in ("200 502", "000 000"):
            with self.subTest(tunnel=tunnel):
                r, log = self.run_on_mac(tunnel, "200 401")
                self.assertEqual(r.returncode, 1)
                self.assertIn("the Mac was not switched over", r.stderr)
                self.assertNotIn("claw-master", log)
                self.assertEqual(log.count("curl "), 10)  # retried, then given up

    def test_default_undoes_the_install_when_the_agent_does_not_reach_the_pool(self):
        r, log = self.run_on_mac("200 401", "200 503")
        self.assertEqual(r.returncode, 1)
        self.assertIn("undoing the install", r.stderr)
        self.assertEqual([l for l in log.splitlines() if l.startswith("claw-master")][-1], "claw-master agent uninstall")


class ConnectorScript(unittest.TestCase):
    """scripts/mac-ssh-connector-setup.sh end to end, with ssh, aws and the macOS tools stubbed."""

    TOKEN = "eyJhIjoiZXhhbXBsZS10b2tlbiJ9"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mac-connector-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"  # the Mac's and fcvm-arm's home alike: ssh runs commands locally here
        (self.home / ".ssh").mkdir(parents=True)
        (self.home / ".local/bin").mkdir(parents=True)
        self.stubs = root / "stubs"
        self.stubs.mkdir()
        self.argv_log = root / "argv.log"
        self.keys = {}
        for name in ("fcvm", "colton", "ejc3"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(root / name)], check=True)
            self.keys[name] = " ".join((root / f"{name}.pub").read_text().split()[:2])
        (self.home / ".ssh/to-colton-mac.pub").write_text(self.keys["fcvm"] + " fcvm-arm ubuntu -> colton-mac\n")
        self.nextjs = root / "nextjs"  # each nextjs-ct account's ~/.ssh/to-colton-mac.pub
        self.nextjs.mkdir()
        (self.nextjs / "colton.pub").write_text(self.keys["colton"] + " nextjs-dev colton -> colton-mac\n")
        (self.nextjs / "ejc3.pub").write_text(self.keys["ejc3"] + " x\n")
        self.offered = root / "offered"
        self.offered.write_text("publickey\n")
        self.dropin = root / "050-keys-only.conf"
        self.nosudo = root / "nosudo"
        bin_sum = re.search(r"^CFD_SHA256_DARWIN_ARM64_BIN=(\S+)$", CONNECTOR.read_text(), re.M).group(1)
        self.stub("ssh", f"""#!/usr/bin/env python3
import os, re, subprocess, sys
with open({str(self.argv_log)!r}, "a") as log:
    log.write(repr(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if "PreferredAuthentications=password,keyboard-interactive" in args:
    # The Remote Login check, run on the Mac: what sshd offers a client with no key.
    sys.stderr.write("debug1: Authentications that can continue: " + open({str(self.offered)!r}).read().strip() + "\\n")
    sys.exit(255)
i = 0
while args[i].startswith("-"):
    i += 2 if args[i] in ("-o", "-i", "-p") else 1
data = sys.stdin.buffer.read()
data = data.replace(b"export PATH=/usr/bin:/bin:/usr/sbin:/sbin", b"export PATH={self.stubs}:/usr/bin:/bin")
# The reload runs detached and can outlive the test, whose temp dir (and the stub with it) is gone by then; a bare
# `launchctl` would then fall through to the real one on a Mac and boot out the real connector of the same label (this
# unloaded the MacBook's own on 2026-11-14). Pinned to the stub's path, a late reload fails instead.
data = re.sub(rb"(?<![/\\w])launchctl ", b"{self.stubs}/launchctl ", data)  # each hop runs this stub again
sys.exit(subprocess.run(["bash", "-c", " ".join(args[i + 1:])], input=data).returncode)
""")
        self.stub("aws", f"""#!/bin/sh
echo "$*" >> {self.argv_log}
case "$1 $2" in
  "ec2 describe-instances") case "$*" in *"Name=tag:Box,Values=nextjs-ct "*) echo i-0123456789abcdef0 ;;
    *"Name=tag:Name,Values=fcvm-metal-arm "*) echo i-0fcfcfcfcfcfcfcf0 ;; *) echo None ;; esac ;;
  "ssm send-command") echo "cmd-$(echo "$*" | sed 's|.*--instance-ids ||; s| .*||')-$(echo "$*" | sed 's|.*cat /home/||; s|/.*||')" ;;
  "ssm wait") ;;
  "ssm get-command-invocation") c=$(echo "$*" | sed 's|.*--command-id cmd-||; s| .*||'); u=${{c#*-*-}}
    # fcvm-arm's ubuntu keeps its key in the shared test home; each nextjs-ct account has its own file.
    case "$c" in i-0fcfcfcfcfcfcfcf0-ubuntu) cat "{self.home}/.ssh/to-colton-mac.pub" 2>/dev/null ;; *) cat "{self.nextjs}/$u.pub" ;; esac ;;
  "secretsmanager get-secret-value") echo "{self.TOKEN}" ;;
  *) echo "unexpected aws $*" >&2; exit 1 ;;
esac
""")
        self.stub("uname", 'echo "Darwin arm64"')
        self.stub("shasum", f'echo "{bin_sum}  $3"')
        self.stub("plutil", "exit 0")
        self.stub("sudo", f'[ "$1 $2 $3" = "-n /usr/bin/tee /etc/ssh/sshd_config.d/050-keys-only.conf" ] && [ ! -e {self.nosudo} ] '
                          f'|| exit 1; cat > {self.dropin} && echo publickey > {self.offered}')
        self.stub("sleep", "exit 0")
        self.loaded = root / "loaded"
        self.stub("launchctl", f'case "$1" in print) [ -e {self.loaded} ] ;; *) echo "launchctl $*" >> {root}/launchctl.log; '
                               f'[ "$1" != bootstrap ] || touch {self.loaded} ;; esac')
        cfd = self.home / ".local/bin/cloudflared"
        cfd.write_text("#!/bin/sh\necho 'cloudflared version 2026.9.3'\n")
        cfd.chmod(0o755)
        self.launchctl = root / "launchctl.log"

    def stub(self, name, body):
        path = self.stubs / name
        path.write_text(body if body.startswith("#!") else f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def reloaded(self):
        """Whether the connector was reloaded: the reload runs detached, so wait for it a moment."""
        for _ in range(50):
            if self.launchctl.exists() and "launchctl bootstrap gui/" in self.launchctl.read_text():
                return True
            time.sleep(0.1)
        return False

    def run_setup(self, *args):
        env = {"HOME": str(self.home), "PATH": f"{self.stubs}:/usr/bin:/bin", "FCVM_KEY": "/nonexistent", "FCVM_HOST": "203.0.113.10"}
        return subprocess.run(["bash", str(CONNECTOR), *args], capture_output=True, text=True, timeout=60,
                              env=env, stdin=subprocess.DEVNULL)

    def test_first_run_over_the_bootstrap_tunnel_installs_everything(self):
        authorized = self.home / ".ssh/authorized_keys"
        bootstrap_line = self.keys["fcvm"] + " fcvm-arm ubuntu -> colton-mac"
        authorized.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIColtonsOwnKey0000000000000000000000000000 colton's own\n"
                              + bootstrap_line + "\n")
        result = self.run_setup("colton-mac", "--bootstrap-port", "2224")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        token = self.home / ".cloudflared/colton-mac-ssh.token"
        self.assertEqual(token.read_text().strip(), self.TOKEN)
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.TOKEN, self.argv_log.read_text(), "the token travels on stdin, never in argv")
        self.assertNotIn(self.TOKEN, result.stdout + result.stderr)
        self.assertIn("'-o', 'ProxyCommand=none', '-o', 'HostName=127.0.0.1', '-o', 'Port=2224', 'colton-mac'",
                      self.argv_log.read_text())
        self.assertIn("'-o', 'ForwardAgent=no', '-o', 'ForwardX11=no', '-o', 'ClearAllForwardings=yes'",
                      self.argv_log.read_text())
        # fcvm-metal-arm is discovered and SSM-queried in us-east-2 (Ohio), while nextjs-ct and Secrets Manager stay in us-west-1.
        aws_lines = self.argv_log.read_text().splitlines()
        self.assertTrue(any("ec2 describe-instances --region us-east-2" in l and "Values=fcvm-metal-arm" in l for l in aws_lines))
        self.assertTrue(any("ssm send-command --region us-east-2 --instance-ids i-0fcfcfcfcfcfcfcf0" in l for l in aws_lines))
        self.assertTrue(any("ec2 describe-instances --region us-west-1" in l and "Values=nextjs-ct" in l for l in aws_lines))
        self.assertTrue(any("ssm send-command --region us-west-1 --instance-ids i-0123456789abcdef0" in l for l in aws_lines))
        self.assertTrue(any("secretsmanager get-secret-value --region us-west-1 --secret-id colton-mac-ssh-tunnel-token" in l for l in aws_lines))
        plist = plistlib.loads((self.home / "Library/LaunchAgents/com.ccgames.colton-mac-ssh.cloudflared.plist").read_bytes())
        self.assertEqual(plist["ProgramArguments"], [f"{self.home}/.local/bin/cloudflared", "tunnel", "--no-autoupdate",
                                                     "--protocol", "http2",
                                                     "run", "--token-file", f"{self.home}/.cloudflared/colton-mac-ssh.token"])
        self.assertEqual((plist["Label"], plist["RunAtLoad"], plist["KeepAlive"]),
                         ("com.ccgames.colton-mac-ssh.cloudflared", True, True))
        self.assertTrue(self.reloaded())
        lines = authorized.read_text().splitlines()
        self.assertEqual(lines[0].split()[-1], "own", "the Mac's other keys are kept")
        block = lines[lines.index("# >>> colton-mac clients (managed by aws scripts/mac-ssh-connector-setup.sh) >>>") + 1:
                      lines.index("# <<< colton-mac clients <<<")]
        self.assertEqual(block, [bootstrap_line, self.keys["colton"] + " nextjs colton -> colton-mac",
                                 self.keys["ejc3"] + " nextjs ejc3 -> colton-mac"])
        self.assertEqual(sum(self.keys["fcvm"].split()[1] in line for line in lines), 1, "the bootstrap line is folded in")
        before = authorized.read_text()
        again = self.run_setup("colton-mac")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(authorized.read_text(), before, "a re-run changes nothing")

    def test_a_missing_client_key_stops_before_anything_is_installed(self):
        (self.home / ".ssh/to-colton-mac.pub").unlink()
        result = self.run_setup("colton-mac")
        self.assertEqual(result.returncode, 1)
        self.assertIn("has no single valid ~/.ssh/to-colton-mac.pub", result.stderr)
        self.assertFalse((self.home / ".cloudflared").exists())

    def test_remote_login_that_takes_passwords_gets_the_keys_only_drop_in(self):
        self.offered.write_text("publickey,password,keyboard-interactive\n")
        result = self.run_setup("colton-mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.dropin.read_text(), "PasswordAuthentication no\nKbdInteractiveAuthentication no\n")
        self.assertIn("Remote Login: publickey only", result.stdout)

    def test_a_password_for_sudo_stops_before_the_token_with_the_command_to_type(self):
        self.offered.write_text("publickey,password\n")
        self.nosudo.write_text("")
        result = self.run_setup("colton-mac")
        self.assertEqual(result.returncode, 1)
        self.assertIn("sudo tee /etc/ssh/sshd_config.d/050-keys-only.conf", result.stderr)
        self.assertFalse((self.home / ".cloudflared").exists())
        self.assertFalse((self.home / ".ssh/authorized_keys").exists())

    def test_a_key_file_with_more_than_one_line_is_refused(self):
        # Security review of #510: a .pub with an extra line could add a key, end the heredoc, or print escapes.
        bad = [self.keys["fcvm"] + "\n" + self.keys["colton"] + "\n",
               self.keys["fcvm"] + " a comment\n" + self.keys["colton"] + " second key\n",
               self.keys["fcvm"] + " c\nKEYS\nrm -rf ~\n",
               self.keys["fcvm"] + "\nKEYS\nrm -rf ~\n",
               self.keys["fcvm"] + "\r\n",
               "restrict " + self.keys["fcvm"] + "\n",
               self.keys["fcvm"] + "AA\n"]
        for text in bad:
            with self.subTest(text=text):
                (self.home / ".ssh/authorized_keys").unlink(missing_ok=True)
                (self.home / ".ssh/to-colton-mac.pub").write_text(text)
                result = self.run_setup("colton-mac")
                self.assertEqual(result.returncode, 1)
                self.assertIn("fcvm-arm ubuntu has no single valid", result.stderr)
                self.assertFalse((self.home / ".ssh/authorized_keys").exists())

    def test_one_nextjs_account_cannot_stand_in_for_another(self):
        # colton's file naming a second key "for ejc3" is colton's file with two lines: refused, whatever it says.
        (self.nextjs / "colton.pub").write_text(self.keys["colton"] + " colton\nejc3 " + self.keys["fcvm"] + "\n")
        result = self.run_setup("colton-mac")
        self.assertEqual(result.returncode, 1)
        self.assertIn("nextjs-ct colton has no single valid", result.stderr)
        log = self.argv_log.read_text()
        self.assertIn("cat /home/colton/.ssh/to-colton-mac.pub", log)
        self.assertEqual(log.count("cat /home/"), 2, "each account is read by its own command: fcvm-arm's, then colton's, "
                         "which failed before ejc3's was read")

    def test_bad_arguments(self):
        for args in [(), ("nobody-mac",), ("colton-mac", "--bootstrap-port"), ("colton-mac", "--bootstrap-port", "x"), ("colton-mac", "extra")]:
            with self.subTest(args=args):
                self.assertEqual(self.run_setup(*args).returncode, 2)

    OWNERS_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.ejcampbell.macbook-ssh.cloudflared</string>
  <key>ProgramArguments</key><array>
    <string>HOME/.local/bin/cloudflared</string><string>tunnel</string><string>--no-autoupdate</string><string>--protocol</string><string>http2</string>
    <string>run</string><string>--token-file</string><string>HOME/.cloudflared/macbook-ssh.token</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>15</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>HOME/Library/Logs/macbook-ssh/cloudflared.log</string>
  <key>StandardErrorPath</key><string>HOME/Library/Logs/macbook-ssh/cloudflared.log</string>
</dict></plist>
"""

    def owners_mac(self):
        """The MacBook as it was set up by hand (README "MacBook: Rebuilding from nothing"), read on 2026-10-19,
        with --protocol http2 added on 2026-12-19."""
        (self.home / ".ssh/to-mac.pub").write_text(self.keys["fcvm"] + " aws-fcvm-arm->mac-tunnel\n")
        (self.nextjs / "ejc3.pub").write_text(self.keys["ejc3"] + " dev->mac-tunnel\n")
        (self.home / ".ssh/authorized_keys").write_text(self.keys["fcvm"] + " aws-fcvm-arm->mac-tunnel\n"
                                                        + self.keys["ejc3"] + " dev->mac-tunnel\n")
        agent = self.home / "Library/LaunchAgents/com.ejcampbell.macbook-ssh.cloudflared.plist"
        agent.parent.mkdir(parents=True)
        agent.write_text(self.OWNERS_PLIST.replace("HOME", str(self.home)))
        (self.home / ".cloudflared").mkdir()
        (self.home / ".cloudflared/macbook-ssh.token").write_text(self.TOKEN + "\n")
        self.loaded.write_text("")
        return agent

    def test_the_macbook_is_rewritten_unchanged_and_nothing_reloads(self):
        agent = self.owners_mac()
        token = self.home / ".cloudflared/macbook-ssh.token"
        token.chmod(0o644)  # drifted, e.g. after a restore
        ak = self.home / ".ssh/authorized_keys"
        result = self.run_setup("mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(token.stat().st_mode & 0o777, 0o600, "an unchanged token still gets its mode back")
        ak.chmod(0o664)  # now its content is current: a rerun must still repair the mode sshd's StrictModes checks
        result = self.run_setup("mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(ak.stat().st_mode & 0o777, 0o600, "an unchanged authorized_keys still gets its mode back")
        self.assertEqual(agent.read_text(), self.OWNERS_PLIST.replace("HOME", str(self.home)), "its LaunchAgent, byte for byte")
        self.assertIn("connector: unchanged and loaded; not reloaded", result.stdout)
        self.assertIn("token unchanged", result.stdout)
        self.assertFalse(self.reloaded())
        self.assertFalse((self.home / "Library/LaunchAgents/com.ccgames.mac-ssh.cloudflared.plist").exists())
        # Who can log in is unchanged: the same two keys, now in the managed block.
        keys = [l.split()[1] for l in (self.home / ".ssh/authorized_keys").read_text().splitlines() if l.startswith("ssh-")]
        self.assertEqual(keys, [self.keys["fcvm"].split()[1], self.keys["ejc3"].split()[1]])
        log = self.argv_log.read_text()
        self.assertIn("cat /home/ejc3/.ssh/to-mac.pub", log)
        self.assertNotIn("/home/colton/", log, "colton is no client of the MacBook")
        self.assertIn("--secret-id macbook-ssh-tunnel-token", log)

    def test_a_new_token_reloads_the_connector_in_the_background(self):
        self.owners_mac()
        (self.home / ".cloudflared/macbook-ssh.token").write_text("an old token\n")
        result = self.run_setup("mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("its token changed", result.stdout)
        self.assertTrue(self.reloaded())
        self.assertEqual((self.home / ".cloudflared/macbook-ssh.token").read_text().strip(), self.TOKEN)
        flag = self.home / ".cloudflared/macbook-ssh.token.changed"
        for _ in range(50):  # removed by the detached reload, once it has bootstrapped
            if not flag.exists():
                break
            time.sleep(0.1)
        self.assertFalse(flag.exists())

    def test_a_failed_reload_keeps_the_token_flag_so_the_next_run_retries(self):
        self.owners_mac()
        (self.home / ".cloudflared/macbook-ssh.token").write_text("an old token\n")
        self.stub("launchctl", f'case "$1" in print) [ -e {self.loaded} ] ;; bootstrap) echo "launchctl $*" >> {self.launchctl}; exit 5 ;; '
                               f'*) echo "launchctl $*" >> {self.launchctl} ;; esac')
        result = self.run_setup("mac")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.reloaded(), "the reload was attempted")
        time.sleep(0.5)
        self.assertTrue((self.home / ".cloudflared/macbook-ssh.token.changed").exists())
        result = self.run_setup("mac")
        self.assertIn("its token changed", result.stdout, "so the next run reloads again")

    def test_each_macs_clients_are_the_accounts_terraform_gives_its_alias(self):
        text = CONNECTOR.read_text()
        mac = text.split("  mac)\n", 1)[1].split(";;", 1)[0]
        self.assertIn('CLIENTS="fcvm:ubuntu nextjs:ejc3"', mac)
        self.assertIn("TUNNEL_SECRET=macbook-ssh-tunnel-token", mac)
        self.assertIn('name                    = "macbook-ssh-tunnel-token"', TUNNEL)
        nextjs = (ROOT / "nextjs-user-data.tf").read_text()
        self.assertIn("MAC_USER=ejc3\nMAC_ALIAS=mac\n", nextjs)
        self.assertIn("for MAC_USER in colton ejc3; do", nextjs)

    def test_pins_match_the_other_mac_script(self):
        other = (ROOT / "scripts/claw-master-mac-setup.sh").read_text()
        for name in ("CFD_VERSION", "CFD_SHA256_DARWIN_ARM64_TGZ", "CFD_SHA256_DARWIN_ARM64_BIN"):
            pin = re.compile(rf"^{name}=(\S+)$", re.M)
            self.assertEqual(pin.search(CONNECTOR.read_text()).group(1), pin.search(other).group(1), name)

    def test_its_clients_are_the_ones_terraform_issues_tokens_to(self):
        text = CONNECTOR.read_text()
        self.assertIn('CLIENTS="fcvm:ubuntu nextjs:colton nextjs:ejc3"', text)
        self.assertIn("TUNNEL_SECRET=colton-mac-ssh-tunnel-token", text)
        self.assertIn('name                    = "colton-mac-ssh-tunnel-token"', COLTON)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
