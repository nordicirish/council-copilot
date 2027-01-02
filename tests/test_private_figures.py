"""The warning about the Owner's real figures, checked against an invented database."""

from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_private_figures as figures  # noqa: E402
import hook_pre_tool_guard as guard  # noqa: E402
import stage_gate  # noqa: E402

SHARES = "share count of one of your stocks"
COST = "average cost of one of your stocks"
AMOUNT = "cash, value or profit amount"
TIME = "time of one of your trades"


class TestPrivateFigures(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "context").mkdir()
        self.db = self.root / "context" / "gem.db"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE portfolio_positions (ticker TEXT, shares TEXT, wac_eur TEXT, wac_usd TEXT);
                CREATE TABLE portfolio_cash (amount TEXT);
                CREATE TABLE trade_journal (ticker TEXT, shares TEXT, shares_before TEXT, shares_after TEXT,
                    wac_eur_before TEXT, wac_eur_after TEXT, realized_pnl_eur TEXT, cash_eur_before TEXT,
                    cash_eur_after TEXT, executed_at_utc TEXT);
                CREATE TABLE portfolio_daily_snapshots (holdings_value_usd TEXT, holdings_value_eur TEXT, cash_eur TEXT,
                    cash_usd TEXT, total_equity_usd TEXT, total_equity_eur TEXT, daily_pnl_usd TEXT, daily_pnl_eur TEXT,
                    realized_pnl_eur TEXT, positions_json TEXT);
                CREATE TABLE decision_log (ticker TEXT, transcript_text TEXT);
                INSERT INTO portfolio_positions VALUES ('ZZTA', '4321', '7.74', '8.470'), ('ZZTB', '12', '33.1234', NULL);
                INSERT INTO portfolio_cash VALUES ('5432.109');
                INSERT INTO trade_journal VALUES
                    ('ZZTB', '77', '0', '77', NULL, '31.4567', '-145.678', '9000', '6543.21', '2026-05-04T14:03:09.5Z');
                INSERT INTO decision_log VALUES ('ZZTA', 'TRIM ZZTA, sell 1,080 sh (25%)'), ('ZZTA', NULL);
            """)
            conn.execute("INSERT INTO portfolio_daily_snapshots (total_equity_eur, positions_json) VALUES (?, ?)",
                         ("65432.10", json.dumps([{"ticker": "ZZTB", "shares": "88", "market_value_usd": "2915.55"}])))
            conn.commit()

    def _kinds(self, line, nearby=None):
        return figures.line_kinds(line, nearby or line, figures.load_figures(self.db))

    def test_each_kind_of_figure_is_recognised(self):
        for line, kind in (
            ('{"ticker": "ZZTA", "shares": "4321"}', SHARES),
            ("Maintain 4,321 shares of ZZTA", SHARES),
            ("- [TRIM] ZZTA: sell 1080 sh", SHARES),
            ("sell 1,080 sh at the limit", SHARES),  # no stock named
            ("ZZTB (Holding: 88 shares)", SHARES),
            ('"ticker": "ZZTA", "wac": "7.740"', COST),
            ("cash of 5,432.11 left", AMOUNT),
            ("profit: -145.68", AMOUNT),
            ("equity 65432.1", AMOUNT),
            ("value $2,915.55", AMOUNT),
            ("at 2026-05-04T14:03:09Z", TIME),
        ):
            with self.subTest(line=line):
                self.assertEqual(self._kinds(line), [kind])
        self.assertEqual(self._kinds("wac_after: '31.4567'", "ticker: 'ZZTB'\nwac_after: '31.4567'"), [COST])

    def test_ordinary_lines_are_left_alone(self):
        for line in (
            "NVDA: 4321 shares",  # another stock's line, and too few words to tie it to the holding
            "ZZTA volume 4321",  # no share wording
            "ZZTB: 12 shares",  # too small to mean anything
            "limit $4321 for shares of ZZTA",  # a price
            "ZZTA moved 7.74 points",  # a short number without cost wording
            "wac 31.4567",  # no stock nearby
            "version 5432.11.2", "total 15432.11", "9000 rows", "2026-05-04T14:03:10Z",
        ):
            with self.subTest(line=line):
                expected = [SHARES] if line.startswith("NVDA") else []
                self.assertEqual(self._kinds(line), expected)

    def _git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.autocrlf=false", *args], cwd=self.root, check=True, capture_output=True)

    def _repo(self):
        self._git("init", "-q")
        (self.root / ".gitignore").write_text("context/\n", encoding="utf-8")
        (self.root / "old.txt").write_text("ZZTA 4321 shares\nplain\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "start")

    def test_only_added_lines_are_checked_and_no_figure_is_shown(self):
        self._repo()
        self.assertEqual(figures.scan(self.root), {"status": "ok", "findings": []})
        (self.root / "old.txt").write_text("ZZTA 4321 shares\nplain\ncash 5432.11\n", encoding="utf-8")
        (self.root / "new file.txt").write_text("x\nZZTA 4321 shares\n", encoding="utf-8")
        (self.root / "blob.bin").write_bytes(b"\xff\xfe4321")
        result = figures.scan(self.root, message='git commit -m "sell 1,080 sh"')
        self.assertEqual([f["where"] for f in result["findings"]],
                         ["command:1", "old.txt:3", "new file.txt:2"])
        everything = figures.scan(self.root, everything=True)
        self.assertIn("old.txt:1", [f["where"] for f in everything["findings"]])
        shown = json.dumps(result) + " ".join(figures.describe(result))
        for secret in ("4321", "4,321", "5432", "1,080", "1080"):
            self.assertNotIn(secret, shown)

        gate = stage_gate.check_private_figures(self.root, ["old.txt"])
        self.assertEqual(len(gate["warnings"]), 2)
        self.assertEqual(stage_gate.check_private_figures(self.root, [])["warnings"], [])

    def _guard(self, tool, command):
        payload = {"hook_event_name": "PreToolUse", "cwd": str(self.root), "tool_name": tool, "tool_input": {"command": command}}
        out = guard.evaluate_pre_tool_guard(json.dumps(payload), repo_root=self.root)
        return out.get("hookSpecificOutput", {})

    def test_commit_and_push_prompts_carry_the_warning(self):
        self._repo()
        clean = self._guard("Bash", "git commit -F msg.txt")
        self.assertEqual(clean["permissionDecision"], "ask")
        self.assertNotIn("PRIVATE FIGURES", clean["permissionDecisionReason"])
        self.assertEqual(self._guard("PowerShell", "git commit -F msg.txt"), {})

        (self.root / "new.txt").write_text("ZZTA 4321 shares\n", encoding="utf-8")
        for tool, command in (("Bash", "git add new.txt && git commit -F msg.txt"), ("PowerShell", "git commit -F msg.txt"),
                              ("Bash", "git push origin main"),  # no remote yet
                              ("PowerShell", "git add .; if ($?) { git commit -F m }"), ("Bash", "(git push)"),
                              ("Bash", "git --no-pager commit -F m"), ("Bash", f'git -C "{self.root}" commit -F m')):
            with self.subTest(tool=tool, command=command):
                out = self._guard(tool, command)
                self.assertEqual(out["permissionDecision"], "ask")
                self.assertIn("PRIVATE FIGURES: new.txt:1", out["permissionDecisionReason"])
                self.assertNotIn("4321", out["permissionDecisionReason"])
        self.assertEqual(self._guard("Bash", "git push --force origin main")["permissionDecision"], "deny")
        self.assertEqual(self._guard("Bash", "git status --short"), {})

    def test_push_checks_commits_that_are_not_on_the_remote_yet(self):
        self._repo()
        with tempfile.TemporaryDirectory() as remote:
            subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
            self._git("remote", "add", "origin", remote)
            self._git("push", "-q", "-u", "origin", "HEAD")
            (self.root / "new.txt").write_text("ZZTA 4321 shares\n", encoding="utf-8")
            self._git("add", "new.txt")
            self._git("commit", "-q", "-m", "add")
            self.assertEqual(figures.scan(self.root)["findings"], [])
            # Removed again, but still in the history that a push would publish.
            self._git("rm", "-q", "new.txt")
            self._git("commit", "-q", "-m", "remove; 1,080 sh")
            reason = self._guard("Bash", "git push origin main")["permissionDecisionReason"]
            self.assertRegex(reason, r"new\.txt:1 in commit [0-9a-f]{7}")
            self.assertRegex(reason, r"message:1 in commit [0-9a-f]{7}")
            self.assertNotIn("PRIVATE", self._guard("Bash", "git commit -F m")["permissionDecisionReason"])
            self._git("push", "-q")
            self.assertEqual(figures.scan(self.root, push=True)["findings"], [])

    def test_staged_text_and_awkward_diffs_are_read_correctly(self):
        self._repo()
        target = self.root / "old.txt"
        target.write_text("ZZTA 4321 shares\n++ b/other\ncash 5432.11\n", encoding="utf-8")
        self._git("config", "diff.noprefix", "true")
        self.assertEqual([f["where"] for f in figures.scan(self.root)["findings"]], ["old.txt:3"])
        self._git("add", "old.txt")
        target.write_text("ZZTA 4321 shares\nplain\n", encoding="utf-8")  # staged, then edited away
        self.assertEqual([f["where"] for f in figures.scan(self.root)["findings"]], ["old.txt:3"])
        self._git("reset", "-q")
        target.unlink()
        (self.root / "caf\u00e9 x.json").write_bytes(b'{"ticker": "ZZTA",\r\n "shares": "4321"}\r\n' + b"9" * 5000)
        self.assertEqual([f["where"] for f in figures.scan(self.root)["findings"]], ["caf\u00e9 x.json:2"])

    def test_the_folder_the_commit_runs_in_is_checked(self):
        self._repo()
        tree = self.root.parent / (self.root.name + "-tree")
        self._git("worktree", "add", "-q", str(tree))
        self.addCleanup(shutil.rmtree, tree, ignore_errors=True)
        (tree / "only here.txt").write_text("ZZTA 4321 shares\n", encoding="utf-8")
        bash = re.sub(r"^([A-Za-z]):", r"/\1", tree.as_posix())
        for command in (f"git -C ../{tree.name} commit -F m", f"git -C '{bash}' commit -F m", f"cd ../{tree.name} && git commit -F m"):
            with self.subTest(command):
                self.assertIn("only here.txt:1", self._guard("Bash", command)["permissionDecisionReason"])
        self.assertNotIn("PRIVATE", self._guard("Bash", "git commit -F m")["permissionDecisionReason"])
        other = tempfile.mkdtemp()  # not this repository: its own settings must not run
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        self.assertIsNone(guard._checkout(Path(other), self.root))
        # From a subfolder the whole checkout counts, and an unreadable path falls back to the hook's own folder.
        (tree / "sub").mkdir()
        name = tree.as_posix()
        for change in (f"Set-Location -Path {name}", f"Set-Location -LiteralPath '{name}'", f"Push-Location {name}", f"cd -- {name}",
                       f'cd /d "{name}"', f"sl -Path:{name}"):
            with self.subTest(change):
                self.assertIn("only here.txt:1", guard.private_figure_warning(f"{change}; git commit -F m", self.root))
        for cwd, command in ((tree, "cd sub && git add -A && git commit -F m"), (tree / "sub", 'cd "$PWD" && git commit -F m')):
            self.assertIn("only here.txt:1", guard.private_figure_warning(command, self.root, cwd))

    def test_long_commands_cannot_stall_the_guard(self):
        started = time.perf_counter()
        self._guard("Bash", "git " + "--ab " * 3000 + "x; git commit -m m")
        for blanks in ("\n" * 20000, " " * 20000, "\n " * 10000, ";" + "\r\n" * 10000):
            self.assertEqual(self._guard("Bash", f"echo hi{blanks}\ngit commit -F m")["permissionDecision"], "ask")
        self._guard("Bash", "git " + '-c "x=y" ' * 40 + "x")
        self.assertLess(time.perf_counter() - started, 8)

    def test_it_stops_at_its_time_limit_and_the_prompt_still_appears(self):
        self._repo()
        (self.root / "new.txt").write_text("ZZTA 4321 shares\n", encoding="utf-8")
        with mock.patch.object(guard, "FIGURE_CHECK_SECONDS", 0):
            out = self._guard("Bash", "git commit -F m")
        self.assertEqual(out["permissionDecision"], "ask")
        self.assertIn("could not finish", out["permissionDecisionReason"])
        self.assertLessEqual(guard.FIGURE_CHECK_SECONDS, 6)

    def test_without_a_database_it_is_silent_and_a_failure_is_said(self):
        self._repo()
        with mock.patch.object(figures, "load_figures", side_effect=sqlite3.OperationalError("locked")):
            result = figures.scan(self.root)
            self.assertEqual(result["status"], "error")
            self.assertIn("could not finish", figures.describe(result)[0])
            self.assertIn("could not finish", self._guard("Bash", "git commit -F m.txt")["permissionDecisionReason"])
        with closing(sqlite3.connect(self.db)) as conn:  # an older schema
            conn.execute("ALTER TABLE trade_journal DROP COLUMN shares_before")
            conn.commit()
        self.assertEqual(figures.scan(self.root)["status"], "error")
        self.assertEqual(stage_gate.check_private_figures(self.root, ["old.txt"])["status"], "error")
        self.db.unlink()
        self.assertEqual(figures.scan(self.root), {"status": "skipped", "findings": []})
        self.assertNotIn("PRIVATE", self._guard("Bash", "git commit -F m.txt")["permissionDecisionReason"])


if __name__ == "__main__":
    unittest.main()
