#!/usr/bin/env python3
"""opencode with DeepSeek on Bedrock on the metal boxes and in the nextjs-ct containers (dev-user-data.tf).

opencode's Bedrock provider walks the AWS credential chain only when it sees a profile, keys, a
bearer token, a web identity or container credentials -- never for an EC2 instance role -- so on
the metal boxes it asked for a key. The opencode() function in the managed ~/.zshrc names the
[default] profile, which makes the chain reach the instance role. This runs that exact function
text (it is bash-compatible) against a fake `opencode`, and pins the install and the default
config. Offline.
"""
import os
import json
import sys
import types
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USER_DATA = (ROOT / "dev-user-data.tf").read_text()
IAM = (ROOT / "dev-instance-common.tf").read_text()
AI = (ROOT / "dev-ai-services.tf").read_text()
CT = (ROOT / "nextjs-ct-user-data.tf").read_text()
PROVISION = (ROOT / "scripts/nextjs-ct/ct/provision").read_text()


def user_setup():
    return USER_DATA.split("opencode_user_setup = <<-OPENCODE", 1)[1].split("\nOPENCODE\n", 1)[0]


def function_text():
    m = re.search(r"^opencode\(\) \{\n.*?^\}\n", USER_DATA, re.S | re.M)
    assert m, "opencode() missing from the managed ~/.zshrc"
    return m.group().replace("$${", "${")  # Terraform's escape: the managed ~/.zshrc gets ${


class OpencodeWebTests(unittest.TestCase):
    def launch(self, aws_body="printf test-inference-key"):
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            (root / ".local/bin").mkdir(parents=True)
            (root / ".opencode/bin").mkdir(parents=True)
            aws = root / ".local/bin/aws"
            aws.write_text("#!/bin/bash\n" + aws_body + "\n")
            aws.chmod(0o755)
            binary = root / ".opencode/bin/opencode"
            binary.write_text('#!/bin/bash\npython3 -c \'import os,json,sys; print(json.dumps({"key":os.environ.get("ABLIT_KEY"), "profile":os.environ.get("AWS_PROFILE"), "args":sys.argv[1:]}))\' "$@"\n')
            binary.chmod(0o755)
            result = subprocess.run(["bash", str(ROOT / "scripts/nextjs-ct/ct/opencode-web")],
                                    env={"HOME": home}, capture_output=True, text=True)
            return result

    def test_the_shared_server_gets_the_key_only_through_its_environment(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data, {"key": "test-inference-key", "profile": "default", "args": ["serve", "--service"]})
        self.assertNotIn("test-inference-key", result.stderr)

    def test_a_failed_or_empty_secret_read_never_starts_a_server(self):
        for body in ("exit 42", "true", "printf None"):
            with self.subTest(body=body):
                result = self.launch(body)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_configured_accounts_enable_the_service_without_overwriting_model_or_password(self):
        web = PROVISION.split("# Each account configured in opencode_web_users", 1)[1].split("/usr/local/bin/user-agents-seed", 1)[0]
        self.assertIn('.opencode_web_users[$u] != null or .opencode_web.user == $u', web)
        self.assertIn('/usr/local/bin/opencode-web-setup "$U"', web)
        setup = (ROOT / "scripts/nextjs-ct/ct/opencode-web-setup").read_text()
        self.assertIn('systemctl enable --now "opencode-web@$U.service"', setup)
        self.assertIn('systemctl enable --now "opencode-web-proxy@$U.service"', setup)
        self.assertIn('service set hostname 127.0.0.1', setup)
        self.assertIn('opencode-seed@$U.timer', setup)
        self.assertNotIn("service set password", web)
        self.assertNotIn("opencode.json", web)
        unit = (ROOT / "scripts/nextjs-ct/ct/units/opencode-web@.service").read_text()
        self.assertIn("User=%i", unit)
        self.assertIn("ExecStartPre=/home/%i/.opencode/bin/opencode service stop", unit)
        self.assertIn("Restart=on-failure", unit)

    def test_every_exact_host_has_its_own_access_gate_before_setup_is_published(self):
        web = (ROOT / "opencode-web.tf").read_text()
        self.assertRegex(web, r'hostname\s*= "opencode\.\$\{local.nextjs_domain\}"')
        self.assertRegex(web, r'user\s*= one\(local.nextjs_ct_owners\)')
        self.assertIn("domain           = local.opencode_web.hostname", web)
        self.assertIn("include          = [{ email = { email = local.browser_manager_owner } }]", web)
        self.assertIn("policies = [{ id = cloudflare_zero_trust_access_policy.opencode_web_owner.id, precedence = 1 }]", web)
        self.assertIn('hostname   = "opencode-${u}.${local.nextjs_domain}"', web)
        self.assertIn("distinct([local.browser_manager_owner, local.nextjs_user_emails[each.key]])", web)
        self.assertIn('try(coalesce(local.nextjs_user_emails[u]), "") != ""', web)
        self.assertNotIn('coalesce(try(', web)
        self.assertNotIn('coalesce(try(', (ROOT / "people.tf").read_text())
        self.assertIn("policies = [{ id = cloudflare_zero_trust_access_policy.opencode_web_member[each.key].id, precedence = 1 }]", web)
        self.assertNotIn('decision         = "bypass"', web)
        self.assertNotIn("cc_games_service", web)
        self.assertIn("local.opencode_web_route_access", CT)
        obj = CT.split('resource "aws_s3_object" "nextjs_ct_user_data" {', 1)[1]
        self.assertIn("cloudflare_zero_trust_access_application.opencode_web,", obj)
        self.assertIn("cloudflare_zero_trust_access_application.opencode_web_member,", obj)

    def test_opencode_seed_users_match_owner_request(self):
        nextjs = (ROOT / "nextjs-user-data.tf").read_text()
        self.assertIn('nextjs_opencode_seed_users = ["colton", "connor", "ejc3"]', nextjs)


class OpencodeProxyTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "scripts/nextjs-ct/ct/opencode-web-proxy"
        self.proxy = types.ModuleType("opencode_web_proxy")
        exec(compile(path.read_text(), str(path), "exec"), self.proxy.__dict__)
        self.spec = {"hostname": "opencode.example.com", "port": 49374, "proxy_port": 49375}

    def test_browser_access_uses_the_private_upstream_and_rejects_other_origins_and_sources(self):
        conf = self.proxy.configuration(self.spec, "example-password", "10.88.3.1", Path("/run/private-proxy"))
        self.assertIn("proxy_pass http://127.0.0.1:49374;", conf)
        self.assertIn('proxy_set_header Authorization "Basic ', conf)
        self.assertIn('map $http_origin $origin_allowed { default 0; \'\' 1; "https://opencode.example.com" 1; }', conf)
        self.assertIn("allow 10.88.3.1;", conf)
        self.assertIn("deny all;", conf)
        self.assertIn("proxy_buffering off;", conf)
        self.assertIn("proxy_set_header Upgrade $http_upgrade;", conf)
        self.assertNotIn("auth_token", conf)
        self.assertNotIn("sub_filter", conf)

    def test_invalid_configuration_never_becomes_nginx_directives(self):
        for change in ({"hostname": 'example.com;bad'}, {"port": 80}, {"proxy_port": 49374}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.proxy.configuration({**self.spec, **change}, "example-password", "10.88.3.1", Path("/run/private"))
        with self.assertRaises(ValueError):
            self.proxy.configuration(self.spec, "", "10.88.3.1", Path("/run/private"))

    def test_loopback_only_proxy_binds_and_allows_loopback_only(self):
        spec = {**self.spec, "hostname": "opencode-fcvm.example.com", "loopback_only": True}
        conf = self.proxy.configuration(spec, "example-password", None, Path("/run/private-proxy"))
        self.assertIn("listen 127.0.0.1:49375;", conf)
        self.assertIn("allow 127.0.0.1;\n        deny all;", conf)
        self.assertNotIn("10.88.", conf)
        self.assertIn('map $http_origin $origin_allowed { default 0; \'\' 1; "https://opencode-fcvm.example.com" 1; }', conf)

    def test_spec_lookup_selects_only_that_account_and_rejects_others(self):
        cfg = {
            "opencode_web": {"hostname": "opencode.example.com", "user": "ejc3", "port": 49374, "proxy_port": 49375},
            "opencode_web_users": {
                "ejc3": {"hostname": "opencode.example.com", "port": 49374, "proxy_port": 49375},
                "colton": {"hostname": "opencode-colton.example.com", "port": 49374, "proxy_port": 49375},
            },
        }
        self.assertEqual(self.proxy.spec_for_user(cfg, "colton")["hostname"], "opencode-colton.example.com")
        self.assertEqual(self.proxy.spec_for_user(cfg, "ejc3")["hostname"], "opencode.example.com")
        with self.assertRaises(ValueError):
            self.proxy.spec_for_user(cfg, "stranger")

    def test_expired_access_session_worker(self):
        subprocess.run(["node", str(ROOT / "scripts/test-opencode-access-worker.cjs")], check=True)


class OpencodeSeedSessionTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "scripts/nextjs-ct/ct/opencode-seed-session"
        self.seeder = types.ModuleType("opencode_seed_session")
        exec(compile(path.read_text(), str(path), "exec"), self.seeder.__dict__)

    def test_default_title_prefers_tmux_window_and_disambiguates_short_worktree_leaves(self):
        self.assertEqual(
            self.seeder.default_title("/home/connor/starfall-arena", {"/home/connor/starfall-arena": "*Connor* Starfall Arena"}),
            "*Connor* Starfall Arena",
        )
        self.assertEqual(self.seeder.default_title("/home/ejc3/wt-foo.abc/w", {}), "wt-foo.abc/w")
        self.assertEqual(self.seeder.default_title("/home/colton/colton-games", {}), "colton-games")

    def test_seeding_is_idempotent_and_authenticates_against_loopback(self):
        import base64
        import http.server
        import threading
        import urllib.parse

        password = "seed-test-password"
        want_auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        sessions = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                raw = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("Authorization") != want_auth:
                    return self._send(401, {"error": "unauthorized"})
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/api/info":
                    return self._send(200, {"version": "2.7.0"})
                if parsed.path == "/api/session":
                    qs = urllib.parse.parse_qs(parsed.query)
                    d = (qs.get("directory") or [""])[0]
                    matches = [s for s in sessions if s["location"]["directory"] == d]
                    return self._send(200, {"data": matches})
                return self._send(404, {})

            def do_POST(self):
                if self.headers.get("Authorization") != want_auth:
                    return self._send(401, {"error": "unauthorized"})
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode())
                item = {"id": f"ses_{len(sessions) + 1}", "title": body["title"], "location": body["location"]}
                sessions.append(item)
                return self._send(200, {"data": item})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as home:
                root = Path(home)
                repo_a = root / "colton-games"
                repo_b = root / "wt-test" / "w"
                repo_a.mkdir(parents=True)
                repo_b.mkdir(parents=True)
                (root / ".config/opencode").mkdir(parents=True)
                (root / ".config/opencode/service.json").write_text(json.dumps({"port": port, "password": password}))
                dirs_file = root / "dirs"
                dirs_file.write_text(f"{repo_a}\n{repo_b}\n{root / 'missing'}\n")
                env = dict(os.environ, HOME=home)
                script = str(ROOT / "scripts/nextjs-ct/ct/opencode-seed-session")
                r1 = subprocess.run([sys.executable, script, "--from", str(dirs_file)], env=env, capture_output=True, text=True)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                self.assertEqual(len(sessions), 2)
                self.assertEqual(sessions[0]["title"], "colton-games")
                self.assertEqual(sessions[1]["title"], "wt-test/w")
                # Second run must not create duplicate sessions.
                r2 = subprocess.run([sys.executable, script, "--from", str(dirs_file)], env=env, capture_output=True, text=True)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                self.assertEqual(len(sessions), 2)
        finally:
            server.shutdown()
            server.server_close()


