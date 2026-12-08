"""Usage / timing parsers for agent CLI logs.

Claude Code (``--output-format stream-json``) emits one JSON object per line.
The final ``type == "result"`` object carries aggregate ``usage`` and
``total_cost_usd``. A single attempt log can contain MORE THAN ONE result row
(observed: a background task notification starts a follow-up turn whose tiny
result row lands after the main one), so usage is summed across all result
rows and the metadata comes from the largest-turn row. When no result row
exists (crash / timeout), we fall back to summing per-assistant
``message.usage`` blocks.

Some gateway-backed runs report neither: the CLI emits per-assistant usage
blocks that are all zero and is killed before its ``result`` row, while the
Hermes usage file is only written on completion. Those runs are *unmeasured*,
not zero-consumption. :func:`recover_usage` reads the gateway's own request log
(``cc-switch`` ``proxy_request_logs``) or Hermes' incremental ``state.db`` so
the episode still carries measured numbers, tagged with how they were
attributed.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .types import TokenUsage


def _as_int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def parse_claude_stream(path: str | Path) -> dict[str, Any]:
    """Return ``{"tokens": TokenUsage, "cost_usd": float|None, "model": str|None,
    "duration_ms": int|None, "num_turns": int|None, "is_error": bool}``."""
    path = Path(path)
    result_rows: list[dict[str, Any]] = []
    result_model: str | None = None
    is_error = False

    summed_in = summed_out = summed_cr = summed_cw = 0
    seen_assistant = False

    if path.exists():
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                typ = obj.get("type")
                if typ == "assistant":
                    msg = obj.get("message") or {}
                    usage = msg.get("usage") or {}
                    if usage:
                        seen_assistant = True
                        summed_in += _as_int(usage.get("input_tokens"))
                        summed_out += _as_int(usage.get("output_tokens"))
                        summed_cr += _as_int(usage.get("cache_read_input_tokens"))
                        summed_cw += _as_int(usage.get("cache_creation_input_tokens"))
                    if not result_model and msg.get("model"):
                        result_model = msg["model"]
                elif typ == "result":
                    result_rows.append(obj)
                    is_error = is_error or bool(obj.get("is_error"))
                    if obj.get("model"):
                        result_model = obj["model"]
                    for m in (obj.get("modelUsage") or {}).values():
                        if isinstance(m, dict) and m.get("canonicalModel"):
                            result_model = result_model or m["canonicalModel"]

    if result_rows:
        # Sum usage across every result row: a follow-up turn (e.g. a task
        # notification) appends its own small result after the main one, and
        # keeping only the last row would drop the main turn's consumption.
        tokens = TokenUsage.from_counts(
            input_tokens=sum(_as_int((r.get("usage") or {}).get("input_tokens")) for r in result_rows),
            output_tokens=sum(_as_int((r.get("usage") or {}).get("output_tokens")) for r in result_rows),
            cache_read=sum(_as_int((r.get("usage") or {}).get("cache_read_input_tokens")) for r in result_rows),
            cache_write=sum(_as_int((r.get("usage") or {}).get("cache_creation_input_tokens")) for r in result_rows),
            source="stream-json",
        )
        # Metadata (turns / duration) describes the main turn: the row with
        # the most turns. total_cost_usd is cumulative per row, so take the
        # max across rows rather than the main row's (possibly stale) value.
        main = max(result_rows, key=lambda r: _as_int(r.get("num_turns")))
        costs = [r.get("total_cost_usd") for r in result_rows
                 if isinstance(r.get("total_cost_usd"), (int, float))]
        result_cost = max(costs) if costs else None
        duration_ms = main.get("duration_ms")
        num_turns = main.get("num_turns")
    elif seen_assistant and (summed_in or summed_out or summed_cr or summed_cw):
        result_cost = None
        duration_ms = None
        num_turns = None
        tokens = TokenUsage.from_counts(
            input_tokens=summed_in,
            output_tokens=summed_out,
            cache_read=summed_cr,
            cache_write=summed_cw,
            source="stream-json-summed",
        )
    else:
        # Assistant messages exist but every usage block is zero: the gateway
        # did not report usage. Reporting total=0 as "summed" would read as a
        # measured zero-consumption run, so keep it explicitly unavailable.
        result_cost = None
        duration_ms = None
        num_turns = None
        tokens = TokenUsage()

    return {
        "tokens": tokens,
        "cost_usd": result_cost,
        "model": result_model,
        "duration_ms": duration_ms,
        "num_turns": num_turns,
        "is_error": is_error,
        "saw_assistant": seen_assistant,
    }


def parse_hermes_log(path: str | Path) -> dict[str, Any]:
    """Best-effort parser for Hermes CLI logs.

    Hermes 0.19 does not guarantee a machine-readable usage block. We look for
    JSON lines containing ``usage`` / ``total_tokens`` and fall back to
    ``TokenUsage(source="unavailable")``. The caller should prefer gateway-side
    accounting when this returns unavailable.
    """
    path = Path(path)
    last_usage: dict[str, Any] | None = None
    if path.exists():
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                usage = obj.get("usage") if isinstance(obj, dict) else None
                if isinstance(usage, dict):
                    last_usage = usage
                elif isinstance(obj, dict) and "total_tokens" in obj:
                    last_usage = obj

    if last_usage:
        return {
            "tokens": TokenUsage.from_counts(
                input_tokens=_as_int(last_usage.get("input_tokens") or last_usage.get("prompt_tokens")),
                output_tokens=_as_int(
                    last_usage.get("output_tokens") or last_usage.get("completion_tokens")
                ),
                cache_read=_as_int(last_usage.get("cache_read_input_tokens")),
                cache_write=_as_int(last_usage.get("cache_creation_input_tokens")),
                source="hermes-log",
            ),
            "cost_usd": None,
            "model": None,
        }
    return {"tokens": TokenUsage(), "cost_usd": None, "model": None}


# ---------------------------------------------------------------------------
# Gateway-side recovery when the CLI reports nothing.
#
# The local Anthropic-compatible proxy (cc-switch) records every request in
# ``proxy_request_logs`` with token counts and the caller's ``session_id``.
# Hermes additionally keeps an incremental ``$HERMES_HOME/state.db``
# (``session_model_usage``). Both are read-only inputs: this module never
# writes them. Counts are reported as measured, with ``source`` saying whether
# they were attributed by session id or only by the run's time window.
# ---------------------------------------------------------------------------

GATEWAY_DB = Path(
    os.environ.get("ADAPTER_GATEWAY_DB", Path.home() / ".cc-switch" / "cc-switch.db")
)


def iso_to_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def stream_session_id(path: str | Path) -> str | None:
    """First ``session_id`` in a Claude Code stream-json log (``system/init``)."""
    path = Path(path)
    if not path.exists():
        return None
    fallback = None
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = obj.get("session_id")
            if not sid:
                continue
            if obj.get("type") == "system":
                return sid
            fallback = fallback or sid
    return fallback


def _ro_connect(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None


def gateway_usage(
    *,
    session_ids: list[str] | tuple[str, ...] = (),
    start: float | None = None,
    end: float | None = None,
    model: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Aggregate ``proxy_request_logs`` for this run, if attributable.

    ``attribution="session"`` is exact. ``"time-window"`` sums requests that
    landed inside the agent's own wall-clock window and, when *model* is given,
    only requests for that backend model — concurrent sessions on the same
    model cannot be excluded, so the caller must label it as such.
    """
    db = Path(db_path) if db_path else GATEWAY_DB
    conn = _ro_connect(db)
    empty = {"tokens": TokenUsage(), "requests": 0, "attribution": "unavailable",
             "sessions": [], "semantics": [], "db": str(db)}
    if conn is None:
        empty["reason"] = "gateway request log not readable"
        return empty
    try:
        where, args, attribution = "", [], "unavailable"
        if session_ids:
            where = f"session_id IN ({','.join('?' * len(session_ids))})"
            args = list(session_ids)
            attribution = "session"
        elif start is not None and end is not None:
            where = "created_at BETWEEN ? AND ?"
            args = [int(start), int(end)]
            attribution = "time-window"
            if model:
                where += " AND model = ?"
                args.append(model)
        else:
            empty["reason"] = "no session id and no time window"
            return empty
        row = conn.execute(
            "SELECT COUNT(*), SUM(input_tokens), SUM(output_tokens), "
            "SUM(cache_read_tokens), SUM(cache_creation_tokens), "
            "GROUP_CONCAT(DISTINCT session_id) "
            f"FROM proxy_request_logs WHERE {where}",
            args,
        ).fetchone()
        n, tin, tout, tcr, tcw, sids = row
        semantics = sorted(
            {
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT input_token_semantics "
                    f"FROM proxy_request_logs WHERE {where}",
                    args,
                )
            }
        )
    except sqlite3.Error as exc:  # schema drift; never guess a number
        empty["reason"] = f"gateway query failed: {exc}"
        return empty
    finally:
        conn.close()

    if not n:
        empty["attribution"] = attribution
        empty["reason"] = "no matching requests"
        return empty
    source = "gateway-proxy-db" if attribution == "session" else "gateway-proxy-db:time-window"
    return {
        "tokens": TokenUsage.from_counts(
            input_tokens=_as_int(tin),
            output_tokens=_as_int(tout),
            cache_read=_as_int(tcr),
            cache_write=_as_int(tcw),
            source=source,
        ),
        "requests": int(n),
        "attribution": attribution,
        "sessions": sorted((sids or "").split(",")) if sids else [],
        # Mixed semantics mean summing input_tokens as-is can double count
        # cached prompt tokens; surface it instead of silently aggregating.
        "semantics": semantics,
        "semantics_mixed": len(semantics) > 1,
        "db": str(db),
    }


