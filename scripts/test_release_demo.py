"""Smoke tests for the standalone rollout demos and authenticated console."""
import http.client
import json
import threading
import unittest

from dashboard_server import DashboardServer
from rollout_demo import run_demo


class RolloutTests(unittest.TestCase):
    def test_healthy_run_closes_only_after_post_rollout_health(self):
        result = run_demo("healthy")
        self.assertTrue(result["simulated"])
        self.assertEqual(result["epic_status"], "verified")
        self.assertEqual(result["active_digest"], result["candidate_digest"])
        self.assertEqual(result["events"][-2]["phase"], "Post-rollout monitoring")
        self.assertEqual(result["events"][-1]["outcome"], "verified")

    def test_failing_canary_restores_previous_artifact_and_keeps_epic_open(self):
        result = run_demo("rollback")
        self.assertEqual(result["epic_status"], "open")
        self.assertNotEqual(result["active_digest"], result["candidate_digest"])
        self.assertEqual([(e["phase"], e["outcome"]) for e in result["events"][-3:]], [
            ("Production monitoring", "failed"), ("Rollback", "restored"), ("Epic", "open"),
        ])


class DashboardHTTPTests(unittest.TestCase):
    def test_only_same_origin_authenticated_sessions_can_read_snapshot(self):
        with DashboardServer(0, lambda: {"factory": "ready"}) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with self.connection(server) as client:
                    status, _, _ = self.request(client, "GET", "/api/factory")
                    self.assertEqual(status, 401)
                    status, _, _ = self.request(client, "POST", "/api/session", {"token": server.token},
                                               {"Origin": "https://example.invalid"})
                    self.assertEqual(status, 403)
                    status, _, headers = self.request(client, "POST", "/api/session", {"token": server.token},
                                                     {"Origin": server.origin})
                    self.assertEqual(status, 200)
                    cookie = headers["Set-Cookie"].split(";", 1)[0]
                    status, body, _ = self.request(client, "GET", "/api/factory", headers={"Cookie": cookie})
                    self.assertEqual((status, body), (200, {"factory": "ready"}))
            finally:
                server.shutdown()
                thread.join()

    @staticmethod
    def connection(server):
        from contextlib import closing

        return closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5))

    @staticmethod
    def request(client, method, path, body=None, headers=None):
        client.request(method, path, None if body is None else json.dumps(body), headers or {})
        response = client.getresponse()
        return response.status, json.loads(response.read()), dict(response.getheaders())


    def test_bad_requests_and_unavailable_snapshots(self):
        from unittest import mock

        snapshot = mock.Mock(side_effect=OSError("private path"))
        with DashboardServer(0, snapshot) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with self.connection(server) as client:
                    status, _, _ = self.request(client, "GET", "/api/factory", headers={"Host": "wrong.invalid"})
                    self.assertEqual(status, 403)
                    status, _, _ = self.request(client, "GET", "/missing")
                    self.assertEqual(status, 404)
                    client.request("GET", "/")
                    page = client.getresponse()
                    self.assertEqual(page.status, 200)
                    self.assertIn("nonce-", page.getheader("Content-Security-Policy"))
                    self.assertIn(b"100xPrism Factory", page.read())
                    origin = {"Origin": server.origin}
                    status, _, _ = self.request(client, "POST", "/missing", {}, origin)
                    self.assertEqual(status, 404)
                    status, _, _ = self.request(client, "POST", "/api/session", {"token": "wrong"}, origin)
                    self.assertEqual(status, 401)
                    status, _, _ = self.request(client, "POST", "/api/session", {"token": "x" * 4096}, origin)
                    self.assertEqual(status, 400)
                    _, _, headers = self.request(client, "POST", "/api/session", {"token": server.token}, origin)
                    cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
                    status, body, _ = self.request(client, "GET", "/api/factory", headers=cookie)
                    self.assertEqual((status, body), (503, {"error": "factory data unavailable"}))
                    status, _, _ = self.request(client, "POST", "/api/session", {}, {**cookie, **origin})
                    self.assertEqual(status, 200)
                snapshot.assert_called_once()
            finally:
                server.shutdown()
                thread.join()

    def test_dashboard_entry_point_selects_the_demo_snapshot(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from dashboard_server import serve

        with mock.patch("dashboard_server.DashboardServer") as server, mock.patch("dashboard_server.webbrowser.open",
                                                                                   return_value=True):
            conn = server.return_value.__enter__.return_value
            conn.origin = "http://127.0.0.1:8000"
            conn.url = conn.origin + "/#token=fixture"
            conn.serve_forever.side_effect = KeyboardInterrupt
            with redirect_stdout(io.StringIO()):
                self.assertEqual(serve(0, open_browser=False, demo=True), 0)
            snapshot = server.call_args.args[1]()
            self.assertEqual([r["epic_status"] for r in snapshot["demo_runs"]], ["verified", "open"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(serve(0, open_browser=True, demo=False), 0)

    def test_unknown_rollout_demo_is_rejected(self):
        with self.assertRaises(ValueError):
            run_demo("unexpected")
