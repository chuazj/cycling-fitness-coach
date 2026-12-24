#!/usr/bin/env python3
"""Offline tests for scripts/coach.py and the stdlib HTTP client.

Run: python3 -m unittest tests.test_coach -v
"""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import coach
from intervals_icu import api_client, metrics

PLAN = """# Plan

## Athlete Profile
| Field | Value |
|---|---|
| FTP | 200W |
| FTP Last Tested | 2026-06-01 |

## Plan Overview
| Field | Value |
|---|---|
| Plan Type | FTP Builder |
| Start Date | 2026-07-06 |
| End Date | 2026-08-02 |
| Current Week | 2 |
| Total Weeks | 4 |
| Current Phase | Build |

## Block Structure
| Week | Phase | Focus | Target TSS |
|---|---|---|---|
| 2 | Build | SS | 200 |

## Current Week Schedule
| Day | Session | Duration | Key Interval | Target TSS | ZWO File | Status |
|---|---|---|---|---|---|---|
| Tue 14 Jul | Threshold | 60 min | 3x10 @ 97-100% | 70 | W2_D1_Thr.zwo | pending |
| Wed 15 Jul | Rest | - | - | - | - | - |
| Thu 16 Jul | Sweet Spot [KEYSTONE] | 60-70 min | 2x20 @ 90% | ~70 | W2_D2_SS.zwo | pending |
| Sat | FTP Test | TBD | TBD | TBD | - | pending |

**Completed session notes:**

## Adaptation Log
- none
"""


def lap(i, watts, secs, hr=150, kind="WORK"):
    return {"lap_index": i, "average_watts": watts, "moving_time": secs, "average_heartrate": hr,
            "max_heartrate": hr + 5, "average_cadence": 90, "type": kind}


class PlanCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "active_plan.md")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(PLAN)
        self.plan = coach.load_plan(self.path, date(2026, 7, 14))