class OpencodeFcvmTests(unittest.TestCase):
    def launch_tunnel(self, aws_body="printf test-tunnel-token"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            runtime = root / "run"
            (home / ".local/bin").mkdir(parents=True)
            runtime.mkdir(mode=0o700)
            aws = home / ".local/bin/aws"
            aws.write_text("#!/bin/bash\n" + aws_body + "\n")
            aws.chmod(0o755)
            cf = home / ".local/bin/cloudflared"
            cf.write_text(
                '#!/bin/bash\npython3 -c \'import json,os,stat,sys; idx=sys.argv.index("--token-file")+1; p=sys.argv[idx]; '
                'print(json.dumps({"args":sys.argv[1:], "token":open(p).read(), "mode":oct(stat.S_IMODE(os.stat(p).st_mode))}))\' "$@"\n'
            )
            cf.chmod(0o755)
            return subprocess.run(
                ["bash", str(ROOT / "scripts/opencode-fcvm-tunnel")],
                env={"HOME": str(home), "RUNTIME_DIRECTORY": str(runtime)},
                capture_output=True, text=True,
            )

    def test_fcvm_tunnel_reads_token_via_private_file_never_argv(self):
        result = self.launch_tunnel()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["token"], "test-tunnel-token")
        self.assertEqual(data["mode"], "0o600")
        self.assertIn("--token-file", data["args"])
        self.assertNotIn("test-tunnel-token", " ".join(data["args"]))
        self.assertNotIn("test-tunnel-token", result.stderr)

    def test_fcvm_tunnel_refuses_empty_or_failed_secret(self):
        for body in ("exit 42", "true", "printf None"):
            with self.subTest(body=body):
                result = self.launch_tunnel(body)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_fcvm_access_gate_tunnel_and_secret_boundaries(self):
        tf = (ROOT / "opencode-fcvm.tf").read_text()
        self.assertIn('hostname      = "opencode-fcvm.${local.nextjs_domain}"', tf)
        self.assertIn("policies = [{ id = cloudflare_zero_trust_access_policy.opencode_web_owner.id, precedence = 1 }]", tf)
        self.assertNotIn('decision         = "bypass"', tf)
        self.assertNotIn("cc_games_service", tf)
        self.assertIn("required  = true", tf)
        self.assertIn("aud_tag   = [cloudflare_zero_trust_access_application.opencode_web_fcvm.aud]", tf)
        self.assertIn("block_public_policy = true", tf)
        self.assertIn('Condition = { StringEquals = { "aws:userid" = user_id } }', tf)
        self.assertIn('StringNotEqualsIfExists = { "aws:userid" = user_id }', tf)
        policy_block = tf.split('resource "aws_secretsmanager_secret_policy" "opencode_web_fcvm_tunnel_token"', 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("ec2:SourceInstanceARN", policy_block)
        self.assertIn("--from /home/ubuntu/.local/state/fcvm-claude/repos", tf)
        # AWS-RunShellScript runs under /bin/sh (dash on Ubuntu), which rejects -o pipefail.
        ssm_block = tf.split('resource "aws_ssm_association" "opencode_fcvm_ohio"', 1)[1]
        self.assertIn('"set -eu",', ssm_block)
        self.assertNotIn("pipefail", ssm_block)
        # Never run apt/dpkg/snap on fcvm-metal-arm.
        self.assertNotRegex(tf, r"\b(apt-get|dpkg|snap)\s+(install|update|upgrade)")


class OpencodeFunctionTests(unittest.TestCase):
    def run_function(self, env_extra, config="[default]\nregion = us-west-1\n", aws=None, full=False):
        """AWS_PROFILE as the fake opencode saw it ('' when unset); with full=True, (profile, ABLIT_KEY, aws calls)."""
        with tempfile.TemporaryDirectory() as home:
            bindir = Path(home, "bin")
            bindir.mkdir()
            fake = bindir / "opencode"
            fake.write_text('#!/bin/sh\nprintf "%s|%s|%s" "${AWS_PROFILE-}" "${ABLIT_KEY-}" "$*"\n')
            fake.chmod(0o755)
            # A fake aws: logs its profile and arguments, prints the key (or fails, as for a member's container).
            calls = Path(home, "aws-calls")
            fake_aws = bindir / "aws"
            fake_aws.write_text('#!/bin/sh\necho "${AWS_PROFILE-}|$*" >> %s\n%s\n' % (
                calls, 'echo ak_test_key' if aws is None else aws))
            fake_aws.chmod(0o755)
            if config is not None:
                Path(home, ".aws").mkdir()
                Path(home, ".aws", "config").write_text(config)
            env = {"PATH": "%s:/usr/bin:/bin" % bindir, "HOME": home, **env_extra}
            out = subprocess.run(["bash", "-c", function_text() + 'opencode run "hi there"'],
                                 env=env, capture_output=True, text=True, check=True).stdout
            profile, key, args = out.split("|", 2)
            self.assertEqual(args, "run hi there", "arguments pass through unchanged")
            if full:
                return profile, key, calls.read_text().splitlines() if calls.exists() else []
            return profile

    def test_a_clean_environment_gets_the_default_profile(self):
        self.assertEqual(self.run_function({}), "default")

    def test_anything_else_that_supplies_credentials_wins(self):
        for name in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_BEARER_TOKEN_BEDROCK", "AWS_WEB_IDENTITY_TOKEN_FILE",
                     "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI"):
            seen = self.run_function({name: "work" if name == "AWS_PROFILE" else "x"})
            self.assertEqual(seen, "work" if name == "AWS_PROFILE" else "", name)

    def test_no_default_profile_means_no_profile(self):
        # The aws CLI refuses AWS_PROFILE=default when [default] does not exist.
        self.assertEqual(self.run_function({}, config="[profile other]\nregion = us-west-2\n"), "")
        self.assertEqual(self.run_function({}, config=None), "")


    def test_the_abliteration_key_is_read_at_launch_into_opencode_only(self):
        profile, key, calls = self.run_function({}, full=True)
        self.assertEqual((profile, key), ("default", "ak_test_key"))
        self.assertEqual(calls, ["default|secretsmanager get-secret-value --region us-west-1 --secret-id abliteration/api-key "
                                 "--query SecretString --output text"])
        self.assertNotIn("export ABLIT_KEY", function_text(), "the key stays out of the shell's environment")
        # A traced zsh would print the key: the function turns xtrace off for itself only.
        self.assertIn('[[ -z "${ZSH_VERSION-}" ]] || setopt localoptions noxtrace', function_text().splitlines()[2])

    def test_a_key_already_set_is_kept_and_a_refused_read_runs_without(self):
        _, key, calls = self.run_function({"ABLIT_KEY": "mine"}, full=True)
        self.assertEqual((key, calls), ("mine", []))
        _, key, calls = self.run_function({}, aws="exit 255", full=True)  # a member container: AccessDenied
        self.assertEqual(key, "")
        self.assertEqual(len(calls), 1)
        # No [default] profile: the read uses whatever credentials there are, with no empty AWS_PROFILE.
        profile, key, calls = self.run_function({}, config=None, full=True)
        self.assertEqual((profile, key), ("", "ak_test_key"))
        self.assertTrue(calls[0].startswith("|"), calls)


