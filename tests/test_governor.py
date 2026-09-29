import os

from tests.helpers import FleetTestCase
from tests.test_supervisor import wait_for

MSG = "[event 10:00] 1 change / - x"


class DeliverPaneTests(FleetTestCase):
    def start(self):
        from fleetlib import config, governor, tmux
        self.governor, self.tmux = governor, tmux
        governor.ensure_governor(config.load_config())
        self.assertTrue(wait_for(lambda: "❯" in tmux.capture("governor")))
        self.inp = os.path.join(self.fleet.home, ".stub", "claude.input")

    def typed(self):
        try:
            with open(self.inp) as f:
                return f.read()
        except OSError:
            return ""

    def test_placeholder_counts_as_empty(self):
        os.environ["STUB_PLACEHOLDER"] = "1"
        self.start()
        self.assertIn('Try "', self.tmux.capture("governor"))
        self.assertTrue(self.governor.deliver(MSG))
        self.assertTrue(wait_for(lambda: MSG in self.typed()))

    def test_dim_placeholder_counts_as_empty(self):
        os.environ["STUB_PLACEHOLDER"] = "dim"
        self.start()
        self.assertTrue(self.governor.deliver(MSG))
        self.assertTrue(wait_for(lambda: MSG in self.typed()))

    def test_unsent_draft_is_not_typed_over(self):
        os.environ["STUB_PLACEHOLDER"] = "1"
        self.start()
        self.tmux.send_literal("governor", "half a thought")
        self.assertTrue(wait_for(lambda: "half a thought" in self.tmux.capture("governor")))
        self.assertFalse(self.governor.deliver(MSG))
        self.assertEqual(self.typed(), "")

    def test_multi_line_draft_is_not_typed_over(self):
        os.environ["STUB_RAW"] = "1"
        self.start()
        self.tmux.send_literal("governor", "first¶second")
        self.assertTrue(wait_for(lambda: "second" in self.tmux.capture("governor")))
        self.assertFalse(self.governor.deliver(MSG))
        self.assertEqual(self.typed(), "")

    def test_dialog_is_refused(self):
        os.environ["STUB_DIALOG"] = "1"
        self.start()
        self.assertFalse(self.governor.deliver(MSG))
        self.assertNotIn("x", self.typed())

    def test_busy_is_refused(self):
        os.environ["STUB_BUSY"] = "1"
        self.start()
        self.assertFalse(self.governor.deliver(MSG))
        self.assertEqual(self.typed(), "")
