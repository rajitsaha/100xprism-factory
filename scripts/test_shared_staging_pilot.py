import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import shared_staging_pilot as pilot


class SharedStagingPilotTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.trace = Path(work) / "evidence" / "snapshot.json"
        self.releases = Path(work) / "releases"
        self.enterContext(patch.object(pilot, "TRACE", self.trace))
        self.enterContext(patch.object(pilot, "RELEASES", self.releases))
        self.enterContext(patch.dict(pilot.os.environ, {"GITHUB_RUN_ID": "456", "GITHUB_RUN_ATTEMPT": "1"}))
        pilot.main("build")

    def test_rollback_reuses_baseline_release_bytes_and_requires_a_matching_digest(self):
        baseline = (self.releases / "baseline" / "checkout.json").read_bytes()
        self.assertEqual((self.releases / "rollback" / "checkout.json").read_bytes(), baseline)
        self.assertFalse((self.releases / "fault" / "checkout.json").exists())
        self.assertEqual((self.releases / "fault" / "release.json").read_bytes(),
                         (self.releases / "candidate" / "release.json").read_bytes())
        with patch.object(pilot, "fetch", return_value=(200, baseline, 1)), patch.object(pilot.time, "sleep"):
            pilot.main("recovery")
        run = pilot.read(self.trace)
        self.assertEqual(run["active_digest"], run["previous_digest"])
        self.assertEqual([e["http_status"] for e in run["events"][-3:]], [200, 200, 200])
        self.assertEqual(run["events"][-1]["requirement"], "recovery")

    def test_issue_creation_requires_a_matching_readback(self):
        body = None

        def issue_api(*args):
            nonlocal body
            if args[0] == "--method":
                body = args[-1].removeprefix("body=")
                return {"number": 321}
            self.assertEqual(args[0], f"repos/{pilot.REPO}/issues/321")
            return {"state": "open", "body": body, "html_url": f"https://github.com/{pilot.REPO}/issues/321"}

        with patch.object(pilot, "github", side_effect=issue_api):
            pilot.main("alert")
        self.assertEqual(pilot.read(self.trace)["events"][-1]["outcome"], "verified")
        with patch.object(pilot, "github", side_effect=[{"number": 321}, {"state": "closed"}]):
            with self.assertRaises(SystemExit):
                pilot.main("alert")
        self.assertEqual(pilot.read(self.trace)["events"][-1]["outcome"], "failed")

    def test_failed_health_gate_keeps_epic_open_for_attention(self):
        with self.assertRaises(SystemExit):
            pilot.main("finish")
        self.assertEqual(pilot.read(self.trace)["status"], "needs attention")

    def test_full_trace_uses_exact_release_identity(self):
        baseline = pilot.encode(pilot.BASELINE)
        candidate = pilot.encode(pilot.CANDIDATE)
        responses = [
            (200, baseline, 1), (200, baseline, 1),
            (200, candidate, 1), (200, candidate, 1),
            (200, candidate, 1), (404, b"", 1),
            *((200, baseline, 1),) * 6,
        ]
        with patch.object(pilot, "fetch", side_effect=responses), patch.object(pilot.time, "sleep"):
            for step in ("baseline", "candidate", "breach"):
                pilot.main(step)
            run = pilot.read(self.trace)
            pilot.record(run, "Alert delivery", "verified", "receipt", requirement="alert-delivery")
            pilot.main("recovery")
        pilot.main("finish")
        run = pilot.read(self.trace)
        self.assertEqual(run["status"], "open")
        self.assertEqual(run["active_digest"], run["previous_digest"])
        self.assertEqual(next(e for e in run["events"] if e["outcome"] == "breach")["http_status"], 404)
        with self.assertRaises(SystemExit):
            pilot.main("unknown")

    def test_fetch_measures_http_errors_without_following_a_fake_probe(self):
        from io import BytesIO
        from urllib.error import HTTPError

        response = HTTPError(pilot.SITE, 404, "Not found", {}, BytesIO(b"withdrawn"))
        with patch.object(pilot, "urlopen", side_effect=response) as request:
            code, body, latency = pilot.fetch("checkout.json")
        self.assertEqual((code, body), (404, b"withdrawn"))
        self.assertGreaterEqual(latency, 0)
        self.assertTrue(request.call_args.args[0].startswith(pilot.SITE + "checkout.json?probe="))

    def test_unavailable_or_wrong_release_is_not_accepted(self):
        release = pilot.encode(pilot.CANDIDATE)
        responses = [pilot.URLError("unavailable"), (404, b"", 1), (200, release, 1)]
        run = pilot.read(self.trace)
        with patch.object(pilot, "fetch", side_effect=responses), patch.object(pilot.time, "sleep"), \
             patch.object(pilot.time, "monotonic", side_effect=[0, 1, 2, 121]):
            with self.assertRaises(SystemExit):
                pilot.observe(run, "Acceptance", run["previous_digest"], 200)
        self.assertEqual(pilot.read(self.trace)["events"][-1]["outcome"], "failed")

    def test_github_receipt_uses_json_response(self):
        with patch.object(pilot.subprocess, "check_output", return_value='{"number": 17}'):
            self.assertEqual(pilot.github("repos/example/example/issues/17"), {"number": 17})


