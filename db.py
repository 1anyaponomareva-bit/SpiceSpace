"""Supabase persistence (PostgREST) with JSON fallback."""

from __future__ import annotations

import json
import logging
import os
import re
from urllib.parse import quote
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any
import threading

import httpx

log = logging.getLogger("coach_bot")


class ProfileReadError(Exception):
    """Supabase profile read failed. Callers must not write a blank profile over the row."""

DATA_DIR = Path(__file__).resolve().parent
USER_PROFILES_PATH = DATA_DIR / "user_profiles.json"
SUBSCRIBERS_PATH = DATA_DIR / "subscribers.json"
DAILY_SUMMARIES_PATH = DATA_DIR / "daily_summaries.json"
FLOW_STATE_PATH = DATA_DIR / "flow_state.json"
FLOW_STATE_ROLE = "flow_state"
CLAUDE_USAGE_PATH = DATA_DIR / "claude_usage.jsonl"

_base_url = ""
_service_key = ""
_use_supabase = False
_UNSET = object()
_supabase_profile_columns: set[str] | None = None

# Fallback when schema introspection fails (no language_code / json blobs).
_SUPABASE_PROFILE_COLUMNS_FALLBACK = frozenset(
    {
        "user_id",
        "name",
        "morning_routine",
        "has_kids",
        "works",
        "main_goal",
        "vision",
        "daily_time",
        "evening_time",
        "timezone",
        "daily_enabled",
        "last_daily_sent_date",
        "last_morning_sent_date",
        "last_evening_sent_date",
        "streak",
        "current_week",
        "weekly_goal",
        "weekly_score",
        "time_per_day",
        "cycle_start_date",
        "goal_start_date",
        "last_weekly_recap_date",
        "morning_time",
        "last_user_message_date",
        "reengagement_sent_date",
        "is_premium",
        "subscription_end",
        "plan",
        "trial_start_date",
    }
)


def init_db() -> bool:
    global _base_url, _service_key, _use_supabase
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not key:
        log.info("Supabase не настроен — профили и summaries в локальных JSON")
        _use_supabase = False
        return False
    _base_url = url
    _service_key = key
    _use_supabase = True
    log.info("Supabase REST подключён")
    refresh_supabase_profile_columns()
    return True