class OpencodeSetupTests(unittest.TestCase):
    def test_both_metal_scripts_run_the_setup_once(self):
        for name in ("arm_user_data", "x86_user_data"):
            body = USER_DATA.split("  %s = <<-SCRIPT" % name, 1)[1].split("\nSCRIPT\n", 1)[0]
            self.assertEqual(body.count("${local.opencode_setup}"), 1, name)

    def test_the_pinned_install_is_the_one_on_path(self):
        setup = user_setup()
        self.assertRegex(USER_DATA, r'opencode_version +=  *"\d+\.\d+\.\d+"')
        # Installed (or kept) at exactly the pinned version in ~/.opencode/bin...
        self.assertIn('have=$(~/.opencode/bin/opencode --version 2>/dev/null || true); have=$${have##* }\n'
                      '[ "$${have#v}" = "${local.opencode_version}" ] ||\n'
                      "  curl -fsSL https://opencode.ai/v2/install | bash -s -- --version ${local.opencode_version} "
                      "--no-modify-path", setup)
        self.assertNotIn("command -v opencode", setup, "another copy on PATH must not stand in for the pinned one")
        # ...and that directory precedes every other copy on the managed PATH.
        zshrc = USER_DATA.split("cat > ~/.zshrc << 'ZSH'", 1)[1].split("\nZSH\n", 1)[0]
        path_line = zshrc.strip().splitlines()[0]
        self.assertRegex(path_line, r'^export PATH=".*\$HOME/\.opencode/bin:\$PATH"$')
        self.assertIn("grep -qs '^\\[default\\]' ~/.aws/config || printf '[default]", setup)
        self.assertIn("if [ ! -e ~/.config/opencode/opencode.jsonc ] && [ ! -e ~/.config/opencode/opencode.json ]",
                      setup, "an existing config must never be overwritten")

    def test_the_version_check_matches_what_opencode_prints(self):
        # OpenCode 2 prints "opencode v2.1.2" (v1 printed "1.18.33"): the check takes the last word and drops the "v",
        # so an installed pinned release is kept rather than reinstalled on every run. Runs the check's two lines.
        version = re.search(r'opencode_version += "([^"]+)"', USER_DATA).group(1)
        lines = [l for l in user_setup().splitlines() if l.startswith("have=") or l.startswith('[ "$${have')]
        self.assertEqual(len(lines), 2, lines)
        check = "\n".join(lines).replace("$${", "${").replace("${local.opencode_version}", version)
        check = check.replace("$(~/.opencode/bin/opencode --version 2>/dev/null || true)", '"$1"')
        self.assertTrue(check.endswith(" ||"), check)
        check = check[:-3] + " && echo keep || echo install"
        for printed, want in ((f"opencode v{version}", "keep"), (version, "keep"), ("opencode v1.18.33", "install"), ("", "install")):
            out = subprocess.run(["bash", "-c", check, "x", printed], capture_output=True, text=True).stdout.strip()
            self.assertEqual(out, want, printed)

    def test_the_default_model_is_ablated_and_bedrock_fallback_stays_configured(self):
        nextjs = AI.split('resource "aws_iam_policy" "nextjs_dev_bedrock_deepseek"', 1)[1].split("\n}\n", 1)[0]
        setup = user_setup()
        default_json = setup.split("<<'JSON'\n", 1)[1].split("\nJSON\n", 1)[0]
        models = re.findall(r'"(?:small_)?model": "([^"]+)"', default_json)
        self.assertEqual(models, ["abliteration-ai/abliterated-model-large-v2", "abliteration-ai/abliterated-model-large-v2"])
        self.assertIn('"amazon-bedrock": { "options": { "region": "us-west-2" } }', default_json)
        # Bedrock DeepSeek remains authorized on both roles as a fallback.
        for model in ("deepseek.v3.2", "deepseek.r1-v1:0"):
            self.assertIn('"arn:aws:bedrock:*::foundation-model/%s"' % model, IAM, model)
            self.assertIn('"arn:aws:bedrock:*::foundation-model/%s"' % model, nextjs, model)

    def test_existing_default_deepseek_config_migrates_without_clobbering_custom_settings(self):
        # Run the config block of opencode_user_setup against a fake home with (a) default DeepSeek config,
        # (b) a custom config carrying remote-claw Bedrock models and a different chosen model.
        setup = user_setup()
        cfg_block = setup[setup.index("if [ ! -e ~/.config/opencode/opencode.jsonc"):]
        with tempfile.TemporaryDirectory() as home:
            cfg = Path(home) / ".config/opencode/opencode.jsonc"
            cfg.parent.mkdir(parents=True)
            cfg.write_text('{\n  "provider": { "amazon-bedrock": { "options": { "region": "us-west-2" }, "models": { "custom": {} } } },\n'
                           '  "model": "amazon-bedrock/deepseek.v3.2",\n  "small_model": "amazon-bedrock/deepseek.v3.2"\n}\n')
            subprocess.run(["bash", "-euo", "pipefail", "-c", cfg_block], env={"HOME": home, "PATH": "/usr/bin:/bin"}, check=True)
            out = cfg.read_text()
            self.assertIn('"model": "abliteration-ai/abliterated-model-large-v2"', out)
            self.assertIn('"small_model": "abliteration-ai/abliterated-model-large-v2"', out)
            self.assertIn('"custom": {}', out)
            # A custom model choice is never overwritten.
            cfg.write_text('{\n  "model": "amazon-bedrock/deepseek.r1-v1:0"\n}\n')
            subprocess.run(["bash", "-euo", "pipefail", "-c", cfg_block], env={"HOME": home, "PATH": "/usr/bin:/bin"}, check=True)
            self.assertIn('"model": "amazon-bedrock/deepseek.r1-v1:0"', cfg.read_text())

    def test_the_metal_boxes_run_it_as_ubuntu(self):
        line = re.search(r"^  opencode_setup += (.*)$", USER_DATA, re.M).group(1)
        self.assertTrue(line.startswith('"sudo -u ubuntu -H bash <<\'OPENCODESETUP\' ||'), line)
        self.assertIn("\\n${local.opencode_user_setup}OPENCODESETUP\\n\"", line)

    def test_every_nextjs_container_account_runs_it_as_itself(self):
        self.assertIn('"/var/lib/nextjs-ct/shared/snippets/opencode-setup.sh"             = local.opencode_user_setup', CT)
        self.assertIn('as_user bash < "$SHARED/snippets/opencode-setup.sh"', PROVISION)
        # After the shell env, which carries the opencode() function that points it at the credentials.
        self.assertLess(PROVISION.index("snippets/user-shell-env.sh"), PROVISION.index("snippets/opencode-setup.sh"))
        self.assertNotIn("sudo", user_setup(), "the shared body runs as the account, never escalates")

    def test_the_nextjs_grant_is_deepseek_only(self):
        nextjs = AI.split('resource "aws_iam_policy" "nextjs_dev_bedrock_deepseek"', 1)[1].split("\n}\n", 1)[0]
        resources = re.findall(r'"(arn:aws:bedrock:[^"]+)"', nextjs)
        self.assertEqual(len(resources), 3)
        for r in resources:
            self.assertRegex(r, r"(foundation-model/deepseek\.(v3\.2|r1-v1:0)|inference-profile/us\.deepseek\.\*)$")
        self.assertIn("role       = aws_iam_role.nextjs_dev.name", AI.split('"nextjs_dev_bedrock_deepseek" {', 2)[2])

    def test_opencode_seed_session_resolves_per_user_tmux_tmpdir(self):
        import importlib.machinery, importlib.util, sys
        path = str(ROOT / "scripts/nextjs-ct/ct/opencode-seed-session")
        prev_bc = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            loader = importlib.machinery.SourceFileLoader("oc_seed_tmux", path)
            spec = importlib.util.spec_from_loader("oc_seed_tmux", loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = prev_bc
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = home / "demo"
            proj.mkdir(parents=True)
            fake_tmux = Path(td) / "fake-tmux"
            log = Path(td) / "tmux.env"
            fake_tmux.write_text(
                f'#!/bin/sh\nprintf "%s\\n" "$TMUX_TMPDIR" > "{log}"\n'
                f'printf "%s\\tdemo-win\\n" "{proj}"\n'
            )
            fake_tmux.chmod(0o755)
            prev = os.environ.pop("TMUX_TMPDIR", None)
            try:
                titles = mod.tmux_window_titles(tmux_bin=str(fake_tmux), home=str(home))
            finally:
                if prev is not None:
                    os.environ["TMUX_TMPDIR"] = prev
            self.assertEqual(log.read_text().strip(), str(home / ".local/state/tmux"))
            self.assertEqual(titles.get(os.path.realpath(proj)), "demo-win")


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