class WatchSharedStagingPilotTests(unittest.TestCase):
    def setUp(self):
        import watch_shared_pilot as watcher

        self.watcher = watcher
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.state / "run" / "snapshot.json"
        self.run = {"path": ".github/workflows/shared-staging-pilot.yml",
                    "head_branch": "codex/factory-shared-staging", "run_attempt": 1,
                    "created_at": "2026-11-29T00:00:00Z", "status": "waiting", "conclusion": None}
        self.jobs = {"jobs": [{"status": "in_progress", "name": "Deploy and observe shared staging", "steps": [
            {"name": "Deploy", "status": "completed", "conclusion": "success",
             "started_at": "2026-11-29T00:00:01Z"},
            {"name": "Monitor", "status": "in_progress", "conclusion": None},
            {"name": "Rollback", "status": "queued", "conclusion": None},
        ]}]}

    def test_waiting_run_is_live_and_downloaded_observations_are_preserved(self):
        finish = {**self.run, "status": "completed", "conclusion": "success"}

        def download(args, **kwargs):
            directory = Path(args[args.index("--dir") + 1])
            pilot.write(directory / "snapshot.json", {"status": "open", "events": [
                {"phase": "Recovery 3/3", "outcome": "passed", "timestamp": 1795910500, "http_status": 200}
            ]})
            return pilot.subprocess.CompletedProcess(args, 0)

        def waiting():
            self.assertEqual(pilot.read(self.path)["status"], "waiting")

        with patch.object(self.watcher, "github", side_effect=[self.run, self.jobs, finish, self.jobs]), \
             patch.object(self.watcher.subprocess, "run", side_effect=download), \
             patch.object(self.watcher.time, "sleep", side_effect=lambda _: waiting()):
            self.assertEqual(self.watcher.watch(42, self.state), 0)
        trace = pilot.read(self.path)
        self.assertEqual(trace["status"], "open")
        self.assertIn("Recovery 3/3", {event["phase"] for event in trace["events"]})
        self.assertNotIn("Rollback", {event["phase"] for event in trace["events"]})

    def test_missing_artifact_is_visible_and_wrong_workflow_is_rejected(self):
        failed = {**self.run, "status": "completed", "conclusion": "failure"}
        self.jobs["jobs"][0]["status"] = "completed"
        with patch.object(self.watcher, "github", side_effect=[failed, self.jobs]), \
             patch.object(self.watcher.subprocess, "run",
                          return_value=pilot.subprocess.CompletedProcess([], 1)):
            self.assertEqual(self.watcher.watch(42, self.state), 1)
        self.assertEqual(pilot.read(self.path)["status"], "needs attention")
        with patch.object(self.watcher, "github", return_value={**self.run, "path": "wrong"}):
            with self.assertRaises(ValueError):
                self.watcher.watch(42, self.state)
