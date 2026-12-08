import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))
import plugin_api  # noqa: E402

QUESTION = {
    "id": "q1",
    "request": {"agent": "screenly-agent", "kind": "http", "target": "google-cloud-compute", "method": "GET", "path": "/compute/v1/projects/p/zones"},
    "summary": "GET google-cloud-compute /compute/v1/projects/p/zones",
    "waited_ms": 1200,
    "newest_ms": 1200,
    "waiting": 1,
    "agent_name": "Screenly agent VM",
}


class FakeAgentIap:
    """An agent-iap control plane that answers `/pending` and records `/decide` calls."""

    def __init__(self, decide_status=200, decide_reply=None):
        self.decide_calls = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, body):
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                if self.headers.get("authorization") != "Bearer admin-secret":
                    return self.reply(401, {"error": "admin token required"})
                self.reply(200, [QUESTION])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.decide_calls.append((self.path, self.headers.get("authorization"), body))
                self.reply(decide_status, decide_reply or {"ok": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port

    def close(self):
        self.server.shutdown()


class PluginApiTest(unittest.TestCase):
    def build_client(self, fake, decoy_port):
        proxies_file = Path(tempfile.mkdtemp()) / "proxies.toml"
        proxies_file.write_text(
            f'''
urls = [
  "http://:admin-secret@127.0.0.1:{fake.port}",
  "http://:admin-secret@127.0.0.1:{decoy_port}",
]
'''
        )
        app = FastAPI()
        app.include_router(plugin_api.build_router(proxies_file))
        return TestClient(app)

    def unused_port(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_port
        server.server_close()
        return port

    def test_pending__when_one_proxy_has_a_question_and_another_is_down__should_list_both(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        decoy_port = self.unused_port()
        client = self.build_client(fake, decoy_port)

        self.assertEqual(
            client.get("/pending").json(),
            {
                "proxies": [
                    {"name": f"http://127.0.0.1:{fake.port}", "error": None, "questions": [QUESTION]},
                    {"name": f"http://127.0.0.1:{decoy_port}", "error": "not reachable", "questions": []},
                ]
            },
        )

    def test_decide__when_answered__should_forward_the_answer_with_the_admin_token(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        client = self.build_client(fake, self.unused_port())

        response = client.post("/decide", json={"proxy": f"http://127.0.0.1:{fake.port}", "id": "q1", "verdict": "allow", "remember": False})

        self.assertEqual(
            (response.status_code, response.json(), fake.decide_calls),
            (200, {"ok": True}, [("/decide", "Bearer admin-secret", {"id": "q1", "verdict": "allow", "remember": False})]),
        )

    def test_decide__when_the_proxy_refuses__should_pass_its_status_and_error_through(self):
        refusal = "`google-cloud-compute` has a 300s grant_ceiling for agent `screenly-agent`, and a remembered allow lasts until exit"
        fake = FakeAgentIap(decide_status=409, decide_reply={"error": refusal})
        self.addCleanup(fake.close)
        client = self.build_client(fake, self.unused_port())

        response = client.post("/decide", json={"proxy": f"http://127.0.0.1:{fake.port}", "id": "q1", "verdict": "allow", "remember": True})

        self.assertEqual((response.status_code, response.json()), (409, {"detail": refusal}))

    def test_decide__when_the_proxy_is_not_configured__should_return_404(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        decoy_port = self.unused_port()
        client = self.build_client(fake, decoy_port)

        response = client.post("/decide", json={"proxy": "http://127.0.0.1:1", "id": "q1", "verdict": "deny", "remember": False})

        self.assertEqual(
            (response.status_code, response.json(), fake.decide_calls),
            (
                404,
                {"detail": f"no agent-iap at http://127.0.0.1:1 in proxies.toml; configured: http://127.0.0.1:{fake.port}, http://127.0.0.1:{decoy_port}"},
                [],
            ),
        )


if __name__ == "__main__":
    unittest.main()