def normalize_time_hhmm(raw: object) -> str | None:
    """Normalize DB/UI time to HH:MM (handles 09:30:00)."""
    s = str(raw or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return f"{h:02d}:{mi:02d}"


def sync_profile_times(profile: dict) -> dict:
    """Keep morning_time and daily_time identical (daily_time is canonical in DB)."""
    daily = normalize_time_hhmm(profile.get("daily_time"))
    morning = normalize_time_hhmm(profile.get("morning_time"))
    canonical = daily or morning or "09:30"
    profile["daily_time"] = canonical
    profile["morning_time"] = canonical
    evening = normalize_time_hhmm(profile.get("evening_time")) or "21:00"
    profile["evening_time"] = evening
    return profile


def refresh_supabase_profile_columns() -> set[str]:
    """Load user_profiles column names from Supabase (one sample row)."""
    global _supabase_profile_columns
    if not _use_supabase:
        _supabase_profile_columns = set()
        return _supabase_profile_columns
    rows = _request("GET", "user_profiles?select=*&limit=1") or []
    if rows and isinstance(rows[0], dict):
        _supabase_profile_columns = set(rows[0].keys())
        log.info(
            "Supabase user_profiles columns: %s",
            ", ".join(sorted(_supabase_profile_columns)),
        )
    else:
        _supabase_profile_columns = set(_SUPABASE_PROFILE_COLUMNS_FALLBACK)
        log.warning(
            "Could not introspect user_profiles columns — using fallback set"
        )
    return _supabase_profile_columns


def _filter_row_for_supabase(row: dict) -> dict:
    cols = _supabase_profile_columns or refresh_supabase_profile_columns()
    allowed = cols if cols else _SUPABASE_PROFILE_COLUMNS_FALLBACK
    out: dict = {}
    for key, value in row.items():
        if key not in allowed:
            continue
        if isinstance(value, (dict, list)) and key not in allowed:
            continue
        out[key] = value
    return out


def _supabase_profile_exists(key: str) -> bool | None:
    """True/False if the lookup succeeded. None if the request failed."""
    rows = _request(
        "GET",
        f"user_profiles?user_id=eq.{key}&select=user_id&limit=1",
    )
    if rows is None:
        return None
    return bool(rows and isinstance(rows[0], dict))


def _write_profile_to_supabase(key: str, row: dict) -> bool:
    """PATCH existing row or INSERT minimal row; only sends columns present in DB."""
    patch_body = _filter_row_for_supabase({k: v for k, v in row.items() if k != "user_id"})
    if not patch_body:
        return False

    exists = _supabase_profile_exists(key)
    if exists is None:
        log.error("Supabase profile exists-check failed uid=%s", key)
        return False

    if exists:
        result = _request(
            "PATCH",
            f"user_profiles?user_id=eq.{key}",
            json=patch_body,
            headers={**_headers(), "Prefer": "return=representation"},
        )
        if result:
            return True
        # Retry without dict/list fields (milestones_shown, cycle_flags, …)
        scalar_body = {
            k: v
            for k, v in patch_body.items()
            if not isinstance(v, (dict, list))
        }
        if scalar_body and scalar_body != patch_body:
            result = _request(
                "PATCH",
                f"user_profiles?user_id=eq.{key}",
                json=scalar_body,
                headers={**_headers(), "Prefer": "return=representation"},
            )
            if result:
                return True

    insert_row = dict(patch_body)
    insert_row["user_id"] = int(key)
    result = _request(
        "POST",
        "user_profiles",
        json=insert_row,
        headers={**_headers(), "Prefer": "return=representation"},
    )
    if result:
        return True

    scalar_insert = {
        k: v for k, v in insert_row.items() if not isinstance(v, (dict, list))
    }
    if scalar_insert != insert_row:
        result = _request(
            "POST",
            "user_profiles",
            json=scalar_insert,
            headers={**_headers(), "Prefer": "return=representation"},
        )
        if result:
            return True

    log.error(
        "Supabase profile write failed uid=%s keys=%s",
        key,
        sorted(patch_body.keys()),
    )
    return False


def _headers() -> dict[str, str]:
    return {
        "apikey": _service_key,
        "Authorization": f"Bearer {_service_key}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


_http_lock = threading.Lock()
_read_client: httpx.Client | None = None
_ssl_ctx = None


def _http_ssl():
    global _ssl_ctx
    if _ssl_ctx is None:
        _ssl_ctx = httpx.create_ssl_context()
    return _ssl_ctx


def _reader() -> httpx.Client:
    """One client for all reads: a new connection for each one cost up to a second
    (25.11.2026, the Mini App opened slowly). httpx.Client is safe to share between threads."""
    global _read_client
    with _http_lock:
        if _read_client is None:
            _read_client = httpx.Client(
                timeout=30.0,
                verify=_http_ssl(),
                limits=httpx.Limits(
                    max_connections=40, max_keepalive_connections=10, keepalive_expiry=60.0
                ),
            )
        return _read_client


def _send(method: str, url: str, **kwargs) -> httpx.Response:
    if method == "GET":
        try:
            return _reader().request(method, url, **kwargs)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
            # the server closed an idle connection; a read is safe to repeat
            return _reader().request(method, url, **kwargs)
    # writes are never repeated, so they keep a connection of their own
    with _http_lock:
        ctx = _http_ssl()
    with httpx.Client(timeout=30.0, verify=ctx) as client:
        return client.request(method, url, **kwargs)


def _request(method: str, path: str, **kwargs) -> list[dict] | dict | None:
    if not _use_supabase:
        return None
    try:
        extra_headers = kwargs.pop("headers", {})
        merged_headers = {**_headers(), **extra_headers}
        url = f"{_base_url}/rest/v1/{path.lstrip('/')}"
        r = _send(method, url, headers=merged_headers, **kwargs)
        if r.status_code >= 400:
            log.warning("Supabase %s %s -> %s %s", method, path, r.status_code, r.text[:200])
            return None
        if not r.content:
            return []
        data = r.json()
        return data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    except Exception as e:
        log.exception("Supabase request %s %s: %s", method, path, e)
        return None


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return default


def _save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")


def load_all_profiles() -> dict[str, dict]:
    if _use_supabase:
        rows = _request("GET", "user_profiles?select=*") or []
        out: dict[str, dict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            uid = str(row.pop("user_id", ""))
            if uid:
                out[uid] = _row_to_profile(row)
        if out:
            return out
    raw = _load_json(USER_PROFILES_PATH, {})
    return raw if isinstance(raw, dict) else {}


def get_profile(user_id: int | str) -> dict | None:
    key = str(user_id)
    if _use_supabase:
        rows = _request("GET", f"user_profiles?user_id=eq.{key}&limit=1")
        if rows is None:
            raise ProfileReadError(f"profile read failed uid={key}")
        if rows and isinstance(rows[0], dict):
            row = dict(rows[0])
            row.pop("user_id", None)
            return sync_profile_times(_row_to_profile(row))
        return None
    profiles = _load_json(USER_PROFILES_PATH, {})
    p = profiles.get(key) if isinstance(profiles, dict) else None
    if isinstance(p, dict):
        return sync_profile_times(p)
    return None


def get_profiles(user_ids) -> dict[str, dict]:
    """Many profiles in one request, keyed by user id; raises ProfileReadError when the
    read failed (21.11.2026: the minute check read ~100 profiles one by one, 2-3 times
    each, and froze the bot for ~16 s every minute)."""
    keys = sorted({str(u) for u in user_ids if str(u).lstrip("-").isdigit()})
    if not keys:
        return {}
    if _use_supabase:
        out: dict[str, dict] = {}
        for i in range(0, len(keys), 200):
            chunk = ",".join(keys[i:i + 200])
            rows = _request("GET", f"user_profiles?user_id=in.({chunk})")
            if rows is None:
                raise ProfileReadError("bulk profile read failed")
            for row in rows:
                if isinstance(row, dict):
                    r = dict(row)
                    uid = str(r.pop("user_id", ""))
                    if uid:
                        out[uid] = sync_profile_times(_row_to_profile(r))
        return out
    profiles = _load_json(USER_PROFILES_PATH, {})
    return {
        k: sync_profile_times(p)
        for k, p in (profiles.items() if isinstance(profiles, dict) else [])
        if k in keys and isinstance(p, dict)
    }


def _merge_base(user_id: int | str) -> dict | None:
    """Profile dict safe to merge into. None means the read failed — do not write."""
    try:
        existing = get_profile(user_id)
    except ProfileReadError:
        log.error("profile read failed, write skipped uid=%s", user_id)
        return None
    return dict(existing or {})


# Everything stored per user, deleted before the profile row: tables that reference
# user_profiles block its deletion while they still have rows.
_USER_DATA_TABLES = (
    ("weekly_summaries", "user_id"),
    ("daily_summaries", "user_id"),
    ("user_facts", "user_id"),
    ("user_personality", "user_id"),
    ("conversation_history", "user_id"),
    ("tasks", "telegram_id"),
)


def delete_profile(user_id: int | str) -> bool:
    """Delete the user and all their data. True when the profile row is really gone.

    Dependent tables go first and the profile last; afterwards the row is read back,
    because a failed DELETE only logs a warning and the profile would otherwise stay.
    """
    key = str(user_id)
    deleted = True
    if _use_supabase:
        for table, column in _USER_DATA_TABLES:
            if _request("DELETE", f"{table}?{column}=eq.{key}") is None:
                log.warning("delete_profile: could not clear %s uid=%s", table, key)
        _request("DELETE", f"user_profiles?user_id=eq.{key}")
        left = _request("GET", f"user_profiles?user_id=eq.{key}&select=user_id")
        deleted = left == []
        if not deleted:
            log.error("delete_profile: profile row still present uid=%s", key)

    profiles = _load_json(USER_PROFILES_PATH, {})
    if isinstance(profiles, dict):
        profiles.pop(key, None)
        _save_json(USER_PROFILES_PATH, profiles)

    store = _load_json(DAILY_SUMMARIES_PATH, {})
    if isinstance(store, dict):
        store.pop(key, None)
        _save_json(DAILY_SUMMARIES_PATH, store)

    subs = _load_json(SUBSCRIBERS_PATH, [])
    if isinstance(subs, list):
        try:
            uid = int(key)
            subs = [x for x in subs if int(x) != uid]
            _save_json(SUBSCRIBERS_PATH, subs)
        except (TypeError, ValueError):
            pass

    flows = _read_flow_file()
    if key in flows:
        flows.pop(key, None)
        _save_json(FLOW_STATE_PATH, flows)
    return deleted


def update_profile_field(user_id: int | str, field: str, value: object) -> dict | None:
    """Update one profile column and return the saved profile."""
    return update_profile(user_id, {field: value})



def _guess_tz(lang: object) -> str:
    from tz_guess import default_timezone

    return default_timezone(str(lang or ""))

def _profile_local_today(profile: dict) -> str:
    tz_name = str(profile.get("timezone") or "").strip() or _guess_tz(profile.get("language_code"))
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")
    return datetime.now(tz).date().isoformat()


def update_profile(user_id: int | str, fields: dict) -> dict | None:
    """Merge fields into the existing profile and persist.

    Returns None when the current row could not be read, so a failed GET
    cannot be saved back as an empty profile.
    """
    key = str(user_id)
    profile = _merge_base(user_id)
    if profile is None:
        log.error(
            "update_profile aborted, profile read failed uid=%s fields=%s",
            key,
            list(fields),
        )
        return None
    profile = sync_profile_times(profile)
    if "main_goal" in fields:
        new_goal = str(fields.get("main_goal") or "").strip()
        old_goal = str(profile.get("main_goal") or "").strip()
        if new_goal and new_goal != old_goal:
            fields = dict(fields)
            fields["goal_start_date"] = _profile_local_today(profile)
    profile.update(fields)
    sync_profile_times(profile)
    ok = upsert_profile(user_id, profile)
    try:
        fresh = get_profile(user_id)
    except ProfileReadError:
        fresh = None
    merged = fresh if isinstance(fresh, dict) else profile
    if _use_supabase and not ok:
        log.error("update_profile Supabase write failed uid=%s fields=%s", key, list(fields))
    return merged


def patch_profile_times(
    user_id: int | str,
    *,
    morning_time: str | None = None,
    evening_time: str | None = None,
) -> tuple[dict | None, str | None]:
    """Persist morning/evening times. Returns (profile, error_code)."""
    key = str(user_id)
    morning = normalize_time_hhmm(morning_time) if morning_time is not None else None
    evening = normalize_time_hhmm(evening_time) if evening_time is not None else None
    if morning_time is not None and not morning:
        return None, "invalid_morning_time"
    if evening_time is not None and not evening:
        return None, "invalid_evening_time"
    if morning is None and evening is None:
        return None, "no_times"

    profile = _merge_base(user_id)
    if profile is None:
        return None, "save_failed"
    profile = sync_profile_times(profile)
    if morning:
        profile["morning_time"] = morning
        profile["daily_time"] = morning
    if evening:
        profile["evening_time"] = evening
    sync_profile_times(profile)

    if not _use_supabase:
        upsert_profile(user_id, profile)
        return profile, None

    cols = _supabase_profile_columns or refresh_supabase_profile_columns()
    body: dict[str, str] = {}
    if morning:
        body["daily_time"] = morning
        if "morning_time" in cols:
            body["morning_time"] = morning
    if evening:
        body["evening_time"] = evening

    result = _request(
        "PATCH",
        f"user_profiles?user_id=eq.{key}",
        json=body,
        headers={**_headers(), "Prefer": "return=representation"},
    )
    if not result and _supabase_profile_exists(key) is False:
        insert_body = dict(body)
        insert_body["user_id"] = int(key)
        if "name" in cols and not profile.get("name"):
            insert_body["name"] = "Friend"
        result = _request(
            "POST",
            "user_profiles",
            json=_filter_row_for_supabase(insert_body),
            headers={**_headers(), "Prefer": "return=representation"},
        )

    if not result:
        log.error("patch_profile_times failed uid=%s body=%s", key, body)
        return None, "save_failed"

    try:
        fresh = get_profile(user_id)
    except ProfileReadError:
        fresh = None
    out = sync_profile_times(fresh if isinstance(fresh, dict) else profile)
    profiles = _load_json(USER_PROFILES_PATH, {})
    if not isinstance(profiles, dict):
        profiles = {}
    profiles[key] = out
    _save_json(USER_PROFILES_PATH, profiles)
    log.info(
        "patch_profile_times ok uid=%s daily=%s evening=%s",
        key,
        out.get("daily_time"),
        out.get("evening_time"),
    )
    return out, None


_CLAIM_SLOT_FIELDS = frozenset(
    {
        "last_morning_sent_date",
        "last_evening_sent_date",
        "last_daily_sent_date",
    }
)


def claim_send_slot(user_id: int | str, field: str, value: str) -> bool:
    """Claim a daily send slot. False if it is already taken or the row cannot be read."""
    key = str(user_id)
    if field not in _CLAIM_SLOT_FIELDS:
        log.error("claim_send_slot rejected field=%s", field)
        return False
    if not _use_supabase:
        return True
    result = _request(
        "PATCH",
        f"user_profiles?user_id=eq.{key}&or=({field}.is.null,{field}.neq.{value})",
        json={field: value},
        headers={**_headers(), "Prefer": "return=representation"},
    )
    if not result:
        log.info(
            "claim_send_slot lost the race or failed uid=%s field=%s value=%s",
            key,
            field,
            value,
        )
        return False
    return True


def milestone_already_shown(profile: dict, days: int) -> bool:
    ms = profile.get("milestones_shown")
    if isinstance(ms, dict) and (ms.get(str(days)) or ms.get(days)):
        return True
    return bool(profile.get(f"milestone_shown_{days}"))


def mark_milestone_shown(user_id: int | str, days: int) -> dict | None:
    profile = _merge_base(user_id)
    if profile is None:
        return None
    ms = profile.get("milestones_shown")
    if not isinstance(ms, dict):
        ms = {}
    ms = dict(ms)
    ms[str(days)] = True
    profile["milestones_shown"] = ms
    profile[f"milestone_shown_{days}"] = True
    upsert_profile(user_id, profile)
    return profile


def weekly_recap_sent_today(profile: dict, today: str) -> bool:
    if str(profile.get("last_weekly_recap_date") or "")[:10] == today:
        return True
    return bool(profile.get(f"weekly_sent_{today}"))


def mark_weekly_recap_sent(user_id: int | str, today: str) -> dict | None:
    profile = _merge_base(user_id)
    if profile is None:
        return None
    profile["last_weekly_recap_date"] = today
    profile[f"weekly_sent_{today}"] = True
    upsert_profile(user_id, profile)
    return profile


def _cycle_flags_for_row(p: dict) -> dict:
    cf = p.get("cycle_flags")
    out: dict = {}
    if isinstance(cf, dict):
        for k, v in cf.items():
            if v:
                # keep times / words (ob_done_at, crisis_at, gender_said), the rest is a tick
                out[str(k)] = v if isinstance(v, str) else True
    for k, v in p.items():
        if (
            k.startswith("weekly_sent_day_")
            or k.startswith("new_week_sent_day_")
            or k.startswith("weekly_sent_")
        ) and v:
            out[str(k)] = True
    return out


def _apply_cycle_flags_to_profile(p: dict) -> None:
    raw = p.pop("cycle_flags", None)
    if not isinstance(raw, dict):
        raw = {}
    p["cycle_flags"] = {str(k): (v if isinstance(v, str) else True) for k, v in raw.items() if v}
    for flag_key, shown in p["cycle_flags"].items():
        if shown:
            p[flag_key] = True


def cycle_flag_sent(profile: dict, flag_key: str) -> bool:
    cf = profile.get("cycle_flags")
    if isinstance(cf, dict) and cf.get(flag_key):
        return True
    return bool(profile.get(flag_key))


def mark_cycle_flag(user_id: int | str, flag_key: str, value: object = True) -> dict | None:
    """value: True, or e.g. the time a payment step happened (counted in /api/stats/daily)."""
    profile = _merge_base(user_id)
    if profile is None:
        return None
    cf = profile.get("cycle_flags")
    if not isinstance(cf, dict):
        cf = {}
    cf = dict(cf)
    cf[flag_key] = value
    profile["cycle_flags"] = cf
    profile[flag_key] = value
    upsert_profile(user_id, profile)
    return profile


def mark_cycle_flags(user_id: int | str, flags: dict) -> dict | None:
    """Several flags in one write."""
    profile = _merge_base(user_id)
    if profile is None:
        return None
    cf = profile.get("cycle_flags")
    profile["cycle_flags"] = {**(cf if isinstance(cf, dict) else {}), **flags}
    profile.update({k: True for k in flags})
    upsert_profile(user_id, profile)
    return profile


def _milestones_shown_for_row(p: dict) -> dict:
    ms = p.get("milestones_shown")
    out: dict = {}
    if isinstance(ms, dict):
        for k, v in ms.items():
            if v:
                out[str(k)] = True
    for k, v in p.items():
        if k.startswith("milestone_shown_") and v:
            day = k[len("milestone_shown_") :]
            out[str(day)] = True
    return out


def _apply_milestones_shown_to_profile(p: dict) -> None:
    raw = p.pop("milestones_shown", None)
    if not isinstance(raw, dict):
        raw = {}
    p["milestones_shown"] = {str(k): bool(v) for k, v in raw.items() if v}
    for day, shown in p["milestones_shown"].items():
        if shown:
            p[f"milestone_shown_{day}"] = True


def upsert_profile(user_id: int | str, profile: dict) -> bool:
    """Persist profile. Returns False if Supabase write failed."""
    key = str(user_id)
    profile = sync_profile_times(dict(profile))
    row = _profile_to_row(profile)
    row["user_id"] = int(key)
    ok = True

    if _use_supabase:
        ok = _write_profile_to_supabase(key, row)

    profiles = _load_json(USER_PROFILES_PATH, {})
    if not isinstance(profiles, dict):
        profiles = {}
    profiles[key] = profile
    _save_json(USER_PROFILES_PATH, profiles)
    return ok


def _profile_daily_enabled(profile: dict) -> bool:
    """Treat null / missing as enabled; only explicit false disables sends."""
    v = profile.get("daily_enabled", True)
    if v is False or v == 0:
        return False
    if isinstance(v, str) and v.strip().lower() in ("false", "0", "no", "off"):
        return False
    return True


def load_subscribers() -> set[int]:
    ids: set[int] = set()
    if _use_supabase:
        rows = (
            _request("GET", "user_profiles?select=user_id,daily_enabled") or []
        )
        for row in rows:
            if not isinstance(row, dict) or not row.get("user_id"):
                continue
            if not _profile_daily_enabled(row):
                continue
            try:
                ids.add(int(row["user_id"]))
            except (TypeError, ValueError):
                pass
        if ids:
            log.info("load_subscribers from Supabase: %s users", len(ids))
            return ids
    data = _load_json(SUBSCRIBERS_PATH, [])
    try:
        ids = {int(x) for x in data}
    except (TypeError, ValueError):
        ids = set()
    if ids:
        log.info("load_subscribers from JSON: %s users", len(ids))
    return ids


def save_subscriber(user_id: int, enabled: bool) -> None:
    p = _merge_base(user_id)
    if p is None:
        return
    p["daily_enabled"] = enabled
    upsert_profile(user_id, p)

    subs = _load_json(SUBSCRIBERS_PATH, [])
    if not isinstance(subs, list):
        subs = []
    s = set()
    for x in subs:
        try:
            s.add(int(x))
        except (TypeError, ValueError):
            pass
    if enabled:
        s.add(user_id)
    else:
        s.discard(user_id)
    _save_json(SUBSCRIBERS_PATH, sorted(s))


def get_daily_summary(user_id: int | str, on_date: date) -> dict | None:
    key = str(user_id)
    d = on_date.isoformat()
    if _use_supabase:
        rows = _request(
            "GET",
            f"daily_summaries?user_id=eq.{key}&summary_date=eq.{d}&limit=1",
        )
        if rows is None:
            log.warning("daily summary read failed uid=%s date=%s", key, d)
            return None
        if rows and isinstance(rows[0], dict):
            return _row_to_summary(rows[0])
        return None

    store = _load_json(DAILY_SUMMARIES_PATH, {})
    if not isinstance(store, dict):
        return None
    user_days = store.get(key, {})
    if not isinstance(user_days, dict):
        return None
    row = user_days.get(d)
    return row if isinstance(row, dict) else None


def get_yesterday_summary(user_id: int | str, tz_name: str) -> dict | None:
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Asia/Ho_Chi_Minh")
    yesterday = datetime.now(tz).date() - timedelta(days=1)
    return get_daily_summary(user_id, yesterday)


def normalize_task_completed(value: object | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "да", "получилось"):
        return "true"
    if s in ("false", "0", "no", "нет", "не получилось"):
        return "false"
    if s in ("partial", "частично", "частич", "немного", "половина"):
        return "partial"
    return None


def upsert_daily_summary(
    user_id: int | str,
    on_date: date,
    *,
    summary: str,
    mood: str,
    key_detail: str,
    task: str = "",
    completed: bool | None = None,
    task_completed: str | None | object = _UNSET,
) -> None:
    key = str(user_id)
    d = on_date.isoformat()
    row = {
        "user_id": int(key),
        "summary_date": d,
        "summary": summary[:4000],
        "mood": mood[:200],
        "key_detail": key_detail[:500],
        "task": (task or "")[:500],
    }
    if completed is not None:
        row["completed"] = bool(completed)
    if task_completed is not _UNSET:
        tc = normalize_task_completed(task_completed) if task_completed is not None else None
        row["task_completed"] = tc

    if _use_supabase:
        _request(
            "POST",
            "daily_summaries?on_conflict=user_id,summary_date",
            json=row,
            headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
        )

    store = _load_json(DAILY_SUMMARIES_PATH, {})
    if not isinstance(store, dict):
        store = {}
    user_days = store.setdefault(key, {})
    if not isinstance(user_days, dict):
        user_days = {}
        store[key] = user_days
    entry = {"summary": summary, "mood": mood, "key_detail": key_detail, "task": task or ""}
    if completed is not None:
        entry["completed"] = bool(completed)
    if task_completed is not _UNSET:
        if task_completed is None:
            entry.pop("task_completed", None)
        else:
            entry["task_completed"] = normalize_task_completed(task_completed)
    user_days[d] = entry
    _save_json(DAILY_SUMMARIES_PATH, store)


def patch_daily_summary(
    user_id: int | str,
    on_date: date,
    **fields: Any,
) -> None:
    """Merge fields into today's summary (creates minimal row if missing)."""
    existing = get_daily_summary(user_id, on_date) or {}
    kwargs: dict[str, Any] = {
        "summary": str(fields.get("summary") or existing.get("summary") or ""),
        "mood": str(fields.get("mood") or existing.get("mood") or ""),
        "key_detail": str(fields.get("key_detail") or existing.get("key_detail") or ""),
        "task": str(fields.get("task") or existing.get("task") or ""),
    }
    if "completed" in fields:
        kwargs["completed"] = fields["completed"]
    if "task_completed" in fields:
        kwargs["task_completed"] = fields["task_completed"]
    else:
        kwargs["task_completed"] = _UNSET
    upsert_daily_summary(user_id, on_date, **kwargs)


def list_daily_summaries(user_id: int | str) -> list[dict]:
    key = str(user_id)
    out: list[dict] = []
    if _use_supabase:
        rows = _request(
            "GET",
            f"daily_summaries?user_id=eq.{key}"
            "&select=summary_date,task,task_completed,completed,summary,mood,key_detail"
            "&order=summary_date.asc",
        )
        if rows is None:
            log.warning("daily summaries list failed uid=%s", key)
            return []
        for row in rows:
            if not isinstance(row, dict):
                continue
            d = str(row.get("summary_date", ""))[:10]
            if not d:
                continue
            tc = row.get("task_completed")
            out.append(
                {
                    "date": d,
                    "task": str(row.get("task") or ""),
                    "task_completed": normalize_task_completed(tc),
                    "completed": row.get("completed"),
                    "summary": str(row.get("summary") or ""),
                    "mood": str(row.get("mood") or ""),
                    "key_detail": str(row.get("key_detail") or ""),
                }
            )
        return out
    store = _load_json(DAILY_SUMMARIES_PATH, {})
    user_days = store.get(key, {}) if isinstance(store, dict) else {}
    if not isinstance(user_days, dict):
        return []
    for d, row in sorted(user_days.items()):
        if not isinstance(row, dict):
            continue
            tc = row.get("task_completed")
            out.append(
                {
                    "date": str(d)[:10],
                    "task": str(row.get("task") or ""),
                    "task_completed": normalize_task_completed(tc),
                "completed": row.get("completed"),
                "summary": str(row.get("summary") or ""),
                "mood": str(row.get("mood") or ""),
                "key_detail": str(row.get("key_detail") or ""),
            }
        )
    return out


def _profile_to_row(p: dict) -> dict:
    p = sync_profile_times(dict(p))
    morning = p.get("daily_time") or p.get("morning_time") or "09:30"
    evening = p.get("evening_time") or "21:00"
    last_m = p.get("last_morning_sent_date") or p.get("last_daily_sent_date") or None
    last_e = p.get("last_evening_sent_date") or None
    row = {
        "name": p.get("name"),
        "morning_routine": p.get("morning_routine"),
        "has_kids": p.get("has_kids"),
        "works": p.get("works"),
        "main_goal": p.get("main_goal"),
        "vision": p.get("vision"),
        "daily_time": morning,
        "morning_time": morning,
        "evening_time": evening,
        "timezone": p.get("timezone") or _guess_tz(p.get("language_code")),
        "daily_enabled": p.get("daily_enabled", True),
        "last_daily_sent_date": last_m if last_m else None,
        "last_morning_sent_date": last_m if last_m else None,
        "last_evening_sent_date": last_e if last_e else None,
        "streak": p.get("streak", 0),
        "current_week": p.get("current_week", 1),
        "weekly_goal": p.get("weekly_goal"),
        "weekly_score": p.get("weekly_score", 0),
        "time_per_day": p.get("time_per_day"),
        "cycle_start_date": p.get("cycle_start_date"),
        "goal_start_date": p.get("goal_start_date") or "",
        "milestones_shown": _milestones_shown_for_row(p),
        "last_weekly_recap_date": p.get("last_weekly_recap_date") or None,
        "last_user_message_date": p.get("last_user_message_date") or "",
        "reengagement_sent_date": p.get("reengagement_sent_date") or "",
        "is_premium": bool(p.get("is_premium")),
        "subscription_end": p.get("subscription_end") or "",
        "plan": p.get("plan") or "",
        "trial_start_date": p.get("trial_start_date") or "",
        "cycle_flags": _cycle_flags_for_row(p),
    }
    cols = _supabase_profile_columns or _SUPABASE_PROFILE_COLUMNS_FALLBACK
    if "language_code" in cols:
        row["language_code"] = str(p.get("language_code") or "en")[:16]
    return row


def _row_to_profile(row: dict) -> dict:
    p = dict(row)
    _apply_milestones_shown_to_profile(p)
    _apply_cycle_flags_to_profile(p)
    for key in ("last_daily_sent_date", "last_morning_sent_date", "last_evening_sent_date"):
        if p.get(key):
            p[key] = str(p[key])[:10]
    if p.get("last_weekly_recap_date"):
        p["last_weekly_recap_date"] = str(p["last_weekly_recap_date"])[:10]
        p[f"weekly_sent_{p['last_weekly_recap_date']}"] = True
    sync_profile_times(p)
    p["main_goal"] = str(p.get("main_goal") or "").strip()
    p.setdefault("raw_goal", p.get("main_goal") or p.get("raw_goal") or "")
    p.setdefault("final_goal", p.get("main_goal") or p.get("final_goal") or "")
    p.setdefault("goal_type", "qualitative")
    p.setdefault("goal_signals", [])
    p.setdefault("streak", 0)
    p.setdefault("weekly_score", 0)
    p.setdefault("completed_tasks", [])
    p.setdefault("missed_tasks", [])
    p.setdefault("current_week", 1)
    p.setdefault("vision", p.get("vision") or "")
    p.setdefault("weekly_goal", p.get("weekly_goal") or "")
    p.setdefault("time_per_day", p.get("time_per_day") or "")
    p.setdefault("cycle_start_date", p.get("cycle_start_date") or "")
    p["goal_start_date"] = str(p.get("goal_start_date") or "")[:10]
    p.setdefault("last_weekly_recap_date", p.get("last_weekly_recap_date") or "")
    p.setdefault("language_code", p.get("language_code") or "en")
    p.setdefault("last_user_message_date", p.get("last_user_message_date") or "")
    p.setdefault("reengagement_sent_date", p.get("reengagement_sent_date") or "")
    p.setdefault("is_premium", bool(p.get("is_premium")))
    p.setdefault("subscription_end", p.get("subscription_end") or "")
    p.setdefault("plan", p.get("plan") or "")
    p.setdefault("trial_start_date", p.get("trial_start_date") or "")
    if p.get("last_user_message_date"):
        p["last_user_message_date"] = str(p["last_user_message_date"])[:10]
    if p.get("reengagement_sent_date"):
        raw_re = str(p["reengagement_sent_date"]).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_re):
            p["reengagement_sent_date"] = raw_re
        elif raw_re.startswith("{"):
            p["reengagement_sent_date"] = raw_re
        else:
            p["reengagement_sent_date"] = raw_re[:10]
    if p.get("subscription_end"):
        p["subscription_end"] = str(p["subscription_end"])[:10]
    if p.get("trial_start_date"):
        p["trial_start_date"] = str(p["trial_start_date"])[:10]
    return p


def _row_to_summary(row: dict) -> dict:
    out = {
        "summary": row.get("summary") or "",
        "mood": row.get("mood") or "",
        "key_detail": row.get("key_detail") or "",
        "task": row.get("task") or "",
        "summary_date": str(row.get("summary_date", ""))[:10],
    }
    if row.get("created_at") is not None:
        out["created_at"] = str(row.get("created_at"))
    if row.get("updated_at") is not None:
        out["updated_at"] = str(row.get("updated_at"))
    if row.get("completed") is not None:
        out["completed"] = bool(row["completed"])
    if "task_completed" in row:
        out["task_completed"] = normalize_task_completed(row.get("task_completed"))
    return out


def save_history_turn(user_id: int | str, role: str, content: str) -> None:
    """Save one conversation turn to Supabase."""
    key = str(user_id)
    if not _use_supabase:
        return
    if not content or not content.strip():
        return
    _request(
        "POST",
        "conversation_history",
        json={
            "user_id": int(key),
            "role": role,
            "content": str(content)[:2000],
        },
        headers={**_headers(), "Prefer": "return=minimal"},
    )


def load_history(user_id: int | str, limit: int = 20) -> list[dict]:
    """Load last N conversation turns from Supabase."""
    key = str(user_id)
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        f"conversation_history?user_id=eq.{key}&role=neq.{FLOW_STATE_ROLE}&order=created_at.desc&limit={limit}",
    ) or []
    turns: list[dict] = []
    for row in reversed(rows):
        if isinstance(row, dict) and row.get("role") and row.get("content"):
            turns.append(
                {
                    "role": row["role"],
                    "parts": [row["content"]],
                    "ts": str(row.get("created_at") or ""),
                }
            )
    return turns


def _read_flow_file() -> dict:
    raw = _load_json(FLOW_STATE_PATH, {})
    return raw if isinstance(raw, dict) else {}


def save_flow_blob(user_id: int | str, blob: dict) -> None:
    """Persist onboarding / morning / evening state so a restart can resume it."""
    key = str(user_id)
    store = _read_flow_file()
    store[key] = blob
    _save_json(FLOW_STATE_PATH, store)
    if not _use_supabase:
        return
    _request(
        "DELETE",
        f"conversation_history?user_id=eq.{key}&role=eq.{FLOW_STATE_ROLE}",
    )
    payload = json.dumps(blob, ensure_ascii=False, default=str)[:12000]
    _request(
        "POST",
        "conversation_history",
        json={
            "user_id": int(key),
            "role": FLOW_STATE_ROLE,
            "content": payload,
        },
        headers={**_headers(), "Prefer": "return=minimal"},
    )


def load_flow_blobs_since(since_iso: str) -> dict[int, dict]:
    """Saved flow states written after since_iso, by user id (the reminder job needs
    them after a restart, before anyone writes)."""
    out: dict[int, dict] = {}
    if _use_supabase:
        rows = _request(
            "GET",
            f"conversation_history?role=eq.{FLOW_STATE_ROLE}&created_at=gte.{since_iso}"
            "&select=user_id,content&order=created_at.asc&limit=1000",
        ) or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                parsed = json.loads(str(row.get("content") or ""))
                uid = int(row.get("user_id"))
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, dict):
                out[uid] = parsed
        return out
    for key, blob in _read_flow_file().items():
        try:
            uid = int(key)
        except ValueError:
            continue
        if isinstance(blob, dict):
            out[uid] = blob
    return out


