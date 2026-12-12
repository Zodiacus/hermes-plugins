"""Read-only quota endpoint. Imported independently by the dashboard, not as a package."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from fastapi import APIRouter

_spec = importlib.util.spec_from_file_location(
    "usage_chip_quota_status", Path(__file__).resolve().parents[1] / "quota_status.py")
quota_status = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quota_status)
router = APIRouter()


def _number_setting(settings, key, default, *, maximum=None):
    value = quota_status.num(settings.get(key))
    return value if value is not None and value >= 0 and (maximum is None or value <= maximum) else default


def _text_setting(settings, key):
    value = settings.get(key)
    return value.strip() if isinstance(value, str) else ""


def _safe_notes(notes):
    # Revalidate even cached data: only these fixed strings or numeric templates may leave the server.
    out = []
    for note in notes if isinstance(notes, list) else []:
        if not isinstance(note, str):
            continue
        if note in ("Extra usage: off", "Extra usage: ON", "Extra usage: unknown"):
            out.append(note)
        elif match := re.fullmatch(r"(\d{1,3}) resets banked", note):
            out.append(f"{int(match[1])} resets banked")
        elif match := re.fullmatch(r"Purchased balance \$(-?\d{1,20}\.\d{2})", note):
            value = quota_status.num(float(match[1]))
            if value is not None:
                out.append(f"Purchased balance ${value:.2f}")
    return out


def _error_text(error):
    # Fixed strings only: the two permanent causes are worth showing; anything else is a generic failure.
    return error if error in quota_status.PERMANENT_ERRORS else "quota check failed"


def _payload(snapshot, providers, config, settings, *, fallback=False):
    q = quota_status
    rows = []
    for provider, entry in zip(providers, snapshot["providers"]):
        good = entry.get("good") or {}
        session, week = q.num(good.get("session")), q.num(good.get("week"))
        failed = (not fallback and bool(entry.get("error"))) or session is None and week is None
        rows.append({"id": provider["id"], "label": provider["label"],
                     "session": None if failed else session, "week": None if failed else week,
                     "session_resets": None if failed else q.norm_reset(good.get("session_resets")),
                     "week_resets": None if failed else q.norm_reset(good.get("week_resets")),
                     "notes": [] if failed else _safe_notes(good.get("notes")),
                     "error": _error_text(entry.get("error")) if failed else None})
    local = snapshot.get("local") or {}
    local_payload = None
    if _text_setting(settings, "local_health_url"):
        up = local.get("up")
        local_payload = {"label": _text_setting(settings, "local_label") or "Local server",
                         "up": up if isinstance(up, bool) else None}
    return {"v": 3, "providers": rows, "local": local_payload,
            "tz": q.display_timezone(config, _text_setting(settings, "timezone")),
            "thresholds": {slot: _number_setting(settings, key, default, maximum=100)
                           for slot, key, default in (("session", "warn_session", 70),
                                                      ("week", "warn_week", 80), ("red", "red", 90))},
            "fetched": max((q.num((e.get("good") or {}).get("fetched") if fallback else e.get("checked")) or 0
                            for e in snapshot["providers"]), default=0)}


def _has_readings(payload):
    return any(p["session"] is not None or p["week"] is not None for p in payload["providers"])


def _no_readings_error(snapshot):
    # Every provider failed for the same permanent reason (e.g. only an API-key login): say so; else generic.
    causes = {e.get("error") for e in snapshot.get("providers", [])
              if not e.get("good") and e.get("error") in quota_status.PERMANENT_ERRORS}
    complete = all(not e.get("good") and e.get("error") in quota_status.PERMANENT_ERRORS
                   for e in snapshot.get("providers", []))
    return causes.pop() if complete and len(causes) == 1 else "quota check failed"


def _fallback(snapshot, providers, config, settings):
    payload = _payload(snapshot, providers, config, settings, fallback=True)
    if not _has_readings(payload):
        return {"error": _no_readings_error(snapshot)}
    # The local result must not be mistaken for a new successful check either.
    if payload["local"]:
        payload["local"]["up"] = None
    return {**payload, "fallback": True, "refresh_error": "live quota check failed"}


@router.get("/usage")
def usage(refresh: bool = False):
    q = quota_status
    providers, config, settings = [], {}, {}
    try:
        config = q.load_config()
        settings = q.plugin_settings(config, "usage-chip")
        providers = q.resolve_providers(config, settings.get("providers"))
        if not providers:
            return {"error": "no supported providers"}
        snap = q.get_snapshot(providers, config=config, local_url=_text_setting(settings, "local_health_url"),
                              max_age=_number_setting(settings, "refresh_minutes", 5) * 60,
                              mode="sync", force=refresh)
        payload = _payload(snap, providers, config, settings)
        return payload if _has_readings(payload) else _fallback(snap, providers, config, settings)
    except Exception:
        # No process-global fallback: cached data is scoped to the active Hermes home and selected providers.
        try:
            snap = q.get_snapshot(providers, config=config, local_url=_text_setting(settings, "local_health_url"),
                                  mode="cache")
            return _fallback(snap, providers, config, settings)
        except Exception:
            return {"error": "quota check failed"}