def hermes_state_usage(
    *,
    state_db: str | Path,
    session_ids: list[str] | tuple[str, ...] = (),
    start: float | None = None,
    end: float | None = None,
    all_rows: bool = False,
) -> dict[str, Any]:
    """Aggregate Hermes' incremental ``session_model_usage`` table.

    ``all_rows`` is only safe for a *run-private* ``HERMES_HOME`` (the adapter
    creates a fresh one per episode): every row in it then belongs to this
    attempt. It is the fallback when a timeout kill leaves no session id.
    """
    db = Path(state_db)
    empty = {"tokens": TokenUsage(), "api_calls": 0, "attribution": "unavailable",
             "sessions": [], "db": str(db)}
    conn = _ro_connect(db)
    if conn is None:
        empty["reason"] = "hermes state.db not readable"
        return empty
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "session_model_usage" not in tables:
            empty["reason"] = "session_model_usage table absent"
            return empty
        if session_ids:
            where = f"session_id IN ({','.join('?' * len(session_ids))})"
            args = list(session_ids)
            attribution = "session"
        elif start is not None and end is not None:
            # Usage rows accumulate over a session: keep any row whose lifetime
            # overlaps the run window.
            where = "last_seen >= ? AND first_seen <= ?"
            args = [start, end]
            attribution = "time-window"
        elif all_rows:
            where = "1=1"
            args = []
            attribution = "state-db-all"
        else:
            empty["reason"] = "no session id and no time window"
            return empty
        row = conn.execute(
            "SELECT COUNT(*), SUM(api_call_count), SUM(input_tokens), "
            "SUM(output_tokens), SUM(cache_read_tokens), SUM(cache_write_tokens), "
            "GROUP_CONCAT(DISTINCT session_id) "
            f"FROM session_model_usage WHERE {where}",
            args,
        ).fetchone()
    except sqlite3.Error as exc:
        empty["reason"] = f"hermes state query failed: {exc}"
        return empty
    finally:
        conn.close()

    n, calls, tin, tout, tcr, tcw, sids = row
    if not n:
        empty["attribution"] = attribution
        empty["reason"] = "no matching usage rows"
        return empty
    source = {
        "session": "hermes-state-db",
        "time-window": "hermes-state-db:time-window",
        "state-db-all": "hermes-state-db:run-private",
    }[attribution]
    return {
        "tokens": TokenUsage.from_counts(
            input_tokens=_as_int(tin),
            output_tokens=_as_int(tout),
            cache_read=_as_int(tcr),
            cache_write=_as_int(tcw),
            source=source,
        ),
        "api_calls": int(calls or 0),
        "attribution": attribution,
        "sessions": sorted((sids or "").split(",")) if sids else [],
        "db": str(db),
    }


