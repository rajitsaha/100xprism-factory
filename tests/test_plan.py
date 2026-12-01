"""T03 · persist and reload draft plans in SQLite."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from support import ROOT, IsolatedTestCase, make_repo, python_cmd

from prism_factory import store as store_mod
from prism_factory.context import Context
from prism_factory.errors import Conflict, InvalidInput, NotFound
from prism_factory.plan import describe_epic, describe_task, find_cycle, load_revision, save_draft, validate_draft
from prism_factory.store import Migration, SqliteLookup, Store, provision_sqlite, readiness

REPO = "github.com/example/checkout"
ORIGIN = "https://github.com/example/checkout.git"

SAMPLE = {
    "goal": "Show when card payments are available at checkout",
    "owner": "checkout-team",
    "target_branch": "main",
    "open_questions": [],
    "scope": ["Payment status on the checkout page"],
    "non_goals": ["Changing payment authorization"],
    "checks": [
        {"id": "checkout-e2e", "kind": "test", "description": "Checkout shows card availability"},
        {"id": "checkout-accessibility", "kind": "test", "description": "Check that the rendered checkout status is announced"},
        {"id": "checkout-a11y", "kind": "human_review", "description": "Verify screen-reader status"},
    ],
    "requirements": [
        {"id": "REQ-01", "text": "Show card availability and expose the same status to a screen reader",
         "acceptance_check_ids": ["checkout-e2e", "checkout-accessibility", "checkout-a11y"]},
    ],
    "tasks": [
        {"id": "TASK-1", "title": "Expose checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
        {"id": "TASK-2", "title": "Render checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
        {"id": "TASK-3", "title": "Verify checkout end to end", "depends_on": ["TASK-1", "TASK-2"],
         "requirement_ids": ["REQ-01"]},
    ],
}


def sample(**changes):
    doc = copy.deepcopy(SAMPLE)
    doc.update(changes)
    return doc


class ValidationTests(unittest.TestCase):
    def errors(self, doc):
        with self.assertRaises(InvalidInput) as caught:
            validate_draft(doc)
        self.assertEqual(caught.exception.code, "draft_invalid")
        return {e["code"] for e in caught.exception.details["errors"]}

    def test_checkout_sample_is_valid(self):
        self.assertEqual(len(validate_draft(sample())["tasks"]), 3)

    def test_duplicate_ids(self):
        doc = sample()
        doc["tasks"].append(copy.deepcopy(doc["tasks"][0]))
        self.assertIn("duplicate_id", self.errors(doc))
        doc = sample()
        doc["checks"].append(copy.deepcopy(doc["checks"][0]))
        self.assertIn("duplicate_id", self.errors(doc))

    def test_duplicate_dependency(self):
        doc = sample()
        doc["tasks"][2]["depends_on"] = ["TASK-1", "TASK-1"]
        self.assertIn("duplicate_dependency", self.errors(doc))

    def test_cyclic_dependency(self):
        doc = sample()
        doc["tasks"][0]["depends_on"] = ["TASK-3"]
        self.assertIn("cyclic_dependency", self.errors(doc))
        doc = sample()
        doc["tasks"][0]["depends_on"] = ["TASK-1"]
        self.assertIn("cyclic_dependency", self.errors(doc))
        self.assertEqual(find_cycle({"a": ["b"], "b": ["a"]}), ["a", "b", "a"])
        self.assertIsNone(find_cycle({"a": ["b"], "b": []}))

    def test_unknown_references(self):
        doc = sample()
        doc["tasks"][0]["requirement_ids"] = ["REQ-99"]
        doc["tasks"][1]["depends_on"] = ["TASK-404"]
        codes = self.errors(doc)
        self.assertIn("unknown_requirement", codes)
        self.assertIn("unknown_task", codes)

    def test_missing_or_unknown_acceptance_checks(self):
        doc = sample()
        doc["requirements"][0]["acceptance_check_ids"] = []
        self.assertIn("missing_acceptance_checks", self.errors(doc))
        doc = sample()
        del doc["requirements"][0]["acceptance_check_ids"]
        self.assertIn("missing_acceptance_checks", self.errors(doc))
        doc = sample()
        doc["requirements"][0]["acceptance_check_ids"] = ["checkout-e2e", "nope"]
        self.assertIn("unknown_check", self.errors(doc))

    def test_shape_errors(self):
        self.assertIn("invalid_type", self.errors([]))
        codes = self.errors({"checks": [1], "requirements": [1], "tasks": [1], "target_branch": "bad..branch",
                             "goal": "", "scope": "x"})
        self.assertTrue({"invalid_type", "required", "invalid_branch"} <= codes)
        doc = sample()
        doc["checks"][0]["kind"] = "lint"
        doc["tasks"][0]["priority"] = "high"
        doc["tasks"][0]["id"] = "bad id!"
        codes = self.errors(doc)
        self.assertTrue({"invalid_kind", "invalid_id"} <= codes)

    def test_uncovered_requirement(self):
        doc = sample()
        doc["requirements"].append({"id": "REQ-02", "text": "x", "acceptance_check_ids": ["checkout-e2e"]})
        self.assertIn("uncovered_requirement", self.errors(doc))


class StoreTestCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.tmp / "state" / "factory.sqlite3"
        provision_sqlite(self.db)
        self.store = Store(self.db)

    def tearDown(self):
        self.store.close()
        super().tearDown()

    def save(self, doc=None, **kw):
        kw.setdefault("confirm_repo", REPO)
        return save_draft(self.store, repo=kw.pop("repo", REPO), origin_url=ORIGIN, document=doc or sample(), **kw)

    def count(self, table):
        return self.store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class DraftPersistenceTests(StoreTestCase):
    def test_saves_sample_with_stable_repo_unique_ids(self):
        first = self.save()
        self.assertEqual(first["epic_id"], "EPIC-1")
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["task_ids"], {"TASK-1": "TASK-1", "TASK-2": "TASK-2", "TASK-3": "TASK-3"})
        second = self.save()
        self.assertEqual(second["epic_id"], "EPIC-2")
        self.assertEqual(second["task_ids"], {"TASK-1": "TASK-4", "TASK-2": "TASK-5", "TASK-3": "TASK-6"})
        doc = load_revision(self.store, REPO, "EPIC-2")
        deps = {t["id"]: t["depends_on"] for t in doc["tasks"]}
        self.assertEqual(deps["TASK-6"], ["TASK-4", "TASK-5"])
        # Another repo has its own ID space.
        other = self.save(repo="github.com/example/other", confirm_repo="github.com/example/other")
        self.assertEqual((other["epic_id"], other["task_ids"]["TASK-1"]), ("EPIC-1", "TASK-1"))

    def test_repo_plan_and_event_saved_together(self):
        self.save()
        types = [e["type"] for e in self.store.events()]
        self.assertEqual(types, ["repo.confirmed", "plan.draft_saved"])
        self.assertEqual(self.count("repos"), 1)

    def test_first_save_requires_repo_confirmation(self):
        with self.assertRaises(Conflict) as caught:
            save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample())
        self.assertEqual(caught.exception.code, "repo_confirmation_required")
        self.assertEqual(self.count("repos"), 0)
        self.save()
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample())  # known now

    def test_failed_validation_leaves_no_partial_revision(self):
        bad = sample()
        bad["tasks"][0]["depends_on"] = ["TASK-3"]
        with self.assertRaises(InvalidInput):
            self.save(bad)
        for table in ("repos", "epics", "tasks", "plan_revisions", "events"):
            self.assertEqual(self.count(table), 0, table)

    def test_interrupted_save_rolls_back_everything(self):
        for step in ("repo", "epic", "tasks", "revision", "event"):
            with self.subTest(step=step):
                def boom(at, step=step):
                    if at == step:
                        raise KeyboardInterrupt
                with self.assertRaises(KeyboardInterrupt):
                    self.save(_fail_after=boom)
                for table in ("repos", "epics", "tasks", "plan_revisions"):
                    self.assertEqual(self.count(table), 0, (step, table))
                self.assertEqual(self.store.events(), [])

    def test_revisions_are_immutable_and_lookups_show_current(self):
        self.save()
        doc = sample(goal="Show card availability (revised)")
        doc["tasks"] = [
            {"id": "TASK-1", "title": "Expose checkout status v2", "depends_on": [], "requirement_ids": ["REQ-01"]},
            {"id": "new-ui", "title": "Render status", "depends_on": ["TASK-1"], "requirement_ids": ["REQ-01"]},
        ]
        rev2 = self.save(doc, epic_id="EPIC-1")
        self.assertEqual(rev2["revision"], 2)
        self.assertEqual(rev2["task_ids"], {"TASK-1": "TASK-1", "new-ui": "TASK-4"})
        self.assertEqual(load_revision(self.store, REPO, "EPIC-1", 1)["goal"], SAMPLE["goal"])
        epic = describe_epic(self.store, REPO, "EPIC-1")
        self.assertEqual(epic["revision"], 2)
        self.assertEqual([t["task_id"] for t in epic["tasks"]], ["TASK-1", "TASK-4"])
        self.assertEqual(describe_task(self.store, REPO, "TASK-2")["next_action"], "removed_from_plan")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute("UPDATE plan_revisions SET document = '{}'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.conn.execute("DELETE FROM plan_revisions")

    def test_revision_of_unknown_epic(self):
        self.save()
        with self.assertRaises(NotFound):
            self.save(epic_id="EPIC-9")

    def test_lookup_interface(self):
        self.save(sample(open_questions=["Which locales?"]))
        lookup = SqliteLookup(self.store)
        self.assertTrue(lookup.repo_known(REPO))
        self.assertFalse(lookup.repo_known("github.com/x/y"))
        epic = lookup.get_epic(REPO, "EPIC-1")
        self.assertEqual((epic["status"], epic["approval_state"]), ("draft", "pending"))
        self.assertEqual(epic["next_action"], "resolve_open_questions")
        task = lookup.get_task(REPO, "TASK-3")
        self.assertEqual(task["depends_on"], ["TASK-1", "TASK-2"])
        self.assertEqual(task["unmet_prerequisites"], ["TASK-1", "TASK-2"])
        self.assertEqual(task["next_action"], "await_plan_approval")
        self.assertIsNone(lookup.get_epic("github.com/x/y", "EPIC-1"))
        self.assertIsNone(lookup.get_task(REPO, "TASK-99"))

    def test_task_next_action_after_approval(self):
        self.save()
        self.store.conn.execute("UPDATE epics SET status = 'approved'")
        self.assertEqual(describe_task(self.store, REPO, "TASK-1")["next_action"], "run_when_scheduled")
        self.assertEqual(describe_task(self.store, REPO, "TASK-3")["next_action"], "await_prerequisites")
        self.store.conn.execute("UPDATE tasks SET state = 'verified' WHERE task_id IN ('TASK-1','TASK-2')")
        self.assertEqual(describe_task(self.store, REPO, "TASK-3")["next_action"], "run_when_scheduled")
        self.assertEqual(describe_epic(self.store, REPO, "EPIC-1")["next_action"], "run_ready_tasks")
        self.store.conn.execute("UPDATE epics SET status = 'awaiting_approval'")
        self.assertEqual(describe_epic(self.store, REPO, "EPIC-1")["next_action"], "await_plan_approval")


class ProvisioningTests(IsolatedTestCase):
    def test_missing_file_is_created_and_probe_leaves_no_data(self):
        db = self.tmp / "s" / "f.sqlite3"
        report = provision_sqlite(db)
        self.assertTrue(report["created"])
        self.assertEqual(report["schema_version"], store_mod.latest_version())
        self.assertEqual(report["write_check"], "passed")
        with Store(db) as s:
            self.assertEqual(s.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(oct(db.stat().st_mode & 0o777), "0o600")

    def test_repeat_install_preserves_data(self):
        db = self.tmp / "f.sqlite3"
        provision_sqlite(db)
        with Store(db) as s:
            save_draft(s, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        again = provision_sqlite(db)
        self.assertFalse(again["created"])
        self.assertEqual(again["applied_migrations"], [])
        with Store(db) as s:
            self.assertIsNotNone(describe_epic(s, REPO, "EPIC-1"))

    def test_older_schema_is_migrated(self):
        db = self.tmp / "old.sqlite3"
        v1 = [m for m in store_mod.bundled_migrations() if m.version == 1]
        conn = store_mod.connect(db)
        store_mod.migrate(conn, v1)
        conn.close()
        report = provision_sqlite(db)
        latest = store_mod.latest_version()
        self.assertGreater(latest, 1)
        self.assertEqual((report["previous_schema_version"], report["schema_version"]), (1, latest))
        self.assertEqual(report["applied_migrations"], list(range(2, latest + 1)))

    def test_postgres_migrations_create_every_required_table_after_released_v1(self):
        # A deployed PostgreSQL database stays at its version; new tables must arrive in new
        # migrations, never by editing 0001 (which an existing database never re-runs).
        import re

        pg = store_mod.bundled_migrations("postgres")
        created = {name: m.version for m in pg
                   for name in re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", m.sql)}
        self.assertEqual([t for t in store_mod.REQUIRED_TABLES if t != "schema_migrations" and t not in created], [])
        self.assertGreater(created["owner_requests"], 1)

    def test_newer_schema_is_incompatible(self):
        db = self.tmp / "new.sqlite3"
        provision_sqlite(db)
        conn = store_mod.connect(db)
        conn.execute("INSERT INTO schema_migrations VALUES (999, 'future', 'x')")
        conn.close()
        with self.assertRaises(Conflict) as caught:
            provision_sqlite(db)
        self.assertEqual(caught.exception.code, "schema_incompatible")
        self.assertEqual(readiness(db)["code"], "schema_incompatible")

    def test_failed_migration_leaves_prior_version(self):
        db = self.tmp / "fail.sqlite3"
        provision_sqlite(db)
        fake = store_mod.bundled_migrations() + [
            Migration(len(store_mod.bundled_migrations()) + 1, "broken",
                      "CREATE TABLE ok_table (id INTEGER);\nCREATE TABLE broken (;\n")]
        with mock.patch.object(store_mod, "bundled_migrations", return_value=fake):
            with self.assertRaises(Conflict) as caught:
                provision_sqlite(db)
        self.assertEqual(caught.exception.code, "migration_failed")
        conn = store_mod.connect(db)
        self.assertEqual(store_mod.current_version(conn), store_mod.latest_version())
        self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='ok_table'").fetchone())
        conn.close()

    def test_missing_bundled_migration_blocks_before_creating_db(self):
        db = self.tmp / "none.sqlite3"
        for listing in ([], [Migration(2, "x", "")], [Migration(1, "a", ""), Migration(3, "c", "")]):
            with self.subTest(listing=listing):
                with mock.patch.object(store_mod.resources, "files") as files:
                    entries = []
                    for m in listing:
                        e = mock.Mock()
                        e.name = f"{m.version:04d}_{m.name}.sql"
                        e.read_text.return_value = m.sql
                        entries.append(e)
                    files.return_value.joinpath.return_value.iterdir.return_value = entries
                    with self.assertRaises(Conflict) as caught:
                        provision_sqlite(db)
                self.assertEqual(caught.exception.code, "migration_missing")
                self.assertFalse(db.exists())
        with mock.patch.object(store_mod.resources, "files") as files:
            files.return_value.joinpath.return_value.iterdir.side_effect = FileNotFoundError
            with self.assertRaises(Conflict):
                store_mod.bundled_migrations()

    def test_built_package_contains_migration(self):
        names = [m.name for m in store_mod.bundled_migrations()]
        self.assertEqual(names[0], "initial")

    def test_read_only_connection_fails_write_probe(self):
        db = self.tmp / "ro.sqlite3"
        provision_sqlite(db)
        conn = store_mod.connect(db, read_only=True)
        with self.assertRaises(Conflict) as caught:
            store_mod.write_probe(conn)
        conn.close()
        self.assertEqual(caught.exception.code, "database_read_only")
        if os.geteuid() != 0:
            db.chmod(0o444)
            self.assertEqual(readiness(db)["code"], "database_read_only")

    def test_readiness_states(self):
        self.assertEqual(readiness(self.tmp / "missing.sqlite3")["code"], "database_missing")
        db = self.tmp / "partial.sqlite3"
        conn = store_mod.connect(db)
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)")
        conn.close()
        self.assertEqual(readiness(db)["code"], "schema_incompatible")
        garbage = self.tmp / "garbage.sqlite3"
        garbage.write_bytes(b"this is not sqlite" * 100)
        self.assertEqual(readiness(garbage)["code"], "database_unreadable")

    def test_split_sql_keeps_trigger_bodies(self):
        stmts = store_mod.split_sql("-- c\nCREATE TABLE a (x);\n\nCREATE TRIGGER t BEFORE DELETE ON a\nBEGIN SELECT 1; END;\nSELECT 2")
        self.assertEqual(len(stmts), 3)
        self.assertIn("END;", stmts[1])


class PlanCliTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "checkout")
        self.ctx = Context(state_dir=self.tmp / "state")

    def draft(self, doc, *extra):
        payload = doc if isinstance(doc, str) else json.dumps(doc)
        return self.cli(["plan", "draft", "--repo", str(self.repo), "--stdin", "--json", *extra], stdin=payload,
                        ctx=self.ctx)

    def test_requires_installed_database(self):
        rc, out, _ = self.draft(sample(), "--confirm-repo", REPO)
        self.assertEqual((rc, out["code"]), (3, "database_missing"))

    def test_install_provisions_and_cli_round_trip(self):
        rc, out, _ = self.cli(["install"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["database"]["write_check"], "passed")
        self.assertTrue(out["database"]["created"])
        ctx = Context()  # installed defaults
        rc, out, _ = self.cli(["doctor", "--repo", str(self.repo)], ctx=ctx)
        self.assertEqual((out["status"], out["code"]), ("ok", "repo_confirmation_required"))
        self.assertEqual(out["database"]["schema_version"], store_mod.latest_version())
        rc, out, _ = self.cli(["plan", "draft", "--repo", str(self.repo), "--stdin"], stdin=json.dumps(sample()), ctx=ctx)
        self.assertEqual((rc, out["code"]), (3, "repo_confirmation_required"))
        rc, out, err = self.cli(["plan", "draft", "--repo", str(self.repo), "--stdin", "--confirm-repo", REPO],
                                stdin=json.dumps(sample()), ctx=ctx)
        self.assertEqual((rc, out["code"], out["epic_id"], out["plan_status"]), (0, "draft_saved", "EPIC-1", "draft"))
        self.assertIn("Saved EPIC-1", err)
        rc, out, _ = self.cli(["intake", "--repo", str(self.repo), "--stdin"], stdin="epic-1", ctx=ctx)
        self.assertEqual((out["code"], out["item"]["revision"]), ("epic_found", 1))
        rc, out, _ = self.cli(["intake", "--repo", str(self.repo), "--stdin"], stdin="TASK-3\n", ctx=ctx)
        self.assertEqual((out["code"], out["epic_id"]), ("task_found", "EPIC-1"))
        rc, out, _ = self.cli(["intake", "--repo", str(self.repo), "--stdin"], stdin="TASK-30", ctx=ctx)
        self.assertEqual((rc, out["code"]), (4, "not_found"))
        rc, out, _ = self.cli(["intake", "--repo", str(self.repo), "--stdin"], stdin="new idea", ctx=ctx)
        self.assertFalse(out["repo_confirmation_required"])
        rc, out, _ = self.cli(["doctor", "--repo", str(self.repo)], ctx=ctx)
        self.assertEqual(out["code"], "ready")
        rc, out, _ = self.cli(["plan", "draft", "--repo", str(self.repo), "--stdin", "--epic", "epic-1"],
                              stdin=json.dumps(sample()), ctx=ctx)
        self.assertEqual((out["epic_id"], out["revision"]), ("EPIC-1", 2))

    def test_cli_errors(self):
        provision_sqlite(self.ctx.database_path)
        rc, out, _ = self.draft("{not json", "--confirm-repo", REPO)
        self.assertEqual((rc, out["code"]), (2, "invalid_json"))
        bad = sample()
        bad["tasks"][0]["depends_on"] = ["TASK-3"]
        rc, out, _ = self.draft(bad, "--confirm-repo", REPO)
        self.assertEqual((rc, out["code"]), (2, "draft_invalid"))
        self.assertIn("cyclic_dependency", {e["code"] for e in out["errors"]})
        rc, out, _ = self.cli(["plan", "draft", "--repo", str(self.repo)], stdin="{}", ctx=self.ctx)
        self.assertEqual(out["code"], "invalid_arguments")
        rc, out, _ = self.draft(sample(), "--epic", "EPIC-x")
        self.assertEqual((rc, out["code"]), (2, "invalid_input"))
        rc, out, _ = self.draft(sample(), "--epic", "EPIC-7", "--confirm-repo", REPO)
        self.assertEqual((rc, out["code"]), (4, "not_found"))
        with Store(self.ctx.database_path) as s:
            self.assertEqual(s.conn.execute("SELECT COUNT(*) FROM plan_revisions").fetchone()[0], 0)

    def test_intake_without_database_reports_it(self):
        rc, out, _ = self.cli(["intake", "--repo", str(self.repo), "--stdin"], stdin="EPIC-1", ctx=self.ctx)
        self.assertEqual((rc, out["code"]), (3, "database_missing"))


class DevCheckoutStoreTests(IsolatedTestCase):
    def launch(self, *argv, stdin=None):
        proc = subprocess.run([*python_cmd(), str(ROOT / "scripts" / "dev_factory.py"), *argv], cwd=ROOT,
                              input=stdin, capture_output=True, text=True, timeout=60, env=dict(os.environ))
        return proc.returncode, json.loads(proc.stdout.strip().splitlines()[-1]), proc.stderr

    def test_fresh_checkout_gets_its_own_store(self):
        installed_db = self.state_root / "factory.sqlite3"
        repo = make_repo(self.tmp / "target")
        rc, out, err = self.launch("plan", "draft", "--repo", str(repo), "--stdin", "--confirm-repo", REPO,
                                   stdin=json.dumps(sample()))
        self.assertEqual((rc, out["code"], out["mode"]), (0, "draft_saved", "dev"), err)
        self.assertIn("created development database", err)
        self.assertFalse(installed_db.exists())
        dev_dbs = list((self.state_root / "dev").glob("*/factory.sqlite3"))
        self.assertEqual(len(dev_dbs), 1)
        rc, out, _ = self.launch("intake", "--repo", str(repo), "--stdin", stdin="EPIC-1")
        self.assertEqual((out["code"], out["source_root"]), ("epic_found", str(ROOT)))
        rc, out, _ = self.launch("doctor", "--repo", str(repo))
        self.assertEqual(out["code"], "ready")


if __name__ == "__main__":
    unittest.main()