def load_flow_blob(user_id: int | str) -> dict | None:
    key = str(user_id)
    if _use_supabase:
        rows = _request(
            "GET",
            f"conversation_history?user_id=eq.{key}&role=eq.{FLOW_STATE_ROLE}&order=created_at.desc&limit=1",
        )
        if rows and isinstance(rows[0], dict):
            raw = str(rows[0].get("content") or "")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                return parsed
        if rows is None:
            log.warning("flow_state read failed uid=%s", key)
    stored = _read_flow_file().get(key)
    return stored if isinstance(stored, dict) else None


def delete_flow_blob(user_id: int | str) -> None:
    key = str(user_id)
    store = _read_flow_file()
    if key in store:
        store.pop(key, None)
        _save_json(FLOW_STATE_PATH, store)
    if _use_supabase:
        _request(
            "DELETE",
            f"conversation_history?user_id=eq.{key}&role=eq.{FLOW_STATE_ROLE}",
        )


def delete_history(user_id: int | str) -> None:
    """Delete all conversation history for user."""
    key = str(user_id)
    if _use_supabase:
        _request("DELETE", f"conversation_history?user_id=eq.{key}")


def save_user_fact(user_id: int | str, fact: str, category: str = "general") -> None:
    """Save a fact. A newer overlapping fact replaces the older row."""
    from goal_change import fact_update_plan

    key = str(user_id)
    if not _use_supabase or not fact or not fact.strip():
        return
    rows = _request("GET", f"user_facts?user_id=eq.{key}&select=fact") or []
    existing = [
        str(r.get("fact") or "")
        for r in rows
        if isinstance(r, dict) and r.get("fact")
    ]
    plan = fact_update_plan(existing, fact)
    if plan["action"] != "insert":
        return
    for old in plan["drop"]:
        encoded = quote(str(old), safe="")
        _request("DELETE", f"user_facts?user_id=eq.{key}&fact=eq.{encoded}")
    _request(
        "POST",
        "user_facts",
        json={
            "user_id": int(key),
            "fact": fact.strip()[:500],
            "category": category[:50],
        },
        headers={**_headers(), "Prefer": "return=minimal"},
    )


