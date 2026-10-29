"""Pool lanes: state from `claude agents --json`, transcript growth, live adoption."""
import json
import os
import time
import uuid

from tests.helpers import FleetTestCase

SID = str(uuid.uuid4())


class PoolLanesTest(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import paths, supervisor, tmux
        from fleetlib.pool import config, lanes
        self.paths, self.sup, self.tmux, self.lanes = paths, supervisor, tmux, lanes
        self.cwd = os.path.join(self.fleet.home, "wt")
        os.makedirs(self.cwd)
        self.cfg = config.load()
        self.cfg["tmux_session"] = "pool"
        self.cfg["lanes"] = {"ce-o7": {"repos": ["wb"]}, "ux-ds2": {"repos": ["wb"]}}
        self.transcript = os.path.join(paths.claude_project_dir(self.cwd), SID + ".jsonl")

    def agents(self, *rows):
        d = os.path.join(self.fleet.home, ".stub")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "agents.json"), "w") as f:
            json.dump(list(rows), f)

    def row(self, name="ce-o7-09", status="busy", sid=SID):
        return {"pid": 1, "id": "ab12cd34", "cwd": self.cwd, "kind": "background", "startedAt": 1,
                "sessionId": sid, "name": name, "status": status}

    def window(self, name, panes=1):
        if self.fleet.tmux("has-session", "-t", "=pool").returncode != 0:
            self.fleet.tmux("new-session", "-d", "-s", "pool", "-n", "base", "sleep", "600")
        self.assertEqual(self.fleet.tmux("new-window", "-d", "-t", "=pool:", "-n", name, "sleep", "600").returncode, 0)
        for _ in range(panes - 1):
            self.fleet.tmux("split-window", "-d", "-t", f"=pool:={name}", "sleep", "600")

    def grow(self, data=b"{}\n"):
        os.makedirs(os.path.dirname(self.transcript), exist_ok=True)
        with open(self.transcript, "ab") as f:
            f.write(data)

    def test_states_maps_agent_names(self):
        self.agents(self.row("ce-o7-09", "busy"))
        self.window("ce-o7")
        st = self.lanes.states(self.cfg, int(time.time()))["ce-o7"]
        self.assertEqual((st.name, st.status, st.session_id, st.cwd), ("ce-o7", "busy", SID, self.cwd))

    def test_missing_lane_is_down(self):
        self.agents(self.row("ce-o7-09", "idle"))
        self.window("ce-o7")  # ux-ds2: no agent and no window
        self.window("ux-ds2")
        self.agents(self.row("ce-o7-09", "idle"))
        out = self.lanes.states(self.cfg, int(time.time()))
        self.assertEqual(out["ux-ds2"].status, "down")
        self.assertEqual(out["ce-o7"].status, "idle")
        # a listed agent whose window is gone is down too
        self.fleet.tmux("kill-window", "-t", "=pool:=ce-o7")
        self.assertEqual(self.lanes.states(self.cfg, int(time.time()))["ce-o7"].status, "down")

    def test_transcript_growth_detected(self):
        self.agents(self.row())
        self.window("ce-o7")
        self.grow()
        now = int(time.time())
        self.assertFalse(self.lanes.states(self.cfg, now)["ce-o7"].transcript_grew_10m)
        self.assertFalse(self.lanes.states(self.cfg, now + 30)["ce-o7"].transcript_grew_10m)
        self.grow(b'{"type":"user"}\n')
        self.assertTrue(self.lanes.states(self.cfg, now + 60)["ce-o7"].transcript_grew_10m)
        self.assertTrue(self.lanes.states(self.cfg, now + 120)["ce-o7"].transcript_grew_10m)
        self.assertFalse(self.lanes.states(self.cfg, now + 60 + 601)["ce-o7"].transcript_grew_10m)
        mode = os.stat(os.path.join(self.fleet.home, "fleet", "pool", "lanes.json")).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_register_refuses_missing_window(self):
        self.agents(self.row())
        with self.assertRaises(self.lanes.LaneError):
            self.lanes.register(self.cfg, "ce-o7")  # no tmux session at all
        self.window("ce-o7", panes=2)
        with self.assertRaises(self.lanes.LaneError):
            self.lanes.register(self.cfg, "ce-o7")  # two panes
        self.window("ux-ds2")
        with self.assertRaises(self.lanes.LaneError):
            self.lanes.register(self.cfg, "ux-ds2")  # no such session in agents
        self.assertEqual(self.sup.all_sessions(), [])

    def test_register_record_is_live_and_never_restarted(self):
        self.agents(self.row())
        self.window("ce-o7")
        wid = self.tmux.window_matches("pool", "ce-o7")[0][2]
        rec = self.lanes.register(self.cfg, "ce-o7")
        stored = self.sup.get("pool/ce-o7")
        for r in (rec, stored):
            self.assertEqual((r["kind"], r["adopted"], r["observe"], r["restart"]), ("pool", True, False, False))
            self.assertEqual((r["tmux_target"], r["window_id"], r["cwd"], r["session_id"]),
                             ("pool:ce-o7", wid, os.path.realpath(self.cwd), SID))
        self.assertFalse(self.sup.observing(stored))
        # the coordinator is a window named by config, registered as pool/coordinator
        self.window("wb-watch")
        self.agents(self.row(), self.row("wb-watch-3f", "idle", str(uuid.uuid4())))
        self.assertEqual(self.lanes.register(self.cfg, "coordinator")["name"], "pool/coordinator")
        self.assertEqual(self.sup.get("pool/coordinator")["tmux_target"], "pool:wb-watch")

    def test_agents_failure_is_none_and_lane_state_unknown(self):
        self.fleet.set_stub("claude", stdout="", code=1, when="agents")
        self.window("ce-o7")
        self.assertIsNone(self.lanes.agents())
        out = self.lanes.states(self.cfg, int(time.time()))
        self.assertEqual({s.status for s in out.values()}, {"unknown"})
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "fleet", "pool", "lanes.json")))

    def test_tmux_failure_is_unknown_not_down(self):
        self.agents(self.row("ce-o7-09", "busy"))  # agents answers, but the tmux session does not exist
        out = self.lanes.states(self.cfg, int(time.time()))
        self.assertEqual({s.status for s in out.values()}, {"unknown"})
        self.assertFalse(os.path.exists(os.path.join(self.fleet.home, "fleet", "pool", "lanes.json")))

    def test_empty_agent_list_is_not_a_failure(self):
        self.agents()
        self.assertEqual(self.lanes.agents(), {})

