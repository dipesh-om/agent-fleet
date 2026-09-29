import contextlib
import os
import sys
import time
import unittest

_LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from fleetlib import detect  # noqa: E402
from fleetlib.transcript import Info, Sub  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
NOW = 1_800_000_000.0


@contextlib.contextmanager
def tz(spec):
    """Set the process TZ (POSIX string, no tzdata needed) and always restore it."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = spec
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def pane(name):
    with open(os.path.join(FIX, "panes", name + ".txt"), encoding="utf-8") as f:
        return f.read()


def info(idle=0, text="hello", final=False, subs=()):
    """Info whose transcript was last written `idle` seconds before NOW."""
    return Info(exists=True, mtime=NOW - idle, last_text=text, last_is_final=final,
                subagents=list(subs))


def sub(silent, finished=False):
    return Sub(path="agent-x.jsonl", mtime=NOW - silent, finished=finished)


def kinds(p, i, now=NOW):
    return [c.kind for c in detect.session_conditions("a", p, i, now)]


WAIT = "Waiting on Task 5 agent to finish; it is still running."


class Stalled(unittest.TestCase):
    def test_stalled_fixture(self):
        cs = detect.session_conditions("myapp/api", pane("stalled"), info(2700, WAIT), NOW)
        self.assertEqual([(c.key, c.kind) for c in cs], [("myapp/api:stalled", "stalled")])

    def test_boundary_1200(self):
        self.assertEqual(kinds(pane("stalled"), info(1199, WAIT)), [])
        self.assertEqual(kinds(pane("stalled"), info(1200, WAIT)), ["stalled"])

    def test_live_subagent_exempts(self):
        self.assertEqual(kinds(pane("stalled"), info(2700, WAIT, subs=[sub(60)])), [])

    def test_subagent_live_window_boundary(self):
        # silent 1799 s still counts as running (exempt); at 1800 s it is dead, so stalled
        self.assertEqual(kinds(pane("stalled"), info(2700, WAIT, subs=[sub(1799)])), [])
        self.assertEqual(kinds(pane("stalled"), info(2700, WAIT, subs=[sub(1800)])),
                         ["stalled", "dead-subagent"])

    def test_finished_subagent_does_not_exempt(self):
        self.assertEqual(kinds(pane("stalled"), info(2700, WAIT, subs=[sub(60, True)])), ["stalled"])

    def test_needs_waiting_text(self):
        self.assertEqual(kinds(pane("stalled"), info(2700, "All quiet here.")), [])

    def test_other_waiting_phrases(self):
        for t in ("waiting for the subagent", "The agent is still running", "subagent running now"):
            self.assertEqual(kinds(pane("stalled"), info(2700, t)), ["stalled"], t)

    def test_busy_pane_is_not_stalled(self):
        self.assertEqual(kinds(pane("busy"), info(2700, WAIT)), ["hung"])  # hung, never stalled

    def test_text_format_local_time(self):
        now = 86400 * 100 + 22 * 3600 + 40 * 60  # 22:40 UTC
        i = Info(exists=True, mtime=now - 45 * 60, last_text=WAIT, last_is_final=False,
                 subagents=[Sub("agent-1.jsonl", now - 45 * 60, True)])
        with tz("UTC0"):
            c = detect.session_conditions("myapp/api", pane("stalled"), i, now)[0]
            self.assertEqual(c.text,
                             'stalled 45m ("Waiting on Task 5 agent"; agent log silent since 21:55)')
        with tz("IST-5:30"):
            c = detect.session_conditions("myapp/api", pane("stalled"), i, now)[0]
            self.assertTrue(c.text.endswith("silent since 03:25)"), c.text)

    def test_text_format_configured_timezone(self):
        now = 86400 * 100 + 22 * 3600 + 40 * 60  # 22:40 UTC
        i = Info(exists=True, mtime=now - 45 * 60, last_text=WAIT, last_is_final=False,
                 subagents=[Sub("agent-1.jsonl", now - 45 * 60, True)])
        with tz("IST-5:30"):  # the machine zone must not matter
            c = detect.session_conditions("a", pane("stalled"), i, now, "UTC")[0]
            self.assertTrue(c.text.endswith("silent since 21:55)"), c.text)
        with tz("UTC0"):
            c = detect.session_conditions("a", pane("stalled"), i, now, "Asia/Kolkata")[0]
            self.assertTrue(c.text.endswith("silent since 03:25)"), c.text)

    def test_silent_since_uses_newest_of_transcript_and_subagents(self):
        now = 86400 * 100 + 22 * 3600 + 40 * 60
        i = Info(exists=True, mtime=now - 45 * 60, last_text=WAIT,
                 subagents=[Sub("agent-1.jsonl", now - 40 * 60, True)])
        with tz("UTC0"):
            c = detect.session_conditions("a", pane("stalled"), i, now)[0]
        self.assertTrue(c.text.startswith("stalled 45m"), c.text)
        self.assertTrue(c.text.endswith("since 22:00)"), c.text)

    def test_review_wait_is_not_stalled(self):
        t = "Waiting for your review before the next task."
        self.assertEqual(kinds(pane("stalled"), info(2700, t)), [])

    def test_reagent_is_not_an_agent(self):
        self.assertEqual(kinds(pane("stalled"), info(2700, "The reagent is still running low")), [])

    def test_fenced_code_is_ignored(self):
        t = "Here is the log:\n```\nwaiting for agent\n```\nAll good."
        self.assertEqual(kinds(pane("stalled"), info(2700, t)), [])
        self.assertEqual(kinds(pane("stalled"), info(2700, "x\n```\nwaiting for agent")), [])

    def test_text_outside_fence_still_matches(self):
        t = "```\ncode\n```\nWaiting on Task 5 agent."
        self.assertEqual(kinds(pane("stalled"), info(2700, t)), ["stalled"])

    def test_quote_capped_at_160(self):
        t = "waiting on " + "x" * 300 + " agent"
        c = detect.session_conditions("a", pane("stalled"), info(2700, t), NOW)[0]
        quote = c.text.split('("', 1)[1].split('";', 1)[0]
        self.assertEqual(quote, t[-160:])

    def test_multiline_and_unicode(self):
        t = "Status \u2714\n\nWaiting on the Task 5 agent \u2014 still running.\nMore text"
        c = detect.session_conditions("a", pane("stalled"), info(2700, t), NOW)[0]
        self.assertIn("Waiting on the Task 5 agent", c.text)


class Hung(unittest.TestCase):
    def test_hung(self):
        cs = detect.session_conditions("a", pane("busy"), info(31 * 60), NOW)
        self.assertEqual([c.kind for c in cs], ["hung"])
        self.assertTrue(cs[0].text.startswith("hung 31m"), cs[0].text)

    def test_not_hung_29(self):
        self.assertEqual(kinds(pane("busy"), info(29 * 60)), [])

    def test_boundary_1800(self):
        self.assertEqual(kinds(pane("busy"), info(1799)), [])
        self.assertEqual(kinds(pane("busy"), info(1800)), ["hung"])

    def test_recent_subagent_write_keeps_alive(self):
        self.assertEqual(kinds(pane("busy"), info(3600, subs=[sub(60)])), [])

    def test_idle_pane_is_not_hung(self):
        self.assertNotIn("hung", kinds(pane("idle_done"), info(3600)))


class DeadSubagent(unittest.TestCase):
    def test_dead(self):
        cs = detect.session_conditions("a", pane("busy"), info(60, subs=[sub(1800)]), NOW)
        self.assertEqual([(c.key, c.kind) for c in cs], [("a:dead-subagent", "dead-subagent")])

    def test_boundary(self):
        self.assertEqual(kinds(pane("busy"), info(60, subs=[sub(1799)])), [])

    def test_finished_subagent_ignored(self):
        self.assertEqual(kinds(pane("busy"), info(60, subs=[sub(9999, True)])), [])

    def test_one_condition_for_several(self):
        self.assertEqual(kinds(pane("busy"), info(60, subs=[sub(2000), sub(3000)])),
                         ["dead-subagent"])


class Asking(unittest.TestCase):
    Q = "Stub it or wait for the release?"

    def test_asking(self):
        cs = detect.session_conditions("a", pane("asking"), info(180, self.Q, final=True), NOW)
        self.assertEqual([c.kind for c in cs], ["asking"])
        self.assertEqual(cs[0].text, 'asking: "%s"' % self.Q)

    def test_boundary_120(self):
        self.assertEqual(kinds(pane("asking"), info(119, self.Q, final=True)), [])
        self.assertEqual(kinds(pane("asking"), info(120, self.Q, final=True)), ["asking"])

    def test_one_minute(self):
        self.assertEqual(kinds(pane("asking"), info(60, self.Q, final=True)), [])

    def test_needs_question_mark(self):
        self.assertEqual(kinds(pane("asking"), info(600, "Stub it or wait.", final=True)), [])

    def test_trailing_whitespace_ok(self):
        self.assertEqual(kinds(pane("asking"), info(600, self.Q + " \n", final=True)), ["asking"])

    def test_new_input_after_question_is_not_asking(self):
        # transcript.read resets last_is_final on any later user record (prompt or tool result)
        self.assertEqual(kinds(pane("asking"), info(600, self.Q, final=False)), [])

    def test_busy_is_not_asking(self):
        self.assertEqual(kinds(pane("busy"), info(300, self.Q, final=True)), [])

    def test_long_question_truncated_to_160(self):
        q = "y" * 100 + "x" * 200 + "?"
        c = detect.session_conditions("a", pane("asking"), info(600, q, final=True), NOW)[0]
        self.assertEqual(c.text, 'asking: "%s"' % q[-160:])

    def test_last_paragraph_used(self):
        t = "Long report here.\n\nShould I continue?"
        c = detect.session_conditions("a", pane("asking"), info(600, t, final=True), NOW)[0]
        self.assertEqual(c.text, 'asking: "Should I continue?"')


class Finished(unittest.TestCase):
    T = "All tasks are done. Draft PR #7 is open."

    def test_finished(self):
        cs = detect.session_conditions("a", pane("idle_done"), info(5, self.T, final=True), NOW)
        self.assertEqual([c.kind for c in cs], ["finished"])
        self.assertTrue(cs[0].text.startswith("finished: "), cs[0].text)

    def test_needs_final(self):
        self.assertEqual(kinds(pane("idle_done"), info(5, self.T, final=False)), [])

    def test_busy_not_finished(self):
        self.assertEqual(kinds(pane("busy"), info(5, self.T, final=True)), [])

    def test_other_phrases(self):
        for t in ("Work complete.", "Stopped after task 3.", "stopped at the review gate", "See PR #12"):
            self.assertEqual(kinds(pane("idle_done"), info(5, t, final=True)), ["finished"], t)

    def test_question_is_not_finished(self):
        for t in ("Task 3 is done. Should I start Task 4?", "Before I start, should I rebase on PR #12?"):
            cs = kinds(pane("asking"), info(600, t, final=True))
            self.assertEqual(cs, ["asking"], t)
        self.assertEqual(kinds(pane("asking"), info(5, "Task 3 is done. Start Task 4?", final=True)), [])

    def test_multiline_unicode_done(self):
        t = "Summary \u2714\n\nAll work is complete \u2014 draft PR #9 is open."
        c = detect.session_conditions("a", pane("idle_done"), info(5, t, final=True), NOW)[0]
        self.assertEqual(c.text, 'finished: "All work is complete \u2014 draft PR #9 is open."')

    def test_no_done_words(self):
        self.assertEqual(kinds(pane("idle_done"), info(5, "Working on it", final=True)), [])


class Limit(unittest.TestCase):
    def test_limit(self):
        cs = detect.session_conditions("a", pane("limit"), info(5), NOW)
        self.assertEqual([(c.key, c.kind) for c in cs], [("a:limit", "limit")])
        self.assertIn("limit", cs[0].text)

    def test_limit_regex(self):
        self.assertTrue(detect.LIMIT_RE.search("You've hit your weekly limit"))
        self.assertFalse(detect.LIMIT_RE.search("You've hit your " + "x" * 50 + " limit"))

    def test_curly_apostrophe(self):
        self.assertTrue(detect.LIMIT_RE.search("You\u2019ve hit your weekly limit"))

    def test_limit_without_transcript(self):
        self.assertEqual(kinds(pane("limit"), Info()), ["limit"])


class Missing(unittest.TestCase):
    def test_missing_transcript(self):
        for p in ("stalled", "asking", "busy", "idle_done"):
            self.assertEqual(kinds(pane(p), Info()), [], p)

    def test_no_mtime(self):
        self.assertEqual(kinds(pane("busy"), Info(exists=True)), [])

    def test_none_text(self):
        self.assertEqual(kinds(pane("idle_done"), info(9999, None, final=True)), [])

    def test_quiet(self):
        self.assertEqual(kinds(pane("busy"), info(5)), [])
        self.assertEqual(kinds(pane("idle_done"), info(5, "hello", final=True)), [])


class Usage(unittest.TestCase):
    def test_fixture(self):
        with open(os.path.join(FIX, "usage.txt"), encoding="utf-8") as f:
            self.assertEqual(detect.parse_usage(f.read()), 54)

    def test_week_higher(self):
        t = "Current session: 10% used\nCurrent week (all models): 81% used · resets x\n"
        self.assertEqual(detect.parse_usage(t), 81)

    def test_none(self):
        self.assertIsNone(detect.parse_usage(None))

    def test_over_100(self):
        self.assertEqual(detect.parse_usage("Current session: 120% used"), 120)

    def test_fraction_documented_as_int(self):
        self.assertEqual(detect.parse_usage("Current session: 5.5% used"), 5)

    def test_garbage(self):
        for t in ("", "nothing here", "Current session: many used", "50% used"):
            self.assertIsNone(detect.parse_usage(t), t)


if __name__ == "__main__":
    unittest.main()