class TestPlan(PlanCase):
    def test_mixed_vo2max_row_takes_the_target_above_ftp(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(PLAN.replace("Threshold | 60 min | 3x10 @ 97-100%", "VO2max sharpener | 60 min | SS 2x10 @ 88% + 2x3 @ 108-112%"))
        rows = coach.load_plan(self.path, date(2026, 7, 14))["rows"]
        self.assertEqual([r["pct"] for r in rows if r["pct"]], [(108, 112), (90, 90)])

    def test_rows(self):
        thr, rest, ss, test = self.plan["rows"]
        self.assertEqual((thr["date"], thr["pct"], thr["tss"], thr["minutes"]), (date(2026, 7, 14), (97, 100), 70, 60))
        self.assertTrue(rest["rest"])
        self.assertEqual((ss["pct"], ss["tss"], ss["minutes"], ss["keystone"]), ((90, 90), 70, 65, True))
        # Weekday without a date resolves inside the plan week, TBD cells stay empty.
        self.assertEqual((test["date"], test["type"], test["tss"], test["minutes"]), (date(2026, 7, 18), "ftp-test", None, None))
        self.assertEqual((self.plan["ftp"], self.plan["targets"]), (200, {2: ("Build", 200)}))

    def test_missing_plan(self):
        self.assertIsNone(coach.load_plan(self.path + ".none"))

    def test_plan_outside_dates_or_undated_is_not_active(self):
        self.assertIn("does not cover", coach.plan_line(self.plan, date(2026, 12, 24)))
        self.plan["start"] = None
        self.assertIn("not usable", coach.plan_line(self.plan, date(2026, 7, 14)))

    def test_stale_ftp_is_flagged(self):
        self.assertIn("STALE", coach.ftp_line(self.plan, 200, 160, date(2026, 12, 24)))
        self.assertNotIn("STALE", coach.ftp_line(self.plan, 200, 160, date(2026, 7, 14)))
        self.assertIn("(after this date)", coach.ftp_line(self.plan, 200, 160, date(2020, 1, 1)))


class TestSignals(unittest.TestCase):
    def test_session_type(self):
        for name, want in {"Zwift - AdHoc - Sweet Spot 2x20": "sweet-spot", "W1 D3 Threshold 2x18": "threshold",
                           "30/15s VO2": "vo2max", "Over-Unders 4x9": "over-under", "Z2 60min": "endurance",
                           "FTP Test ramp": "ftp-test", "L Loop": None}.items():
            self.assertEqual(coach.session_type(name), want, name)

    def test_perfect_vo2max_session_is_green(self):
        # 4x4 @ 110% in 50 min gives session IF about 0.81. The old midpoint x 0.97 target scored this red.
        sig = coach.score_signals("vo2max", 55, 0.81, {}, 2.0, target_tss=55, minutes=50)
        self.assertEqual(coach.overall(sig)[0], "green")

    def test_severity_bands_and_direction(self):
        sig = {s[0]: s for s in coach.score_signals("endurance", 100, 0.90, {"Z1": 10, "Z2": 45, "Z4": 45}, 9, 60, 60)}
        self.assertEqual([sig[k][3] for k in ("TSS", "IF", "Zone mix", "Drift")], ["red"] * 4)
        self.assertEqual(coach.overall(list(sig.values())), ("red", "over"))
        low = coach.score_signals("sweet-spot", 45, 0.72, {}, None, 70, 60)
        self.assertEqual(coach.overall(low), ("red", "under"))
        self.assertEqual(coach.overall([]), (None, None))

    def test_day_intent(self):
        rest, easy = {"rest": True, "type": None}, {"rest": False, "type": "recovery"}
        self.assertEqual(coach.day_intent_severity(rest, 30, 0.6, {}, 0), "yellow")
        self.assertEqual(coach.day_intent_severity(rest, 60, 0.6, {}, 0), "red")
        self.assertEqual(coach.day_intent_severity(easy, 30, 0.6, {}, 0), "green")
        self.assertEqual(coach.day_intent_severity({"rest": False, "type": "endurance"}, 60, 0.7, {"Z4": 12}, 5), "yellow")

    def test_rpe_check(self):
        for rpe, if_, word in ((9, 0.8, "OVERCOOKING"), (7, 0.7, "FATIGUE"), (5, 0.9, "TOO LOW"), (7, 0.85, "no RPE")):
            self.assertIn(word, coach.rpe_check(rpe, if_))
        self.assertIsNone(coach.rpe_check(None, 0.8))


class TestIntervals(unittest.TestCase):
    laps = [lap(0, 109, 600, 125), lap(1, 154, 120), lap(2, 164, 1200, 169), lap(3, 80, 413), lap(4, 160, 1201, 172), lap(5, 80, 360)]

    def test_main_set_ignores_warmup_and_recovery(self):
        reps = coach.main_set(self.laps)
        self.assertEqual([r["lap_index"] for r in reps], [2, 4])
        text = coach.main_set_text(reps, (90, 92), 188)
        self.assertIn("164/160W", text)
        self.assertIn("Within 3%: 0/2", text)

    def test_mixed_vo2max_session_uses_the_reps_above_ftp(self):
        laps = [lap(0, 164, 600), lap(1, 165, 600), lap(2, 203, 180), lap(3, 95, 180), lap(4, 209, 180)]
        self.assertEqual([r["lap_index"] for r in coach.main_set(laps, "vo2max", 186)], [2, 4])
        self.assertEqual([r["lap_index"] for r in coach.main_set(laps, "sweet-spot", 186)], [0, 1])
        self.assertEqual([r["lap_index"] for r in coach.main_set(laps, "vo2max", 205)], [0, 1])  # fewer than 2 reps above FTP

    def test_drift_prefers_matched_reps(self):
        reps = coach.main_set(self.laps)
        self.assertEqual(coach.best_drift("sweet-spot", reps, {"cardiac_drift": 13.7}), (4.1, "first vs last work rep"))
        self.assertEqual(coach.best_drift("endurance", [], {"steady_drift": 3.0, "cardiac_drift": 13.7})[0], 3.0)
        self.assertIsNone(coach.best_drift("endurance", [], {"steady_drift": -20.6, "variability_index": 1.48})[0])

    def test_steady_drift_drops_warmup_and_cooldown(self):
        watts = [80] * 600 + [150] * 3000 + [60] * 300
        hr = [110] * 600 + [140] * 3000 + [130] * 300
        self.assertAlmostEqual(metrics.compute_steady_drift(watts, hr), 0, places=1)


class TestSimilarRides(unittest.TestCase):
    def ride(self, day, name, secs=3600, trainer=True):
        return {"id": day, "name": name, "start_date_local": f"2026-05-{day:02d}T07:00:00", "moving_time": secs, "trainer": trainer, "type": "Ride"}

    def test_same_type_plus_one_other_interval_session(self):
        rides = [self.ride(d, n) for d, n in ((20, "Sweet Spot"), (18, "Z2"), (16, "Threshold 2x15"), (14, "VO2"),
                                              (12, "SS 3x12"), (10, "Sweet Spot"), (8, "Sweet Spot"))]
        got = coach.similar_rides(rides, date(2026, 5, 20), "sweet-spot", {})
        self.assertEqual([r["id"] for r in got], [12, 10, 8, 16])

    def test_untyped_ride_matches_place_and_length(self):
        rides = [self.ride(18, "Loop", 3500, False), self.ride(17, "Loop", 9000, False), self.ride(16, "Loop", 3600, True)]
        got = coach.similar_rides(rides, date(2026, 5, 20), None, {"context": "outdoor", "moving_time": 3600})
        self.assertEqual([r["id"] for r in got], [18])


class TestStuckHeartRate(unittest.TestCase):
    def test_only_a_frozen_sensor_warns(self):
        self.assertIsNone(metrics.stuck_hr_warning([150] * 123 + [151] * 60))
        self.assertIsNone(metrics.stuck_hr_warning([0] * 900 + [None] * 900))
        self.assertIsNone(metrics.stuck_hr_warning(None))
        self.assertIn("exactly 145 bpm for 39 min", metrics.stuck_hr_warning([120] * 60 + [145] * 2388))


class TestFitBrief(unittest.TestCase):
    """coach.py ride --fit: whole brief from a local file, no network, frozen HR sensor."""

    def test_brief(self):
        import fit_ingest
        records = [{"seconds": i, "watts": 150 + i % 20, "heartrate": 145, "cadence": 88} for i in range(3600)]
        meta = {"name": "Morning loop", "sport_type": "Ride", "start_date_local": "2026-07-14T07:00:00", "distance_m": 30000,
                "moving_time_s": 3600, "elapsed_time_s": 3840, "device_watts": True, "trainer": False,
                "laps": [lap(0, 150, 1800, 145), lap(1, 160, 2040, 145)]}
        text = self.brief(fit_ingest, records, meta)
        self.assertIn("Morning loop", text)
        self.assertIn("DATA WARNING: heart_rate_stuck", text)
        self.assertIn("1h 00m + 4min stopped (lap times include the stops)", text)
        self.assertIn("HR avg - max -", text)
        self.assertNotIn("Cardiac drift", text)
        self.assertIn("No plans/active_plan.md", text)
        self.assertIn("FTP 200W (--ftp)", text)
        records = [{**r, "watts": None} for r in records]
        meta["device_watts"] = False
        text = self.brief(fit_ingest, records, meta)
        self.assertIn("Score guide (no power: effort against intent)", text)
        self.assertIn("7-8 = Threshold, VO2max", text)
        self.assertIn("NO SCORE YET: the intent of the ride not known", text)
        self.assertIn("NO SCORE YET: RPE not known", self.brief(fit_ingest, records, {**meta, "name": "Z2 endurance"}, rpe=None))
        self.assertNotIn("NO SCORE YET", self.brief(fit_ingest, records, {**meta, "name": "Z2 endurance"}))

    def brief(self, fit_ingest, records, meta, rpe=5):
        args = argparse.Namespace(fit="x.fit", ftp=200, weight=70, rpe=rpe, target="latest")
        with patch.object(fit_ingest, "parse_fit", return_value=(records, meta)), patch.object(coach, "load_plan", return_value=None), \
                patch.dict(os.environ, {"CYCLING_VAULT_PATH": "/nonexistent"}), contextlib.redirect_stdout(io.StringIO()) as out:
            coach.cmd_ride(args, date(2026, 7, 15))
        return out.getvalue()


class TestIncompleteRide(PlanCase):
    """The brief, the saved note and the plan line must not show numbers that the ride cannot support."""

    def brief_and_note(self, past=(), newer=(), target="i1", **changes):
        ride = {"id": "i1", "name": "Threshold 2x15", "type": "Ride", "start_date_local": "2026-07-14T07:00:00", "moving_time": 3600,
                "elapsed_time": 3600, "distance": 30000, "device_watts": True, "icu_average_watts": 150, "icu_weighted_avg_watts": 160,
                "average_heartrate": 140, "max_heartrate": 160, **changes}
        client = Mock(**{"get_activity.return_value": ride, "get_wellness.return_value": [], "get_power_curve.return_value": {},
                         "get_intervals.return_value": [{"type": "WORK", "moving_time": 900, "elapsed_time": 900, "average_watts": w,
                                                                           "average_heartrate": 150, "max_heartrate": 160} for w in (180, 178)],
                         "get_streams.return_value": [{"type": "watts", "data": [150] * 3600}, {"type": "heartrate", "data": [140, 141] * 1800}]})
        self.client = client
        args = argparse.Namespace(fit=None, ftp=None, weight=None, rpe=7, target=target, score=4, takeaway="Done", text=os.path.join(self.dir.name, "t.md"), force=False)
        with open(args.text, "w", encoding="utf-8") as f:
            f.write("**Went well:** pace")
        with patch.object(coach, "make_client", return_value=client), patch.object(coach, "list_rides", return_value=[*newer, ride, *past]), \
                patch.object(coach, "readiness_check", return_value={}), patch.object(coach, "load_plan", return_value=self.plan), \
                patch.dict(os.environ, {"CYCLING_VAULT_PATH": self.dir.name}), contextlib.redirect_stdout(io.StringIO()) as out:
            coach.cmd_ride(args, date(2026, 7, 15))
            coach.cmd_save_ride(args, date(2026, 7, 15))
        folder = os.path.join(self.dir.name, "workout-reviews")
        with open(os.path.join(folder, os.listdir(folder)[0]), encoding="utf-8") as f:
            return out.getvalue(), f.read()

    def test_no_ftp(self):
        text, note = self.brief_and_note()
        for want in ("DATA WARNING: ftp_missing", "IF - · TSS -", "2 reps, 180/178W, fade", "FTP not set in intervals.icu", "RPE: 7, no IF", "no signal could be scored"):
            self.assertIn(want, text)
        self.assertRegex(note, r"(?m)^if:\s*(null)?$")
        self.assertNotIn("Zone time", note)
        # A named test still gets its estimate, an unnamed ride is not guessed to be one.
        self.assertEqual(metrics.detect_ftp_test("FTP test", {"20min": 200}, 2400, None)["estimated_ftp_20min"], 190)
        self.assertIsNone(metrics.detect_ftp_test("Morning loop", {"20min": 200}, 2400, None))

    def test_similar_rides_show_the_id(self):
        text, _ = self.brief_and_note(past=[{"id": "i0", "name": "Threshold 2x15", "start_date_local": "2026-07-07T07:00:00", "moving_time": 3600}])
        self.assertIn("| i0 | 2026-07-07 07:00 | Threshold 2x15 |", text)

    def test_newest_ride_of_a_type(self):
        newer = [{"id": "s1", "_note": "STRAVA", "start_date_local": "2026-07-15T18:00:00"},
                 {"id": "i9", "name": "Z2 easy", "start_date_local": "2026-07-15T07:00:00", "moving_time": 3600}]
        text, _ = self.brief_and_note(newer=newer, target="threshold")
        self.assertEqual({c.args[0] for c in self.client.get_activity.call_args_list}, {"i1"})
        self.assertIn("latest readable threshold ride, 2026-07-14: say so first", text)
        with self.assertRaisesRegex(RuntimeError, "No readable vo2max ride"):
            self.brief_and_note(newer=newer, target="vo2max")

    def test_estimated_power(self):
        text, note = self.brief_and_note(name="FTP test 2x15", device_watts=False, icu_ftp=188, icu_intensity=85, icu_training_load=70)
        for want in ("ESTIMATED POWER", "RPE: 7, no IF", "no signal could be scored", "**: no power meter, TSS 70. 4/5. RPE 7."):
            self.assertIn(want, text)
        for hidden in ("Cardiac drift", "Durability", "drift", "FTP TEST", "180/178", "NP 160W"):
            self.assertNotIn(hidden, text + note)
        self.assertRegex(note, r"(?m)^tss: 70$")
        self.assertRegex(note, r"(?m)^if:\s*(null)?$")


class TestCascade(PlanCase):
    def text(self, day, sev, way="over"):
        return "\n".join(coach.cascade_text(self.plan, day, sev, way))

    def test_keystone_kept_on_yellow_cut_on_red(self):
        self.assertIn("KEYSTONE: keep", self.text(date(2026, 7, 14), "yellow"))
        self.assertIn("demote", self.text(date(2026, 7, 14), "red"))

    def test_rest_day_and_ftp_test_are_protected(self):
        self.assertIn("REST day comes first", self.text(date(2026, 7, 14), "red"))
        self.assertIn("FTP TEST within 3 days", self.text(date(2026, 7, 16), "red"))

    def test_taper_and_illness_notes(self):
        self.plan["fields"]["Current Phase"] = "Taper"
        self.plan["text"] += "- 2026-07-12: illness Severity 1\n"
        out = self.text(date(2026, 7, 14), "red")
        self.assertIn("TAPER", out)
        self.assertIn("illness", out)


def week(**kw):
    w = dict(acwr=1.0, tsb=0, taper=False, missed=[], planned=3, done=3, light=0, planned_tss=200, tss=200,
             easy_pct=70, peaks={}, prev_peaks={}, eftp_high=False, hr_up=[], trend={}, week_no=2, drifty=[],
             sets=[], ftp=200, rpe_flags=[], flags=[])
    return coach.week_rules({**w, **kw})


class TestWeekRules(unittest.TestCase):
    def test_quiet_week_states_safe_zone_only(self):
        self.assertEqual(week(), [(4, "ACWR 1.00: safe zone, no load change needed")])

    def test_each_rule_fires_with_its_priority(self):
        cases = [
            (dict(acwr=1.6), 1, ">1.5"), (dict(acwr=1.4), 2, ">1.3"), (dict(acwr=0.7), 4, "<0.8"),
            (dict(tsb=-41), 1, "<-40"), (dict(tsb=-31), 2, "<-30"), (dict(tsb=16), 4, "detraining"),
            (dict(missed=["a"]), 4, "do not compensate"), (dict(missed=["a", "b"]), 4, "never double up"),
            (dict(missed=["a", "b", "c"]), 2, "involuntary"), (dict(done=1), 4, "Under 60%"), (dict(light=2), 4, "80%"),
            (dict(tss=230), 3, "110%"), (dict(easy_pct=50), 4, "base squeezed"),
            (dict(peaks={"20min": 210}, prev_peaks={"20min": 200}), 3, "retest"),
            (dict(peaks={"5min": 260}, prev_peaks={"5min": 240}), 3, "VO2max responds"),
            (dict(trend={"20min": [200, 198, 197]}, week_no=3, peaks={"20min": 196}), 3, "plateau"),
            (dict(eftp_high=True), 3, "eFTP"), (dict(rpe_flags=["sweet-spot"]), 2, "overreaching"),
            (dict(flags=[{"severity": "red"}]), 1, "RED wellness"),
        ]
        for kw, prio, word in cases:
            self.assertTrue(any(p == prio and word in t for p, t in week(**kw)), f"{kw} -> {week(**kw)}")

    def test_fresh_in_taper_is_fine(self):
        self.assertFalse(any("detraining" in t for _, t in week(tsb=20, taper=True)))

    def test_ftp_too_high_needs_two_sessions(self):
        bad = ("Tue", [lap(0, 180, 1200), lap(1, 178, 1200)], (97, 100))
        self.assertFalse(any("FTP set too high" in t for _, t in week(sets=[bad])))
        self.assertTrue(any("FTP set too high" in t for _, t in week(sets=[bad, bad])))


class TestNotes(PlanCase):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.dir.name, ".obsidian"))
        self.vault = os.path.join(self.dir.name, "Cycling")
        os.makedirs(self.vault)
        env = patch.dict(os.environ, {"CYCLING_VAULT_PATH": self.vault})
        env.start()
        self.addCleanup(env.stop)

    def ride(self, day, row, name="Zwift - AdHoc - Threshold 3x10"):
        return {"day": day, "plan": self.plan, "row": row, "mismatch": False, "measured": True, "signals": [], "reps": [], "kind": "threshold",
                "drift": 3.0, "rpe": 7, "a": {"name": name, "moving_time": 3600},
                "m": {"normalized_power": 180, "intensity_factor": 0.9, "tss": 70}}

    def record(self, d):
        with contextlib.redirect_stdout(io.StringIO()):
            coach.record_in_plan(d, argparse.Namespace(score=4, takeaway="Solid", rpe=7))
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def test_names(self):
        row = self.plan["rows"][0]
        self.assertEqual(coach.note_name("2026-07-14", "Zwift - AdHoc - Threshold 3x10", True, row), "2026-07-14 - W2 D1 Threshold 3x10.md")
        self.assertEqual(coach.note_name("2026-06-13", "L Loop 🎢", False, None), "2026-06-13 Outdoor - L Loop.md")
        self.assertEqual(coach.note_name("2026-06-13", "../../x: y", True, None), "2026-06-13 AdHoc - ....x y.md")

    def test_never_overwrites_without_force(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            coach.write_note("workout-reviews", "2026-07-14 AdHoc - X.md", "one", False)
        self.assertIn('path="Cycling/workout-reviews/2026-07-14 AdHoc - X.md"', out.getvalue())
        with self.assertRaises(RuntimeError):
            coach.write_note("workout-reviews", "2026-07-14 AdHoc - X.md", "two", False)
        self.assertTrue(coach.existing_review(date(2026, 7, 14), "Zwift - AdHoc - X", None))
        self.assertIsNone(coach.existing_review(date(2026, 7, 14), "Other ride", "i1"))

    def test_last_advice_reads_old_and_new_note_styles(self):
        folder = os.path.join(self.vault, "workout-reviews")
        os.makedirs(folder)
        for name, text in (("2026-07-10 AdHoc - Z2.md", "x\n## Next session\n1. **Threshold** Wed.\n2. Early slot.\n\n## RPE\n4"),
                           ("2026-07-14 - W2.md", "**Improve:** pace\n**Next session:** Sat 2x20.\n\n## Intervals\nt")):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write(text)
        self.assertEqual(coach.last_advice(date(2026, 7, 14)), "Advice in the review of 2026-07-10: 1. Threshold Wed. 2. Early slot.")
        self.assertEqual(coach.last_advice(date(2026, 7, 18)), "Advice in the review of 2026-07-14: Sat 2x20.")
        self.assertIsNone(coach.last_advice(date(2026, 9, 1)))

    def test_plan_row_changes_only_this_ride_and_only_once(self):
        d = self.ride(date(2026, 7, 14), self.plan["rows"][0])
        text = self.record(d)
        self.assertIn("| W2_D1_Thr.zwo | completed |", text)
        self.assertIn("| W2_D2_SS.zwo | pending |", text)
        self.assertEqual(text.count("(14 Jul)**"), 1)
        d["plan"] = coach.load_plan(self.path, date(2026, 7, 14))
        self.assertEqual(self.record(d), text)

    def test_unplanned_ride_is_appended(self):
        text = self.record(self.ride(date(2026, 7, 17), None, "Coffee | ride"))
        self.assertIn("| Fri 17 Jul | Coffee / ride (unplanned) | 60min | - | 70 | - | completed |", text)


class TestZwo(unittest.TestCase):
    def run_zwo(self, workout, out, **kw):
        args = argparse.Namespace(file="-", out=out, ftp=200, force=False, **kw)
        text = workout if isinstance(workout, str) else json.dumps(workout)
        with patch("sys.stdin", io.StringIO(text)), contextlib.redirect_stdout(io.StringIO()) as buf:
            coach.cmd_zwo(args, date(2026, 7, 14))
        return buf.getvalue()

    def test_valid_file_then_no_overwrite_and_bad_input_writes_nothing(self):
        good = {"name": "Easy", "workout": [{"type": "steadystate", "duration": 1800, "power": 0.6}]}
        bad = {"name": "Bad", "workout": [{"type": "warmup", "duration": 300, "power_low": 0.7, "power_high": 0.4}]}
        with tempfile.TemporaryDirectory() as out:
            self.run_zwo(good, out)
            self.assertEqual(os.listdir(out), ["Easy.zwo"])
            with self.assertRaisesRegex(RuntimeError, "not overwritten"):
                self.run_zwo(good, out)
            with self.assertRaisesRegex(RuntimeError, "Nothing written"):
                self.run_zwo([dict(good, name="Two"), bad], out)
            self.assertEqual(os.listdir(out), ["Easy.zwo"])


    STEPS = """workout W2_D3_SS | Sweet Spot 1x20 | 45 min. Purpose.
warmup 5m 40-65
steady 20m 90 @85-95 | 10s Settle in | 15m Last 5 minutes
intervals 2x 1m30s/60s 110/45 @95
cooldown 5m 55-35

workout Test | FTP Test 20min
free 20m avg
"""

    def test_steps_equal_the_json_form(self):
        ss, test = coach.parse_steps(self.STEPS)
        self.assertEqual((ss["filename"], ss["name"], ss["description"]), ("W2_D3_SS.zwo", "Sweet Spot 1x20", "45 min. Purpose."))
        self.assertEqual(ss["workout"], [
            {"type": "warmup", "duration": 300, "power_low": 0.4, "power_high": 0.65},
            {"type": "steadystate", "duration": 1200, "power": 0.9, "cadence_low": 85, "cadence_high": 95,
             "text_events": [{"timeoffset": 10, "message": "Settle in"}, {"timeoffset": 900, "message": "Last 5 minutes"}]},
            {"type": "intervals", "repeat": 2, "on_duration": 90, "off_duration": 60, "on_power": 1.1, "off_power": 0.45, "cadence": 95},
            {"type": "cooldown", "duration": 300, "power_low": 0.55, "power_high": 0.35}])
        self.assertTrue(test["is_ftp_test"] and test["workout"][0]["show_avg"])
        with tempfile.TemporaryDirectory() as out:
            self.assertIn("0 error(s)", self.run_zwo(self.STEPS, out))
            self.assertEqual(sorted(os.listdir(out)), ["Test.zwo", "W2_D3_SS.zwo"])

    def test_bad_steps_name_the_line_and_write_nothing(self):
        head = "workout X | X\n"
        for steps, word in ((head + "steady 20 90", "Line 2.*duration"), (head + "steady 20m", "Line 2.*missing"),
                            (head + "sprint 5m 90", "unknown step"), ("steady 5m 90", "no workout line"),
                            (head + "steady 5m 80-90", "use ramp"), (head + "steady 5m 900", "Nothing written"), ("", "No workout")):
            with tempfile.TemporaryDirectory() as out, self.assertRaisesRegex(RuntimeError, word, msg=steps):
                self.run_zwo(steps, out)
            self.assertFalse(os.path.exists(out))


class TestReferences(unittest.TestCase):
    """coach.py reads these tables from the docs, so a doc edit must not break it."""

    def test_fuel_cue_score_guide_and_audit(self):
        self.assertNotEqual(coach.fuel_cue(30, "recovery"), coach.fuel_cue(180, "endurance"))
        self.assertEqual(coach.score_guide().count(" = "), 5)
        self.assertEqual(coach.score_guide(False).count(" = "), 5 + 6)  # 5 scores, 6 RPE bands
        self.assertGreater(len(coach.audit_due(date(2030, 1, 1))), 3)
        self.assertEqual(coach.audit_due(date(2020, 1, 1)), [])


class TestHttpClient(unittest.TestCase):
    def setUp(self):
        self.session = api_client.IntervalsIcuClient("i1", "secret").session

    def test_sends_own_user_agent(self):
        self.assertTrue(self.session.headers["User-Agent"].startswith("cycling-fitness-coach/"))

    def test_errors_map_to_the_types_the_retry_loop_catches(self):
        for cause, want in ((OSError("refused"), ConnectionError), (TimeoutError("slow"), TimeoutError)):
            with patch("urllib.request.urlopen", side_effect=urllib.error.URLError(cause)):
                with self.assertRaises(want):
                    self.session.get("https://example.invalid/x")

    def test_strava_stub(self):
        self.assertTrue(api_client.is_blocked({"id": "1", "_note": "STRAVA activities are not available"}))
        self.assertFalse(api_client.is_blocked({"id": "i1", "_note": None}))

    def test_error_shows_the_reason_only(self):
        # The body of a 403 holds the profile of the ride owner. Cloudflare answers in plain text.
        for body, want in ((b'{"status":403,"error":"Access denied","athlete":{"name":"Someone Else"}}', "HTTP 403: Access denied"),
                           (b"error code: 1010", "HTTP 403: error code: 1010")):
            with self.assertRaises(RuntimeError) as ctx:
                api_client._Response(403, body, {}).raise_for_status()
            self.assertEqual(str(ctx.exception), want)


if __name__ == "__main__":
    unittest.main()
