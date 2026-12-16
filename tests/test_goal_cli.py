"""Test the packaged entry point against a local JSON gateway."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


NODE = shutil.which("node")
CLI = Path(__file__).resolve().parents[1] / "npm-package" / "cli.js"


@pytest.mark.skipif(NODE is None, reason="Node is required for the npm CLI")
@pytest.mark.parametrize("credential", ["TOKEN", "PASSWORD"])
def test_refuse_remote_plaintext_credentials_before_fetch(credential):
    script = """
    const { runGoalCli } = require('./goal-cli.js');
    global.fetch = () => { throw Error('unexpected request'); };
    runGoalCli(['list', '--gateway', 'http://gateway.invalid'], { [process.argv[1]]: 'fixture' })
      .catch(error => { console.error(error.message); process.exitCode = 1; });
    """
    result = subprocess.run([NODE, "-e", script, f"AURORACODER_ACCESS_{credential}"],
                            cwd=CLI.parent, capture_output=True, text=True, timeout=5)
    assert result.returncode == 1 and "requires HTTPS" in result.stderr


@pytest.mark.skipif(NODE is None, reason="Node is required for the npm CLI")
def test_packaged_goal_cli_uses_current_owner_and_waits_across_a_new_chat():
    calls = []
    creation_chat = "33be5c72-fae9-4a0e-9004-9722f2d45af8"
    run_id = "a003d472-40ea-4d7f-a194-bbb205301c19"
    tasks = [
        {"id": "fixture-goal", "revision": 7, "conversation_id": "chat-original", "status": "paused"},
        {"id": "fixture-goal", "revision": 8, "conversation_id": "chat-original", "status": "active"},
        {"id": "fixture-goal", "revision": 9, "conversation_id": "chat-successor", "status": "completed"},
        {"id": "fixture-goal", "revision": 10, "conversation_id": "chat-successor", "status": "active", "active_run_id": run_id},
    ]

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, value):
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append(("GET", self.path, self.headers.get("Authorization")))
            self.reply({"task": tasks.pop(0)})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(("POST", self.path, self.headers.get("Authorization"), body))
            if self.path.endswith("/pause"):
                self.reply({"task": {"id": "fixture-goal", "status": "paused"}})
            else:
                self.reply({"conversation_id": "chat-original"})

        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(("PUT", self.path, self.headers.get("Authorization"), body))
            self.reply({"task": {"id": "fixture-goal", "conversation_id": creation_chat}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        gateway = f"http://127.0.0.1:{server.server_port}"
        env = {**os.environ, "AURORACODER_ACCESS_TOKEN": "fixture-only"}

        def invoke(command, *flags):
            return subprocess.run([NODE, str(CLI), "goal", command, "--gateway", gateway, *flags],
                                  capture_output=True, text=True, env=env, timeout=8)

        try:
            created = invoke("create", "--objective", "Verify the fixture", "--criterion", "Read the result",
                             "--criterion", "Check the marker", "--chat", creation_chat)
            assert created.returncode == 0, created.stderr
            assert json.loads(created.stdout)["task"]["id"] == "fixture-goal"
            started = invoke("resume", "--goal", "fixture-goal", "--provider", "opencode", "--model", "glm-5.3")
            assert started.returncode == 0, started.stderr
            assert json.loads(started.stdout) == {"conversation_id": "chat-original"}
            waited = invoke("wait", "--goal", "fixture-goal", "--timeout", "2", "--interval", "100")
            assert waited.returncode == 0, waited.stderr
            assert json.loads(waited.stdout)["task"]["conversation_id"] == "chat-successor"
            paused = invoke("pause", "--goal", "fixture-goal")
            assert paused.returncode == 0, paused.stderr
            assert json.loads(paused.stdout)["task"]["status"] == "paused"
        finally:
            server.shutdown()
            thread.join()

    assert calls == [
        ("PUT", f"/api/conversations/{creation_chat}/task?create_only=true", "Bearer fixture-only",
         {"objective": "Verify the fixture", "criteria": ["Read the result", "Check the marker"]}),
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
        ("POST", "/api/conversations/chat-original/task/resume", "Bearer fixture-only",
         {"goal_id": "fixture-goal", "revision": 7, "provider": "opencode", "model": "glm-5.3"}),
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
        ("POST", "/api/goals/fixture-goal/pause", "Bearer fixture-only",
         {"conversation_id": "chat-successor", "revision": 10, "expected_run_id": run_id}),
    ]


@pytest.mark.skipif(NODE is None, reason="Node is required for the npm CLI")
@pytest.mark.parametrize("supplied_token", [False, True])
def test_packaged_goal_wait_handles_a_gateway_login_reset(supplied_token):
    login_count = 0
    polls = []

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, value):
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            nonlocal login_count
            assert self.path == "/api/auth/login"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body == {"password": "fixture-only"}
            login_count += 1
            self.reply(200, {"token": f"session-{login_count}"})

        def do_GET(self):
            assert self.path == "/api/goals/fixture-goal"
            received = self.headers.get("Authorization")
            polls.append(received)
            required = "Bearer session-1" if len(polls) == 1 else "Bearer session-2"
            if received != required:
                self.reply(401, {"detail": "Login was lost when the gateway restarted."})
                return
            status = "active" if len(polls) == 1 else "completed"
            self.reply(200, {"task": {"id": "fixture-goal", "status": status, "conversation_id": "saved-successor"}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        gateway = f"http://127.0.0.1:{server.server_port}"
        env = {**os.environ, "AURORACODER_ACCESS_PASSWORD": "fixture-only",
               "AURORACODER_ACCESS_TOKEN": "session-1" if supplied_token else ""}
        try:
            result = subprocess.run([NODE, str(CLI), "goal", "wait", "--gateway", gateway, "--goal", "fixture-goal",
                                     "--timeout", "2", "--interval", "100"],
                                    capture_output=True, text=True, env=env, timeout=8)
        finally:
            server.shutdown()
            thread.join()

    if supplied_token:
        assert result.returncode == 1 and "401" in result.stderr
        assert login_count == 0 and polls == ["Bearer session-1"] * 2
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["task"]["status"] == "completed"
        assert login_count == 2 and polls == ["Bearer session-1", "Bearer session-1", "Bearer session-2"]
