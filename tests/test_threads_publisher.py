"""Auto-publishing of the threads Anya picked: pools, timing, reply chain."""

import unittest
from datetime import date, datetime, timedelta, timezone

import threads_publisher as tp

tp.time.sleep = lambda s: None  # no real waiting in tests


class Store(dict):
    def get_(self, k):
        return self.get(k)

    def set_(self, k, v):
        self[k] = v
        return True


class FakeThreads:
    def __init__(self, replies=0):
        self.posts = []
        self.replies = replies
        self.n = 0

    def post(self, url, params):
        assert params.get("access_token") == "TOK"
        if url.endswith("/me/threads"):
            self.n += 1
            self.posts.append(dict(params))
            return {"id": f"c{self.n}"}
        if url.endswith("/me/threads_publish"):
            return {"id": "p" + params["creation_id"][1:]}
        raise AssertionError(url)

    def get(self, url, params):
        if "status" in str(params.get("fields")):
            return {"status": "FINISHED"}
        if url.endswith("/conversation"):  # our own replies plus self.replies people
            own = [{"id": "o1", "is_reply_owned_by_me": True}, {"id": "o2", "username": "panomarieva"}]
            return {"data": own + [{"id": f"u{i}", "username": f"user{i}"} for i in range(self.replies)]}
        return {"data": [{"name": "replies", "values": [{"value": self.replies}]}]}


def items(n, **extra):
    return [{"tid": f"t{i:02d}", "text": f"тред {i}", **extra} for i in range(1, n + 1)]


DAY = date(2026, 11, 18)
EARLY = datetime(2026, 11, 18, 3, 0, tzinfo=timezone.utc)  # 6:00 MSK


class ScheduleTests(unittest.TestCase):
    def test_fifteen_picks_fill_three_pools_msk(self):
        out = tp.schedule(DAY, items(15), now=EARLY)
        pools = [x["pool"] for x in out]
        self.assertEqual(pools.count("morning"), 5)
        self.assertEqual(pools.count("day"), 5)
        self.assertEqual(pools.count("evening"), 5)
        first = {p: min(x["at"] for x in out if x["pool"] == p) for p in tp.POOL_ORDER}
        self.assertEqual(first["morning"], "2026-11-18T06:00:00+00:00")  # 9:00 MSK
        self.assertEqual(first["day"], "2026-11-18T10:00:00+00:00")      # 13:00 MSK
        self.assertEqual(first["evening"], "2026-11-18T16:00:00+00:00")  # 19:00 MSK
        morning = sorted(datetime.fromisoformat(x["at"]) for x in out if x["pool"] == "morning")
        gaps = {(b - a).total_seconds() / 60 for a, b in zip(morning, morning[1:])}
        self.assertTrue(all(15 <= g <= 25 for g in gaps), gaps)  # random step, not an even beat
        self.assertLessEqual(morning[-1], datetime(2026, 11, 18, 8, 0, tzinfo=timezone.utc))  # done by 11:00 MSK

    def test_explicit_pool_is_kept(self):
        out = tp.schedule(DAY, [{"tid": "a", "text": "x", "pool": "evening"}] + items(2), now=EARLY)
        self.assertEqual({x["tid"]: x["pool"] for x in out}, {"a": "evening", "t01": "morning", "t02": "morning"})

    def test_late_picks_start_now(self):
        late = datetime(2026, 11, 18, 7, 0, tzinfo=timezone.utc)  # 10:00 MSK, morning already started
        out = tp.schedule(DAY, items(2), now=late)
        self.assertEqual(out[0]["at"], "2026-11-18T07:02:00+00:00")