def load_user_facts(user_id: int | str, limit: int = 20) -> list[str]:
    """Load facts about the user (people are kept apart, see load_people)."""
    key = str(user_id)
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        f"user_facts?user_id=eq.{key}&or=(category.is.null,category.neq.{PERSON_CATEGORY})"
        f"&order=created_at.desc&limit={limit}",
    ) or []
    return [
        str(r.get("fact", ""))
        for r in rows
        if isinstance(r, dict) and r.get("fact")
    ]


PERSON_CATEGORY = "person"


def load_people(user_id: int | str, limit: int = 60) -> list[str]:
    """Every person she told about, oldest first: these always go into the chat."""
    key = str(user_id)
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        f"user_facts?user_id=eq.{key}&category=eq.{PERSON_CATEGORY}"
        f"&select=fact&order=created_at.asc&limit={limit}",
    ) or []
    return [str(r.get("fact", "")) for r in rows if isinstance(r, dict) and r.get("fact")]


def save_person(user_id: int | str, line: str, same_as: list[str]) -> None:
    """Insert a person line, dropping older lines about the same person."""
    key = str(user_id)
    if not _use_supabase or not line.strip():
        return
    for old in same_as:
        encoded = quote(str(old), safe="")
        _request(
            "DELETE",
            f"user_facts?user_id=eq.{key}&category=eq.{PERSON_CATEGORY}&fact=eq.{encoded}",
        )
    _request(
        "POST",
        "user_facts",
        json={"user_id": int(key), "fact": line.strip()[:400], "category": PERSON_CATEGORY},
        headers={**_headers(), "Prefer": "return=minimal"},
    )


