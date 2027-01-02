#!/usr/bin/env python3
"""
Warns when lines about to be committed contain the Owner's real share counts, costs, amounts or trade times.

Compares added lines with the local database (read-only) and with the saved Council calls. It reports only the
file, the line and the kind of figure: the figure itself is never printed or stored. Numbers can match by
coincidence, so this is a warning for a person to judge, never a block.

Usage: python scripts/check_private_figures.py [--push] [--all]
  --push  also check every commit that is on no remote yet
  --all   check every tracked and new file instead of only the added lines
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

DB_REL = "context/gem.db"
MIN_SHARES = 25  # smaller counts match by chance too often
MIN_SHARES_UNNAMED = 100  # "sell 480 sh" on a line that names none of the stocks
TICKER_REACH = 5  # a cost counts only with its ticker this many lines away or nearer
MAX_LINE = 5000
MAX_BYTES = 3_000_000
MAX_COMMITS = 200

_SHARES_TEXT_RE = re.compile(r"(?<![\d.,$])(\d{1,3}(?:,\d{3})+|\d+)(?:\.0+)?\s*(?:sh|shs|shares?)\b", re.IGNORECASE)
_SHARE_WORD_RE = re.compile(r"shares|\b(?:sh|shs|share|qty|quantity|holding)\b", re.IGNORECASE)
_SHARE_KEY_RE = re.compile(r"\bshares\w*[\"']?\s*[:=]", re.IGNORECASE)  # the ticker may be on the line above
_COST_WORD_RE = re.compile(r"wac|avg|average|cost", re.IGNORECASE)
_INT_RE = re.compile(r"(?<![\d.,$\u20ac])(\d{1,3}(?:,\d{3})+|\d+)(?:\.0+)?(?![\d%]|[.,]\d)")
_DECIMAL_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)\.(\d{1,8})(?![\d%]|\.\d)")
_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_WORD_RE = re.compile(r"(?<![A-Za-z0-9])\^?[A-Z][A-Z0-9.\-]{0,9}(?![A-Za-z0-9])")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Figures:
    shares: Dict[str, Set[int]] = field(default_factory=lambda: defaultdict(set))  # ticker -> counts
    costs: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))  # average cost -> tickers
    amounts: Set[str] = field(default_factory=set)  # cash, equity, profit, position values
    times: Set[str] = field(default_factory=set)  # when a trade was made, to the second


def _plain(text: str) -> str:
    """A number without thousands separators, sign or trailing zeros, so 1,234.50 equals 1234.5."""
    plain = text.strip().lstrip("+-").replace(",", "")
    return plain.rstrip("0").rstrip(".") if "." in plain else plain


def _count(text: str) -> int:
    """A share count as a number, or 0 when it is too long to be one."""
    digits = text.replace(",", "")
    return int(digits) if len(digits) <= 9 else 0


def _digits(plain: str) -> int:
    return len(plain.replace(".", "").lstrip("0"))


def _spellings(value: Any) -> Set[str]:
    """How a stored amount may be written: in full or rounded to cents."""
    text = "" if value is None else str(value)
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
        return set()
    return {_plain(text), _plain(f"{float(text):.2f}")}


def load_figures(db_path: Path) -> Figures:
    fig = Figures()
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row

        def add_shares(ticker: Any, value: Any) -> None:
            text = _plain(str(value or ""))
            if ticker and text.isdigit() and _count(text) >= MIN_SHARES:
                fig.shares[str(ticker)].add(_count(text))

        def add_amount(value: Any) -> None:
            fig.amounts.update(s for s in _spellings(value) if "." in s and _digits(s) >= 5)

        for row in conn.execute("SELECT ticker, shares, wac_eur, wac_usd FROM portfolio_positions"):
            add_shares(row["ticker"], row["shares"])
            for spelled in _spellings(row["wac_eur"]) | _spellings(row["wac_usd"]):
                fig.costs[spelled].add(row["ticker"])
        for row in conn.execute("SELECT * FROM trade_journal"):
            for key in ("shares", "shares_before", "shares_after"):
                add_shares(row["ticker"], row[key])
            for key in ("wac_eur_before", "wac_eur_after"):
                for spelled in _spellings(row[key]):
                    fig.costs[spelled].add(row["ticker"])
            for key in ("realized_pnl_eur", "cash_eur_before", "cash_eur_after"):
                add_amount(row[key])
            if _TIME_RE.match(str(row["executed_at_utc"] or "")):
                fig.times.add(str(row["executed_at_utc"])[:19])
        for row in conn.execute("SELECT amount FROM portfolio_cash"):
            add_amount(row["amount"])
        for row in conn.execute("SELECT * FROM portfolio_daily_snapshots"):
            for key in ("holdings_value_usd", "holdings_value_eur", "cash_eur", "cash_usd", "total_equity_usd",
                        "total_equity_eur", "daily_pnl_usd", "daily_pnl_eur", "realized_pnl_eur"):
                add_amount(row[key])
            try:
                held = json.loads(row["positions_json"] or "[]")
            except ValueError:
                held = []
            for item in held if isinstance(held, list) else []:
                if isinstance(item, dict):
                    add_shares(item.get("ticker"), item.get("shares"))
                    for key in ("market_value_usd", "market_value_eur", "daily_pnl_usd", "daily_pnl_eur"):
                        add_amount(item.get(key))
        for ticker, text in conn.execute("SELECT ticker, transcript_text FROM decision_log WHERE transcript_text IS NOT NULL"):
            for count in _SHARES_TEXT_RE.findall(str(text)):
                add_shares(ticker, count)
    return fig


def line_kinds(line: str, nearby: str, fig: Figures) -> List[str]:
    """Which kinds of real figure a line contains. `nearby` is the line with its neighbours, to find the ticker."""
    line = line[:MAX_LINE]
    kinds: List[str] = []
    if _SHARE_WORD_RE.search(line):
        named = {word for word in _WORD_RE.findall(line) if word in fig.shares}
        if not named and _SHARE_KEY_RE.search(line):
            named = {word for word in _WORD_RE.findall(nearby) if word in fig.shares}
        if named:
            held, counts = {n for word in named for n in fig.shares[word]}, _INT_RE.findall(line)
        else:
            held, counts = {n for s in fig.shares.values() for n in s if n >= MIN_SHARES_UNNAMED}, _SHARES_TEXT_RE.findall(line)
        if any(_count(n) in held for n in counts):
            kinds.append("share count of one of your stocks")
    decimals = {_plain(f"{whole}.{part}") for whole, part in _DECIMAL_RE.findall(line)}
    near = set(_WORD_RE.findall(nearby)) if decimals & fig.costs.keys() else set()
    if any(fig.costs[d] & near and (_digits(d) >= 5 or (_digits(d) >= 3 and _COST_WORD_RE.search(line)))
           for d in decimals & fig.costs.keys()):
        kinds.append("average cost of one of your stocks")
    if decimals & fig.amounts:
        kinds.append("cash, value or profit amount")
    if any(t in fig.times for t in _TIME_RE.findall(line)):
        kinds.append("time of one of your trades")
    return kinds


class _OutOfTime(Exception):
    pass


class _Clock:
    """One time limit for the whole check, so the hook that runs it always answers in time."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        remaining = self._end - time.monotonic()
        if remaining <= 0:
            raise _OutOfTime
        return remaining


