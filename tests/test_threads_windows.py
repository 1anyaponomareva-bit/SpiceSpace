"""Anya, 1.12.2026: from 2.12 ru threads go out in four Moscow windows, 10 each:
morning 7-9, day 12-14, evening 19-21:30, night 23-01 (night still belongs to the set's day)."""

import random
import unittest
from datetime import date, datetime, timedelta, timezone

import threads_publisher as tp

MSK = timezone(timedelta(hours=3))
DAY = date(2026, 12, 2)
SENT = datetime(2026, 12, 2, 6, 30, tzinfo=MSK)  # the set arrives at 6:30 Moscow


def items(n, pool=None):
    return [{"tid": f"t{i:02d}", "text": f"тред {i}", **({"pool": pool} if pool else {})} for i in range(1, n + 1)]


def times(out, pool):
    return sorted(datetime.fromisoformat(x["at"]).astimezone(MSK) for x in out if x["pool"] == pool)


class WindowTests(unittest.TestCase):
    def test_forty_fill_four_windows(self):
        for seed in range(20):
            out = tp.schedule(DAY, items(40), now=SENT, rng=random.Random(seed))
            for pool, (lo, hi) in tp.RU_WINDOWS.items():
                t = times(out, pool)
                self.assertEqual(len(t), 10, pool)
                start = datetime(2026, 12, 2, tzinfo=MSK) + timedelta(minutes=lo)
                end = datetime(2026, 12, 2, tzinfo=MSK) + timedelta(minutes=hi)
                self.assertEqual(t[0], start, pool)  # morning starts at 7:00, not lost
                self.assertLessEqual(t[-1], end, pool)
                gaps = [(b - a).total_seconds() / 60 for a, b in zip(t, t[1:])]
                self.assertTrue(all(g >= 9 for g in gaps), (pool, gaps))
            self.assertEqual({x["day"] for x in out}, {"2026-12-02"})

    def test_night_crosses_midnight_same_day(self):
        out = tp.schedule(DAY, items(10, "night"), now=SENT, rng=random.Random(1))
        t = times(out, "night")
        self.assertEqual(t[0], datetime(2026, 12, 2, 23, 0, tzinfo=MSK))
        self.assertLessEqual(t[-1], datetime(2026, 12, 3, 1, 0, tzinfo=MSK))
        self.assertGreater(t[-1], datetime(2026, 12, 3, 0, 0, tzinfo=MSK))
        self.assertEqual({x["day"] for x in out}, {"2026-12-02"})

    def test_morning_kept_when_set_comes_early(self):
        early = datetime(2026, 12, 1, 22, 0, tzinfo=MSK)  # even the evening before
        out = tp.schedule(DAY, items(10, "morning"), now=early, rng=random.Random(2))
        self.assertEqual(times(out, "morning")[0], datetime(2026, 12, 2, 7, 0, tzinfo=MSK))

    def test_late_set_starts_now_and_fits(self):
        late = datetime(2026, 12, 2, 7, 40, tzinfo=MSK)
        t = times(tp.schedule(DAY, items(10, "morning"), now=late, rng=random.Random(3)), "morning")
        self.assertEqual(t[0], late + timedelta(minutes=2))
        self.assertLessEqual(t[-1], datetime(2026, 12, 2, 9, 0, tzinfo=MSK))

    def test_window_over_no_burst(self):
        late = datetime(2026, 12, 2, 9, 30, tzinfo=MSK)
        t = times(tp.schedule(DAY, items(5, "morning"), now=late, rng=random.Random(4)), "morning")
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(t, t[1:])]
        self.assertTrue(all(10 <= g <= 12 for g in gaps), gaps)

    def test_before_dec_2_old_pools_and_en_untouched(self):
        old = tp.schedule(date(2026, 12, 1), items(3), now=datetime(2026, 12, 1, 3, 0, tzinfo=MSK))
        self.assertEqual(times(old, "morning")[0], datetime(2026, 12, 1, 9, 0, tzinfo=MSK))
        en = tp.schedule(DAY, items(3), now=datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc), account="en")
        self.assertNotIn("night", {x["pool"] for x in en})


if __name__ == "__main__":
    unittest.main()
