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
def test_packaged_goal_cli_uses_current_owner_and_waits_across_a_new_chat():
    calls = []
    tasks = [
        {"id": "fixture-goal", "revision": 7, "conversation_id": "chat-original", "status": "paused"},
        {"id": "fixture-goal", "revision": 8, "conversation_id": "chat-original", "status": "active"},
        {"id": "fixture-goal", "revision": 9, "conversation_id": "chat-successor", "status": "completed"},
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
            self.reply({"conversation_id": "chat-original"})

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        gateway = f"http://127.0.0.1:{server.server_port}"
        env = {**os.environ, "AURORACODER_ACCESS_TOKEN": "fixture-only"}

        def invoke(command, *flags):
            return subprocess.run([NODE, str(CLI), "goal", command, "--gateway", gateway, *flags],
                                  capture_output=True, text=True, env=env, timeout=8)

        try:
            started = invoke("resume", "--goal", "fixture-goal", "--provider", "opencode", "--model", "glm-5.3")
            assert started.returncode == 0, started.stderr
            assert json.loads(started.stdout) == {"conversation_id": "chat-original"}
            waited = invoke("wait", "--goal", "fixture-goal", "--timeout", "2", "--interval", "100")
            assert waited.returncode == 0, waited.stderr
            assert json.loads(waited.stdout)["task"]["conversation_id"] == "chat-successor"
        finally:
            server.shutdown()
            thread.join()

    assert calls == [
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
        ("POST", "/api/conversations/chat-original/task/resume", "Bearer fixture-only",
         {"goal_id": "fixture-goal", "revision": 7, "provider": "opencode", "model": "glm-5.3"}),
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
        ("GET", "/api/goals/fixture-goal", "Bearer fixture-only"),
    ]