def delete_user_facts(user_id: int | str) -> None:
    """Delete all facts for user."""
    key = str(user_id)
    if _use_supabase:
        _request("DELETE", f"user_facts?user_id=eq.{key}")


def save_weekly_summary(
    user_id: int | str,
    week_number: int,
    week_start: str,
    summary: str,
    achievements: str = "",
    challenges: str = "",
    next_week_goal: str = "",
    score: int = 0,
) -> None:
    key = str(user_id)
    if not _use_supabase:
        return
    _request(
        "POST",
        "weekly_summaries?on_conflict=user_id,week_number",
        json={
            "user_id": int(key),
            "week_number": week_number,
            "week_start": week_start,
            "summary": summary[:4000],
            "achievements": achievements[:2000],
            "challenges": challenges[:2000],
            "next_week_goal": next_week_goal[:1000],
            "score": max(0, min(100, score)),
        },
        headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
    )


def load_weekly_summaries(user_id: int | str, limit: int = 4) -> list[dict]:
    key = str(user_id)
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        f"weekly_summaries?user_id=eq.{key}&order=week_number.desc&limit={limit}",
    ) or []
    return [r for r in rows if isinstance(r, dict)]


def load_cycle_weekly_summaries(user_id: int | str, cycle_start: str) -> list[dict]:
    """All week summaries of the current 12-week program, oldest first."""
    rows = load_weekly_summaries(user_id, limit=24)
    start = str(cycle_start or "")[:10]
    if start:
        rows = [r for r in rows if str(r.get("week_start") or "")[:10] >= _days_before(start, 6)]
    return sorted(rows, key=lambda r: int(r.get("week_number") or 0))


