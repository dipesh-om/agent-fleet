"""fleet-watchdog: no pane text on disk, the Enter marker, idle-once-per-episode, atomic writes."""
import os
import unittest

from tests.test_watchdog import Base, MENU, MIN, T0, pane  # noqa: F401

from fleetlib import watchdog  # noqa: E402

DESC = "ZZ-DISTINCT-DESC-QQ"
TYPED = "ZZ-TYPED-TEXT-QQ"


def tree_text(root):
    out = {}
    for d, _dirs, files in os.walk(root):
        for n in files:
            with open(os.path.join(d, n)) as f:
                out[os.path.join(d, n)] = f.read()
    return out


class NoPaneText(Base):
    def test_description_and_input_text_reach_no_file_and_no_nudge(self):
        row = f"◯ general-purpose  {DESC}    1h 1m 19s · ↓ 70.8k tokens"
        self.rig.status = {"lane-a": "idle", "lane-b": "idle"}
        self.rig.panes = {"lane-a": pane(subs=[row], footer="3% until auto-compact"), "lane-b": pane(TYPED)}
        self.rig.mtime = {"/w/lane-a": T0 - 90 * MIN}
        for m in (0, 3, 3, 3):
            self.rig.run(m)
        files = tree_text(self.coord)
        self.assertTrue(any(f.endswith("state.json") for f in files))
        for path, text in files.items():
            self.assertNotIn(DESC, text, path)
            self.assertNotIn(TYPED, text, path)
        for n in self.rig.nudges:
            self.assertNotIn(DESC, n)
        self.assertIn("lane lane-a: subagent hung (61m, transcript quiet)", "\n".join(files.values()))

    def test_hung_cooldown_is_keyed_on_a_code(self):
        self.rig.status = {"lane-a": "busy"}
        self.rig.mtime = {"/w/lane-a": T0 - 90 * MIN}
        self.rig.panes = {"lane-a": pane(subs=[f"◯ general-purpose  {DESC}  61m 1s · ↓ 1k tokens"])}
        self.rig.run(0)
        self.rig.panes = {"lane-a": pane(subs=["◯ general-purpose  Another description  62m 1s · ↓ 1k tokens"])}
        self.rig.run(3)
        self.assertEqual(watchdog.last_alerts(self.rig.coord), [])    # same lane, same code: cooling down


class EnterMarker(Base):
    def stuck(self):
        self.rig.status = {"lane-a": "idle", "lane-b": "busy"}
        self.rig.panes = {"lane-a": pane("stuck text"), "lane-b": pane()}

    def pressed(self):
        return self.rig.keys.count("lane-a")

    def test_marker_survives_a_menu_and_an_unmapped_lane(self):
        self.stuck()
        self.rig.run(0)
        self.rig.run(3)
        self.assertEqual(self.pressed(), 1)
        self.rig.panes["lane-a"] = MENU                 # input record cleared by a dialog
        self.rig.run(3)
        self.rig.panes["lane-a"] = pane("stuck text")
        self.rig.run(3)
        self.rig.run(3)
        self.rig.run(3)
        self.assertEqual(self.pressed(), 1)
        saved = self.rig.status.pop("lane-a")           # window and agent gone for two runs
        self.rig.run(3)
        self.rig.run(3)
        self.rig.status["lane-a"] = saved
        self.rig.run(3)
        self.rig.run(3)
        self.rig.run(3)
        self.assertEqual(self.pressed(), 1)

    def test_marker_cleared_once_delivered_then_new_text_gets_its_own_enter(self):
        self.stuck()
        self.rig.run(0)
        self.rig.run(3)
        self.rig.panes["lane-a"] = pane()               # box empty: delivered
        self.rig.run(3)
        self.rig.panes["lane-a"] = pane("stuck text")   # same words typed again later
        self.rig.run(3)
        self.rig.run(3)
        self.assertEqual(self.pressed(), 2)

    def test_marker_cleared_when_the_lane_is_busy(self):
        self.stuck()
        self.rig.run(0)
        self.rig.run(3)
        self.rig.status["lane-a"] = "busy"
        self.rig.run(3)
        self.rig.status["lane-a"] = "idle"
        self.rig.run(3)
        self.rig.run(3)
        self.assertEqual(self.pressed(), 2)


class IdleEpisode(Base):
    def test_idle_alert_once_per_episode(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.run(0)
        for m in (16, 20, 30, 30, 30):
            self.rig.run(m)
        self.assertEqual(sum("idle" in a for a in watchdog.last_alerts(self.rig.coord)), 0)
        text = "".join(t for p, t in tree_text(os.path.join(self.coord, "inbox")).items())
        self.assertEqual(text.count("lane lane-a: idle"), 1)

    def test_new_episode_alerts_again(self):
        self.rig.status = {"lane-a": "idle"}
        self.rig.run(0)
        self.rig.run(16)
        self.rig.status["lane-a"] = "busy"
        self.rig.run(3)
        self.rig.status["lane-a"] = "idle"
        self.rig.run(3)
        self.rig.run(16)
        text = "".join(tree_text(os.path.join(self.coord, "inbox")).values())
        self.assertEqual(text.count("lane lane-a: idle"), 2)


class AtomicWrite(Base):
    def test_unique_tmp_fsync_and_replace(self):
        seen = {"fsync": 0, "src": []}
        real_fsync, real_replace = os.fsync, os.replace
        os.fsync = lambda fd: (seen.__setitem__("fsync", seen["fsync"] + 1), real_fsync(fd))[1]
        os.replace = lambda a, b: (seen["src"].append((a, b)), real_replace(a, b))[1]
        self.addCleanup(setattr, os, "fsync", real_fsync)
        self.addCleanup(setattr, os, "replace", real_replace)
        self.rig.status = {"lane-a": "busy"}
        self.rig.run(0)
        self.assertGreaterEqual(seen["fsync"], 3)
        for src, dst in seen["src"]:
            self.assertNotEqual(src, dst + ".tmp")
            self.assertEqual(os.path.dirname(src), os.path.dirname(dst))
        self.assertEqual(sorted(os.listdir(os.path.join(self.coord, "watchdog"))),
                         ["cap.json", "health.json", "lanes.json", "state.json"])


class Docs(unittest.TestCase):
    def test_cap_consumer_rule_documented(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "fleet-watchdog.md")) as f:
            d = f.read()
        self.assertIn("missing, corrupt or stale", d)
        self.assertIn("MemAvailable", d)


if __name__ == "__main__":
    unittest.main()