def _git(root: Path, clock: _Clock, *args: str) -> str:
    # Output goes to a file: after a timeout, Windows would otherwise wait for the pipes of git's own child process.
    with tempfile.TemporaryFile() as out:
        proc = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=str(root), stdin=subprocess.DEVNULL,
                              stdout=out, stderr=subprocess.DEVNULL, timeout=clock.left())
        if proc.returncode != 0:
            raise OSError(f"git {args[0]} failed")
        out.seek(0)
        return out.read().decode("utf-8", errors="replace")  # not text mode, which would turn a lone CR into a new line


_DIFF = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", f"--unified={TICKER_REACH}")


def find_database(root: Path, clock: _Clock) -> Optional[Path]:
    """The local database, also from a worktree, where it lives in the main checkout."""
    if (root / DB_REL).is_file():
        return root / DB_REL
    try:
        main = (root / _git(root, clock, "rev-parse", "--git-common-dir").strip()).resolve().parent
    except (OSError, subprocess.SubprocessError):
        return None
    return main / DB_REL if (main / DB_REL).is_file() else None


def diff_lines(diff: str) -> Iterator[Tuple[str, int, str, str]]:
    """(path, line number, text, text with its neighbours) of each added line in a diff."""
    path, old_left, new_left, number = "", 0, 0, 0
    block: List[Tuple[int, bool, str]] = []  # the new side of one hunk: line number, added, text

    def added() -> Iterator[Tuple[str, int, str, str]]:
        texts = [text for _, _, text in block]
        for k, (n, is_new, text) in enumerate(block):
            if is_new and path:
                yield path, n, text, _around(texts, k)

    for line in diff.split("\n"):
        if old_left > 0 or new_left > 0:  # inside a hunk, where "+++ x" is an added line and not a file name
            if line.startswith("\\"):
                continue
            if line.startswith("-"):
                old_left -= 1
                continue
            is_new = line.startswith("+")
            block.append((number, is_new, line[1:]))
            number, new_left, old_left = number + 1, new_left - 1, old_left - (0 if is_new else 1)
            continue
        yield from added()
        block = []
        hunk = _HUNK_RE.match(line)
        if hunk:
            old_left, new_left = int(hunk.group(1) or 1), int(hunk.group(3) or 1)
            number = int(hunk.group(2))
        elif line.startswith("diff --git "):
            path = ""
        elif line.startswith("+++ "):
            path = line[6:].rstrip("\t") if line.startswith("+++ b/") else ""
    yield from added()


