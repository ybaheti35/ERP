"""
request_perf.py
===============
TEMPORARY structured per-request timing instrumentation.

Collects, per API request (stored in a ContextVar so it is isolated per
thread/request under ThreadingHTTPServer):

  - time waiting for / acquiring a database connection
  - number of SQL queries and the duration of each
  - JSON serialization time
  - total endpoint time (python time = total - conn - sql - json)
  - request start/finish wall-clock timestamps (to verify concurrency)

Output: one `[perf] {...}` JSON line per API request on stdout.
Disable with ERP_PERF_LOG=0. Remove this module (and its call sites) once
the performance investigation is over.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Optional

ENABLED = os.environ.get("ERP_PERF_LOG", "1") != "0"

_REQ: ContextVar[Optional[dict]] = ContextVar("erp_request_perf", default=None)

_WS_RE = re.compile(r"\s+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def start(method: str, path: str) -> None:
    if not ENABLED:
        return
    _REQ.set(
        {
            "method": method,
            "path": path,
            "t0": time.perf_counter(),
            "started_at": _now_iso(),
            "thread": threading.current_thread().name,
            "conn_wait_ms": 0.0,
            "conn_acquires": 0,
            "queries": [],
            "json_ms": 0.0,
        }
    )


def record_conn_wait(seconds: float) -> None:
    rec = _REQ.get()
    if rec is None:
        return
    rec["conn_wait_ms"] += seconds * 1000.0
    rec["conn_acquires"] += 1


def record_query(seconds: float, sql) -> None:
    rec = _REQ.get()
    if rec is None:
        return
    text = _WS_RE.sub(" ", str(sql)).strip()
    # GUC setup queries are part of connection acquisition; skip the noise.
    if text.startswith("SELECT set_config("):
        return
    rec["queries"].append({"ms": round(seconds * 1000.0, 1), "sql": text[:80]})


def record_json(seconds: float) -> None:
    rec = _REQ.get()
    if rec is None:
        return
    rec["json_ms"] += seconds * 1000.0


def finish(status: Optional[int] = None) -> None:
    rec = _REQ.get()
    if rec is None:
        return
    _REQ.set(None)
    total_ms = (time.perf_counter() - rec["t0"]) * 1000.0
    sql_ms = sum(q["ms"] for q in rec["queries"])
    python_ms = max(0.0, total_ms - rec["conn_wait_ms"] - sql_ms - rec["json_ms"])
    line = {
        "path": rec["path"],
        "method": rec["method"],
        "started_at": rec["started_at"],
        "finished_at": _now_iso(),
        "thread": rec["thread"],
        "total_ms": round(total_ms, 1),
        "conn_wait_ms": round(rec["conn_wait_ms"], 1),
        "conn_acquires": rec["conn_acquires"],
        "sql_count": len(rec["queries"]),
        "sql_ms": round(sql_ms, 1),
        "python_ms": round(python_ms, 1),
        "json_ms": round(rec["json_ms"], 1),
        "queries": rec["queries"],
    }
    if status is not None:
        line["status"] = status
    print("[perf] " + json.dumps(line), flush=True)
