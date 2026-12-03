"""Publishes the threads Anya picked («Беру» in Пульт) at set times, then the reply chain.

The queue lives in app_kv under QUEUE_KEY. Claude (on her word) sends the day's picks
to POST /api/threads/queue; a scheduler job calls run_once() every minute.

Pools, Moscow time (her audience): morning 9-11, day 13-15, evening 19-21. Inside a
pool threads go out one by one, a random SPACING_MIN..SPACING_MAX apart (an even
12-minute beat looked robotic; Anya, 18.11.2026: 15 a day, 5 per pool). Each thread may carry a two-message
chain: `reply` (no link) under the thread, then `reply2` (with the link) under `reply`.
The chain goes out only once CHAIN_MIN_PEOPLE other people have commented (Anya, 2.12.2026:
«если в ветке нет минимум 3 комментариев от людей, то мы не пишем остальные комментарии ветки.
А то это щас на спам похоже»); our own replies don't count. No such comments within
CHAIN_GIVE_UP of posting: no chain under that thread at all.
Exception (Anya, 4.12.2026): the first `story_replies` (0-2) replies continue the story and go
out right away; only the closing ones (link, Спейс) wait for the people.

Two accounts (Anya, 22.11.2026): "ru" (the first one, Moscow pools) and "en" (@anyapnm,
US Eastern pools 8-10, 12-14, 19-21). Every item carries `account` (missing = "ru"); a
day of one account is queued, replaced and cancelled without touching the other.

Nothing here logs or returns the token.
"""

from __future__ import annotations

import logging
import random
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

log = logging.getLogger("coach_bot")

QUEUE_KEY = "threads_queue"
THREADS_BASE = "https://graph.threads.net/v1.0"
MSK = timezone(timedelta(hours=3))
POOLS = {"morning": (9, 0), "day": (13, 0), "evening": (19, 0)}
POOL_ORDER = ("morning", "day", "evening")
# account -> (zone, pools, Railway variable with its token, app_kv kind of the refreshed copy)
ACCOUNTS: dict[str, dict[str, Any]] = {
    "ru": {"tz": MSK, "pools": POOLS, "env": "THREADS_ACCESS_TOKEN", "kind": "threads"},
    "en": {
        "tz": ZoneInfo("America/New_York"),
        "pools": {"morning": (8, 0), "day": (12, 0), "evening": (19, 0)},
        "env": "THREADS_ACCESS_TOKEN_EN",
        "kind": "threads_en",
    },
}
DEFAULT_ACCOUNT = "ru"


def norm_account(value: Any) -> str:
    """'en' / 'ru'; anything else (or nothing) is the first account."""
    v = str(value or "").strip().lower()
    return v if v in ACCOUNTS else DEFAULT_ACCOUNT


def account_of(item: dict) -> str:
    return norm_account(item.get("account"))