def _around(lines: Sequence[str], k: int) -> str:
    return "\n".join(x[:MAX_LINE] for x in lines[max(0, k - TICKER_REACH):k + TICKER_REACH + 1])


def _whole(where: str, text: str) -> Iterator[Tuple[str, int, str, str]]:
    lines = text.split("\n")
    for k, line in enumerate(lines):
        yield where, k + 1, line, _around(lines, k)


def _files(root: Path, clock: _Clock, *options: str) -> Iterator[Tuple[str, int, str, str]]:
    for rel in _git(root, clock, "ls-files", "--others", "--exclude-standard", *options).split("\n"):
        path = root / rel
        if rel and path.is_file() and path.stat().st_size <= MAX_BYTES:
            yield from _whole(rel, path.read_bytes().decode("utf-8", errors="replace"))


def _unpushed(root: Path, clock: _Clock) -> Iterator[Tuple[str, int, str, str]]:
    """Every commit that is on no remote yet, one by one: a figure removed again later is still in the history."""
    log = _git(root, clock, "log", "-p", "--format=%x00%h%x00%B%x00", f"--max-count={MAX_COMMITS}", *_DIFF,
               "HEAD", "--not", "--remotes")
    parts = log.split("\0")[1:]
    for k in range(0, len(parts) - 2, 3):
        commit = f" in commit {parts[k]}"
        yield from _whole(f"message{commit}", parts[k + 1])
        for path, number, text, nearby in diff_lines(parts[k + 2]):
            yield path + commit, number, text, nearby


def scan(root: Path, push: bool = False, everything: bool = False, message: str = "", seconds: float = 30,
         database: Optional[Path] = None) -> Dict[str, Any]:
    """{"status": "ok" | "skipped" | "error", "findings": [{"where", "kinds"}]}. Never contains a figure.

    Checks added lines that are staged, unstaged or in new files; `push` adds commits that are on no remote yet.
    """
    clock = _Clock(seconds)
    found: Dict[str, List[str]] = {}

    def sources() -> Iterator[Tuple[str, int, str, str]]:
        yield from _whole("command", message)
        if everything:
            yield from _files(root, clock, "--cached")
            return
        yield from diff_lines(_git(root, clock, "diff", *_DIFF, "HEAD", "--"))
        yield from diff_lines(_git(root, clock, "diff", "--cached", *_DIFF, "HEAD", "--"))
        yield from _files(root, clock)
        if push:
            yield from _unpushed(root, clock)

    status = "ok"
    try:
        database = database or find_database(root, clock)
        if database is None:
            return {"status": "skipped", "findings": []}
        fig = load_figures(database)
        for where, number, line, nearby in sources():
            clock.left()
            kinds = line_kinds(line, nearby, fig)
            if kinds:
                name, _, commit = where.partition(" in commit ")
                found.setdefault(f"{name}:{number}" + (f" in commit {commit}" if commit else ""), kinds)
    except (_OutOfTime, sqlite3.Error, OSError, subprocess.SubprocessError, ValueError, LookupError):
        status = "error"  # what was found before the failure is still reported
    return {"status": status, "findings": [{"where": where, "kinds": kinds} for where, kinds in found.items()]}


def describe(result: Dict[str, Any], limit: int = 10) -> List[str]:
    """Plain-English lines for a person; empty when there is nothing to say."""
    found = result["findings"]
    out = [f"{f['where']} may contain a real {' and a real '.join(f['kinds'])}" for f in found[:limit]]
    if len(found) > limit:
        out.append(f"and {len(found) - limit} more")
    if result["status"] == "error":
        out.append("the check for your real share counts and amounts could not finish")
    return out


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    result = scan(Path(__file__).resolve().parent.parent, push="--push" in args, everything="--all" in args, seconds=120)
    lines = describe(result, limit=200)
    if result["status"] == "skipped":
        print("Private figures: not checked, no local database here.")
    elif lines:
        print("Private figures: WARNING\n  " + "\n  ".join(lines))
    else:
        print("Private figures: none found.")
    return 1 if lines else 0


if __name__ == "__main__":
    raise SystemExit(main())
