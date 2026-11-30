import tempfile
import threading
import unittest
from pathlib import Path

import staging_pilot


class StagingPilotTest(unittest.TestCase):
    def test_rollback_restores_measured_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with staging_pilot.Stage(state, 0) as stage:
                thread = threading.Thread(target=stage.serve_forever)
                thread.start()
                try:
                    self.assertIsNone(staging_pilot.snapshot(state))
                    self.assertEqual(staging_pilot.run(state, interval=0), 0)
                    run = staging_pilot.snapshot(state)
                    self.assertEqual(run['status'], 'open')
                    self.assertEqual(run['active_digest'], run['previous_digest'])
                    self.assertNotEqual(run['active_digest'], run['candidate_digest'])
                    events = run['events']
                    self.assertEqual([event['sequence'] for event in events], list(range(1, len(events) + 1)))
                    breach = next(event for event in events if event['outcome'] == 'breach')
                    self.assertEqual(breach['http_status'], 503)
                    self.assertEqual(breach['digest'], run['candidate_digest'])
                    recovery = [event for event in events if event['phase'].startswith('Recovery ')]
                    self.assertEqual(len(recovery), 3)
                    for sample in recovery:
                        self.assertGreater(sample['sequence'], breach['sequence'])
                        self.assertEqual(sample['http_status'], 200)
                        self.assertEqual(sample['digest'], run['previous_digest'])
                    self.assertEqual(staging_pilot.probe(stage.origin)['digest'], run['previous_digest'])
                    self.assertEqual(staging_pilot.probe(stage.origin)['http_status'], 200)
                    with self.assertRaises(FileExistsError):
                        staging_pilot.run(state, interval=0)
                finally:
                    stage.shutdown()
                    thread.join()

    def test_stage_reports_no_release_and_unknown_route(self):
        from urllib.error import HTTPError
        from urllib.request import urlopen

        with tempfile.TemporaryDirectory() as directory, staging_pilot.Stage(Path(directory), 0) as stage:
            thread = threading.Thread(target=stage.serve_forever, daemon=True)
            thread.start()
            try:
                with self.assertRaises(HTTPError) as missing:
                    urlopen(stage.origin + "/absent", timeout=3)
                self.assertEqual(missing.exception.code, 404)
                missing.exception.close()
                self.assertEqual(staging_pilot.probe(stage.origin)["http_status"], 503)
                staging_pilot.write(stage.state / "route.json", {"digest": "../invalid"})
                self.assertEqual(staging_pilot.probe(stage.origin)["http_status"], 503)
            finally:
                stage.shutdown()
                thread.join()

    def test_unavailable_stage_and_failed_recovery_are_recorded(self):
        from unittest.mock import patch
        from urllib.error import URLError

        baseline = staging_pilot.BASELINE
        identity = staging_pilot.digest(staging_pilot.encode(baseline))
        healthy = {**baseline, "digest": identity, "http_status": 200, "latency_ms": 1}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging_pilot.write(root / "stage.json", {"port": -1})
            with self.assertRaises(ValueError):
                staging_pilot.run(root)
            staging_pilot.write(root / "stage.json", {"port": 1})
            failure = URLError("test unavailable stage")
            with patch.object(staging_pilot, "probe", side_effect=[healthy, failure, failure]):
                self.assertEqual(staging_pilot.run(root, interval=0), 1)
            run = staging_pilot.snapshot(root)
            self.assertEqual(run["status"], "needs attention")
            self.assertIn(("Recovery", "failed"), [(e["phase"], e["outcome"]) for e in run["events"]])

    def test_cli_routes_pilot_commands_and_handles_missing_state(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch
        from factory import main

        capture = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(capture), redirect_stderr(capture):
            with patch("staging_pilot.Stage") as stage:
                conn = stage.return_value.__enter__.return_value
                conn.origin = "http://127.0.0.1:4321"
                conn.serve_forever.side_effect = KeyboardInterrupt
                self.assertEqual(main(["stage-pilot", directory]), 0)
            self.assertIn("http://127.0.0.1:4321/checkout", capture.getvalue())
            self.assertEqual(main(["run-pilot", directory]), 1)
            with patch("staging_pilot.run", return_value=0) as run:
                self.assertEqual(main(["run-pilot", directory]), 0)
                run.assert_called_once_with(Path(directory))
            with self.assertRaises(SystemExit):
                main(["dashboard", "--demo", "--pilot", directory])

    def test_dashboard_serves_staging_evidence_from_requested_run(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from factory import main

        with tempfile.TemporaryDirectory() as directory, patch("dashboard_server.DashboardServer") as server, \
             patch("_factory_live.live_snapshot", return_value={"factories": []}), redirect_stdout(io.StringIO()):
            run_dir = Path(directory) / "run"
            run_dir.mkdir()
            staging_pilot.write(run_dir / "snapshot.json", {"status": "open"})
            conn = server.return_value.__enter__.return_value
            conn.url = "http://127.0.0.1:8000/#token=fixture"
            conn.serve_forever.side_effect = KeyboardInterrupt
            self.assertEqual(main(["dashboard", "--pilot", directory, "--no-open"]), 0)
            self.assertEqual(server.call_args.args[1]()["pilot"], {"status": "open"})
