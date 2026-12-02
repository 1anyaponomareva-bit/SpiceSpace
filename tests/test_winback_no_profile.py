"""Anya, 2.12.2026: after «reset full» the profile is gone but the onboarding flow stayed -
she stopped on 30.11 and got no win-back for days. A stalled flow without a profile counts."""

import unittest
from datetime import datetime, timezone
from unittest import mock

import main
import winback

FLOWS = {
    7: {"onboarding": {"step": 3, "name": "Anna", "language_code": "ru",
                       "timezone": "Asia/Ho_Chi_Minh", "last_activity_at": "2026-11-30T12:16:23"}},
    8: {"onboarding": {"step": 3, "name": "X", "language_code": "ru", "age_blocked": True,
                       "timezone": "Asia/Ho_Chi_Minh", "last_activity_at": "2026-11-30T12:16:23"}},
    9: {"onboarding": {"step": 3, "name": "Y", "language_code": "ru",
                       "last_activity_at": "2026-11-30T12:16:23"}},  # has a profile: counted there
}
PROFILES = {"9": {"created_at": "2026-12-02T10:00:00+00:00", "language_code": "ru"}}


def plan(now):
    with mock.patch.object(main.db_store, "kv_get", return_value={}), \
         mock.patch.object(main.db_store, "load_all_profiles", return_value=PROFILES), \
         mock.patch.object(main.db_store, "load_flow_blobs_since", return_value=FLOWS):
        return main._winback_plan(now)


class NoProfileWinback(unittest.TestCase):
    def test_stalled_flow_gets_the_day_one_message(self):
        out = plan(datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc))  # 20:00 in Nha Trang
        self.assertEqual([(p["cid"], p["kind"], p["n"]) for p in out], [(7, "onb", 0)])
        text = winback.onb_text(0, "ru", out[0]["profile"]["name"])
        self.assertTrue(text.startswith("Anna, привет"), text)

    def test_recently_quiet_first(self):
        flows = {
            20 + i: {"onboarding": {"step": 3, "name": "Z", "language_code": "ru",
                                    "timezone": "Asia/Ho_Chi_Minh",
                                    "last_activity_at": f"2026-11-{d}T12:00:00"}}
            for i, d in enumerate(["05", "30", "15"])
        }
        with mock.patch.object(main.db_store, "kv_get", return_value={}), \
             mock.patch.object(main.db_store, "load_all_profiles", return_value={}), \
             mock.patch.object(main.db_store, "load_flow_blobs_since", return_value=flows):
            out = main._winback_plan(datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc))
        self.assertEqual([p["cid"] for p in out], [21, 22, 20])

    def test_her_evening_only(self):
        self.assertEqual(plan(datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc)), [])  # noon there

    def test_flows_unreadable_no_crash(self):
        with mock.patch.object(main.db_store, "kv_get", return_value={}), \
             mock.patch.object(main.db_store, "load_all_profiles", return_value={}), \
             mock.patch.object(main.db_store, "load_flow_blobs_since", side_effect=RuntimeError):
            self.assertEqual(main._winback_plan(datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc)), [])


if __name__ == "__main__":
    unittest.main()