class EveningSameDayTests(unittest.TestCase):
    """21.11.2026: the evening pool ran till 07:09 Moscow next day."""

    MID = datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc)  # 23:59 MSK

    def _times(self, out):
        return sorted(datetime.fromisoformat(x["at"]) for x in out)

    def test_posted_threads_leave_no_holes(self):
        s = Store()
        posted = items(18)
        for x in posted:
            x["pool"] = "morning"
        tp.put_day(s.get_, s.set_, DAY, posted, now=EARLY)
        q = tp.load(s.get_)
        for x in q:
            x["status"] = "posted"
        s.set_(tp.QUEUE_KEY, {"items": q})
        new = [{"tid": f"n{i:02d}", "text": f"новый {i}", "pool": "evening"} for i in range(1, 21)]
        afternoon = datetime(2026, 11, 18, 12, 3, tzinfo=timezone.utc)
        resend = [dict(x, pool="evening") for x in posted] + new  # the day's whole list again
        tp.put_day(s.get_, s.set_, DAY, resend, now=afternoon)
        ev = self._times([x for x in tp.load(s.get_) if x["status"] == "queued"])
        self.assertEqual(len(ev), 20)
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(ev, ev[1:])]
        self.assertLessEqual(max(gaps), 25, gaps)
        self.assertLessEqual(ev[-1], self.MID)

    def test_overfull_evening_tightens_to_ten_twelve(self):
        out = tp.schedule(DAY, items(25, pool="evening"), now=EARLY)
        ev = self._times(out)
        gaps = {(b - a).total_seconds() / 60 for a, b in zip(ev, ev[1:])}
        self.assertTrue(all(10 <= g <= 12 for g in gaps), gaps)
        self.assertLessEqual(ev[-1], self.MID)

    def test_very_overfull_evening_spreads_to_deadline(self):
        ev = self._times(tp.schedule(DAY, items(40, pool="evening"), now=EARLY))
        self.assertLessEqual(ev[-1], self.MID)
        gaps = {round((b - a).total_seconds() / 60, 1) for a, b in zip(ev, ev[1:])}
        self.assertTrue(all(g >= tp.MIN_TIGHT for g in gaps), gaps)

    def test_normal_evening_keeps_usual_beat(self):
        ev = self._times(tp.schedule(DAY, items(5, pool="evening"), now=EARLY))
        gaps = {(b - a).total_seconds() / 60 for a, b in zip(ev, ev[1:])}
        self.assertTrue(all(15 <= g <= 25 for g in gaps), gaps)