def recover_usage(
    *,
    session_ids: list[str] | tuple[str, ...] = (),
    start: float | None = None,
    end: float | None = None,
    model: str | None = None,
    hermes_state_db: str | Path | None = None,
    gateway_db: str | Path | None = None,
) -> dict[str, Any]:
    """Measured usage from the gateway/state DB, or an explicit ``unavailable``.

    Hermes' own state DB is preferred when present; otherwise the gateway
    request log. The returned dict always carries ``source``; a caller must
    never replace ``unavailable`` with a zero count.
    """
    attempts: list[dict[str, Any]] = []
    if hermes_state_db is not None:
        # A run-private HERMES_HOME means every row belongs to this episode,
        # so an all-rows sum is valid when a timeout killed the run before it
        # could report its session id.
        state = hermes_state_usage(
            state_db=hermes_state_db,
            session_ids=session_ids,
            start=start,
            end=end,
            all_rows=not session_ids and start is None and end is None,
        )
        attempts.append({"backend": "hermes-state-db", "attribution": state["attribution"],
                         "reason": state.get("reason"), "requests": state.get("api_calls", 0)})
        if state["tokens"].source != "unavailable":
            return {**state, "attempts": attempts}
    gw = gateway_usage(
        session_ids=session_ids, start=start, end=end, model=model, db_path=gateway_db
    )
    attempts.append({"backend": "gateway-proxy-db", "attribution": gw["attribution"],
                     "reason": gw.get("reason"), "requests": gw["requests"]})
    if gw["tokens"].source != "unavailable":
        return {**gw, "attempts": attempts}
    return {"tokens": TokenUsage(), "attribution": "unavailable",
            "attempts": attempts, "sessions": []}