POOL_SIZE = 5
# Anya, 1.12.2026: «сдвигать окно раньше... 7 утра когда люди в пробках» + «10 тредов с 23-01 по мск».
# From WINDOWS_FROM the ru account posts in fixed windows (Moscow, minutes from midnight of the set's
# day; night runs past midnight and still belongs to that day), WINDOW_POOL_SIZE threads each, spread
# evenly with a little jitter so the last one lands by the window's end.
WINDOWS_FROM = date(2026, 12, 2)
RU_WINDOWS: dict[str, tuple[int, int]] = {
    "morning": (7 * 60, 9 * 60),
    "day": (12 * 60, 14 * 60),
    "evening": (19 * 60, 21 * 60 + 30),
    "night": (23 * 60, 25 * 60),
}
RU_WINDOW_ORDER = ("morning", "day", "evening", "night")
WINDOW_POOL_SIZE = 10
WINDOW_JITTER = 0.15  # each gap is 85-100 % of the even step
LATE_STEP_MIN, LATE_STEP_MAX = 10, 12  # window already over when the picks came: no burst
SPACING_MIN, SPACING_MAX = 15, 25  # minutes between threads in a pool
TIGHT_MIN, TIGHT_MAX = 10, 12  # evening pool that would run past 23:59 Moscow
MIN_TIGHT = 5  # never closer than this, even when the evening is overfull
CHAIN_MIN_PEOPLE = 3  # comments from other accounts before reply / reply2 / reply3 go out
CHAIN_GIVE_UP = timedelta(hours=24)
CHAIN_FAST = timedelta(hours=2)  # checked every 10 minutes at first, then every 30
OWN_USERNAMES = {"panomarieva"}  # Anya's own replies from the app never count as people
CHAIN_CHECK_AFTER = timedelta(minutes=20)
# Anya, 4.12.2026: replies that continue the story go out right away (without them the thread
# reads as unfinished); the closing replies (link, Спейс) still wait for 3 people.
# `story_replies` (0-2) says how many first replies are the story. Not given: a thread that
# promises a continuation («рассказываю в ветке 👇», 3.12.2026) counts its first reply as story.
CHAIN_PROMISED_AFTER = timedelta(minutes=1)
_PROMISE = re.compile(r"в\s+ветк|в\s+комментар|в\s+коммент|👇|in the (thread|replies|comments)|below", re.I)
PARTS = (("reply", "reply_id"), ("reply2", "reply2_id"), ("reply3", "reply3_id"))


def promises_chain(text: Any) -> bool:
    return bool(_PROMISE.search(str(text or "")))


def story_count(it: dict) -> int:
    raw = it.get("story_replies")
    if raw is None or raw == "":
        return 1 if promises_chain(it.get("text")) else 0
    try:
        return max(0, min(2, int(raw)))
    except (TypeError, ValueError):
        return 0


def _parts(it: dict) -> list[tuple[str, str]]:
    out = []
    for key, id_key in PARTS:
        if not str(it.get(key) or "").strip():
            break
        out.append((key, id_key))
    return out


CHAIN_BACKFILL_GAP = timedelta(minutes=6)
MAX_ATTEMPTS = 3
KEEP_DAYS = 4
MAX_TEXT = 500

_lock = threading.Lock()

