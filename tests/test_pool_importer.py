import os

from tests.helpers import FleetTestCase

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "pool")


class PoolImporterTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib.pool import importer, queue
        self.importer, self.queue = importer, queue
        self.db = queue.open_db(os.path.join(queue.pool_dir(), "queue.db"))
        self.a = os.path.join(FIX, "plan-a.md")
        self.b = os.path.join(FIX, "plan-a-renumbered.md")

    def imp(self, path):
        return self.importer.import_plan(self.db, path, "CLEAN4", "workflow-builder")

    def test_headings_and_deps(self):
        res = self.imp(self.a)
        ids = {r["id"] for r in self.db.execute("SELECT id FROM tasks")}
        self.assertEqual(ids, {"CLEAN4-T1", "CLEAN4-T2", "CLEAN4-T5", "CLEAN4-T6", "CLEAN4-T12a", "CLEAN4-T13"})
        self.assertEqual(res["added"], 6)
        import json
        self.assertEqual(json.loads(self.queue.get(self.db, "CLEAN4-T2")["deps"]), ["CLEAN4-T1"])
        self.assertEqual(json.loads(self.queue.get(self.db, "CLEAN4-T12a")["deps"]), ["CLEAN4-T2", "CLEAN2-T8"])
        self.assertEqual(json.loads(self.queue.get(self.db, "CLEAN4-T1")["deps"]), [])
        self.assertIn("CLEAN4-T1", res["no_deps"])
        self.assertNotIn("CLEAN4-T2", res["no_deps"])

    def test_heading_repo_tag(self):
        self.imp(self.a)
        t = self.queue.get(self.db, "CLEAN4-T12a")
        self.assertEqual(t["repo"], "carrum-workspace")
        self.assertEqual(t["title"], "Wire the UI")
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["repo"], "workflow-builder")

    def test_reimport_drops_only_vanished_todo(self):
        self.imp(self.a)
        self.queue.set_state(self.db, "CLEAN4-T6", "claimed", owner="ux-ds2")
        res = self.imp(self.b)
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T5")["state"], "dropped")
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T6")["state"], "claimed")
        self.assertEqual(self.queue.get(self.db, "CLEAN4-T1")["state"], "todo")
        self.assertIn("CLEAN4-T5", res["dropped"])
        self.assertNotIn("CLEAN4-T6", res["dropped"])
        ev = self.db.execute("SELECT task FROM events WHERE kind='dropped'").fetchall()
        self.assertIn("CLEAN4-T5", [r["task"] for r in ev])
        self.assertNotIn("CLEAN4-T6", [r["task"] for r in ev])

    def test_reimport_is_idempotent(self):
        self.imp(self.a)
        self.assertEqual(self.imp(self.a)["added"], 0)
