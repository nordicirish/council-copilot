"""
Portfolio Performance Repository (core schema v4).

Persists exact-Decimal daily portfolio equity/P&L snapshots (`portfolio_daily_snapshots`)
and external cash flows (`portfolio_cash_flows`) inside the core SQLite database.
All decimal values are stored as exact canonical TEXT; all dates are validated YYYY-MM-DD
America/New_York trading session dates; all write timestamps are strict UTC ISO-8601.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence

from python.database.repositories.base import (
    BaseRepository,
    EntityNotFoundError,
    IntegrityConflictError,
    ValidationError,
    _resolve_effective_actor,
    decimal_to_canonical_str,
    increment_db_revision,
    repository_transaction,
    utc_now_iso,
    validate_date_str,
    validate_identifier,
    validate_timestamp_utc,
)
from python.tool_registry import authorize_financial_mutation

__all__ = [
    "PortfolioPerformanceRepository",
    "SNAPSHOT_COLUMNS",
    "CASH_FLOW_COLUMNS",
    "SNAPSHOT_SOURCES",
    "CASH_FLOW_TYPES",
    "CASH_FLOW_SOURCES",
]

SNAPSHOT_SOURCES = frozenset({"EOD_SNAPSHOT", "BACKFILLED"})
CASH_FLOW_TYPES = frozenset({"DEPOSIT", "WITHDRAWAL", "ADJUSTMENT"})
CASH_FLOW_SOURCES = frozenset({"MANUAL", "BASKET_EDIT"})

SNAPSHOT_COLUMNS = (
    "account_id",
    "session_date",
    "holdings_value_usd",
    "holdings_value_eur",
    "cash_eur",
    "cash_usd",
    "total_equity_usd",
    "total_equity_eur",
    "eurusd_rate",
    "external_cash_flow_eur",
    "external_cash_flow_usd",
    "daily_pnl_usd",
    "daily_pnl_eur",
    "daily_return_pct",
    "cumulative_twr_pct",
    "realized_pnl_eur",
    "spy_close",
    "spy_daily_return_pct",
    "source",
    "positions_json",
    "captured_at_utc",
)

_SNAPSHOT_DECIMAL_COLS = frozenset({
    "holdings_value_usd",
    "holdings_value_eur",
    "cash_eur",
    "cash_usd",
    "total_equity_usd",
    "total_equity_eur",
    "eurusd_rate",
    "external_cash_flow_eur",
    "external_cash_flow_usd",
    "daily_pnl_usd",
    "daily_pnl_eur",
    "daily_return_pct",
    "cumulative_twr_pct",
    "realized_pnl_eur",
    "spy_close",
    "spy_daily_return_pct",
})

_SNAPSHOT_NON_NEGATIVE_COLS = frozenset({
    "holdings_value_usd",
    "holdings_value_eur",
    "cash_eur",
    "cash_usd",
    "total_equity_usd",
    "total_equity_eur",
    "eurusd_rate",
    "spy_close",
})

_SNAPSHOT_REQUIRED_COLS = frozenset({
    "session_date",
    "holdings_value_usd",
    "holdings_value_eur",
    "cash_eur",
    "cash_usd",
    "total_equity_usd",
    "total_equity_eur",
    "eurusd_rate",
    "source",
})

CASH_FLOW_COLUMNS = (
    "flow_id",
    "account_id",
    "session_date",
    "flow_type",
    "amount_eur",
    "eurusd_rate",
    "amount_usd",
    "source",
    "note",
    "recorded_at_utc",
)

_CASH_FLOW_DECIMAL_COLS = frozenset({"amount_eur", "eurusd_rate", "amount_usd"})
_MAX_NOTE_LEN = 500
_MAX_POSITIONS_JSON_BYTES = 131_072


def _validate_flow_id(flow_id: Any) -> str:
    if not isinstance(flow_id, str) or len(flow_id) != 32 or any(c not in "0123456789abcdef" for c in flow_id):
        raise ValidationError("flow_id must be 32 lowercase hex characters")
    return flow_id


def _validate_decimal_text(col: str, value: Any, *, allow_none: bool = False, non_negative: bool = False) -> Optional[str]:
    if value is None:
        if allow_none:
            return None
        raise ValidationError(f"{col} is required")
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, Decimal):
        raise ValidationError(f"{col} must be an exact finite Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValidationError(f"{col} must be finite")
    if value != Decimal("0"):
        _sign, digits, exponent = value.as_tuple()
        if max(0, len(digits) + exponent) > 28:
            raise ValidationError(f"{col} exceeds maximum 28-digit precision")
    if non_negative and value < Decimal("0"):
        raise ValidationError(f"{col} cannot be negative")
    return decimal_to_canonical_str(value)


def _normalize_positions_json(raw: Any) -> str:
    if raw is None:
        return "[]"
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > _MAX_POSITIONS_JSON_BYTES:
            raise ValidationError("positions_json exceeds maximum allowed size")
        try:
            parsed = json.loads(raw)
        except ValueError as e:
            raise ValidationError(f"positions_json must be valid JSON: {e}") from e
    elif isinstance(raw, list):
        parsed = raw
    else:
        raise ValidationError("positions_json must be a JSON list or serialized JSON array")
    if not isinstance(parsed, list):
        raise ValidationError("positions_json must decode to a JSON list")
    encoded = json.dumps(parsed, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > _MAX_POSITIONS_JSON_BYTES:
        raise ValidationError("positions_json exceeds maximum allowed size")
    return encoded


def _hydrate_snapshot_row(raw: Sequence[Any]) -> Dict[str, Any]:
    item = dict(zip(SNAPSHOT_COLUMNS, raw))
    for col in _SNAPSHOT_DECIMAL_COLS:
        if item.get(col) is not None:
            item[col] = Decimal(item[col])
    try:
        item["positions"] = json.loads(item.get("positions_json") or "[]")
    except ValueError:
        item["positions"] = []
    return item


def _hydrate_cash_flow_row(raw: Sequence[Any]) -> Dict[str, Any]:
    item = dict(zip(CASH_FLOW_COLUMNS, raw))
    for col in _CASH_FLOW_DECIMAL_COLS:
        if item.get(col) is not None:
            item[col] = Decimal(item[col])
    return item


class PortfolioPerformanceRepository(BaseRepository):
    """Repository for daily portfolio snapshots and external cash flows."""

    def upsert_snapshots(
        self,
        account_id: str,
        rows: Sequence[Dict[str, Any]],
        *,
        overwrite_eod: bool = False,
        recompute_derived_only: bool = False,
        caller_role: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Atomically upserts one or more daily portfolio snapshots.

        Unless `overwrite_eod=True`, an existing `EOD_SNAPSHOT` row's holdings/cash/prices
        are never overwritten by a `BACKFILLED` row. When `recompute_derived_only=True`,
        only derived P&L/TWR/cash-flow/SPY fields are refreshed on existing `EOD_SNAPSHOT` rows.
        """
        self._check_active()
        norm_account = validate_identifier(account_id or "PRIMARY", "account_id")
        if not rows:
            return []

        prepared: List[Dict[str, Any]] = []
        for idx, rec in enumerate(rows):
            if not isinstance(rec, dict):
                raise ValidationError(f"snapshot row {idx} must be a dict")
            missing = [c for c in _SNAPSHOT_REQUIRED_COLS if rec.get(c) is None]
            if missing:
                raise ValidationError(f"snapshot row {idx} missing required field(s): {sorted(missing)}")
            sdate = validate_date_str(rec["session_date"])
            src = str(rec["source"]).strip().upper()
            if src not in SNAPSHOT_SOURCES:
                raise ValidationError(f"Invalid snapshot source: {src!r}")
            captured_utc = validate_timestamp_utc(rec.get("captured_at_utc") or utc_now_iso())

            row: Dict[str, Any] = {
                "account_id": norm_account,
                "session_date": sdate,
                "source": src,
                "positions_json": _normalize_positions_json(
                    rec["positions"] if "positions" in rec else rec.get("positions_json", "[]")
                ),
                "captured_at_utc": captured_utc,
            }
            for col in _SNAPSHOT_DECIMAL_COLS:
                val = rec.get(col)
                if val is None and col in ("external_cash_flow_eur", "external_cash_flow_usd", "cumulative_twr_pct", "realized_pnl_eur"):
                    val = Decimal("0.00")
                allow_none = col in ("daily_pnl_usd", "daily_pnl_eur", "daily_return_pct", "spy_close", "spy_daily_return_pct")
                row[col] = _validate_decimal_text(
                    col,
                    val,
                    allow_none=allow_none,
                    non_negative=col in _SNAPSHOT_NON_NEGATIVE_COLS,
                )
            if Decimal(row["eurusd_rate"]) <= Decimal("0"):
                raise ValidationError("eurusd_rate must be > 0")
            prepared.append(row)

        effective_actor = _resolve_effective_actor(caller_role)
        authorize_financial_mutation(
            operation_name="update_ssot",
            target_resource=f"portfolio_daily_snapshots/{norm_account}",
            payload={"count": len(prepared), "dates": [r["session_date"] for r in prepared[:5]]},
            caller_role=effective_actor,
        )

        cols_sql = ", ".join(SNAPSHOT_COLUMNS)
        marks = ", ".join("?" for _ in SNAPSHOT_COLUMNS)
        written: List[Dict[str, Any]] = []
        latest_ts = prepared[-1]["captured_at_utc"]

        with repository_transaction(self._conn, uow=self._uow):
            for row in prepared:
                existing = self._conn.execute(
                    "SELECT source FROM portfolio_daily_snapshots WHERE account_id = ? AND session_date = ?",
                    (norm_account, row["session_date"]),
                ).fetchone()
                try:
                    if existing is None:
                        self._conn.execute(
                            f"INSERT INTO portfolio_daily_snapshots ({cols_sql}) VALUES ({marks})",
                            tuple(row[c] for c in SNAPSHOT_COLUMNS),
                        )
                    elif existing[0] == "EOD_SNAPSHOT" and row["source"] == "BACKFILLED" and not overwrite_eod:
                        if recompute_derived_only:
                            self._conn.execute(
                                """
                                UPDATE portfolio_daily_snapshots
                                SET external_cash_flow_eur = ?,
                                    external_cash_flow_usd = ?,
                                    daily_pnl_usd = ?,
                                    daily_pnl_eur = ?,
                                    daily_return_pct = ?,
                                    cumulative_twr_pct = ?,
                                    realized_pnl_eur = ?,
                                    spy_close = COALESCE(?, spy_close),
                                    spy_daily_return_pct = COALESCE(?, spy_daily_return_pct)
                                WHERE account_id = ? AND session_date = ?
                                """,
                                (
                                    row["external_cash_flow_eur"],
                                    row["external_cash_flow_usd"],
                                    row["daily_pnl_usd"],
                                    row["daily_pnl_eur"],
                                    row["daily_return_pct"],
                                    row["cumulative_twr_pct"],
                                    row["realized_pnl_eur"],
                                    row["spy_close"],
                                    row["spy_daily_return_pct"],
                                    norm_account,
                                    row["session_date"],
                                ),
                            )
                        # Preserve existing EOD_SNAPSHOT holdings/cash/prices verbatim
                        continue
                    else:
                        update_cols = [c for c in SNAPSHOT_COLUMNS if c not in ("account_id", "session_date")]
                        set_sql = ", ".join(f"{c} = ?" for c in update_cols)
                        self._conn.execute(
                            f"UPDATE portfolio_daily_snapshots SET {set_sql} WHERE account_id = ? AND session_date = ?",
                            tuple(row[c] for c in update_cols) + (norm_account, row["session_date"]),
                        )
                except sqlite3.IntegrityError as e:
                    raise IntegrityConflictError(f"Integrity violation saving daily snapshot: {e}") from e
                written.append(row)
            increment_db_revision(self._conn, latest_ts)

        return written

    def list_snapshots(
        self,
        account_id: str = "PRIMARY",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 365,
    ) -> List[Dict[str, Any]]:
        """Chronological ascending list of daily snapshots with exact Decimal fields."""
        self._check_active()
        norm_account = validate_identifier(account_id or "PRIMARY", "account_id")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 2000:
            raise ValidationError("limit must be an integer between 1 and 2000")

        clauses = ["account_id = ?"]
        params: List[Any] = [norm_account]
        if start_date is not None:
            clauses.append("session_date >= ?")
            params.append(validate_date_str(start_date))
        if end_date is not None:
            clauses.append("session_date <= ?")
            params.append(validate_date_str(end_date))

        where_sql = " AND ".join(clauses)
        # Fetch newest `limit` rows, then reverse to chronological ascending order
        rows = self._conn.execute(
            f"SELECT {', '.join(SNAPSHOT_COLUMNS)} FROM portfolio_daily_snapshots "
            f"WHERE {where_sql} ORDER BY session_date DESC LIMIT ?",
            tuple(params + [limit]),
        ).fetchall()
        rows.reverse()
        return [_hydrate_snapshot_row(r) for r in rows]

    def get_latest_snapshot(self, account_id: str = "PRIMARY") -> Optional[Dict[str, Any]]:
        """Returns the most recent daily snapshot, or None."""
        self._check_active()
        norm_account = validate_identifier(account_id or "PRIMARY", "account_id")
        row = self._conn.execute(
            f"SELECT {', '.join(SNAPSHOT_COLUMNS)} FROM portfolio_daily_snapshots "
            "WHERE account_id = ? ORDER BY session_date DESC LIMIT 1",
            (norm_account,),
        ).fetchone()
        return _hydrate_snapshot_row(row) if row is not None else None

    def insert_cash_flow(
        self,
        record: Dict[str, Any],
        caller_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inserts an external cash flow (DEPOSIT, WITHDRAWAL, or ADJUSTMENT)."""
        self._check_active()
        if not isinstance(record, dict):
            raise ValidationError("cash flow record must be a dict")
        flow_id = _validate_flow_id(record.get("flow_id") or uuid.uuid4().hex)
        norm_account = validate_identifier(record.get("account_id") or "PRIMARY", "account_id")
        sdate = validate_date_str(record.get("session_date"))
        flow_type = str(record.get("flow_type") or "").strip().upper()
        if flow_type not in CASH_FLOW_TYPES:
            raise ValidationError(f"flow_type must be one of {sorted(CASH_FLOW_TYPES)}")
        src = str(record.get("source") or "MANUAL").strip().upper()
        if src not in CASH_FLOW_SOURCES:
            raise ValidationError(f"source must be one of {sorted(CASH_FLOW_SOURCES)}")

        amt_eur_str = _validate_decimal_text("amount_eur", record.get("amount_eur"), allow_none=False, non_negative=False)
        amt_eur_dec = Decimal(amt_eur_str)
        if amt_eur_dec == Decimal("0"):
            raise ValidationError("amount_eur must be non-zero")
        if flow_type == "DEPOSIT" and amt_eur_dec < Decimal("0"):
            raise ValidationError("DEPOSIT amount_eur must be positive")
        if flow_type == "WITHDRAWAL" and amt_eur_dec > Decimal("0"):
            raise ValidationError("WITHDRAWAL amount_eur must be negative")

        fx_str = _validate_decimal_text("eurusd_rate", record.get("eurusd_rate"), allow_none=True, non_negative=True)
        if fx_str is not None and Decimal(fx_str) <= Decimal("0"):
            raise ValidationError("eurusd_rate must be > 0 when provided")
        amt_usd_str = _validate_decimal_text("amount_usd", record.get("amount_usd"), allow_none=True, non_negative=False)
        note = record.get("note")
        if note is not None:
            note = str(note).strip()
            if len(note) > _MAX_NOTE_LEN:
                raise ValidationError(f"note exceeds {_MAX_NOTE_LEN} characters")
            if not note:
                note = None
        recorded_utc = validate_timestamp_utc(record.get("recorded_at_utc") or utc_now_iso())

        row = {
            "flow_id": flow_id,
            "account_id": norm_account,
            "session_date": sdate,
            "flow_type": flow_type,
            "amount_eur": amt_eur_str,
            "eurusd_rate": fx_str,
            "amount_usd": amt_usd_str,
            "source": src,
            "note": note,
            "recorded_at_utc": recorded_utc,
        }

        effective_actor = _resolve_effective_actor(caller_role)
        authorize_financial_mutation(
            operation_name="update_ssot",
            target_resource=f"portfolio_cash_flows/{norm_account}/{flow_id}",
            payload=row,
            caller_role=effective_actor,
        )

        cols_sql = ", ".join(CASH_FLOW_COLUMNS)
        marks = ", ".join("?" for _ in CASH_FLOW_COLUMNS)
        with repository_transaction(self._conn, uow=self._uow):
            try:
                self._conn.execute(
                    f"INSERT INTO portfolio_cash_flows ({cols_sql}) VALUES ({marks})",
                    tuple(row[c] for c in CASH_FLOW_COLUMNS),
                )
                increment_db_revision(self._conn, recorded_utc)
            except sqlite3.IntegrityError as e:
                raise IntegrityConflictError(f"Integrity violation recording cash flow: {e}") from e

        return _hydrate_cash_flow_row([row[c] for c in CASH_FLOW_COLUMNS])

    def list_cash_flows(
        self,
        account_id: str = "PRIMARY",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Lists recorded external cash flows, newest first."""
        self._check_active()
        norm_account = validate_identifier(account_id or "PRIMARY", "account_id")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 2000:
            raise ValidationError("limit must be an integer between 1 and 2000")
        clauses = ["account_id = ?"]
        params: List[Any] = [norm_account]
        if start_date is not None:
            clauses.append("session_date >= ?")
            params.append(validate_date_str(start_date))
        if end_date is not None:
            clauses.append("session_date <= ?")
            params.append(validate_date_str(end_date))
        rows = self._conn.execute(
            f"SELECT {', '.join(CASH_FLOW_COLUMNS)} FROM portfolio_cash_flows "
            f"WHERE {' AND '.join(clauses)} ORDER BY session_date DESC, recorded_at_utc DESC LIMIT ?",
            tuple(params + [limit]),
        ).fetchall()
        return [_hydrate_cash_flow_row(r) for r in rows]

    def delete_cash_flow(
        self,
        account_id: str,
        flow_id: str,
        caller_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deletes a cash flow row by flow_id and returns the deleted row."""
        self._check_active()
        norm_account = validate_identifier(account_id or "PRIMARY", "account_id")
        norm_id = _validate_flow_id(flow_id)
        effective_actor = _resolve_effective_actor(caller_role)
        authorize_financial_mutation(
            operation_name="update_ssot",
            target_resource=f"portfolio_cash_flows/{norm_account}/{norm_id}",
            payload={"flow_id": norm_id, "action": "delete"},
            caller_role=effective_actor,
        )
        with repository_transaction(self._conn, uow=self._uow):
            existing = self._conn.execute(
                f"SELECT {', '.join(CASH_FLOW_COLUMNS)} FROM portfolio_cash_flows "
                "WHERE account_id = ? AND flow_id = ?",
                (norm_account, norm_id),
            ).fetchone()
            if existing is None:
                raise EntityNotFoundError(f"Cash flow '{norm_id}' not found")
            self._conn.execute(
                "DELETE FROM portfolio_cash_flows WHERE account_id = ? AND flow_id = ?",
                (norm_account, norm_id),
            )
            increment_db_revision(self._conn, utc_now_iso())
        return _hydrate_cash_flow_row(existing)