Poster = Callable[[str, dict], Any]
Getter = Callable[[str, dict], Any]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(ts: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _http(method: str, url: str, params: dict) -> Any:
    try:
        with httpx.Client(timeout=30.0) as client:
            r = client.request(method, url, params=params)
    except httpx.HTTPError as e:
        raise RuntimeError(f"network error: {type(e).__name__}") from None
    if r.status_code >= 400:
        try:
            msg = (r.json().get("error") or {}).get("message") or r.text
        except Exception:
            msg = r.text
        raise RuntimeError(f"HTTP {r.status_code}: {str(msg)[:200]}")
    return r.json()


def http_post(url: str, params: dict) -> Any:
    return _http("POST", url, params)


def http_get(url: str, params: dict) -> Any:
    return _http("GET", url, params)


# ------------------------------------------------------------------ schedule
def schedule(day: date, items: list[dict], now: datetime | None = None,
             rng: random.Random | None = None, account: str = DEFAULT_ACCOUNT) -> list[dict]:
    """Give each picked thread a pool and a time. Items may carry pool
    (morning/day/evening); the rest fill pools in order, POOL_SIZE each.
    Times are in the account's own zone (Moscow for ru, US Eastern for en)."""
    now = now or _now()
    account = norm_account(account)
    zone, pools = ACCOUNTS[account]["tz"], ACCOUNTS[account]["pools"]
    rng = rng or random.Random()
    if account == "ru" and day >= WINDOWS_FROM:
        return _schedule_windows(day, items, now, rng, account)
    by_pool: dict[str, list[dict]] = {p: [] for p in POOL_ORDER}
    loose: list[dict] = []
    for it in items:
        pool = str(it.get("pool") or "").strip().lower()
        (by_pool[pool] if pool in by_pool else loose).append(it)
    for it in loose:
        target = next((p for p in POOL_ORDER if len(by_pool[p]) < POOL_SIZE), POOL_ORDER[-1])
        by_pool[target].append(it)

    out: list[dict] = []
    for pool in POOL_ORDER:
        h, m = pools[pool]
        start = datetime(day.year, day.month, day.day, h, m, tzinfo=zone)
        if start < now:
            # picks came in late: start this pool right away
            start = now + timedelta(minutes=2)
        todo = [it for it in by_pool[pool] if str(it.get("text") or "").strip()]
        deadline = datetime(day.year, day.month, day.day, 23, 59, tzinfo=zone) if pool == POOL_ORDER[-1] else None
        for it, at in zip(todo, _pool_times(start, len(todo), deadline, rng)):
            text = str(it.get("text") or "").strip()
            out.append({
                "account": account,
                "day": day.isoformat(),
                "tid": str(it.get("tid") or it.get("id") or ""),
                "pool": pool,
                "at": _iso(at),
                "text": text[:MAX_TEXT],
                "reply": str(it.get("reply") or "").strip()[:MAX_TEXT],
                "reply2": str(it.get("reply2") or "").strip()[:MAX_TEXT],
                "reply3": str(it.get("reply3") or "").strip()[:MAX_TEXT],  # 30.11.2026: a 3rd reply
                "story_replies": story_count({**it, "text": text}),
                "status": "queued",
                "attempts": 0,
            })
    return out


def _schedule_windows(day: date, items: list[dict], now: datetime, rng: random.Random,
                      account: str) -> list[dict]:
    """ru from 2.12.2026: four Moscow windows, see RU_WINDOWS."""
    zone = ACCOUNTS[account]["tz"]
    by_pool: dict[str, list[dict]] = {p: [] for p in RU_WINDOW_ORDER}
    loose: list[dict] = []
    for it in items:
        pool = str(it.get("pool") or "").strip().lower()
        (by_pool[pool] if pool in by_pool else loose).append(it)
    for it in loose:
        target = next((p for p in RU_WINDOW_ORDER if len(by_pool[p]) < WINDOW_POOL_SIZE), RU_WINDOW_ORDER[-1])
        by_pool[target].append(it)
    midnight = datetime(day.year, day.month, day.day, tzinfo=zone)
    out: list[dict] = []
    for pool in RU_WINDOW_ORDER:
        lo, hi = RU_WINDOWS[pool]
        start, end = midnight + timedelta(minutes=lo), midnight + timedelta(minutes=hi)
        if start < now:
            start = now + timedelta(minutes=2)  # picks came in late: start this pool right away
        todo = [it for it in by_pool[pool] if str(it.get("text") or "").strip()]
        for it, at in zip(todo, _window_times(start, end, len(todo), rng)):
            text = str(it.get("text") or "").strip()
            out.append({
                "account": account,
                "day": day.isoformat(),
                "tid": str(it.get("tid") or it.get("id") or ""),
                "pool": pool,
                "at": _iso(at),
                "text": text[:MAX_TEXT],
                "reply": str(it.get("reply") or "").strip()[:MAX_TEXT],
                "reply2": str(it.get("reply2") or "").strip()[:MAX_TEXT],
                "reply3": str(it.get("reply3") or "").strip()[:MAX_TEXT],
                "story_replies": story_count({**it, "text": text}),
                "status": "queued",
                "attempts": 0,
            })
    return out


def _window_times(start: datetime, end: datetime, n: int, rng: random.Random) -> list[datetime]:
    """n times from start, the last one by end: an even step (about 13 minutes for 10 threads in
    2 hours) shortened by up to WINDOW_JITTER at random. If the window is already over (late
    picks), 10-12 minutes apart; never closer than MIN_TIGHT."""
    if n <= 0:
        return []
    if end - start < timedelta(minutes=MIN_TIGHT * max(1, n - 1)):
        out, at = [], start
        for _ in range(n):
            out.append(at)
            at += timedelta(minutes=rng.randint(LATE_STEP_MIN, LATE_STEP_MAX))
        return out
    step = (end - start) / max(1, n - 1)
    out, at = [], start
    for _ in range(n):
        out.append(at)
        at += step * (1 - WINDOW_JITTER * rng.random())
    return [x.replace(microsecond=0) for x in out]


def _pool_times(start: datetime, n: int, deadline: datetime | None,
                rng: random.Random) -> list[datetime]:
    """Times for n threads from start, the usual 15-25 minutes apart. The evening pool
    must end by 23:59 Moscow (Anya, 21.11.2026: «все сегодня выкладывай», threads of the
    day go out that day): if it doesn't fit, 10-12 minutes apart, and if even that
    doesn't fit, evenly spread up to the deadline (never closer than MIN_TIGHT)."""
    def walk(lo: int, hi: int) -> list[datetime]:
        out, at = [], start
        for _ in range(n):
            out.append(at)
            at += timedelta(minutes=rng.randint(lo, hi))
        return out

    times = walk(SPACING_MIN, SPACING_MAX)
    if deadline is None or n < 2 or times[-1] <= deadline:
        return times
    times = walk(TIGHT_MIN, TIGHT_MAX)
    if times[-1] <= deadline or deadline <= start:
        return times  # sent after the deadline: no burst, just the tight beat
    step =max((deadline - start) / (n - 1), timedelta(minutes=MIN_TIGHT))
    return [start + step * i for i in range(n)]


def load(kv_get) -> list[dict]:
    data = kv_get(QUEUE_KEY) or {}
    items = data.get("items") if isinstance(data, dict) else None
    return [x for x in (items or []) if isinstance(x, dict)]


def _prune(items: list[dict], now: datetime) -> list[dict]:
    cutoff = (now - timedelta(days=KEEP_DAYS)).date().isoformat()
    return [x for x in items if str(x.get("day") or "") >= cutoff]


def put_day(kv_get, kv_set, day: date, picked: list[dict], now: datetime | None = None,
            account: str = DEFAULT_ACCOUNT) -> list[dict]:
    """Replace the not-yet-posted threads of `day` (of this account) with a fresh schedule.
    Threads already posted (same tid) stay as they are and are not posted twice."""
    now = now or _now()
    account = norm_account(account)
    with _lock:
        items = load(kv_get)
        d = day.isoformat()

        def mine(x: dict) -> bool:
            return x.get("day") == d and account_of(x) == account

        # resending the day re-queues what failed or was cancelled; posted stays posted
        done = {x.get("tid") for x in items if mine(x) and x.get("status") == "posted"}
        keep = [x for x in items if not mine(x) or x.get("status") == "posted"]
        # threads already out don't get a slot: scheduling them and dropping them after
        # left 50-100 minute holes and pushed the evening into the night (21.11.2026)
        planned = schedule(
            day, [p for p in picked if str(p.get("tid") or p.get("id") or "") not in done], now,
            account=account,
        )
        # a thread that went out without a chain gets one if the resend carries it
        # (Anya, 18.11.2026: under every thread - thread + reply + reply2);
        # spread them out so links don't land all in one burst
        by_tid = {
            str(p.get("tid") or p.get("id") or ""): {
                "reply": str(p.get("reply") or "").strip()[:MAX_TEXT],
                "reply2": str(p.get("reply2") or "").strip()[:MAX_TEXT],
                "reply3": str(p.get("reply3") or "").strip()[:MAX_TEXT],
                "story_replies": p.get("story_replies"),
            }
            for p in picked
        }
        slot = now
        for x in keep:
            if not mine(x) or x.get("reply") or x.get("chain"):
                continue
            new = by_tid.get(x.get("tid"))
            if new and new.get("reply"):
                x["reply"], x["reply2"], x["reply3"] = new["reply"], new.get("reply2", ""), new.get("reply3", "")
                x["story_replies"] = story_count({**new, "text": x.get("text")})
                x["chain_not_before"] = _iso(slot)
                slot += CHAIN_BACKFILL_GAP
        fresh = [x for x in planned if x["tid"] not in done]
        items = _prune(keep + fresh, now)
        if not kv_set(QUEUE_KEY, {"items": items}):
            raise RuntimeError("queue not saved (app_kv)")
        return [x for x in items if mine(x)]


def cancel_day(kv_get, kv_set, day: date, account: str = DEFAULT_ACCOUNT) -> int:
    account = norm_account(account)
    with _lock:
        items = load(kv_get)
        d = day.isoformat()
        n = 0
        for x in items:
            if x.get("day") == d and account_of(x) == account and x.get("status") == "queued":
                x["status"] = "cancelled"
                n += 1
        kv_set(QUEUE_KEY, {"items": items})
        return n


# ------------------------------------------------------------------ Threads API
def _publish_text(token: str, text: str, reply_to: str = "", post: Poster = http_post,
                  get: Getter = http_get, sleep: Callable[[float], None] | None = None) -> str:
    params = {"media_type": "TEXT", "text": text, "access_token": token}
    if reply_to:
        params["reply_to_id"] = reply_to
    try:
        container = post(f"{THREADS_BASE}/me/threads", params) or {}
    except RuntimeError as e:
        raise RuntimeError(f"create: {e}") from None
    cid = str(container.get("id") or "")
    if not cid:
        raise RuntimeError("no container id")
    # Publishing a container that is not ready yet fails with
    # "The requested resource does not exist" — wait until it is FINISHED.
    sleep = sleep or time.sleep
    for _ in range(10):
        sleep(3)
        try:
            st = get(f"{THREADS_BASE}/{cid}", {"fields": "status,error_message", "access_token": token}) or {}
        except Exception:
            continue
        status = str(st.get("status") or "")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {status}: {str(st.get('error_message') or '')[:120]}")
    try:
        res = post(f"{THREADS_BASE}/me/threads_publish", {"creation_id": cid, "access_token": token}) or {}
    except RuntimeError as e:
        raise RuntimeError(f"publish: {e}") from None
    pid = str(res.get("id") or "")
    if not pid:
        raise RuntimeError("no post id")
    return pid


def permalink(token: str, post_id: str, get: Getter = http_get) -> str:
    try:
        return str((get(f"{THREADS_BASE}/{post_id}", {"fields": "permalink", "access_token": token}) or {}).get("permalink") or "")
    except Exception:
        return ""


def _reply_count(token: str, post_id: str, get: Getter = http_get) -> int:
    data = get(f"{THREADS_BASE}/{post_id}/insights", {"metric": "replies", "access_token": token}) or {}
    for row in data.get("data") or []:
        vals = row.get("values") or []
        if vals:
            try:
                return int(vals[-1].get("value") or 0)
            except (TypeError, ValueError):
                return 0
        tv = row.get("total_value") or {}
        if "value" in tv:
            return int(tv.get("value") or 0)
    return 0


def _people_count(token: str, post_id: str, get: Getter = http_get) -> int:
    """Comments anywhere in the thread's conversation from other accounts (not ours)."""
    data = get(f"{THREADS_BASE}/{post_id}/conversation",
               {"fields": "id,username,is_reply_owned_by_me", "limit": 100, "access_token": token}) or {}
    return sum(
        1 for r in data.get("data") or []
        if isinstance(r, dict) and not r.get("is_reply_owned_by_me")
        and str(r.get("username") or "").strip().lstrip("@").lower() not in OWN_USERNAMES
    )


def run_once(kv_get, kv_set, token: str, now: datetime | None = None,
             post: Poster = http_post, get: Getter = http_get,
             sleep: Callable[[float], None] | None = None,
             account: str = DEFAULT_ACCOUNT) -> list[str]:
    """One tick for one account: post at most one due thread, then any chains that are due.
    Returns short human notes for the owner (no secrets)."""
    now = now or _now()
    account = norm_account(account)
    notes: list[str] = []
    if not token:
        return notes
    tag = "" if account == DEFAULT_ACCOUNT else f" ({account})"
    with _lock:
        items = load(kv_get)
        changed = False

        due = [x for x in items if account_of(x) == account and x.get("status") == "queued"
               and (_parse(x.get("at")) or now) <= now]
        due.sort(key=lambda x: str(x.get("at")))
        if due:
            it = due[0]
            it["attempts"] = int(it.get("attempts") or 0) + 1
            try:
                it["post_id"] = _publish_text(token, it["text"], post=post, get=get, sleep=sleep)
                it["status"] = "posted"
                it["posted_at"] = _iso(now)
                it.pop("error", None)
                log.info("threads published account=%s tid=%s day=%s pool=%s",
                         account, it.get("tid"), it.get("day"), it.get("pool"))
            except Exception as e:
                it["error"] = str(e)[:200]
                if it["attempts"] >= MAX_ATTEMPTS:
                    it["status"] = "error"
                    notes.append(f"⚠️ Тред{tag} {it.get('tid')} не вышел: {it['error']}")
                else:
                    it["at"] = _iso(now + timedelta(minutes=5))
                log.warning("threads publish failed tid=%s: %s", it.get("tid"), it["error"])
            changed = True

        for it in items:
            if account_of(it) != account:
                continue
            if it.get("status") != "posted" or not it.get("reply") or it.get("chain"):
                continue
            posted = _parse(it.get("posted_at"))
            parts = _parts(it)
            done = 0
            while done < len(parts) and it.get(parts[done][1]):
                done += 1
            story = min(story_count(it), len(parts))
            in_story = done < story
            if not posted or now - posted < (CHAIN_PROMISED_AFTER if in_story else CHAIN_CHECK_AFTER):
                continue
            not_before = _parse(it.get("chain_not_before"))
            if not_before and now < not_before:
                continue
            if in_story:
                replies = -1  # the story part: no waiting for people
                changed = True
            else:
                if now - posted >= CHAIN_GIVE_UP:
                    it["chain"] = "skipped"  # nobody joined in a day: no replies under an empty thread
                    changed = True
                    log.info("threads chain skipped tid=%s: under %s people in a day", it.get("tid"),
                             CHAIN_MIN_PEOPLE)
                    continue
                last_check = _parse(it.get("chain_checked_at"))
                every = timedelta(minutes=10 if now - posted < CHAIN_FAST else 30)
                if last_check and now - last_check < every:
                    continue
                try:
                    replies = _people_count(token, it["post_id"], get=get)
                except Exception as e:
                    log.warning("threads people count failed tid=%s: %s", it.get("tid"), type(e).__name__)
                    replies = 0
                it["chain_checked_at"] = _iso(now)
                changed = True
                if replies < CHAIN_MIN_PEOPLE:
                    continue
            try:
                # each reply goes under the previous one (reply3 since 30.11.2026)
                for i in range(done, story if in_story else len(parts)):
                    key, id_key = parts[i]
                    parent = it[parts[i - 1][1]] if i else it["post_id"]
                    it[id_key] = _publish_text(token, it[key], reply_to=parent, post=post, get=get, sleep=sleep)
                if in_story and story < len(parts):
                    it["story_at"] = _iso(now)
                    log.info("threads story posted tid=%s parts=%s", it.get("tid"), story)
                else:
                    it["chain"] = "posted"
                    it["chain_at"] = _iso(now)
                    log.info("threads chain posted tid=%s replies=%s", it.get("tid"), replies)
            except Exception as e:
                it["chain_attempts"] = int(it.get("chain_attempts") or 0) + 1
                it["chain_error"] = str(e)[:200]
                if it["chain_attempts"] >= MAX_ATTEMPTS:
                    it["chain"] = "error"
                    notes.append(f"⚠️ Ответ под тредом{tag} {it.get('tid')} не вышел: {it['chain_error']}")
            break  # at most one chain per tick

        if changed:
            kv_set(QUEUE_KEY, {"items": items})
    return notes


def summary(items: list[dict]) -> list[dict]:
    """What the owner may see: no tokens, short texts."""
    keys = ("day", "tid", "pool", "at", "status", "posted_at", "post_id", "chain", "chain_at",
            "reply_id", "reply2_id", "reply3_id", "story_replies", "chain_not_before", "error", "chain_error")
    return [{k: x.get(k) for k in keys if x.get(k) is not None}
            | {"account": account_of(x), "text": str(x.get("text") or "")[:80]}
            for x in items]