def _days_before(iso: str, days: int) -> str:
    try:
        return (date.fromisoformat(iso) - timedelta(days=days)).isoformat()
    except ValueError:
        return ""


def load_last_weekly_summary(user_id: int | str) -> dict | None:
    rows = load_weekly_summaries(user_id, limit=1)
    return rows[0] if rows else None


def save_personality(user_id: int | str, fields: dict) -> None:
    """Upsert personality profile for user."""
    key = str(user_id)
    if not _use_supabase:
        return
    row = {
        "user_id": int(key),
        **{k: str(v)[:2000] for k, v in fields.items() if v},
    }
    row["updated_at"] = datetime.utcnow().isoformat()
    _request(
        "POST",
        "user_personality?on_conflict=user_id",
        json=row,
        headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
    )


def load_personality(user_id: int | str) -> dict | None:
    """Load personality profile for user."""
    key = str(user_id)
    if not _use_supabase:
        return None
    rows = _request("GET", f"user_personality?user_id=eq.{key}&limit=1") or []
    if rows and isinstance(rows[0], dict):
        return rows[0]
    return None


def delete_personality(user_id: int | str) -> None:
    key = str(user_id)
    if _use_supabase:
        _request("DELETE", f"user_personality?user_id=eq.{key}")


def save_task(task: dict) -> None:
    """Save or update task in Supabase."""
    if not _use_supabase:
        return
    row = {
        "id": str(task.get("id", "")),
        "telegram_id": int(task.get("telegram_id", 0)),
        "title": str(task.get("title", ""))[:500],
        "description": str(task.get("description", ""))[:2000],
        "date": str(task.get("date", "")),
        "time": str(task.get("time", "")),
        "timezone": str(task.get("timezone", "UTC")),
        "repeat": str(task.get("repeat", "none")),
        "days_of_week": task.get("days_of_week") or [],
        "remind_before_minutes": int(task.get("remind_before_minutes") or 0),
        "status": str(task.get("status", "active")),
        "done": bool(task.get("done", False)),
        "last_sent_at": str(task.get("last_sent_at") or ""),
        "snooze_until": str(task.get("snooze_until") or ""),
    }
    created = str(task.get("created_at") or "").strip()
    if created:
        row["created_at"] = created
    _request(
        "POST",
        "tasks?on_conflict=id",
        json=row,
        headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
    )


