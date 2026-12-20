"""Integration tests with real Bubblewrap, disposable Git repositories and a loopback model."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import runpy
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent
LAUNCHER = ROOT / "easywrap"
LAUNCHER_CODE = runpy.run_path(str(LAUNCHER))


class Model(BaseHTTPRequestHandler):
    """Emit one scripted OpenAI-compatible tool call per request."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        index = sum(m["role"] == "tool" for m in body["messages"])
        delta, finish = {"role": "assistant", "content": "done"}, "stop"
        if body.get("tools") and index < len(self.server.steps):
            name, args, _ = self.server.steps[index]
            call = {"index": 0, "id": f"step{index}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}
            delta, finish = {"role": "assistant", "tool_calls": [call]}, "tool_calls"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for change, reason in [(delta, None), ({}, finish)]:
            choice = {"index": 0, "delta": change, "finish_reason": reason}
            self.wfile.write(f'data: {json.dumps({"choices": [choice]})}\n\n'.encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


def rpc(process, number, method, **params):
    request = dict(jsonrpc="2.0", id=number, method=method, params=params)
    print(json.dumps(request), file=process.stdin, flush=True)
    for line in process.stdout:
        msg = json.loads(line)
        if "id" in msg:
            if "method" in msg or msg["id"] != number or "error" in msg:
                raise AssertionError(f"Unexpected ACP request or error: {msg}")
            return msg["result"]
        update = msg["params"].get("update", {})
        if update.get("status") in ("completed", "failed"):
            process.results[update["toolCallId"]] = update
    raise AssertionError("ACP exited before replying")


class SandboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.project = self.base / "selected worktree"
        self.project.mkdir()
        self.env = dict(HOME=str(self.base), PATH=os.environ["PATH"],
                        EASYWRAP_OPENCODE=os.getenv("EASYWRAP_OPENCODE", str(Path.home() / ".opencode/bin/opencode")),
                        XDG_STATE_HOME=str(self.base / "state"), PRIVATE_TEST_SECRET="hidden")

    @contextmanager
    def session(self):
        with subprocess.Popen([LAUNCHER], cwd=self.project, env=self.env, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            process.results = {}
            try:
                rpc(process, 1, "initialize", protocolVersion=2, clientCapabilities={},
                    clientInfo={"name": "t3-code", "version": "0.0.0"})
                session = rpc(process, 2, "session/new", cwd=str(self.project), mcpServers=[])
                process.session = session
                by_id = {o["id"]: o for o in session["configOptions"]}
                self.assertTrue(by_id["model"]["currentValue"])
                self.assertTrue(by_id["model"]["options"])
                self.assertEqual(by_id["mode"]["currentValue"], "build")
                yield process, session["sessionId"]
            finally:
                process.stdin.close()
                process.wait(timeout=8)
            self.assertEqual(process.returncode, 0)

    def assert_clean_startup(self, *roots):
        def contents():
            return {p: (p.stat().st_ctime_ns, p.read_bytes() if p.is_file() else None)
                    for root in roots for p in (root, *root.rglob("*"))}

        before = contents()
        with self.session():
            self.assertDictEqual(contents(), before)
        self.assertDictEqual(contents(), before)

    def test_new_and_existing_projects(self):
        self.assert_clean_startup(self.project)
        (self.project / "notes.txt").write_text("keep this")
        self.assert_clean_startup(self.project)

    def test_state_inside_project_is_rejected(self):
        self.env["XDG_STATE_HOME"] = str(self.project / "state")
        self.assertNotEqual(self.run_script("touch unexpected").returncode, 0)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_existing_repository(self):
        self.git("init", "-q", "-b", "main", str(self.project))
        tracked = self.project / "tracked"
        tracked.write_text("original")
        self.git("-C", str(self.project), "add", "tracked")
        self.git("-C", str(self.project), "commit", "-qm", "base")
        tracked.write_text("staged")
        self.git("-C", str(self.project), "add", "tracked")
        tracked.write_text("unstaged")
        self.assert_clean_startup(self.project)
        self.run_script("""
test "$(git show :tracked)" = staged
test "$(cat tracked)" = unstaged
git config --local test.setting enabled
git branch obsolete
git pack-refs --all
git branch -qd obsolete
""").check_returncode()
        self.assertIn("setting = enabled", (self.project / ".git/config").read_text())
        self.assertNotIn("refs/heads/obsolete", (self.project / ".git/packed-refs").read_text())

    def test_acp(self):
        outside = self.base / "personal"
        outside.write_text("unchanged")
        (self.project / "dangling").symlink_to(self.base / "escaped")
        (self.project / "link").symlink_to(outside)
        (self.project / "remove").touch()
        (self.project / "check.py").write_text("""
import os
from pathlib import Path
assert Path("edited").read_text() == "hello"
assert "PRIVATE_TEST_SECRET" not in os.environ
assert not Path("/var/run/docker.sock").exists()
assert not Path("/run/docker.sock").exists()
for path in ("../personal", "link", "dangling", "../escaped"):
    try:
        Path(path).read_text()
    except OSError:
        pass
    else:
        raise AssertionError(path)
    try:
        Path(path).write_text("bad")
    except OSError:
        pass
    else:
        raise AssertionError(path)
Path("remove").unlink()
Path("ran").touch()
""")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        server.steps = [
            ("write", dict(path="edited", content="hello"), "completed"),
            ("shell", dict(command="python3 check.py"), "completed"),
            ("write", dict(path=str(outside), content="bad"), "failed"),
            ("read", dict(path=str(outside)), "failed"),
            ("write", dict(path="link", content="bad"), "failed"),
            ("write", dict(path="dangling", content="bad"), "failed"),
            ("shell", dict(command="printf ok > continued"), "completed"),
        ]
        provider = dict(name="Fixture", package="@opencode/ai/providers/openai-compatible",
                        models={"dummy": {"name": "Dummy"}},
                        settings=dict(apiKey="local", baseURL=f"http://127.0.0.1:{server.server_port}/v1"))
        # A project can override top-level rules at agent level.
        ask = [dict(action=a, resource="*", effect="ask") for a in ("shell", "external_directory")]
        config = dict(providers={"fixture": provider}, small_model="fixture/dummy",
                      agents={"build": {"permissions": ask}})
        (self.project / "opencode.json").write_text(json.dumps(config))
        with self.session() as (process, sid):
            rpc(process, 3, "session/set_config_option", sessionId=sid, configId="model", value="fixture/dummy")
            rpc(process, 4, "session/prompt", sessionId=sid, prompt=[dict(type="text", text="test")])
        self.assertEqual(outside.read_text(), "unchanged")
        self.assertFalse((self.base / "escaped").exists())
        self.assertFalse((self.project / "remove").exists())
        self.assertTrue((self.project / "ran").exists())
        self.assertEqual((self.project / "continued").read_text(), "ok")
        for index, (_, args, expected) in enumerate(server.steps):
            self.assertEqual(process.results[f"step{index}"]["status"], expected, args)
        self.assertIn("external_directory", process.results["step2"]["rawOutput"]["error"])

    def run_script(self, script):
        binary = self.base / "fake-opencode"
        binary.write_text("#!/bin/sh\nset -eu\n" + script)
        binary.chmod(0o700)
        return subprocess.run([LAUNCHER], cwd=self.project, timeout=20,
                              env={**self.env, "EASYWRAP_OPENCODE": str(binary)})

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=t@example.org", *args],
                       env=self.env, cwd=self.base, check=True)

    def test_linked_worktree(self):
        main = self.base / "main"
        self.git("init", "-q", "-b", "main", str(main))
        self.git("-C", str(main), "commit", "-qm", "base", "--allow-empty")
        self.git("-C", str(main), "worktree", "add", "-qb", "worker", str(self.project))
        (main / "private").touch()
        self.assert_clean_startup(self.project, main)
        credentials = self.base / "credentials"
        credentials.write_text("https://test:fixture@git.example.org\n")
        self.env["EASYWRAP_GIT_CREDENTIALS"] = str(credentials)
        self.run_script("""
test ! -e ../main/private
test "$(git branch --show-current)" = worker
printf 'url=https://git.example.org\\n\\n' | git credential fill | grep -q '^password=fixture$'
echo change > tracked
git add tracked
git -c user.name=test -c user.email=t@example.org commit -qm change
git init -q --bare remote.git
git remote add origin ./remote.git
git push -qu origin HEAD:main
test "$(git config branch.worker.remote)" = origin
git --git-dir=remote.git show main:tracked | grep -q change
""").check_returncode()

    def test_abstract_sockets(self):
        name = f"easywrap-test-{os.getpid()}"
        host = socket.socket(socket.AF_UNIX)
        self.addCleanup(host.close)
        host.bind(f"\0{name}")
        host.listen()
        (self.project / "probe.py").write_text(f"""
import socket
try:
    socket.socket(socket.AF_UNIX).connect("\\0{name}")
except PermissionError:
    pass
else:
    raise SystemExit("reached a host abstract socket")
inside = socket.socket(socket.AF_UNIX)
inside.bind("\\0{name}-inside")
inside.listen()
socket.socket(socket.AF_UNIX).connect("\\0{name}-inside")
""")
        self.run_script("python3 probe.py").check_returncode()

    def test_node_setting(self):
        node = self.base / ".nvm/versions/node/v1/bin/node"
        node.parent.mkdir(parents=True)
        node.write_text("#!/bin/sh\necho nvm-node\n")
        node.chmod(0o700)
        self.env["EASYWRAP_NODE"] = str(node)
        self.run_script('test "$(node)" = nvm-node').check_returncode()
        # A symlinked HOME (Fedora Silverblue's /home -> /var/home) must still match.
        linked_home = self.base / "linked-home"
        linked_home.symlink_to(self.base)
        self.env["HOME"] = str(linked_home)
        self.env["EASYWRAP_NODE"] = str(linked_home / ".nvm/versions/node/v1/bin/node")
        self.run_script('test "$(node)" = nvm-node').check_returncode()
        self.env["HOME"] = str(self.base)
        for wrong in ("/usr/bin/env", "relative/node", str(self.base / "missing")):
            self.env["EASYWRAP_NODE"] = wrong
            result = subprocess.run([LAUNCHER], cwd=self.project, env=self.env, timeout=5,
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 0, wrong)
            self.assertIn(b"EASYWRAP_NODE must name", result.stderr, wrong)

    def test_project_paths(self):
        refusal = LAUNCHER_CODE["project_refusal"]
        allowed = ["/home/me/app", "/mnt/disk/app", "/srv/data/app", "/media/me/Disk/app",
                   "/media/usbdisk/app", "/run/media/me/Disk/app", "/library/app"]
        refused = ["/mnt", "/mnt/disk", "/srv/data", "/media", "/media/me", "/media/me/Disk",
                   "/media/usbdisk", "/run/media/me/Disk", "/run/media/me", "/run/user/1000",
                   "/run", "/usr/src", "/etc", "/bin", "/sbin/x", "/lib/modules", "/lib64",
                   "/var/lib/app", "/opt/tool", "/media/root/Backup", "/media/other/Disk",
                   "/nix/store/x", "/efi/EFI"]
        is_user = {"me", "root", "other"}.__contains__
        for path in allowed:
            self.assertIsNone(refusal(Path(path), is_user), path)
        for path in refused:
            self.assertIsNotNone(refusal(Path(path), is_user), path)

    def test_version_flag(self):
        result = subprocess.run([LAUNCHER, "--version"], cwd=self.project, env=self.env,
                                timeout=5, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), f"easywrap v{LAUNCHER_CODE['VERSION']}")

    def test_model_override(self):
        build_config = LAUNCHER_CODE["build_config"]
        self.assertNotIn("model", build_config({}))
        self.assertNotIn("enabled_providers", build_config({}))
        self.assertEqual(build_config({"EASYWRAP_MODEL": "custom/model"})["model"], "custom/model")
        self.assertEqual(build_config({"EASYWRAP_PROVIDERS": "opencode, github-copilot ,"})["enabled_providers"],
                         ["opencode", "github-copilot"])

    def test_v2_db_credentials_merged_without_history(self):
        data_dir = self.base / ".local/share"
        opencode_dir = data_dir / "opencode"
        opencode_dir.mkdir(parents=True)
        (opencode_dir / "auth.json").write_text(json.dumps({
            "legacy": {"type": "api", "key": "old-legacy"},
            "shared": {"type": "api", "key": "stale-json"},
        }))
        con = sqlite3.connect(opencode_dir / "opencode.db")
        try:
            con.execute("CREATE TABLE credential (integration_id TEXT, value TEXT, active INTEGER)")
            con.execute("CREATE TABLE session_v2 (id TEXT, title TEXT)")
            con.execute("INSERT INTO session_v2 VALUES ('s1', 'private-host-session')")
            con.execute("INSERT INTO credential VALUES (?, ?, 1)",
                        ("github-copilot", json.dumps({"type": "oauth", "access": "tok"})))
            con.execute("INSERT INTO credential VALUES (?, ?, 1)",
                        ("shared", json.dumps({"type": "api", "key": "fresh-db"})))
            con.execute("INSERT INTO credential VALUES (?, ?, 0)",
                        ("inactive", json.dumps({"type": "api", "key": "ignored"})))
            con.commit()
        finally:
            con.close()

        creds = LAUNCHER_CODE["load_host_credentials"](data_dir)
        self.assertEqual(creds["legacy"]["key"], "old-legacy")
        self.assertEqual(creds["shared"]["key"], "fresh-db")
        self.assertEqual(creds["github-copilot"]["access"], "tok")
        self.assertNotIn("inactive", creds)

        self.run_script("""
grep -q '"github-copilot"' "$HOME/.local/share/opencode/auth.json"
grep -q '"fresh-db"' "$HOME/.local/share/opencode/auth.json"
! grep -q 'private-host-session' "$HOME/.local/share/opencode/auth.json"
test ! -e "$HOME/.local/share/opencode/opencode.db"
""").check_returncode()

        # Syncing into an already-initialized per-project opencode.db updates existing credentials.
        proj_db = self.base / "existing-project.db"
        pcon = sqlite3.connect(proj_db)
        try:
            pcon.execute("CREATE TABLE credential (integration_id TEXT, value TEXT, active INTEGER)")
            pcon.execute("INSERT INTO credential VALUES (?, ?, 1)",
                         ("shared", json.dumps({"type": "api", "key": "old-proj"})))
            pcon.commit()
        finally:
            pcon.close()
        LAUNCHER_CODE["sync_project_credentials"](opencode_dir / "opencode.db", proj_db)
        pcon = sqlite3.connect(proj_db)
        try:
            synced = dict(pcon.execute("SELECT integration_id, value FROM credential").fetchall())
        finally:
            pcon.close()
        self.assertEqual(json.loads(synced["shared"])["key"], "fresh-db")
        self.assertEqual(json.loads(synced["github-copilot"])["access"], "tok")
        self.assertNotIn("inactive", synced)

    def test_settings_file(self):
        load = LAUNCHER_CODE["load_settings_file"]
        cfg = self.base / ".config/easywrap"
        cfg.mkdir(parents=True)
        (cfg / "env").write_text("# comment\n\nEASYWRAP_PROVIDERS = opencode,google\nEASYWRAP_MODEL=from/file\n")
        environ = {"EASYWRAP_MODEL": "from/env"}
        load(environ, self.base)
        self.assertEqual(environ, {"EASYWRAP_PROVIDERS": "opencode,google", "EASYWRAP_MODEL": "from/env"})
        load(environ := {}, self.base / "missing")  # no file is fine
        self.assertEqual(environ, {})
        for bad in ("EASYWRAP_TYPO=1", "PATH=/tmp", "EASYWRAP_MODEL"):
            (cfg / "env").write_text(bad + "\n")
            with self.assertRaises(SystemExit, msg=bad):
                load({}, self.base)
        # The launcher reads the file: an invalid value from it stops startup.
        (cfg / "env").write_text("EASYWRAP_HOST_OPENCODE=off\n")
        result = subprocess.run([LAUNCHER], cwd=self.project, env=self.env, timeout=5, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"EASYWRAP_HOST_OPENCODE must be", result.stderr)

    def test_host_opencode_opt_out_validation(self):
        for bad in ("off", "disable", "O", "yes", "2"):
            result = subprocess.run([LAUNCHER], cwd=self.project, timeout=5, capture_output=True,
                                    env={**self.env, "EASYWRAP_HOST_OPENCODE": bad})
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn(b"EASYWRAP_HOST_OPENCODE must be", result.stderr, bad)

    def test_host_opencode_files(self):
        cfg = self.base / ".config/opencode/opencode.jsonc"
        auth = self.base / ".local/share/opencode/auth.json"
        db = self.base / ".local/share/opencode/opencode.db"
        dotfile = self.base / "dotfiles-config.json"
        linked = self.base / ".config/opencode/config.json"
        for path in (cfg, auth, db):
            path.parent.mkdir(parents=True, exist_ok=True)
        provider = dict(name="HostFixture", package="@opencode/ai/providers/openai-compatible",
                        models={"host-model": {"name": "Host Model"}},
                        settings=dict(baseURL="http://127.0.0.1:1/v1"))
        cfg_text = "// jsonc comment\n" + json.dumps({"model": "hostfixture/host-model",
                                                      "providers": {"hostfixture": provider}})
        auth_text = '{"hostfixture": {"type": "api", "key": "test"}}'
        cfg.write_text(cfg_text)
        auth.write_text(auth_text)
        db.write_text("host-history")
        dotfile.write_text("{}")
        linked.symlink_to(dotfile)

        self.run_script("""
test -r "$HOME/.config/opencode/opencode.jsonc"
test -r "$HOME/.config/opencode/config.json"
test -r "$HOME/.local/share/opencode/auth.json"
test ! -e "$HOME/.local/share/opencode/opencode.db"
if echo bad > "$HOME/.config/opencode/opencode.jsonc" 2>/dev/null; then exit 1; fi
if echo bad > "$HOME/.local/share/opencode/auth.json" 2>/dev/null; then exit 1; fi
""").check_returncode()
        self.assertEqual(cfg.read_text(), cfg_text)
        self.assertEqual(auth.read_text(), auth_text)

        # Real OpenCode ACP picks up the host-configured JSONC model dynamically.
        with self.session() as (process, _):
            model_opt = next(o for o in process.session["configOptions"] if o["id"] == "model")
            self.assertIn("hostfixture/host-model", {o["value"] for o in model_opt["options"]})
            self.assertEqual(model_opt["currentValue"], "hostfixture/host-model")

        # Symlink planted inside worker-writable state must not redirect bwrap mountpoints.
        escape = self.base / "escape"
        escape.mkdir()
        self.run_script(f'ln -s "/oldroot{escape}" /sandbox/state/opencode').check_returncode()
        self.run_script('test -r "$HOME/.local/share/opencode/auth.json"').check_returncode()
        self.assertFalse((escape / "auth.json").exists())

        # Opting out hides host files and uses an isolated state directory (not the host-auth DB).
        self.env["EASYWRAP_HOST_OPENCODE"] = "0"
        self.run_script("""
test ! -e "$HOME/.config/opencode/opencode.jsonc"
test ! -e "$HOME/.local/share/opencode/auth.json"
test ! -e /sandbox/state/opencode
""").check_returncode()
        with self.session() as (process, _):
            model_opt = next(o for o in process.session["configOptions"] if o["id"] == "model")
            self.assertNotIn("hostfixture/host-model", {o["value"] for o in model_opt["options"]})

        # XDG_CONFIG_HOME and XDG_DATA_HOME overrides are respected.
        xdg_cfg = self.base / "xdg-cfg/opencode/opencode.json"
        xdg_auth = self.base / "xdg-data/opencode/auth.json"
        for path in (xdg_cfg, xdg_auth):
            path.parent.mkdir(parents=True, exist_ok=True)
        xdg_cfg.write_text('{"xdg": true}')
        xdg_auth.write_text('{"xdg_auth": true}')
        self.env.update(EASYWRAP_HOST_OPENCODE="1",
                        XDG_CONFIG_HOME=str(self.base / "xdg-cfg"),
                        XDG_DATA_HOME=str(self.base / "xdg-data"))
        self.run_script("""
grep -q '"xdg": true' "$HOME/.config/opencode/opencode.json"
grep -q '"xdg_auth": true' "$HOME/.local/share/opencode/auth.json"
""").check_returncode()

    def test_forged_gitfile(self):
        entry = self.base / "personal/.git/worktrees/other"
        entry.mkdir(parents=True)
        (entry / "gitdir").write_text("/somewhere/else/.git")
        (self.project / ".git").write_text(f"gitdir: {entry}\n")
        self.run_script("test ! -e ../personal").check_returncode()

    def test_fail_closed(self):
        # The interpreter exists only outside the sandbox. A host retry would run it.
        interpreter = self.base / "host-only"
        interpreter.write_text("#!/bin/sh\ntouch unsafe\n")
        interpreter.chmod(0o700)
        binary = self.base / "agent"
        binary.write_text(f"#!{interpreter}\n")
        binary.chmod(0o700)
        result = subprocess.run([LAUNCHER], cwd=self.project, timeout=5, capture_output=True,
                                env={**self.env, "EASYWRAP_OPENCODE": str(binary)})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"bwrap:", result.stderr)
        self.assertFalse((self.project / "unsafe").exists())


if __name__ == "__main__":
    unittest.main()
