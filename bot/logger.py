"""Event logging: JSONL event stream plus a rolling daily summary.

One record per session (and per ad click) is appended to ``logs/events.jsonl``
with the required fields (``ip_address``, ``timestamp``, ``session_id``,
``tool_used``, ``final_action``) plus the diagnostics used for pacing checks.
``logs/daily_summary.json`` aggregates the same events per UTC day.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

try:
    import config
except ImportError:  # pragma: no cover
    config = None

FINAL_ACTIONS = ("impression_only", "smartlink_click")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _day_key(ts: str | None = None) -> str:
    return (ts or utc_now())[:10]


class EventLog:
    """Append-only JSONL writer with an in-memory tail and daily rollups."""

    def __init__(self, events_path: str | Path | None = None,
                 summary_path: str | Path | None = None, buffer: int = 200):
        self.events_path = Path(events_path or getattr(config, "EVENTS_LOG", "logs/events.jsonl"))
        self.summary_path = Path(summary_path or getattr(config, "DAILY_SUMMARY_LOG", "logs/daily_summary.json"))
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        self.summary_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._tail: deque[dict] = deque(maxlen=buffer)
        self.counts = {"events": 0, "impressions": 0, "clicks": 0, "errors": 0, "sessions": 0}
        self.started_at = utc_now()
        self.session_ids: set[str] = set()

    # ------------------------------------------------------------------
    def session_record(self, **fields) -> dict:
        """Build the canonical per-session event record."""
        final_action = fields.pop("final_action", "impression_only")
        if final_action not in FINAL_ACTIONS:
            final_action = "impression_only"
        record = {
            "ip_address": fields.pop("ip_address", "unknown"),
            "timestamp": fields.pop("timestamp", utc_now()),
            "session_id": fields.pop("session_id", ""),
            "tool_used": fields.pop("tool_used", ""),
            "final_action": final_action,
        }
        record.update({k: v for k, v in fields.items() if v is not None})
        return record

    def write(self, record: dict) -> dict:
        """Append one record and fold it into the daily summary."""
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            self._tail.append(record)
            self.counts["events"] += 1
            action = record.get("final_action")
            if action == "smartlink_click":
                self.counts["clicks"] += 1
            elif action == "impression_only":
                self.counts["impressions"] += 1
            if record.get("session_id"):
                self.session_ids.add(record["session_id"])
            self.counts["sessions"] = len(self.session_ids)
            if record.get("status") not in (None, "ok", "completed"):
                self.counts["errors"] += 1
            self._fold_summary(record)
        return record

    # ------------------------------------------------------------------
    def _load_summary(self) -> dict:
        try:
            return json.loads(self.summary_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, OSError):
            return {"days": {}, "updated_at": None, "totals": {}}

    def _fold_summary(self, record: dict) -> None:
        summary = self._load_summary()
        days = summary.setdefault("days", {})
        day = days.setdefault(_day_key(record.get("timestamp")), {
            "sessions": 0, "unique_sessions": 0, "impressions": 0, "smartlink_clicks": 0,
            "click_rate": 0.0, "errors": 0, "dwell_seconds_avg": 0.0,
            "tools": {}, "final_actions": {a: 0 for a in FINAL_ACTIONS},
            "proxies_quarantined": 0, "sessions_per_hour": 0.0,
            "ads_served": 0, "ads_blocked_sessions": 0, "_bytes": 0,
        })
        session_id = record.get("session_id") or ""
        day["sessions"] += 1
        day.setdefault("_seen", [])
        if session_id and session_id not in day["_seen"]:
            day["_seen"].append(session_id)
        day["unique_sessions"] = len(day["_seen"])
        action = record.get("final_action", "impression_only")
        day["final_actions"][action] = day["final_actions"].get(action, 0) + 1
        if action == "smartlink_click":
            day["smartlink_clicks"] += 1
        else:
            day["impressions"] += 1
        if record.get("status") not in (None, "ok", "completed"):
            day["errors"] += 1
        if record.get("ads_served"):
            day["ads_served"] = day.get("ads_served", 0) + 1
        if record.get("ads_blocked"):
            day["ads_blocked_sessions"] = day.get("ads_blocked_sessions", 0) + 1
        nbytes = record.get("bytes_transferred")
        if isinstance(nbytes, (int, float)):
            day["_bytes"] = day.get("_bytes", 0) + int(nbytes)
        tool = record.get("tool_used") or "unknown"
        day["tools"][tool] = day["tools"].get(tool, 0) + 1
        dwell = record.get("dwell_seconds")
        if isinstance(dwell, (int, float)):
            day["_dwell_sum"] = day.get("_dwell_sum", 0.0) + float(dwell)
            day["_dwell_n"] = day.get("_dwell_n", 0) + 1
        total = day["sessions"]
        day["click_rate"] = round(day["smartlink_clicks"] / total, 4) if total else 0.0
        day["bytes"] = int(day.pop("_bytes", 0) or 0)
        day["bytes_avg"] = round(day["bytes"] / total, 1) if total else 0.0
        day["gb_today"] = round(day["bytes"] / 1_073_741_824, 4)
        day["dwell_seconds_avg"] = round(day.get("_dwell_sum", 0.0) / day["_dwell_n"], 1) if day.get("_dwell_n") else 0.0
        span_hours = max(1e-6, (datetime.now(timezone.utc) - datetime.fromisoformat(self.started_at)).total_seconds() / 3600)
        day["sessions_per_hour"] = round(total / span_hours, 2)
        day["target_sessions_per_hour"] = getattr(config, "TARGET_SESSIONS_PER_HOUR", None)
        for key in ("_seen", "_dwell_sum", "_dwell_n"):
            day.pop(key, None)
        totals = summary.setdefault("totals", {})
        totals["events"] = sum(d.get("sessions", 0) for d in days.values())
        totals["smartlink_clicks"] = sum(d.get("smartlink_clicks", 0) for d in days.values())
        totals["impressions"] = sum(d.get("impressions", 0) for d in days.values())
        totals["click_rate"] = round(totals["smartlink_clicks"] / totals["events"], 4) if totals["events"] else 0.0
        totals["ads_served"] = sum(d.get("ads_served", 0) for d in days.values())
        totals["ads_blocked_sessions"] = sum(d.get("ads_blocked_sessions", 0) for d in days.values())
        totals["bytes"] = sum(d.get("bytes", 0) for d in days.values())
        totals["gb"] = round(totals["bytes"] / 1_073_741_824, 4)
        totals["days"] = len(days)
        summary["updated_at"] = utc_now()
        summary["config"] = config.describe() if hasattr(config, "describe") else {}
        self._atomic_write(self.summary_path, summary)

    @staticmethod
    def _atomic_write(path: Path, payload: dict) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            try:
                path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

    # ------------------------------------------------------------------
    def write_batch(self, records: list[dict]) -> int:
        for record in records:
            self.write(record)
        return len(records)

    def tail(self, count: int = 10) -> list[dict]:
        with self._lock:
            return list(self._tail)[-count:]

    def recompute_summary(self) -> dict:
        """Rebuild the daily summary from the full events file (self-healing)."""
        days: dict[str, dict] = {}
        if self.events_path.exists():
            for line in self.events_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                day = days.setdefault(_day_key(record.get("timestamp")), {
                    "sessions": 0, "impressions": 0, "smartlink_clicks": 0, "_seen": set(),
                    "errors": 0, "tools": {}, "_dwell_sum": 0.0, "_dwell_n": 0,
                    "ads_served": 0, "ads_blocked_sessions": 0, "_bytes": 0})
                day["sessions"] += 1
                if record.get("session_id"):
                    day["_seen"].add(record["session_id"])
                if record.get("final_action") == "smartlink_click":
                    day["smartlink_clicks"] += 1
                else:
                    day["impressions"] += 1
                if record.get("status") not in (None, "ok", "completed"):
                    day["errors"] += 1
                if record.get("ads_served"):
                    day["ads_served"] += 1
                if record.get("ads_blocked"):
                    day["ads_blocked_sessions"] += 1
                nbytes = record.get("bytes_transferred")
                if isinstance(nbytes, (int, float)):
                    day["_bytes"] += int(nbytes)
                tool = record.get("tool_used") or "unknown"
                day["tools"][tool] = day["tools"].get(tool, 0) + 1
                dwell = record.get("dwell_seconds")
                if isinstance(dwell, (int, float)):
                    day["_dwell_sum"] += float(dwell)
                    day["_dwell_n"] += 1
        serialised = {}
        for key, day in days.items():
            dwell_n = day.pop("_dwell_n") or 0
            dwell_sum = day.pop("_dwell_sum")
            seen = day.pop("_seen")
            day["bytes"] = int(day.pop("_bytes") or 0)
            day["bytes_avg"] = round(day["bytes"] / day["sessions"], 1) if day["sessions"] else 0.0
            day["gb_today"] = round(day["bytes"] / 1_073_741_824, 4)
            day["unique_sessions"] = len(seen)
            day["click_rate"] = round(day["smartlink_clicks"] / day["sessions"], 4) if day["sessions"] else 0.0
            day["dwell_seconds_avg"] = round(dwell_sum / dwell_n, 1) if dwell_n else 0.0
            day["final_actions"] = {"impression_only": day["impressions"],
                                    "smartlink_click": day["smartlink_clicks"]}
            serialised[key] = day
        payload = {"days": serialised, "updated_at": utc_now(),
                   "totals": {"events": sum(d["sessions"] for d in serialised.values()),
                              "smartlink_clicks": sum(d["smartlink_clicks"] for d in serialised.values()),
                              "impressions": sum(d["impressions"] for d in serialised.values()),
                              "ads_served": sum(d.get("ads_served", 0) for d in serialised.values()),
                              "ads_blocked_sessions": sum(d.get("ads_blocked_sessions", 0)
                                                          for d in serialised.values()),
                              "bytes": sum(d.get("bytes", 0) for d in serialised.values()),
                              "gb": round(sum(d.get("bytes", 0) for d in serialised.values())
                                          / 1_073_741_824, 4)}}
        self._atomic_write(self.summary_path, payload)
        return payload

    def stats(self) -> dict:
        with self._lock:
            total = self.counts["sessions"] or 1
            return {**self.counts,
                    "unique_sessions": len(self.session_ids),
                    "click_rate": round(self.counts["clicks"] / total, 4) if total else 0.0,
                    "events_file": str(self.events_path),
                    "summary_file": str(self.summary_path)}
