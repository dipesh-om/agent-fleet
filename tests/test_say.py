import json
import os
import subprocess
import time

from tests.helpers import REPO, FleetTestCase
from tests.test_supervisor import wait_for

PROJECT = """\
repo: {repo}
base: main
tracks:
  api: {{ branch: feat-api, brief: briefs/api.md }}
  ui: {{ branch: feat-ui, brief: briefs/ui.md }}
"""

CAP_MSG = "cap reached: 2 nudges to myapp/api in the last hour — tell the human instead"


class SayTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        from fleetlib import say, supervisor, tmux
        self.say, self.sup, self.tmux = say, supervisor, tmux
        self.repo = os.path.join(self.fleet.home, "repo")
        os.makedirs(self.repo)
        pdir = os.path.join(self.fleet.home, "fleet", "myapp")
        os.makedirs(os.path.join(pdir, "briefs"))
        with open(os.path.join(pdir, "fleet.yaml"), "w") as f:
            f.write(PROJECT.format(repo=self.repo))
        self.inp = os.path.join(self.fleet.home, ".stub", "claude.input")
        os.environ["STUB_TRANSCRIPT"] = "1"  # sessions have their transcript file from the start

    def start(self, name="myapp/api"):
        self.sup.register({"name": name, "cwd": self.repo, "prompt": "first"})
        self.sup.sync()
        self.assertTrue(wait_for(lambda: self.tmux.windows().get(name)))
        self.assertTrue(wait_for(lambda: "❯" in self.tmux.capture(name)))

    def idle(self, name="myapp/api"):
        """Wait until the stub has redrawn an empty prompt after a submit."""
        self.assertTrue(wait_for(lambda: self.box(name) == "" and self.tmux.capture(name).rstrip().endswith("❯")))

    def box(self, name="myapp/api"):
        return self.tmux.input_box(self.tmux.capture(name))

    def keys(self):
        try:
            with open(os.path.join(self.fleet.home, ".stub", "claude.keys")) as f:
                return f.read()
        except OSError:
            return ""

    def draft(self, text, name="myapp/api"):
        """Type an unsent draft into the box and wait until it shows."""
        self.tmux.send_literal(name, text)
        self.assertTrue(wait_for(lambda: self.box(name) == text.split("¶")[0].strip()), self.tmux.capture(name))

    def lines(self):
        try:
            with open(self.inp) as f:
                text = f.read()
        except OSError:
            return []
        # the CLI tags every message with its sender; these tests are about the text that follows
        return text.replace("[from shell] ", "").splitlines()

    def wait_lines(self, n):
        self.assertTrue(wait_for(lambda: len(self.lines()) >= n), self.lines())
        return self.lines()

    def cli(self, *args):
        return self.fleet.run(["fleet-say", *args])

    def read_say(self):
        from fleetlib import paths
        try:
            with open(os.path.join(paths.state_dir(), "say.json")) as f:
                return json.load(f)
        except OSError:
            return {}

    def test_no_draft_sends_exactly_the_message(self):
        self.start()
        r = self.cli("myapp/api", "please redo task 3")
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertEqual(self.wait_lines(1), ["please redo task 3"])

    def test_plain_track_name_resolves(self):
        self.start()
        self.assertEqual(self.cli("api", "hi there").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["hi there"])

    def test_draft_is_cleared_and_quoted(self):
        self.start()
        self.tmux.send_literal("myapp/api", "half typed")
        self.assertTrue(wait_for(lambda: self.tmux.input_box(self.tmux.capture("myapp/api")) == "half typed"))
        r = self.cli("myapp/api", "check the tests")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "half typed") / check the tests'])
        self.assertEqual(self.tmux.input_box(self.tmux.capture("myapp/api")), "")

    def test_draft_that_cannot_be_cleared_aborts_without_sending(self):
        os.environ["STUB_SLOWCLEAR"] = "1"  # C-u deletes one character only
        self.start()
        draft = "unsent-draft-text"
        self.tmux.send_literal("myapp/api", draft)
        self.assertTrue(wait_for(lambda: self.tmux.input_box(self.tmux.capture("myapp/api")) == draft))
        r = self.cli("myapp/api", "hello")
        self.assertEqual(r.returncode, 1)
        self.assertIn("could not clear", r.stderr)
        # the draft is put back exactly as it was, and nothing was sent
        self.assertTrue(wait_for(lambda: self.tmux.input_box(self.tmux.capture("myapp/api")) == draft),
                        self.tmux.capture("myapp/api"))
        self.assertEqual(self.lines(), [])
        self.assertNotIn("myapp/api", self.read_say())

    def test_placeholder_without_draft_sends_the_message(self):
        os.environ["STUB_PLACEHOLDER"] = "1"
        self.start()
        self.assertTrue(self.tmux.input_box(self.tmux.capture("myapp/api")).startswith("Try"))
        r = self.cli("myapp/api", "do the thing")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.wait_lines(1), ["do the thing"])  # no bogus draft quoted

    def test_placeholder_with_a_real_draft_quotes_the_draft(self):
        os.environ["STUB_PLACEHOLDER"] = "1"
        self.start()
        self.tmux.send_literal("myapp/api", "half typed")
        self.assertTrue(wait_for(lambda: self.tmux.input_box(self.tmux.capture("myapp/api")) == "half typed"))
        self.assertEqual(self.cli("myapp/api", "go on").returncode, 0)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "half typed") / go on'])

    def test_leading_slash_bang_hash_are_neutralised(self):
        self.start()
        for i, m in enumerate(("/clear", "!rm x", "#note"), 1):
            self.assertTrue(self.say.say_ex("myapp/api", m, time.time(), False)[0])
            self.assertEqual(self.wait_lines(i)[-1], "Message from the governor: " + m)
        self.assertEqual(self.cli("myapp/api", "see /clear and !x", "--no-cap").returncode, 0)
        self.assertEqual(self.wait_lines(4)[-1], "see /clear and !x")

    def test_cli_tag_keeps_specials_from_the_tui(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "/clear", "--no-cap").returncode, 0)
        self.assertTrue(wait_for(lambda: "[from shell] /clear" in open(self.inp).read()))

    def test_tabs_and_control_characters_become_spaces(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "a\tb\x1bc").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["a b c"])

    def test_reason_codes(self):
        self.start()
        self.assertEqual(self.say.say_ex("myapp/ui", "x", 5.0)[:2], (False, "down"))
        self.assertEqual(self.say.say_ex("myapp/api", "x", 5.0)[:2], (True, "sent"))
        self.idle()
        self.assertEqual(self.say.say_ex("myapp/api", "x", 6.0)[:2], (True, "sent"))
        self.idle()
        self.assertEqual(self.say.say_ex("myapp/api", "x", 7.0)[:2], (False, "cap"))

    def test_concurrent_calls_cannot_both_take_the_last_slot(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "one").returncode, 0)
        ps = [subprocess.Popen([os.path.join(REPO, "bin", "fleet-say"), "myapp/api", f"racer {i}"],
                               env=self.fleet.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
              for i in (1, 2)]
        codes = sorted(p.wait(timeout=30) for p in ps)
        self.assertEqual(codes, [0, 3])
        self.assertEqual(len(self.read_say()["myapp/api"]), 2)
        self.assertEqual(len(self.wait_lines(2)), 2)

    def test_flags_only_count_outside_the_message_position(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "--help").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["--help"])
        self.assertEqual(self.cli("myapp/api", "--no-cap").returncode, 0)
        self.assertEqual(self.wait_lines(2)[-1], "--no-cap")
        self.assertEqual(len(self.read_say()["myapp/api"]), 2)
        r = self.cli("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("usage: fleet-say", r.stdout)
        r = self.cli("myapp/api", "hi", "--help")
        self.assertEqual((r.returncode, len(self.lines())), (0, 2))
        r = self.cli("myapp/api", "--", "x")  # '--' is not a message and 'x' is a third word
        self.assertEqual(r.returncode, 1)

    def test_third_nudge_in_an_hour_is_refused(self):
        self.start()
        for i in (1, 2):
            self.assertEqual(self.cli("myapp/api", f"nudge {i}").returncode, 0)
        self.wait_lines(2)
        r = self.cli("myapp/api", "nudge 3")
        self.assertEqual(r.returncode, 3)
        self.assertIn(CAP_MSG, r.stderr)
        self.assertEqual(self.lines(), ["nudge 1", "nudge 2"])
        self.assertEqual(len(self.read_say()["myapp/api"]), 2)

    def test_cap_is_a_rolling_hour_per_session(self):
        self.start()
        self.start("myapp/ui")
        t = 1_000_000.0
        self.assertEqual(self.say.say("myapp/api", "a", t), (True, ""))
        self.idle()
        self.assertEqual(self.say.say("myapp/api", "b", t + 600), (True, ""))
        self.idle()
        ok, note = self.say.say("myapp/api", "c", t + 3599)
        self.assertFalse(ok)
        self.assertEqual(note, CAP_MSG)
        self.assertEqual(self.say.say("myapp/ui", "other session", t + 3599), (True, ""))
        self.idle("myapp/ui")
        self.assertEqual(self.say.say("myapp/api", "d", t + 3601), (True, ""))  # the first one aged out
        self.idle()
        self.assertEqual(self.say.say("myapp/api", "e", t + 3602), (False, CAP_MSG))

    def test_no_cap_neither_checks_nor_records(self):
        self.start()
        for i in range(4):
            self.assertEqual(self.cli("myapp/api", f"answer {i}", "--no-cap").returncode, 0)
        self.wait_lines(4)
        self.assertEqual(self.read_say().get("myapp/api", []), [])
        for i in (1, 2):
            self.assertEqual(self.cli("myapp/api", f"nudge {i}").returncode, 0)
        self.assertEqual(self.cli("myapp/api", "answer 5", "--no-cap").returncode, 0)
        self.assertEqual(self.cli("myapp/api", "nudge 3").returncode, 3)

    def test_unknown_target_and_usage(self):
        self.start()
        r = self.cli("nosuch", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no track named 'nosuch'", r.stderr)
        self.assertEqual(self.cli("myapp/api").returncode, 1)
        self.assertEqual(self.cli().returncode, 1)
        self.assertEqual(self.cli("myapp/api", "hi", "--bogus").returncode, 1)
        self.assertEqual(self.lines(), [])

    def test_down_window_is_refused(self):
        self.start()  # myapp/ui exists in fleet.yaml but has no window
        r = self.cli("myapp/ui", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertIn("myapp/ui is not running", r.stderr)
        self.assertEqual(self.lines(), [])
        self.assertNotIn("myapp/ui", self.read_say())

    def test_governor_target(self):
        self.start("governor")
        self.assertEqual(self.cli("governor", "wake up").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["wake up"])

    def test_special_characters_arrive_intact_on_one_line(self):
        self.start()
        msg = "say \"hi\" $HOME `echo pwned` it's\nsecond ; rm -x"
        self.assertEqual(self.cli("myapp/api", msg).returncode, 0)
        self.assertEqual(self.wait_lines(1), ["say \"hi\" $HOME `echo pwned` it's / second ; rm -x"])

    def test_message_starting_with_a_dash(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "-n dashed").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["-n dashed"])

    def test_exact_window_match(self):
        # a window named "myapp/api2" must not receive a message meant for "myapp/api"
        self.start("myapp/api2")
        r = self.cli("myapp/api", "hi")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.lines(), [])
        self.assertFalse(self.say.say("myapp/api", "hi", time.time())[0])
        self.assertEqual(self.lines(), [])

    # ---- fix round 2: refuse unless the box is provably empty or a placeholder ----

    def failing(self, marker, which):
        """Patch tmux.send_literal / send_keys to fail for `marker`, passing everything else through."""
        from unittest import mock
        import subprocess as sp
        real = getattr(self.tmux, which)

        def fake(name, *a):
            if a and marker in a[0]:
                return sp.CompletedProcess([], 1, "", "boom")
            return real(name, *a)
        return mock.patch.object(self.tmux, which, fake)

    def test_dim_placeholder_without_draft_sends(self):
        os.environ["STUB_PLACEHOLDER"] = "dim"
        self.start()
        self.assertEqual(self.box(), "ask me anything")
        r = self.cli("myapp/api", "do the thing")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.wait_lines(1), ["do the thing"])
        self.assertNotIn("\x15", self.keys())  # a placeholder needs no C-u

    def test_dim_placeholder_with_a_real_draft(self):
        os.environ["STUB_PLACEHOLDER"] = "dim"
        self.start()
        self.draft("half typed")
        self.assertEqual(self.cli("myapp/api", "go on").returncode, 0)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "half typed") / go on'])

    def test_a_draft_that_only_looks_like_a_placeholder_word_is_real(self):
        self.start()
        self.draft("Try harder")  # normal rendering, no Try "..." form
        self.assertEqual(self.cli("myapp/api", "hi").returncode, 0)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "Try harder") / hi'])

    def test_dialog_is_never_typed_into(self):
        os.environ["STUB_DIALOG"] = "1"
        self.start()
        self.assertTrue(wait_for(lambda: "1. Yes" in self.tmux.capture("myapp/api")))
        r = self.cli("myapp/api", "hello")
        self.assertEqual(r.returncode, 1)
        self.assertIn("myapp/api is busy / showing a dialog — not sending", r.stderr)
        self.assertEqual((self.keys(), self.lines()), ("", []))
        self.assertNotIn("myapp/api", self.read_say())

    def test_busy_pane_is_left_alone(self):
        os.environ["STUB_BUSY"] = "1"
        self.start()
        self.draft("half typed")
        keys_before = self.keys()
        r = self.cli("myapp/api", "hello")
        self.assertEqual(r.returncode, 1)
        self.assertIn("busy / showing a dialog", r.stderr)
        self.assertEqual((self.keys(), self.box(), self.lines()), (keys_before, "half typed", []))

    def test_no_prompt_line_is_refused(self):
        from unittest import mock
        self.start()
        with mock.patch.object(self.tmux, "capture", lambda *a, **k: "just some output\n"):
            ok, code, note = self.say.say_ex("myapp/api", "hi", 1.0)
        self.assertEqual((ok, code), (False, "busy"))
        self.assertEqual(self.keys(), "")

    def test_selection_menu_variants_are_recognised(self):
        from fleetlib import say
        for pane in ("❯ 1. Yes\n  2. No\n", "Pick one\n  1) a\n❯ 2) b\n", "❯ 3.  Yes, and don't ask again\n",
                     "Choose\n❯ Yes\n  2. No\n"):
            lines = pane.splitlines()
            idx = max(i for i, l in enumerate(lines) if l.startswith("❯"))
            self.assertTrue(say._is_menu(lines, idx), pane)
        for pane in ("❯ fix 2. the thing\n", "❯ \n", "❯ Try \"x\"\n────\n"):
            self.assertFalse(say._is_menu(pane.splitlines(), 0), pane)

    def test_slow_redraw_within_the_wait_keeps_the_draft(self):
        os.environ["STUB_SLOWREDRAW"] = "1.2"
        self.start()
        self.draft("half typed")
        r = self.cli("myapp/api", "later")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "half typed") / later'])

    def test_c_u_ignored_refuses_with_the_draft_intact(self):
        from unittest import mock
        os.environ["STUB_IGNORE_CU"] = "1"
        self.start()
        self.draft("half typed")
        with mock.patch.object(self.say, "CHANGE_WAIT", 0.3):
            self.assertEqual(self.say.say_ex("myapp/api", "hello", 9.0)[:2], (False, "draft"))
        self.assertEqual((self.box(), self.lines()), ("half typed", []))
        self.assertNotIn("myapp/api", self.read_say())

    def test_multiline_draft_is_refused_untouched(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("line one¶line two")
        keys_before = self.keys()
        r = self.cli("myapp/api", "hello")
        self.assertEqual(r.returncode, 1)
        self.assertIn("multi-line", r.stderr)
        self.assertEqual(self.keys(), keys_before)
        self.assertIn("line two", self.tmux.capture("myapp/api"))
        self.assertEqual(self.lines(), [])

    def test_long_message_is_refused_before_clearing(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half typed")
        keys_before = self.keys()
        r = self.cli("myapp/api", "x" * 4000)  # the draft prefix pushes it over 4000
        self.assertEqual(r.returncode, 1)
        self.assertIn("message too long", r.stderr)
        self.assertEqual((self.keys(), self.box()), (keys_before, "half typed"))
        self.assertNotIn("myapp/api", self.read_say())
        self.assertEqual(self.cli("myapp/api", "x" * 3000).returncode, 0)

    def test_failed_send_restores_the_draft(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half typed")
        with self.failing("go on", "send_literal"):
            self.assertEqual(self.say.say("myapp/api", "go on", 1000.0), (False, "send to myapp/api failed"))
        self.assertTrue(wait_for(lambda: self.box() == "half typed"), self.tmux.capture("myapp/api"))
        self.assertEqual(self.lines(), [])
        self.assertNotIn("myapp/api", self.read_say())

    def test_failed_enter_clears_the_message_and_restores_the_draft(self):
        from unittest import mock
        import subprocess as sp
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half typed")
        real = self.tmux.send_keys

        def fake(name, *keys):
            if keys == ("Enter",):
                return sp.CompletedProcess([], 1, "", "boom")
            return real(name, *keys)
        with mock.patch.object(self.tmux, "send_keys", fake):
            self.assertEqual(self.say.say_ex("myapp/api", "go on", 1000.0)[:2], (False, "failed"))
        self.assertTrue(wait_for(lambda: self.box() == "half typed"), self.tmux.capture("myapp/api"))
        self.assertEqual(self.lines(), [])
        self.assertNotIn("myapp/api", self.read_say())

    def test_leading_specials_are_neutralised_even_after_whitespace(self):
        self.start()
        for i, m in enumerate(("  /clear", "\n!rm x", "?", "@file.txt", "\t#note"), 1):
            self.assertTrue(self.say.say_ex("myapp/api", m, time.time(), False)[0])
            self.idle()
            self.assertEqual(self.wait_lines(i)[-1], "Message from the governor: " + m.strip().replace("\n", " / "))

    def test_empty_message_is_refused_without_a_cap_slot(self):
        self.start()
        for m in ("", "   ", "\n\t "):
            r = self.cli("myapp/api", m)
            self.assertEqual(r.returncode, 1, m)
            self.assertIn("empty message", r.stderr)
        self.assertEqual((self.lines(), self.read_say()), ([], {}))

    # ---- fix round 3 ----

    def test_grey_detection_is_strict(self):
        from fleetlib import say

        def dim(sgr):
            return say._dim_text("❯ " + sgr + "text\x1b[0m")
        for sgr in ("\x1b[38;2;0;0;0m", "\x1b[38;2;30;30;30m", "\x1b[38;2;63;63;63m", "\x1b[38;2;200;200;200m",
                    "\x1b[38;2;128;40;40m", "\x1b[38;5;16m", "\x1b[38;5;232m", "\x1b[38;5;237m",
                    "\x1b[38;5;251m", "\x1b[30m", "\x1b[37m", "\x1b[m", "",
                    "\x1b[90m\x1b[91m", "\x1b[90;95m", "\x1b[90m\x1b[97m", "\x1b[90m\x1b[39m"):
            self.assertFalse(dim(sgr), repr(sgr))
        for sgr in ("\x1b[38;2;128;128;128m", "\x1b[38;2;64;64;64m", "\x1b[38;5;244m", "\x1b[38;5;238m",
                    "\x1b[38;5;250m", "\x1b[90m", "\x1b[2m", "\x1b[2;37m"):
            self.assertTrue(dim(sgr), repr(sgr))

    def test_only_control_characters_is_an_empty_message(self):
        self.start()
        for m in ("\x07", "\x1b\x1b", " ", "\u0085 \t"):
            r = self.cli("myapp/api", m)
            self.assertEqual(r.returncode, 1, repr(m))
            self.assertIn("empty message", r.stderr)
        self.assertEqual((self.lines(), self.read_say(), self.keys()), ([], {}, ""))

    def test_unicode_line_separators_are_flattened(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "a b\u0085c").returncode, 0)
        self.assertEqual(self.wait_lines(1), ["a / b / c"])

    def test_restore_gives_up_within_its_budget_and_says_so(self):
        from unittest import mock
        os.environ["STUB_SLOWCLEAR"] = "1"
        os.environ["STUB_SLOWREDRAW"] = "0.1"  # each C-u takes 0.1 s, so 55 of them cannot fit in the budget however fast the box is
        self.start()
        draft = "d" * 60
        self.draft(draft)
        t0 = time.time()
        with mock.patch.object(self.say, "RESTORE_BUDGET", 0.001), mock.patch.object(self.say, "CHANGE_WAIT", 0.3):
            ok, code, note = self.say.say_ex("myapp/api", "hello", 9.0)
        self.assertLess(time.time() - t0, 6)
        self.assertEqual((ok, code), (False, "draft"))
        self.assertIn("draft restore incomplete", note)
        self.assertEqual(self.lines(), [])
        self.assertNotIn("myapp/api", self.read_say())
        r = self.fleet.run(["fleet-say", "myapp/api", "hello"])  # the CLI turns the same into exit 1
        self.assertEqual(r.returncode, 1)

    def test_failed_enter_waits_for_a_slow_redraw_before_undoing(self):
        from unittest import mock
        import subprocess as sp
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half typed")
        real_lit, real_keys, real_cap = self.tmux.send_literal, self.tmux.send_keys, self.tmux.capture
        frozen = {"until": 0.0, "text": None}

        def lit(name, text):
            if "go on" in text:
                wait_for(lambda: self.tmux.input_box(real_cap(name)) == "")  # the C-u has been drawn
                frozen["text"] = real_cap(name, escapes=True)  # what the pane showed before the typing
            r = real_lit(name, text)
            if "go on" in text:
                frozen["until"] = time.time() + 1.0
            return r

        def cap(name, *a, **k):
            if time.time() < frozen["until"]:
                return frozen["text"]
            return real_cap(name, *a, **k)

        def keys(name, *k):
            if k == ("Enter",):
                return sp.CompletedProcess([], 1, "", "boom")
            return real_keys(name, *k)
        with mock.patch.object(self.tmux, "send_literal", lit), mock.patch.object(self.tmux, "capture", cap), \
                mock.patch.object(self.tmux, "send_keys", keys):
            self.assertEqual(self.say.say("myapp/api", "go on", 1000.0), (False, "send to myapp/api failed"))
        self.assertTrue(wait_for(lambda: self.box() == "half typed"), repr(self.keys()) + self.tmux.capture("myapp/api"))
        self.assertEqual(self.lines(), [])

    def test_leading_spaces_of_a_draft_are_kept_exactly(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("   indented draft")
        self.assertEqual(self.cli("myapp/api", "ok").returncode, 0)
        self.assertEqual(self.wait_lines(1), ['(Your unsent draft was: "   indented draft") / ok'])

    def test_leading_spaces_survive_a_restore(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("   indented draft")
        with self.failing("go on", "send_literal"):
            self.assertEqual(self.say.say_ex("myapp/api", "go on", 9.0)[:2], (False, "failed"))
        self.assertTrue(wait_for(lambda: "❯    indented draft\n" in self.tmux.capture("myapp/api")),
                        self.tmux.capture("myapp/api"))

    # ---- fix round 4: delivery is confirmed in the session transcript ----

    def transcript_path(self, name="myapp/api"):
        from fleetlib import transcript
        rec = self.sup.get(name)
        return transcript.path_for(rec["cwd"], rec["session_id"])

    def transcript_texts(self, name="myapp/api"):
        try:
            with open(self.transcript_path(name)) as f:
                return [json.loads(l)["message"]["content"] for l in f if l.strip()]
        except OSError:
            return []

    def fast(self, wait=0.6, settle=0.4):
        import contextlib
        from unittest import mock
        st = contextlib.ExitStack()
        st.enter_context(mock.patch.object(self.say, "DELIVERY_WAIT", wait))
        st.enter_context(mock.patch.object(self.say, "SETTLE", settle))
        st.enter_context(mock.patch.object(self.say, "CHANGE_WAIT", 0.5))
        return st

    def test_delivery_is_confirmed_in_the_transcript(self):
        self.start()
        self.assertEqual(self.cli("myapp/api", "hello there").returncode, 0)
        self.assertEqual(self.transcript_texts(), ["[from shell] hello there"])

    def test_an_earlier_identical_message_does_not_confirm(self):
        os.environ["STUB_DROP"] = "99"
        self.start()
        os.makedirs(os.path.dirname(self.transcript_path()), exist_ok=True)
        with open(self.transcript_path(), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hello there"}}) + "\n")
        with self.fast():
            self.assertEqual(self.say.say_ex("myapp/api", "hello there", 5.0)[:2], (False, "undelivered"))

    def test_retry_without_a_dialog_just_retypes(self):
        os.environ["STUB_DROP"] = "1"
        self.start()
        with self.fast():
            self.assertEqual(self.say.say_ex("myapp/api", "hello there", 5.0), (True, "sent", ""))
        self.assertEqual(self.wait_lines(1), ["hello there"])
        self.assertEqual(self.keys(), "hello there<CR>hello there<CR>")  # no Escape, no other key
        self.assertEqual(len(self.read_say()["myapp/api"]), 1)  # one nudge, not two

    def test_retry_with_a_known_dialog_sends_escape_first_and_nothing_else(self):
        os.environ["STUB_DIALOG_ONCE"] = "1"
        self.start()
        with self.fast():
            self.assertEqual(self.say.say_ex("myapp/api", "hello there", 5.0), (True, "sent", ""))
        self.assertEqual(self.wait_lines(1), ["hello there"])
        self.assertEqual(self.keys(), "hello there<CR>\x1bhello there<CR>")  # never Enter/arrows/digits at the dialog
        self.assertEqual(len(self.read_say()["myapp/api"]), 1)

    def test_undelivered_exits_4(self):
        import io
        import contextlib
        os.environ["STUB_DROP"] = "99"
        self.start()
        err = io.StringIO()
        with self.fast(), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = self.say.main(["myapp/api", "hello there"])
        self.assertEqual(rc, 4)
        self.assertIn("not delivered", err.getvalue())
        self.assertEqual(self.keys().count("hello there<CR>"), 2)  # first try and exactly one retry
        self.assertEqual((self.box(), self.lines()), ("", []))
        self.assertEqual(len(self.read_say()["myapp/api"]), 1)  # the attempt counts, once

    def test_not_delivered_puts_the_draft_back(self):
        os.environ["STUB_NOENTER"] = "1"  # Enter does nothing: the message just sits in the box
        self.start()
        self.draft("half typed")
        with self.fast():
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual((ok, code), (False, "undelivered"))
        self.assertIn("not delivered", note)
        self.assertTrue(wait_for(lambda: self.box() == "half typed"), self.tmux.capture("myapp/api"))
        self.assertEqual(len(self.read_say()["myapp/api"]), 1)
        msg = '(Your unsent draft was: "half typed") / hello there'
        keys = self.keys()
        self.assertEqual(keys.count(msg), 2)  # one retry, and its own unsent copy was cleared first
        self.assertIn(msg + "<CR>\x15" + msg, keys)

    def test_a_late_arrival_is_not_typed_twice(self):
        os.environ["STUB_DELAY"] = "1.0"
        self.start()
        with self.fast(wait=0.5, settle=1.6):
            self.assertEqual(self.say.say_ex("myapp/api", "hello there", 5.0), (True, "sent", ""))
        self.assertEqual(self.keys(), "hello there<CR>")
        self.assertEqual(self.transcript_texts(), ["hello there"])

    def test_a_session_without_a_transcript_record_cannot_be_confirmed(self):
        self.tmux.ensure_server()
        self.tmux.new_window("myapp/ui", self.repo, "claude")
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/ui")))
        self.assertTrue(wait_for(lambda: "❯" in self.tmux.capture("myapp/ui")))
        self.assertEqual(self.say.say_ex("myapp/ui", "hello there", 5.0),
                         (True, "sent", "sent (unconfirmed: no registry record)"))
        self.assertEqual(self.say.say("myapp/ui", "again", 6.0), (True, "sent (unconfirmed: no registry record)"))

    def test_transcript_reader_ignores_old_and_partial_lines(self):
        from fleetlib import transcript
        p = os.path.join(self.fleet.home, "t.jsonl")
        self.assertEqual((transcript.size(p), transcript.user_texts_since(p, 0)), (0, []))
        rec = lambda **k: json.dumps(k) + "\n"  # noqa: E731
        with open(p, "w") as f:
            f.write(rec(type="user", message={"content": "old one"}))
        off = transcript.size(p)
        with open(p, "a") as f:
            f.write(rec(type="user", message={"content": [{"type": "text", "text": "block text"}, {"type": "image"}]}))
            f.write(rec(type="queue-operation", operation="enqueue", content="queued text"))
            f.write(rec(type="assistant", message={"content": [{"type": "text", "text": "not a user"}]}))
            f.write("garbage\n")
            f.write('{"type": "user", "message": {"content": "half wri')
        self.assertEqual(transcript.user_texts_since(p, off), ["block text", "queued text"])
        self.assertEqual(transcript.user_texts_since(p, 10 ** 9)[:1], ["old one"])  # file shrank: start over

    def test_a_long_confirmation_wait_does_not_block_other_sessions(self):
        import threading
        from unittest import mock
        self.start()
        self.start("myapp/ui")
        release, started, out = threading.Event(), threading.Event(), {}
        real_seen = self.say._seen

        def seen(path, off, needle, wait):
            if needle.startswith("slow one"):
                started.set()
                release.wait(30)
                return True
            return real_seen(path, off, needle, wait)

        def run(key, name, msg):
            out[key] = self.say.say_ex(name, msg, 5.0)
        with mock.patch.object(self.say, "_seen", seen):
            a = threading.Thread(target=run, args=("a", "myapp/api", "slow one"))
            a.start()
            self.assertTrue(started.wait(10))  # the first sender is now parked in its confirmation wait
            b = threading.Thread(target=run, args=("b", "myapp/ui", "other"))
            b.start()
            b.join(15)
            still_waiting = a.is_alive()
            done_b = not b.is_alive()
            release.set()
            a.join(15)
            b.join(15)
        self.assertTrue(done_b and still_waiting, "another session had to wait for the first one's confirmation")
        self.assertEqual((out["a"][:2], out["b"][:2]), ((True, "sent"), (True, "sent")))

    # ---- fix round 5 ----

    def test_plain_output_with_a_dialog_phrase_gets_no_escape(self):
        os.environ["STUB_NOTE"] = "Do you want to proceed?"  # ordinary agent output, not a dialog
        os.environ["STUB_DROP"] = "1"
        self.start()
        with self.fast():
            self.assertEqual(self.say.say_ex("myapp/api", "hello there", 5.0), (True, "sent", ""))
        self.assertEqual(self.keys(), "hello there<CR>hello there<CR>")

    def test_an_unknown_dialog_gets_no_escape_and_no_retype(self):
        os.environ["STUB_DIALOG_ONCE"] = "other"
        self.start()
        with self.fast():
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual((ok, code), (False, "undelivered"))
        self.assertEqual(self.keys(), "hello there<CR>")  # not even a C-u into the dialog

    def test_escape_that_does_not_close_the_dialog_ends_the_retry(self):
        os.environ["STUB_DIALOG_ONCE"] = "1"
        os.environ["STUB_DIALOG_STICKY"] = "1"
        self.start()
        self.draft("half typed")
        with self.fast():
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual((ok, code), (False, "undelivered"))
        self.assertEqual(self.keys(), 'half typed\x15(Your unsent draft was: "half typed") / hello there<CR>\x1b')
        self.assertIn('draft was: "half typed"', note)  # it could not be put back, so it is quoted here

    def test_no_escape_while_busy(self):
        from unittest import mock
        os.environ["STUB_DIALOG_ONCE"] = "1"
        self.start()
        real = self.tmux.is_busy
        with self.fast(), mock.patch.object(self.tmux, "is_busy", lambda pane: "\x1b" not in self.keys() and
                                            "<CR>" in self.keys() or real(pane)):
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual(code, "undelivered")
        self.assertNotIn("\x1b", self.keys())

    def test_foreign_text_in_the_box_is_never_erased(self):
        from unittest import mock
        os.environ["STUB_DROP"] = "99"
        self.start()
        self.draft("half typed")
        real_seen = self.say._seen
        typed = []

        def seen(*a):
            if not typed:
                typed.append(1)
                self.tmux.send_literal("myapp/api", "operator typing")
                wait_for(lambda: self.box() == "operator typing")
            return False
        with self.fast(), mock.patch.object(self.say, "_seen", seen):
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual((ok, code), (False, "undelivered"))
        self.assertEqual(self.box(), "operator typing")
        self.assertEqual(self.keys().count("\x15"), 1)  # only the one that cleared the draft
        self.assertIn('draft was: "half typed"', note)

    def test_leftover_text_that_will_not_clear_prints_the_draft(self):
        os.environ["STUB_NOENTER"] = "1"
        os.environ["STUB_CU_LIMIT"] = "1"  # the first C-u clears the draft, later ones do nothing
        self.start()
        self.draft("half typed")
        with self.fast():
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual((ok, code), (False, "undelivered"))
        self.assertIn('draft restore incomplete (draft was: "half typed")', note)

    def test_failed_send_with_incomplete_restore_quotes_the_draft(self):
        from unittest import mock
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half typed")
        real_lit = self.tmux.send_literal

        def lit(name, text):
            if "go on" in text:
                return __import__("subprocess").CompletedProcess([], 1, "", "boom")
            return real_lit(name, text)
        with mock.patch.object(self.tmux, "send_literal", lit), \
                mock.patch.object(self.say, "_restore", lambda *a, **k: False):
            ok, code, note = self.say.say_ex("myapp/api", "go on", 9.0)
        self.assertEqual((ok, code), (False, "failed"))
        self.assertIn('draft was: "half typed"', note)

    def test_unsafe_pane_right_before_typing_restores_the_draft(self):
        from unittest import mock
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half typed")
        real_clear, real_pane = self.say._clear, self.say.Pane
        armed = []

        def clear(*a, **k):
            r = real_clear(*a, **k)
            armed.append(1)
            return r

        class P(real_pane):
            @property
            def unsafe(self):
                if armed and not getattr(P, "used", False):
                    P.used = True
                    return True
                return super().unsafe
        with mock.patch.object(self.say, "_clear", clear), mock.patch.object(self.say, "Pane", P):
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 9.0)
        self.assertEqual((ok, code), (False, "busy"))
        self.assertTrue(wait_for(lambda: self.box() == "half typed"), self.tmux.capture("myapp/api"))
        self.assertEqual((self.keys(), self.lines()), ("half typed\x15half typed", []))

    def test_missing_transcript_file_is_unconfirmed_not_retyped(self):
        self.tmux.ensure_server()
        self.sup.register({"name": "myapp/ui", "cwd": self.repo})  # a session id, but its file never appears
        self.tmux.new_window("myapp/ui", self.repo, "claude")
        self.assertTrue(wait_for(lambda: self.tmux.windows().get("myapp/ui")))
        self.assertTrue(wait_for(lambda: "❯" in self.tmux.capture("myapp/ui")))
        with self.fast():
            self.assertEqual(self.say.say_ex("myapp/ui", "hello there", 5.0),
                             (True, "sent", "sent (unconfirmed: transcript not found)"))
        self.assertEqual(self.wait_lines(1), ["hello there"])  # typed once, never twice
        self.assertEqual(len(self.read_say()["myapp/ui"]), 1)

    def test_unconfirmed_is_printed_and_exits_zero(self):
        import io
        import contextlib
        self.sup.register({"name": "myapp/ui", "cwd": self.repo})
        self.tmux.ensure_server()
        self.tmux.new_window("myapp/ui", self.repo, "claude")
        self.assertTrue(wait_for(lambda: "❯" in self.tmux.capture("myapp/ui")))
        out = io.StringIO()
        with self.fast(), contextlib.redirect_stdout(out):
            rc = self.say.main(["myapp/ui", "hello there"])
        self.assertEqual(rc, 0)
        self.assertIn("unconfirmed: transcript not found", out.getvalue())

    def test_a_queued_message_confirms_delivery(self):
        os.environ["STUB_QUEUE"] = "1"
        self.start()
        self.assertEqual(self.cli("myapp/api", "hello there").returncode, 0)
        with open(self.transcript_path()) as f:
            self.assertEqual(json.loads(f.read().splitlines()[-1])["type"], "queue-operation")

    def test_matching_is_by_start_of_the_text_not_anywhere_in_it(self):
        from fleetlib import transcript
        p = os.path.join(self.fleet.home, "t2.jsonl")
        with open(p, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "quoting: hello there is what I said"}}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": "  hello there and more \n"}}) + "\n")
        self.assertTrue(self.say._seen(p, 0, "hello there", 0))  # the second record starts with it
        with open(p, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "quoting: hello there is what I said"}}) + "\n")
        self.assertFalse(self.say._seen(p, 0, "hello there", 0))

    def test_dialog_structure_needs_more_than_a_phrase(self):
        from fleetlib import say
        yes = ("Do you want to proceed?\n❯ 1. Yes\n  2. No\n", "Do you trust the files in this folder?\n ❯ Yes\n   No\n",
               "Some settings\n\nEnter to confirm · Esc to cancel\n", "  Esc to cancel\n")
        no = ("I asked: Do you want to proceed?\n❯ \n", "Do you want to proceed?\n", "please press enter to confirm it\n",
              "the docs say esc to cancel a request\n", "Something unfamiliar\n❯ 1. Yes\n  2. No\n")
        for pane in yes:
            self.assertTrue(say._known_dialog(pane), pane)
        for pane in no:
            self.assertFalse(say._known_dialog(pane), pane)

    def test_restore_and_undo_never_type_into_a_dialog(self):
        os.environ["STUB_DIALOG"] = "footer"  # an empty prompt line, but a dialog all the same
        self.start()
        self.assertTrue(wait_for(lambda: "Enter to confirm" in self.tmux.capture("myapp/api")))
        self.assertFalse(self.say._restore("myapp/api", "half typed"))
        self.assertFalse(self.say._undo("myapp/api", "half typed", "", False, "msg"))
        self.assertFalse(self.say._undo("myapp/api", "", "", True, "msg"))  # not even a blind C-u
        self.assertEqual(self.keys(), "")

    def test_a_footer_dialog_that_stays_open_is_left_alone(self):
        os.environ["STUB_DIALOG_ONCE"] = "footer"
        os.environ["STUB_DIALOG_STICKY"] = "1"
        self.start()
        with self.fast():
            ok, code, note = self.say.say_ex("myapp/api", "hello there", 5.0)
        self.assertEqual((ok, code), (False, "undelivered"))
        self.assertEqual(self.keys(), "hello there<CR>\x1b")  # one Escape; no retype, no C-u

    def test_restore_will_not_erase_text_that_is_not_ours(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("operator typing")
        self.assertFalse(self.say._restore("myapp/api", "half typed"))
        self.assertEqual((self.box(), self.keys()), ("operator typing", "operator typing"))
        self.assertFalse(self.say._restore("myapp/api", "half typed", "the message we sent"))
        self.assertEqual(self.keys(), "operator typing")

    def test_restore_clears_a_remainder_of_the_draft_it_is_restoring(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("half")
        self.assertTrue(self.say._restore("myapp/api", "half typed"))
        self.assertTrue(wait_for(lambda: self.box() == "half typed"), self.tmux.capture("myapp/api"))

    # ---- fix round 6 ----

    ASKED = ("⏺ Two choices:\n  1. Refactor the parser\n  2. Skip it\n  Do you want to go with 1?\n"
             "\n────\n❯ \n────\n  ? for shortcuts\n")

    def test_a_numbered_question_above_an_idle_prompt_is_not_a_dialog(self):
        from fleetlib import say
        self.assertFalse(say._known_dialog(self.ASKED))
        self.assertFalse(say._known_dialog(self.ASKED.replace("❯ \n", "❯ 1. do that\n")))  # a typed draft
        self.assertFalse(say._known_dialog("Do you want to go with 1?\n\n────\n❯ Yes\n────\n"))  # an answer being typed
        self.assertFalse(say._known_dialog("Do you want to go with 1?\n❯ yes please\n"))  # ordinary typing
        far = "Do you want to go with 1?\n" + "\n".join(f"line {i}" for i in range(6)) + "\n❯ 1. Yes\n  2. No\n"
        self.assertFalse(say._known_dialog(far))  # the phrase is not near the option
        self.assertFalse(say._known_dialog("Do you want to proceed with these?\n  1. Add it\n  2. Skip it\n❯ \n"))

    def test_real_dialogs_are_still_detected_and_framed_ones_too(self):
        from fleetlib import say
        for screen in ("Do you want to proceed?\n❯ 1. Yes\n  2. No\n",
                       "Do you trust the files in this folder?\n\n ❯ 1. Yes, proceed\n   2. No, exit\n",
                       "old output\n────\nDo you want to proceed?\n\n❯ 1. Yes\n  2. No\n",
                       "╭──────────────╮\n│ Do you want to proceed? │\n│ ❯ 1. Yes │\n│   2. No │\n╰──────────────╯\n",
                       "│ Do you trust the files? │\n│                        │\n│ ❯ Yes │\n│   No │\n",
                       "Some settings\n❯ \nEnter to confirm · Esc to cancel\n",
                       "│ Enter to confirm · Esc to cancel │\n"):
            self.assertTrue(say._known_dialog(screen), screen)

    def test_a_footer_only_counts_near_the_bottom_of_the_screen(self):
        from fleetlib import say
        far = "Esc to cancel\n" + "\n".join(f"line {i}" for i in range(6)) + "\n"
        self.assertFalse(say._known_dialog(far))
        self.assertTrue(say._known_dialog("x\ny\nEsc to cancel\nz\n"))

    def test_an_idle_agent_that_asked_a_question_is_messaged(self):
        os.environ["STUB_NOTE"] = self.ASKED.split("❯")[0].rstrip("\n")  # the list, the question and a rule
        os.environ["STUB_DROP"] = "1"
        self.start()
        with self.fast():
            self.assertEqual(self.say.say_ex("myapp/api", "hello there", 5.0), (True, "sent", ""))
        self.assertEqual(self.keys(), "hello there<CR>hello there<CR>")  # sent, retried, and no Escape

    def test_short_text_is_not_taken_for_ours(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.draft("h")  # the operator is typing; "h" is also a prefix of the draft we would restore
        self.assertFalse(self.say._restore("myapp/api", "half typed", "hello there"))
        self.assertEqual((self.box(), self.keys()), ("h", "h"))
        self.assertTrue(self.say._ours("half", "half typed", ""))
        self.assertFalse(self.say._ours("hal", "half typed", ""))
        self.assertFalse(self.say._ours("he", "", "hello there"))

    def test_clearing_stops_when_a_dialog_appears_between_tries(self):
        from unittest import mock
        os.environ["STUB_SLOWCLEAR"] = "1"
        self.start()
        self.draft("unsent-draft-text")
        real = self.say.Pane

        class P(real):
            @property
            def dialog(self):
                return "\x15" in outer.keys() or super().dialog
        outer = self
        with mock.patch.object(self.say, "Pane", P):
            self.assertIsNone(self.say._clear("myapp/api", "unsent-draft-text", 5))
        self.assertEqual(self.keys().count("\x15"), 1)
