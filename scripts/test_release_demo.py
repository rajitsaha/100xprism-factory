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