class RunTests(unittest.TestCase):
    def test_publishes_one_due_thread_per_tick(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(3), now=EARLY)
        fake = FakeThreads()
        at = datetime(2026, 11, 18, 7, 30, tzinfo=timezone.utc)  # 3 morning threads due
        tp.run_once(s.get_, s.set_, "TOK", now=at, post=fake.post, get=fake.get)
        q = tp.load(s.get_)
        self.assertEqual([x["status"] for x in q], ["posted", "queued", "queued"])
        self.assertEqual(fake.posts[0]["text"], "тред 1")
        self.assertNotIn("reply_to_id", fake.posts[0])

    def test_nothing_before_time(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(1), now=EARLY)
        fake = FakeThreads()
        tp.run_once(s.get_, s.set_, "TOK", now=EARLY, post=fake.post, get=fake.get)
        self.assertEqual(fake.posts, [])

    def test_chain_after_enough_comments(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(1, reply="а у меня…", reply2="вот ссылка"), now=EARLY)
        fake = FakeThreads(replies=2)
        t0 = datetime(2026, 11, 18, 6, 0, tzinfo=timezone.utc)
        tp.run_once(s.get_, s.set_, "TOK", now=t0, post=fake.post, get=fake.get)
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(minutes=30), post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 1)  # 2 people (our own replies don't count): wait
        fake.replies = 3
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(minutes=45), post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 3)
        thread_id = tp.load(s.get_)[0]["post_id"]
        self.assertEqual(fake.posts[1]["reply_to_id"], thread_id)
        self.assertEqual(fake.posts[2]["reply_to_id"], tp.load(s.get_)[0]["reply_id"])
        self.assertEqual(fake.posts[2]["text"], "вот ссылка")

    def test_no_people_no_chain(self):
        """Anya, 2.12.2026: under 3 comments from people - no replies at all, it looks like spam."""
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(1, reply="r", reply2="r2", reply3="r3"), now=EARLY)
        fake = FakeThreads(replies=2)
        t0 = datetime(2026, 11, 18, 6, 0, tzinfo=timezone.utc)
        tp.run_once(s.get_, s.set_, "TOK", now=t0, post=fake.post, get=fake.get)
        for h in (2, 5, 12, 23):
            tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(hours=h, minutes=1), post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 1)  # the thread only
        fake.replies = 5  # too late: a day has passed
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(hours=24, minutes=1), post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 1)
        self.assertEqual(tp.load(s.get_)[0]["chain"], "skipped")

    def _story(self, picked, people):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, picked, now=EARLY)
        fake = FakeThreads(replies=people)
        t0 = datetime(2026, 11, 18, 6, 0, tzinfo=timezone.utc)
        tp.run_once(s.get_, s.set_, "TOK", now=t0, post=fake.post, get=fake.get)
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(minutes=2), post=fake.post, get=fake.get)
        return s, fake, t0

    def test_story_right_away_closing_waits_for_people(self):
        """Anya, 4.12.2026: the story replies go at once, the link/Спейс replies only after 3 people."""
        picked = [{"tid": "t01", "text": "тред", "reply": "r", "reply2": "r2", "reply3": "r3", "story_replies": 2}]
        s, fake, t0 = self._story(picked, people=0)
        self.assertEqual([p["text"] for p in fake.posts], ["тред", "r", "r2"])
        self.assertEqual(fake.posts[2]["reply_to_id"], tp.load(s.get_)[0]["reply_id"])  # r2 under r
        self.assertIsNone(tp.load(s.get_)[0].get("chain"))
        fake.replies = 3
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(minutes=30), post=fake.post, get=fake.get)
        self.assertEqual([p["text"] for p in fake.posts][-1], "r3")
        self.assertEqual(fake.posts[-1]["reply_to_id"], tp.load(s.get_)[0]["reply2_id"])
        self.assertEqual(tp.load(s.get_)[0]["chain"], "posted")

    def test_story_then_nobody_closing_skipped(self):
        picked = [{"tid": "t01", "text": "тред", "reply": "r", "reply2": "r2", "story_replies": 1}]
        s, fake, t0 = self._story(picked, people=0)
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(hours=24, minutes=1), post=fake.post, get=fake.get)
        self.assertEqual([p["text"] for p in fake.posts], ["тред", "r"])
        self.assertEqual(tp.load(s.get_)[0]["chain"], "skipped")

    def test_no_story_field_promise_means_first_reply(self):
        """«рассказываю в ветке 👇» without story_replies: the first reply only, the link waits."""
        picked = [{"tid": "t01", "text": "рассказываю в ветке 👇", "reply": "r", "reply2": "r2", "reply3": "r3"}]
        s, fake, t0 = self._story(picked, people=0)
        self.assertEqual([p["text"] for p in fake.posts], ["рассказываю в ветке 👇", "r"])

    def test_story_zero_waits(self):
        picked = [{"tid": "t01", "text": "рассказываю в ветке 👇", "reply": "r", "story_replies": 0}]
        s, fake, t0 = self._story(picked, people=0)
        self.assertEqual(len(fake.posts), 1)

    def test_promise_words(self):
        self.assertTrue(tp.promises_chain("рассказываю в ветке 👇"))
        self.assertTrue(tp.promises_chain("подробности в комментариях"))
        self.assertFalse(tp.promises_chain("год слишком длинный, чтобы торопиться"))

    def test_resend_does_not_post_twice(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(2), now=EARLY)
        fake = FakeThreads()
        tp.run_once(s.get_, s.set_, "TOK", now=datetime(2026, 11, 18, 6, 1, tzinfo=timezone.utc),
                    post=fake.post, get=fake.get)
        tp.put_day(s.get_, s.set_, DAY, items(2), now=EARLY)
        q = tp.load(s.get_)
        self.assertEqual(sorted(x["tid"] for x in q), ["t01", "t02"])
        self.assertEqual([x["status"] for x in q if x["tid"] == "t01"], ["posted"])

    def test_resend_adds_chain_to_posted_thread(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(2), now=EARLY)  # no chains
        fake = FakeThreads(replies=3)
        t = datetime(2026, 11, 18, 7, 0, tzinfo=timezone.utc)
        tp.run_once(s.get_, s.set_, "TOK", now=t, post=fake.post, get=fake.get)
        tp.run_once(s.get_, s.set_, "TOK", now=t + timedelta(minutes=1), post=fake.post, get=fake.get)
        later = t + timedelta(hours=5)
        tp.put_day(s.get_, s.set_, DAY, items(2, reply="r", reply2="r2"), now=later)
        self.assertEqual(len(tp.load(s.get_)), 2)  # nothing posted twice
        tp.run_once(s.get_, s.set_, "TOK", now=later, post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 4)  # one chain now
        tp.run_once(s.get_, s.set_, "TOK", now=later + timedelta(minutes=1), post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 4)  # second waits its slot
        tp.run_once(s.get_, s.set_, "TOK", now=later + timedelta(minutes=7), post=fake.post, get=fake.get)
        self.assertEqual(len(fake.posts), 6)
        self.assertEqual({x.get("chain") for x in tp.load(s.get_)}, {"posted"})

    def test_failure_retries_then_reports(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(1), now=EARLY)

        def boom(url, params):
            raise RuntimeError("HTTP 400: nope")

        t = datetime(2026, 11, 18, 6, 0, tzinfo=timezone.utc)
        notes = []
        for i in range(3):
            notes += tp.run_once(s.get_, s.set_, "TOK", now=t + timedelta(minutes=6 * i), post=boom)
        self.assertEqual(tp.load(s.get_)[0]["status"], "error")
        self.assertEqual(len(notes), 1)

    def test_summary_has_no_token(self):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(1), now=EARLY)
        self.assertNotIn("TOK", repr(tp.summary(tp.load(s.get_))))