def load_tasks(telegram_id: int | str) -> list[dict]:
    """Load all active tasks for user from Supabase."""
    key = str(telegram_id)
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        f"tasks?telegram_id=eq.{key}&status=eq.active&done=eq.false&order=created_at.asc",
    ) or []
    return [r for r in rows if isinstance(r, dict)]


def load_all_tasks() -> list[dict]:
    """Load all active tasks from Supabase for reminder job."""
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        "tasks?status=eq.active&done=eq.false&order=created_at.asc",
    ) or []
    return [r for r in rows if isinstance(r, dict)]


def update_task(task_id: str, patch: dict) -> None:
    """Update specific task fields in Supabase."""
    if not _use_supabase:
        return
    _request(
        "PATCH",
        f"tasks?id=eq.{task_id}",
        json=patch,
        headers={**_headers(), "Prefer": "return=minimal"},
    )


def delete_task_db(task_id: str, telegram_id: int | str) -> bool:
    """Delete task from Supabase."""
    if not _use_supabase:
        return False
    result = _request(
        "DELETE",
        f"tasks?id=eq.{task_id}&telegram_id=eq.{telegram_id}",
    )
    return result is not None


def delete_all_tasks(telegram_id: int | str) -> None:
    """Delete all tasks for user."""
    key = str(telegram_id)
    if _use_supabase:
        _request("DELETE", f"tasks?telegram_id=eq.{key}")


def save_claude_usage(row: dict) -> None:
    """Persist one Claude call (feature, model, tokens, cost) so totals survive deploys.

    Supabase table `claude_usage`; without Supabase, appends to claude_usage.jsonl.
    Never raises: losing one usage row must not break a reply.
    """
    record = {k: row.get(k) for k in (
        "user_id", "feature", "model", "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_write_tokens", "cost_usd",
    )}
    try:
        uid = str(record.get("user_id") or "").strip()
        record["user_id"] = int(uid) if uid.lstrip("-").isdigit() else None
        if _use_supabase:
            _request(
                "POST",
                "claude_usage",
                json=record,
                headers={**_headers(), "Prefer": "return=minimal"},
            )
            return
        record["created_at"] = datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")
        with CLAUDE_USAGE_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning("save_claude_usage failed: %s", e)


# ---------------------------------------------------------------- lava.top payments
# One row per lava contract (first payment and each renewal). Table `lava_payments`
# (supabase/migrations/20261112_lava_payments.sql); local file without Supabase or
# when the table is missing, so a payment is never lost silently.
LAVA_PAYMENTS_PATH = DATA_DIR / "lava_payments.json"
APP_KV_PATH = DATA_DIR / "app_kv.json"
_LAVA_FIELDS = (
    "contract_id", "parent_contract_id", "telegram_id", "email", "plan",
    "currency", "amount", "status", "paid_until",
)


def _lava_local() -> dict:
    raw = _load_json(LAVA_PAYMENTS_PATH, {})
    return raw if isinstance(raw, dict) else {}


