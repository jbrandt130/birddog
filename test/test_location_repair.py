import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "utility"))

import location_repair  # noqa: E402
from location_repair import LOST, matches_with_losses, plan_records, repair_text  # noqa: E402


def garble(text):
    """What the bad import did: UTF-8 bytes read as cp1252 (holes as C1)."""
    return "".join(bytes([b]).decode("cp1252", errors="ignore") or chr(b)
                   for b in text.encode("utf-8"))


OKHTYRKA = "\u041e\u0445\u0442\u0438\u0440\u043a\u0430"
AKHTYRKA = "\u0410\u0445\u0442\u044b\u0440\u043a\u0430"   # starts with byte 0x90, a cp1252 hole
WOLYN = "Wo\u0142y\u0144"
YIDDISH = "\u05d9\u05d0\u05b7\u05d1\u05dc\u05d0\u05b8\u05e0\u05e2\u05d5\u05d5"
CURLY = "Armyans\u2019k"
S_CEDILLA = "Cire\u015f"


class RepairTextTest(unittest.TestCase):

    def test_repairs_cyrillic_hebrew_and_latin(self):
        for good in (OKHTYRKA, AKHTYRKA, WOLYN, YIDDISH, "\u00d3s\u00e1ndorfalva", "50\u00b019' N"):
            with self.subTest(good=good):
                self.assertEqual(repair_text(garble(good)), (good, 0))

    def test_repairs_mixed_sentence(self):
        good = f"Ukrainian: {OKHTYRKA}. Russian: {AKHTYRKA}. / 42 miles S of Sumy"
        self.assertEqual(repair_text(garble(good))[0], good)

    def test_leaves_correct_text_alone(self):
        for good in ("Kyiv", CURLY, S_CEDILLA, OKHTYRKA, WOLYN):
            with self.subTest(good=good):
                self.assertEqual(repair_text(good), (good, 0))

    def test_correct_and_garbled_in_one_value(self):
        value = f"{CURLY}, {garble(WOLYN)}"
        self.assertEqual(repair_text(value)[0], f"{CURLY}, {WOLYN}")

    def test_repair_is_idempotent(self):
        fixed = repair_text(garble(YIDDISH))[0]
        self.assertEqual(repair_text(fixed)[0], fixed)

    def test_undecodable_run_is_counted_and_kept(self):
        broken = garble(OKHTYRKA)[:5] + LOST + LOST + garble(OKHTYRKA)[5:]
        fixed, failed = repair_text(broken)
        self.assertGreater(failed, 0)
        self.assertIn(LOST, fixed)


class LossMatchTest(unittest.TestCase):

    def test_matches_original_apart_from_lost_bytes(self):
        original = garble(f"Ukrainian: {OKHTYRKA}.")
        damaged = original[:15] + LOST + LOST + original[17:]
        self.assertTrue(matches_with_losses(damaged, original))

    def test_rejects_other_differences(self):
        original = garble(f"Ukrainian: {OKHTYRKA}.")
        damaged = original[:15] + LOST + original[17:] + " extra"
        self.assertFalse(matches_with_losses(damaged, original))


class PlanRecordsTest(unittest.TestCase):

    def test_plan(self):
        lossy_good = f"Yiddish: {YIDDISH}."
        lossy_raw = garble(lossy_good)
        lossy_db = lossy_raw[:12] + LOST + LOST + lossy_raw[14:]
        records = [
            {"Id": 1, "location_id": "-1", "notes": garble(OKHTYRKA), "lat": 50.3},
            {"Id": 2, "location_id": "-2", "notes": "clean", "c2000_town": CURLY},
            {"Id": 3, "location_id": "-3", "notes": lossy_db},
        ]
        source = {"-3": {"notes": lossy_good}}
        original = {"-3": {"notes": lossy_raw}}
        updates, counts, unresolved = plan_records(records, source, original)
        self.assertEqual(updates, [{"location_id": "-1", "notes": OKHTYRKA},
                                   {"location_id": "-3", "notes": lossy_good}])
        self.assertEqual(counts["notes"], 2)
        self.assertEqual(unresolved, [])

    def test_unresolved_when_no_spreadsheet_match(self):
        records = [{"location_id": "-9", "notes": garble(OKHTYRKA)[:3] + LOST + LOST}]
        updates, _, unresolved = plan_records(records, {}, {})
        self.assertEqual(updates, [])
        self.assertEqual([u[:2] for u in unresolved], [("-9", "notes")])


if __name__ == "__main__":
    unittest.main()
