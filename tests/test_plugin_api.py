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

    def __init__(self, decide_status=200, decide_reply=None, pending_body=None):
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
                if pending_body is None:
                    return self.reply(200, [QUESTION])
                self.send_response(200)
                self.send_header("content-length", str(len(pending_body)))
                self.end_headers()
                self.wfile.write(pending_body)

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
            f"""
[[proxies]]
label = "Work"
url = "http://:admin-secret@127.0.0.1:{fake.port}"

[[proxies]]
url = "http://:admin-secret@127.0.0.1:{decoy_port}"
"""
        )
        app = FastAPI()
        app.include_router(plugin_api.build_router(proxies_file))
        return TestClient(app)

    def unused_port(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_port
        server.server_close()
        return port

    def test_pending__when_one_proxy_has_a_question_and_another_is_down__should_list_both_with_labels(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        decoy_port = self.unused_port()
        client = self.build_client(fake, decoy_port)

        self.assertEqual(
            client.get("/pending").json(),
            {
                "proxies": [
                    {"address": f"http://127.0.0.1:{fake.port}", "label": "Work", "error": None, "questions": [QUESTION]},
                    {"address": f"http://127.0.0.1:{decoy_port}", "label": "", "error": "not reachable", "questions": []},
                ]
            },
        )

    def test_decide__when_answered__should_forward_the_answer_with_the_admin_token(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        client = self.build_client(fake, self.unused_port())

        response = client.post("/decide", json={"address": f"http://127.0.0.1:{fake.port}", "id": "q1", "verdict": "allow", "remember": False})

        self.assertEqual(
            (response.status_code, response.json(), fake.decide_calls),
            (200, {"ok": True}, [("/decide", "Bearer admin-secret", {"id": "q1", "verdict": "allow", "remember": False})]),
        )

    def test_decide__when_the_proxy_refuses__should_pass_its_status_and_error_through(self):
        refusal = "`google-cloud-compute` has a 300s grant_ceiling for agent `screenly-agent`, and a remembered allow lasts until exit"
        fake = FakeAgentIap(decide_status=409, decide_reply={"error": refusal})
        self.addCleanup(fake.close)
        client = self.build_client(fake, self.unused_port())

        response = client.post("/decide", json={"address": f"http://127.0.0.1:{fake.port}", "id": "q1", "verdict": "allow", "remember": True})

        self.assertEqual((response.status_code, response.json()), (409, {"detail": refusal}))

    def test_decide__when_the_proxy_is_not_configured__should_return_404(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        decoy_port = self.unused_port()
        client = self.build_client(fake, decoy_port)

        response = client.post("/decide", json={"address": "http://127.0.0.1:1", "id": "q1", "verdict": "deny", "remember": False})

        self.assertEqual(
            (response.status_code, response.json(), fake.decide_calls),
            (
                404,
                {"detail": f"no agent-iap at http://127.0.0.1:1 in proxies.toml; configured: http://127.0.0.1:{fake.port}, http://127.0.0.1:{decoy_port}"},
                [],
            ),
        )

    def test_pending__when_one_proxy_answers_html__should_report_it_and_still_list_the_other(self):
        fake = FakeAgentIap()
        self.addCleanup(fake.close)
        html_server = FakeAgentIap(pending_body=b"<html>not agent-iap</html>")
        self.addCleanup(html_server.close)
        client = self.build_client(fake, html_server.port)

        self.assertEqual(
            client.get("/pending").json(),
            {
                "proxies": [
                    {"address": f"http://127.0.0.1:{fake.port}", "label": "Work", "error": None, "questions": [QUESTION]},
                    {"address": f"http://127.0.0.1:{html_server.port}", "label": "", "error": "did not answer with JSON", "questions": []},
                ]
            },
        )


ONE_PROXY_TOML = '[[proxies]]\nlabel = "Work"\nurl = "http://:one@127.0.0.1:8081"\n'
TWO_PROXIES_TOML = (
    '[[proxies]]\nlabel = "Work"\nurl = "http://:one@127.0.0.1:8081"\n\n'
    '[[proxies]]\nlabel = "Personal"\nurl = "https://:two@iap.example.com"\n'
)


class ProxySettingsTest(unittest.TestCase):
    def build_client(self, proxies_toml):
        proxies_file = Path(tempfile.mkdtemp()) / "proxies.toml"
        if proxies_toml is not None:
            proxies_file.write_text(proxies_toml)
        app = FastAPI()
        app.include_router(plugin_api.build_router(proxies_file))
        return TestClient(app), proxies_file

    def test_list_proxies__when_two_are_configured__should_return_addresses_and_labels_without_tokens(self):
        client, _ = self.build_client(TWO_PROXIES_TOML)

        self.assertEqual(
            client.get("/proxies").json(),
            {"proxies": [{"address": "http://127.0.0.1:8081", "label": "Work"}, {"address": "https://iap.example.com", "label": "Personal"}]},
        )

    def test_pending__when_proxies_file_is_missing__should_list_no_proxies(self):
        client, _ = self.build_client(None)

        self.assertEqual(client.get("/pending").json(), {"proxies": []})

    def test_add_proxy__when_proxies_file_is_missing__should_create_it_readable_only_by_owner(self):
        client, proxies_file = self.build_client(None)

        response = client.post("/proxies", json={"url": "http://127.0.0.1:8081", "label": "Work \"main\"", "admin_token": "s3cret/+"})

        self.assertEqual(
            (response.status_code, response.json(), proxies_file.read_text(), proxies_file.stat().st_mode & 0o777),
            (
                200,
                {"proxies": [{"address": "http://127.0.0.1:8081", "label": 'Work "main"'}]},
                '[[proxies]]\nlabel = "Work \\"main\\""\nurl = "http://:s3cret%2F%2B@127.0.0.1:8081"\n',
                0o600,
            ),
        )

    def test_add_proxy__when_already_configured__should_replace_its_label_and_token(self):
        client, proxies_file = self.build_client(TWO_PROXIES_TOML)

        response = client.post("/proxies", json={"url": "http://127.0.0.1:8081/", "label": "Office", "admin_token": "new"})

        self.assertEqual(
            (response.json(), proxies_file.read_text()),
            (
                {"proxies": [{"address": "http://127.0.0.1:8081", "label": "Office"}, {"address": "https://iap.example.com", "label": "Personal"}]},
                '[[proxies]]\nlabel = "Office"\nurl = "http://:new@127.0.0.1:8081"\n\n'
                '[[proxies]]\nlabel = "Personal"\nurl = "https://:two@iap.example.com"\n',
            ),
        )

    def test_add_proxy__when_already_configured_and_token_is_empty__should_rename_and_keep_the_token(self):
        client, proxies_file = self.build_client(ONE_PROXY_TOML)

        response = client.post("/proxies", json={"url": "http://127.0.0.1:8081", "label": "Office", "admin_token": ""})

        self.assertEqual(
            (response.json(), proxies_file.read_text()),
            (
                {"proxies": [{"address": "http://127.0.0.1:8081", "label": "Office"}]},
                '[[proxies]]\nlabel = "Office"\nurl = "http://:one@127.0.0.1:8081"\n',
            ),
        )

    def test_add_proxy__when_url_is_not_http__should_return_422_and_keep_file(self):
        client, proxies_file = self.build_client(ONE_PROXY_TOML)

        response = client.post("/proxies", json={"url": "127.0.0.1:8081", "admin_token": "new"})

        self.assertEqual(
            (response.status_code, response.json(), proxies_file.read_text()),
            (422, {"detail": "127.0.0.1:8081 is not an http:// or https:// URL"}, '[[proxies]]\nlabel = "Work"\nurl = "http://:one@127.0.0.1:8081"\n'),
        )

    def test_add_proxy__when_url_carries_a_token__should_return_422(self):
        client, _ = self.build_client(None)

        response = client.post("/proxies", json={"url": "http://:tok@127.0.0.1:8081", "admin_token": "tok"})

        self.assertEqual(
            (response.status_code, response.json()),
            (422, {"detail": "put the admin token in its own field, not in the URL"}),
        )

    def test_add_proxy__when_url_has_a_path__should_return_422(self):
        client, _ = self.build_client(None)

        response = client.post("/proxies", json={"url": "http://127.0.0.1:8081/admin", "admin_token": "tok"})

        self.assertEqual(
            (response.status_code, response.json()),
            (422, {"detail": "http://127.0.0.1:8081/admin has a path; give only scheme, host and port"}),
        )

    def test_add_proxy__when_new_and_token_is_empty__should_return_422(self):
        client, _ = self.build_client(None)

        response = client.post("/proxies", json={"url": "http://127.0.0.1:8081", "admin_token": ""})

        self.assertEqual(
            (response.status_code, response.json()),
            (422, {"detail": "http://127.0.0.1:8081 is not configured yet, so it needs an admin token"}),
        )

    def test_add_proxy__when_url_is_ipv6__should_keep_the_brackets_and_reload(self):
        client, proxies_file = self.build_client(None)

        client.post("/proxies", json={"url": "http://[::1]:8081", "admin_token": "tok"})

        self.assertEqual(
            (client.get("/proxies").json(), proxies_file.read_text()),
            ({"proxies": [{"address": "http://[::1]:8081", "label": ""}]}, '[[proxies]]\nlabel = ""\nurl = "http://:tok@[::1]:8081"\n'),
        )

    def test_add_proxy__when_port_is_out_of_range__should_return_422(self):
        client, _ = self.build_client(None)

        response = client.post("/proxies", json={"url": "http://127.0.0.1:99999", "admin_token": "tok"})

        self.assertEqual(
            (response.status_code, response.json()),
            (422, {"detail": "http://127.0.0.1:99999 has an invalid port"}),
        )

    def test_add_proxy__when_proxies_dir_is_missing__should_create_it(self):
        proxies_file = Path(tempfile.mkdtemp()) / "plugin-data" / "agent-iap" / "proxies.toml"
        app = FastAPI()
        app.include_router(plugin_api.build_router(proxies_file))

        TestClient(app).post("/proxies", json={"url": "http://127.0.0.1:8081", "admin_token": "tok"})

        self.assertEqual(proxies_file.read_text(), '[[proxies]]\nlabel = ""\nurl = "http://:tok@127.0.0.1:8081"\n')

    def test_list_proxies__when_proxies_file_is_malformed__should_return_500_naming_the_file(self):
        client, proxies_file = self.build_client('[[proxies]]\nurl = "http://:one@127.0.0.1:8081\n')

        response = client.get("/proxies")

        self.assertEqual(
            (response.status_code, response.json()["detail"].replace(str(proxies_file), "<proxies_file>")),
            (500, "<proxies_file>: Illegal character '\\n' (at line 2, column 34)"),
        )

    def test_remove_proxy__when_configured__should_drop_it_from_file(self):
        client, proxies_file = self.build_client(TWO_PROXIES_TOML)

        response = client.delete("/proxies", params={"address": "http://127.0.0.1:8081"})

        self.assertEqual(
            (response.json(), proxies_file.read_text()),
            (
                {"proxies": [{"address": "https://iap.example.com", "label": "Personal"}]},
                '[[proxies]]\nlabel = "Personal"\nurl = "https://:two@iap.example.com"\n',
            ),
        )

    def test_remove_proxy__when_not_configured__should_return_404(self):
        client, _ = self.build_client(ONE_PROXY_TOML)

        response = client.delete("/proxies", params={"address": "http://127.0.0.1:1"})

        self.assertEqual(
            (response.status_code, response.json()),
            (404, {"detail": "no agent-iap at http://127.0.0.1:1 in proxies.toml"}),
        )


if __name__ == "__main__":
    unittest.main()