def lava_save_payment(row: dict) -> None:
    """Insert or update a contract row (merged by contract_id)."""
    cid = str(row.get("contract_id") or "").strip()
    if not cid:
        return
    record = {k: row.get(k) for k in _LAVA_FIELDS if row.get(k) not in (None, "")}
    record["contract_id"] = cid
    if "telegram_id" in record:
        try:
            record["telegram_id"] = int(record["telegram_id"])
        except (TypeError, ValueError):
            record.pop("telegram_id")
    record["updated_at"] = datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")
    saved = False
    if _use_supabase:
        res = _request(
            "POST",
            "lava_payments?on_conflict=contract_id",
            json=record,
            headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
        )
        saved = res is not None
        if not saved:
            log.error("lava_save_payment: Supabase write failed contract=%s", cid)
    if not saved:
        store = _lava_local()
        merged = dict(store.get(cid) or {})
        merged.update(record)
        store[cid] = merged
        _save_json(LAVA_PAYMENTS_PATH, store)


def _lava_rows(query: str, local_filter) -> list[dict]:
    rows: list[dict] = []
    if _use_supabase:
        got = _request("GET", f"lava_payments?{query}&order=updated_at.desc&limit=20")
        if got:
            rows = [r for r in got if isinstance(r, dict)]
    if not rows:
        local = [r for r in _lava_local().values() if isinstance(r, dict) and local_filter(r)]
        rows = sorted(local, key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def lava_find_contract(contract_id: str) -> dict | None:
    cid = str(contract_id or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F\-]{8,64}", cid):
        return None
    rows = _lava_rows(f"contract_id=eq.{cid}", lambda r: r.get("contract_id") == cid)
    return rows[0] if rows else None


def lava_latest_for_user(telegram_id: int | str) -> dict | None:
    key = str(telegram_id)
    if not key.lstrip("-").isdigit():
        return None
    rows = _lava_rows(
        f"telegram_id=eq.{key}", lambda r: str(r.get("telegram_id")) == key
    )
    return rows[0] if rows else None


def lava_latest_for_email(email: str) -> dict | None:
    mail = str(email or "").strip().lower()
    if not mail or "," in mail or "&" in mail:
        return None
    from urllib.parse import quote

    rows = _lava_rows(
        f"email=eq.{quote(mail, safe='@.')}",
        lambda r: str(r.get("email") or "").lower() == mail,
    )
    rows = [r for r in rows if r.get("telegram_id")]
    return rows[0] if rows else None


def claude_usage_spent_since(user_id: int | str, since_iso: str) -> float | None:
    """Sum of cost_usd for this user since the given moment; None when it cannot be read."""
    key = str(user_id)
    if not key.lstrip("-").isdigit():
        return None
    if not _use_supabase:
        return None
    from urllib.parse import quote

    rows = _request(
        "GET",
        f"claude_usage?user_id=eq.{key}&created_at=gte.{quote(since_iso)}&select=cost_usd&limit=5000",
    )
    if rows is None:
        return None
    total = 0.0
    for r in rows:
        try:
            total += float((r or {}).get("cost_usd") or 0)
        except (TypeError, ValueError):
            continue
    return total


# ---------------------------------------------------------------- owner dashboard stats
def claude_usage_rows_since(since_iso: str) -> list[dict] | None:
    """All claude_usage rows (cost_usd, created_at) since the moment; None if unreadable."""
    from urllib.parse import quote

    if not _use_supabase:
        out = []
        try:
            with CLAUDE_USAGE_PATH.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if str(r.get("created_at") or "") >= since_iso:
                        out.append(r)
        except FileNotFoundError:
            return []
        return out
    return _paged(
        f"claude_usage?created_at=gte.{quote(since_iso)}&select=cost_usd,created_at&order=created_at.asc",
        max_rows=200000,
    )


def _paged(path: str, page: int = 1000, max_rows: int = 50000) -> list[dict] | None:
    """GET all rows of a PostgREST query page by page. None if the table is unreachable."""
    if not _use_supabase:
        return None
    out: list[dict] = []
    offset = 0
    while offset < max_rows:
        sep = "&" if "?" in path else "?"
        rows = _request("GET", f"{path}{sep}limit={page}&offset={offset}")
        if rows is None:
            return None if offset == 0 else out
        out.extend(r for r in rows if isinstance(r, dict))
        if len(rows) < page:
            break
        offset += page
    return out


def user_message_times_since(since_iso: str) -> list[dict]:
    """[{user_id, created_at}] of user messages since since_iso (UTC ISO)."""
    from urllib.parse import quote

    rows = _paged(
        "conversation_history?role=eq.user"
        f"&created_at=gte.{quote(since_iso)}&select=user_id,created_at&order=created_at.asc"
    )
    return rows or []


def lava_payments_all() -> list[dict] | None:
    """All lava payment rows, or None when the lava_payments table is not there."""
    if _use_supabase:
        rows = _paged("lava_payments?select=*&order=created_at.asc")
        if rows is not None:
            return rows
    local = [r for r in _lava_local().values() if isinstance(r, dict)]
    return local or None


def profiles_created_since(since_iso: str) -> list[dict]:
    """user_id, language_code, timezone, cycle_flags of profiles created after since_iso."""
    if not _use_supabase:
        return []
    rows = _request(
        "GET",
        f"user_profiles?created_at=gte.{since_iso}"
        "&select=user_id,language_code,timezone,cycle_flags&limit=5000",
    )
    return [r for r in (rows or []) if isinstance(r, dict)]


def kv_get(key: str) -> dict | None:
    """Small app settings store (table app_kv). None when missing or unreachable."""
    from urllib.parse import quote

    if not _use_supabase:
        data = _load_json(APP_KV_PATH, {})
        val = data.get(key) if isinstance(data, dict) else None
        return val if isinstance(val, dict) else None
    rows = _request("GET", f"app_kv?key=eq.{quote(key)}&select=value&limit=1")
    if rows:
        val = rows[0].get("value")
        return val if isinstance(val, dict) else None
    return None


def kv_get_strict(key: str) -> dict:
    """Like kv_get, but a failed read raises instead of looking like an empty record."""
    from urllib.parse import quote

    if _use_supabase:
        rows = _request("GET", f"app_kv?key=eq.{quote(key)}&select=value&limit=1")
        if rows is None:
            raise RuntimeError(f"kv read failed: {key}")
        val = rows[0].get("value") if rows else None
        return val if isinstance(val, dict) else {}
    return kv_get(key) or {}


def kv_set(key: str, value: dict) -> bool:
    if not _use_supabase:
        data = _load_json(APP_KV_PATH, {})
        if not isinstance(data, dict):
            data = {}
        data[key] = value
        _save_json(APP_KV_PATH, data)
        return True
    res = _request(
        "POST",
        "app_kv?on_conflict=key",
        json={
            "key": key,
            "value": value,
            "updated_at": datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds"),
        },
        headers={**_headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
    )
    return res is not None
