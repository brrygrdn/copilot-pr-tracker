import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pr_panel


class PanelTests(unittest.TestCase):
    def test_title_uses_the_copilot_session_name(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"COPILOT_HOME": home}):
            workspace = Path(home) / "session-state" / "session-1" / "workspace.yaml"
            workspace.parent.mkdir(parents=True)
            workspace.write_text("id: session-1\nname: 'Batch: it''s \x1b]0;x\x07done'\nuser_named: true\n")
            self.assertEqual(pr_panel.title("session-1"), "Copilot PRs: Batch: it's ]0;xdone")
            self.assertEqual(pr_panel.title("missing"), "Copilot PRs")

    def test_renders_pr_status_and_sanitizes_terminal_control_characters(self):
        lines = pr_panel.render([{
            "repo": "acme/app",
            "number": 4,
            "title": "Ready\x1b[31m to merge",
            "status": "ready",
        }], 80)
        self.assertEqual(lines[1], "\x1b]8;;https://github.com/acme/app/pull/4\x1b\\"
                                   "\x1b[4;38;2;133;153;0macme/app#4 [ready] Ready to merge\x1b[0m\x1b]8;;\x1b\\")

    def test_narrow_row_keeps_the_pr_status_and_link(self):
        lines = pr_panel.render([
            {"repo": "acme/app", "number": 4, "status": "draft", "title": "Long title"},
        ], 12)
        self.assertEqual(lines[1], "\x1b]8;;https://github.com/acme/app/pull/4\x1b\\"
                                   "\x1b[4;38;2;131;148;150m#4 [draft]\x1b[0m\x1b]8;;\x1b\\")

    def test_does_not_link_invalid_references(self):
        lines = pr_panel.render([{"repo": "acme/app\x1b\\", "number": 4}], 80)
        self.assertNotIn("\x1b", lines[1])

    def test_limits_display_to_eight_prs_and_reports_overflow(self):
        prs = [{"repo": "acme/app", "number": n, "title": "", "status": "draft"}
               for n in range(1, 11)]
        lines = pr_panel.render(prs, 80)
        self.assertEqual(sum("acme/app#" in line for line in lines), 8)
        self.assertIn("2 more", lines[-1])


if __name__ == "__main__":
    unittest.main()