if __name__ == "__main__":
    unittest.main()


class ThirdReply(unittest.TestCase):
    """Anya, 30.11.2026: from 1.12 a 3rd reply under some threads, as an answer to reply2."""

    def _run(self, **replies):
        s = Store()
        tp.put_day(s.get_, s.set_, DAY, items(1, **replies), now=EARLY)
        fake = FakeThreads(replies=16)
        t0 = datetime(2026, 11, 18, 6, 0, tzinfo=timezone.utc)
        tp.run_once(s.get_, s.set_, "TOK", now=t0, post=fake.post, get=fake.get)
        tp.run_once(s.get_, s.set_, "TOK", now=t0 + timedelta(minutes=45), post=fake.post, get=fake.get)
        return s, fake

    def test_reply3_goes_under_reply2(self):
        s, fake = self._run(reply="r1", reply2="r2", reply3="ссылка")
        self.assertEqual(len(fake.posts), 4)
        it = tp.load(s.get_)[0]
        self.assertEqual(fake.posts[3]["reply_to_id"], it["reply2_id"])
        self.assertEqual(fake.posts[3]["text"], "ссылка")
        self.assertIn("reply3_id", tp.summary([it])[0])

    def test_empty_reply3_as_before(self):
        s, fake = self._run(reply="r1", reply2="r2", reply3="")
        self.assertEqual(len(fake.posts), 3)

    def test_no_reply2_no_reply3(self):
        s, fake = self._run(reply="r1", reply3="ссылка")
        self.assertEqual(len(fake.posts), 2)
