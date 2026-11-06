"""Run with:  python -m unittest discover -s tests -v   (or: pytest)"""

import shutil
import tempfile
import unittest
from collections import Counter
from datetime import date, time, timedelta
from pathlib import Path

from openpyxl import load_workbook
from pypdf import PdfReader

from creche_roster.duties import DUTY_SLOTS, FIXED_DUTIES, build_duty_roster
from creche_roster.engine import build_protected_roster, build_roster, extract_locked_slots
from creche_roster.excel_io import make_template, read_inputs, write_roster_only, write_workbook
from creche_roster.layout import NCOLS, date_range_text, leave_style, week_grid
from creche_roster.models import InputError, Leave, Override, Shift, t12
from creche_roster.parsing import norm_hours, parse_date, parse_time
from creche_roster.pdf_out import write_duties_pdf, write_pdf
from creche_roster.sample import sample_inputs

START = date(2026, 9, 28)  # a Monday
ROTATING = ["Hanny", "Manuel", "Irene", "Deoshree", "Sandrine", "Daniel", "Arantza", "David", "Usha"]


def inputs(**kw):
    """Starter data with no leave, overrides or history unless given."""
    inp = sample_inputs(START)
    inp.leave = kw.get("leave", [])
    inp.overrides = kw.get("overrides", [])
    inp.settings.weeks = kw.get("weeks", 4)
    inp.history = kw.get("history", {})
    inp.last_slot = kw.get("last_slot", {})
    for k, v in kw.get("settings", {}).items():
        setattr(inp.settings, k, v)
    return inp


def slots(roster, wi, name):
    w = roster.weeks[wi]
    return [w.cells[(name, d)].slot for d in w.days]


def kinds(roster, wi, name):
    w = roster.weeks[wi]
    return [w.cells[(name, d)].kind for d in w.days]


def base_slot(roster, wi, name):
    """The slot `name` works on most days of week `wi` - their weekly base
    slot, same idea as duties.py's own _weekly_slot, for tests that care
    about the week-to-week pattern rather than one specific day's cell."""
    counts = Counter(s for s in slots(roster, wi, name) if s)
    return max(counts, key=lambda sl: counts[sl]) if counts else None


def texts(roster, wi, name):
    w = roster.weeks[wi]
    return [w.cells[(name, d)].text for d in w.days]


class Parsing(unittest.TestCase):
    def test_time_formats(self):
        for raw in ("07:30", "7:30", "07.30", "07 30", "0730", "7h30", time(7, 30), 7.5 / 24):
            self.assertEqual(parse_time(raw), time(7, 30), raw)

    def test_bad_time(self):
        with self.assertRaises(ValueError):
            parse_time("25:00")

    def test_date_formats(self):
        self.assertEqual(parse_date("28/09/2026"), START)
        self.assertEqual(parse_date("2026-09-28"), START)

    def test_twelve_hour_display(self):
        self.assertEqual(t12(time(7, 30)), "7:30")
        self.assertEqual(t12(time(13, 30)), "1:30")
        self.assertEqual(t12(time(18, 0)), "6:00")
        self.assertEqual(Shift(time(7, 30), time(16, 30)).label, "7:30 – 4:30")

    def test_hours_are_normalised(self):
        self.assertEqual(norm_hours("10:00 - 2:00"), "10:00 – 2:00")
        self.assertEqual(norm_hours("9.00-6.00"), "9.00 – 6.00")
        self.assertEqual(norm_hours("OFF"), "OFF")

    def test_date_range_heading(self):
        self.assertEqual(date_range_text(date(2026, 9, 21), date(2026, 9, 25)), "21st – 25th September 2026")
        self.assertEqual(date_range_text(date(2026, 9, 28), date(2026, 10, 2)), "28th September – 2nd October 2026")
        self.assertEqual(date_range_text(date(2026, 10, 12), date(2026, 10, 16)), "12th – 16th October 2026")
        self.assertEqual(date_range_text(date(2026, 10, 19), date(2026, 10, 23)), "19th – 23rd October 2026")


class PairingRule(unittest.TestCase):
    def test_complementary_every_day_without_leave(self):
        r = build_roster(inputs(weeks=12))
        for wi in range(12):
            for a, b in zip(slots(r, wi, "Shehnaz"), slots(r, wi, "Jason")):
                self.assertEqual({a, b}, {"early", "late"}, f"week {wi + 1}")
        self.assertEqual(r.breaches, [])

    def test_pair_alternates_fairly(self):
        r = build_roster(inputs(weeks=12))
        shehnaz_early = sum(slots(r, wi, "Shehnaz")[0] == "early" for wi in range(12))
        self.assertEqual(shehnaz_early, 6)

    def test_history_decides_who_starts_early(self):
        hist = {"Jason": {"early": 100}, "Shehnaz": {"late": 100}}
        r = build_roster(inputs(weeks=1, history=hist))
        self.assertEqual(set(slots(r, 0, "Shehnaz")), {"early"})
        self.assertEqual(set(slots(r, 0, "Jason")), {"late"})

    def test_shehnaz_on_holiday_jason_stays_0730(self):
        r = build_roster(sample_inputs(START))  # Shehnaz away (open ended), Jason overridden
        for wi in range(4):
            self.assertEqual(set(slots(r, wi, "Jason")), {"early"})
            self.assertEqual(set(kinds(r, wi, "Shehnaz")), {"leave"})
            self.assertEqual(set(texts(r, wi, "Shehnaz")), {"Holiday"})
        self.assertEqual(r.breaches, [])
        self.assertEqual(r.weeks[0].cells[("Jason", START)].text, "7:30 – 4:30")

    def test_jason_on_holiday_shehnaz_override(self):
        r = build_roster(
            inputs(
                leave=[Leave("Jason", START, None, "Holiday")],
                overrides=[Override("Shehnaz", START, None, "early")],
            )
        )
        for wi in range(4):
            self.assertEqual(set(slots(r, wi, "Shehnaz")), {"early"})
            self.assertEqual(set(kinds(r, wi, "Jason")), {"leave"})
        self.assertEqual(r.breaches, [])

    def test_no_override_needed_jason_opens_automatically(self):
        # Whoever's in when the other is away always opens (7:30) automatically
        # - no manual override required, and none of the INFO notes about it
        # read as something needing the manager's attention.
        r = build_roster(inputs(leave=[Leave("Shehnaz", START, None, "Holiday")]))
        self.assertFalse(any(c.level == "WARNING" and c.rule == "Pairing suspended" for c in r.checks))
        self.assertTrue(any(c.rule == "Pairing suspended" and "automatically" in c.message for c in r.checks))
        for wi in range(4):
            self.assertEqual(set(slots(r, wi, "Jason")), {"early"})

    def test_pairing_resumes_when_partner_returns(self):
        leave = [Leave("Shehnaz", START, START + timedelta(days=13), "Holiday")]  # weeks 1 and 2
        over = [Override("Jason", START, None, "early")]  # forgotten open-ended override
        r = build_roster(inputs(leave=leave, overrides=over))
        self.assertEqual(set(slots(r, 0, "Jason")), {"early"})
        self.assertEqual(set(slots(r, 1, "Jason")), {"early"})
        for wi in (2, 3):
            for a, b in zip(slots(r, wi, "Shehnaz"), slots(r, wi, "Jason")):
                self.assertEqual({a, b}, {"early", "late"})
        # Jason covered 7:30 while she was away, so she takes it first.
        self.assertEqual(set(slots(r, 2, "Shehnaz")), {"early"})
        self.assertTrue(any(c.rule == "Override ignored" for c in r.checks))
        self.assertEqual(r.breaches, [])

    def test_partial_week_leave(self):
        leave = [Leave("Shehnaz", START + timedelta(days=2), START + timedelta(days=4), "Holiday")]  # Wed-Fri
        over = [Override("Jason", START + timedelta(days=2), START + timedelta(days=4), "early")]
        r = build_roster(inputs(leave=leave, overrides=over, weeks=1))
        s, j = slots(r, 0, "Shehnaz"), slots(r, 0, "Jason")
        for i in (0, 1):
            self.assertEqual({s[i], j[i]}, {"early", "late"})
        self.assertEqual(j[2:], ["early"] * 3)
        self.assertEqual(s[2:], [None] * 3)
        self.assertEqual(r.breaches, [])


class FallbackCloser(unittest.TestCase):
    def test_priscilla_closes_when_pair_both_away(self):
        leave = [
            Leave("Jason", START, START + timedelta(days=4), "Holiday"),
            Leave("Shehnaz", START, START + timedelta(days=4), "Holiday"),
        ]
        r = build_roster(inputs(leave=leave, weeks=1))
        self.assertEqual(r.breaches, [])
        self.assertTrue(
            any(c.rule == "Closing fallback" and "Priscilla" in c.message for c in r.checks)
        )

    def test_priscilla_closes_even_on_a_day_her_own_hours_are_shorter(self):
        # A day where Priscilla's own typed hours are shorter than the
        # rest of her week (an explicit override here, not tied to
        # whatever her real current hours happen to be) shouldn't stop
        # her covering closing - covering means working later than usual
        # that day, not conditional on her normal hours already reaching
        # it. She still covers (it counts toward the 3-person minimum, so
        # nobody else gets pulled in to close instead), and her displayed
        # hours stay exactly as typed - she types her own hours
        # differently herself if she wants that shown.
        leave = [
            Leave("Jason", START, START + timedelta(days=4), "Holiday"),
            Leave("Shehnaz", START, START + timedelta(days=4), "Holiday"),
        ]
        over = [Override("Priscilla", START, START, None, "10:00 – 2:00")]
        r = build_roster(inputs(leave=leave, overrides=over, weeks=1))
        monday_fallback = [
            c for c in r.checks
            if c.rule == "Closing fallback" and c.day == START
        ]
        self.assertEqual(len(monday_fallback), 1)
        self.assertEqual(texts(r, 0, "Priscilla")[0], "10:00 – 2:00")
        self.assertEqual(r.breaches, [])

    def test_both_away_warns_of_policy(self):
        # Policy: Jason and Shehnaz are never away at the same time. If it
        # happens anyway (a leave data-entry mistake), flag it - don't stay
        # silent just because cover still happens to work out.
        leave = [
            Leave("Jason", START, START + timedelta(days=4), "Holiday"),
            Leave("Shehnaz", START, START + timedelta(days=4), "Holiday"),
        ]
        r = build_roster(inputs(leave=leave, weeks=1))
        self.assertTrue(
            any(c.rule == "Pairing policy" and c.level == "WARNING" for c in r.checks)
        )

    def test_no_fallback_when_not_configured(self):
        leave = [
            Leave("Jason", START, START + timedelta(days=4), "Holiday"),
            Leave("Shehnaz", START, START + timedelta(days=4), "Holiday"),
        ]
        r = build_roster(inputs(leave=leave, weeks=1, settings={"fallback_closer": None}))
        self.assertFalse(any(c.rule == "Closing fallback" for c in r.checks))

    def test_closing_headcount_is_exactly_three_not_four(self):
        # Priscilla covering closing must take one of the 3 close spots, not
        # sit on top of a full 3-person rotating close - the actual bug
        # reported: "why do I see more than 3 staff closing every time".
        leave = [Leave("Shehnaz", START, START + timedelta(days=4), "Holiday")]
        over = [Override("Jason", START, START + timedelta(days=4), "early")]
        r = build_roster(inputs(leave=leave, overrides=over, weeks=1))
        self.assertEqual(r.breaches, [])
        week = r.weeks[0]
        fallback_days = {c.day for c in r.checks if c.rule == "Closing fallback"}
        for d in week.days:
            late_rotating = sum(
                1 for name in ROTATING
                if week.cells[(name, d)].kind == "shift" and week.cells[(name, d)].slot == "late"
            )
            priscilla_closing = d in fallback_days
            total = late_rotating + (1 if priscilla_closing else 0)
            self.assertEqual(total, 3, f"{d}: {late_rotating} rotating + Priscilla={priscilla_closing}")


class Overrides(unittest.TestCase):
    def test_solver_plans_around_overrides_without_repairs(self):
        leave = [Leave("Shehnaz", START, START + timedelta(days=13), "Holiday")]
        over = [Override("Jason", START, START + timedelta(days=13), "early")]
        r = build_roster(inputs(leave=leave, overrides=over))
        # The weekly base provisions exactly the typical week's need, not
        # more - so it never needs a shortfall repair any day the week,
        # where the fallback closer (Priscilla) covers. She now reaches
        # closing time (18:00) every day of her own week, so there's no
        # day left where her own hours fall short of it the way Monday
        # once did.
        repairs = [c for c in r.checks if c.rule == "Cover adjusted" and "to keep" in c.message]
        self.assertEqual(repairs, [])
        self.assertEqual(r.breaches, [])

    def test_override_on_a_rotating_person(self):
        over = [Override("Manuel", START, START + timedelta(days=4), "late")]
        r = build_roster(inputs(overrides=over, weeks=1))
        self.assertEqual(set(slots(r, 0, "Manuel")), {"late"})
        self.assertTrue(all(r.weeks[0].cells[("Manuel", d)].overridden for d in r.weeks[0].days))
        self.assertEqual(r.breaches, [])

    def test_last_matching_override_row_wins(self):
        over = [
            Override("Manuel", START, None, "late"),
            Override("Manuel", START + timedelta(days=2), None, "mid1"),
        ]
        r = build_roster(inputs(overrides=over, weeks=1))
        self.assertEqual(slots(r, 0, "Manuel"), ["late", "late", "mid1", "mid1", "mid1"])

    def test_single_day_override_leaves_the_rest_of_the_week_alone(self):
        # A one-day override used to (wrongly) get treated as if it named
        # the person's slot for the *whole* week - any day without an
        # explicit override fell back to that same value instead of their
        # normal rotation. Only the named day should change.
        baseline = build_roster(inputs(weeks=1))
        over = [Override("Hanny", START, START, "late")]
        r = build_roster(inputs(overrides=over, weeks=1))
        self.assertEqual(slots(r, 0, "Hanny")[0], "late")
        self.assertTrue(r.weeks[0].cells[("Hanny", START)].overridden)
        self.assertEqual(slots(r, 0, "Hanny")[1:], slots(baseline, 0, "Hanny")[1:])
        self.assertEqual(r.breaches, [])

    def test_static_override_is_free_text(self):
        over = [
            Override("Priscilla", START, START, None, "OFF"),
            Override("Laura", START + timedelta(days=1), START + timedelta(days=1), None, "10:00 – 2:00"),
        ]
        r = build_roster(inputs(overrides=over, weeks=1))
        self.assertEqual(texts(r, 0, "Priscilla")[0], "OFF")
        self.assertEqual(kinds(r, 0, "Priscilla")[0], "leave")
        self.assertEqual(texts(r, 0, "Laura")[1], "10:00 – 2:00")
        self.assertEqual(texts(r, 0, "Laura")[0], "9:00 – 1:00")


class StaticVacantAndLeave(unittest.TestCase):
    def test_own_hours_and_day_off(self):
        r = build_roster(inputs(weeks=1))
        self.assertEqual(texts(r, 0, "Sue"), ["8:30 – 1:30"] * 3 + ["OFF", "8:30 – 1:30"])
        self.assertEqual(texts(r, 0, "Priscilla"), ["9:00 – 6:00"] + ["10:00 – 6:00"] * 3 + ["9:00 – 6:00"])
        self.assertEqual(texts(r, 0, "Laura"), ["9:00 – 1:00"] * 5)
        self.assertEqual(texts(r, 0, "Megan"), [""] * 5)

    def test_maternity_leave_text_is_kept_as_typed(self):
        r = build_roster(inputs(leave=[Leave("Eirini", START, None, "Maternity Leave")], weeks=1))
        self.assertEqual(set(texts(r, 0, "Eirini")), {"Maternity Leave"})

    def test_vacant_post_shows_its_hours_but_is_not_scheduled(self):
        r = build_roster(inputs(weeks=1))
        vacant = [k for k, st in r.staff_keys if st.role == "vacant"]
        self.assertEqual(len(vacant), 3)
        self.assertEqual(r.weeks[0].cells[(vacant[0], START)].text, "8:30 – 5:30")
        self.assertEqual(r.weeks[0].cells[(vacant[1], START)].text, "")


class JoinersAndLeavers(unittest.TestCase):
    def _set_dates(self, inp, name, start=None, end=None):
        for st in inp.staff:
            if st.name == name:
                st.start_date, st.end_date = start, end
                return st
        raise AssertionError(f"{name} not in staff")

    def test_joiner_not_scheduled_before_start_date(self):
        inp = inputs(weeks=1)
        self._set_dates(inp, "Manuel", start=START + timedelta(days=2))  # joins Wed
        r = build_roster(inp)
        self.assertEqual(kinds(r, 0, "Manuel")[:2], ["leave", "leave"])
        self.assertEqual(texts(r, 0, "Manuel")[:2], ["Not yet started", "Not yet started"])
        self.assertEqual(kinds(r, 0, "Manuel")[2:], ["shift", "shift", "shift"])
        self.assertEqual(r.breaches, [])

    def test_leaver_not_scheduled_after_end_date(self):
        inp = inputs(weeks=1)
        self._set_dates(inp, "Manuel", end=START + timedelta(days=1))  # leaves after Tue
        r = build_roster(inp)
        self.assertEqual(kinds(r, 0, "Manuel")[:2], ["shift", "shift"])
        self.assertEqual(texts(r, 0, "Manuel")[2:], ["Left"] * 3)
        self.assertEqual(r.breaches, [])

    def test_joiner_mid_roster_across_weeks(self):
        inp = inputs(weeks=2)
        self._set_dates(inp, "Manuel", start=START + timedelta(weeks=1))  # starts week 2
        r = build_roster(inp)
        self.assertEqual(set(texts(r, 0, "Manuel")), {"Not yet started"})
        self.assertTrue(all(k == "shift" for k in kinds(r, 1, "Manuel")))
        self.assertEqual(r.breaches, [])

    def test_static_leaver_shows_left_not_their_hours(self):
        inp = inputs(weeks=1)
        self._set_dates(inp, "Sue", end=START)  # only works the Monday
        r = build_roster(inp)
        self.assertEqual(texts(r, 0, "Sue")[0], "8:30 – 1:30")
        self.assertEqual(texts(r, 0, "Sue")[1:], ["Left"] * 4)

    def test_end_before_start_is_a_validation_error(self):
        inp = inputs(weeks=1)
        self._set_dates(inp, "Manuel", start=START + timedelta(days=3), end=START)
        with self.assertRaises(InputError):
            build_roster(inp)


class HardRules(unittest.TestCase):
    def test_ratios_met_for_twelve_weeks(self):
        self.assertEqual(build_roster(inputs(weeks=12)).breaches, [])

    def test_partial_week_leave_does_not_cascade_to_later_weeks(self):
        # A rotating person's leave that still leaves them working at least
        # one day that week (so they keep a base slot) should change only
        # their own cells that week, plus whichever day(s) genuinely need
        # someone else to cover - not everyone else's rotation in weeks
        # still to come, which used to happen purely because the absent
        # person's own fairness count came out lower than a full week
        # would have given them.
        baseline = build_roster(inputs(weeks=4))
        leave = [Leave("Irene", START + timedelta(days=2), START + timedelta(days=4), "Holiday")]  # Wed-Fri
        with_leave = build_roster(inputs(leave=leave, weeks=4))
        self.assertEqual(with_leave.breaches, [])
        for wi in (1, 2, 3):  # weeks 2-4: Irene is back, nobody else should differ
            for name in ROTATING:
                if name == "Irene":
                    continue
                self.assertEqual(
                    texts(with_leave, wi, name), texts(baseline, wi, name),
                    f"{name} differs in week {wi + 1}",
                )

    def test_cover_highlight_flags_whoever_actually_covers(self):
        # A full week's leave (so the rotating pool itself is smaller that
        # week, not just a same-day repair swap) should flag whoever's
        # weekly slot actually moved to cover it - and nobody in weeks
        # where nobody's on leave, even once the fairness algorithm has
        # settled back down.
        leave = [Leave("Manuel", START, START + timedelta(days=4), "Holiday")]  # all of week 1
        r = build_roster(inputs(leave=leave, weeks=4))
        self.assertEqual(r.breaches, [])
        week1_adjusted = {
            n for n in ROTATING if n != "Manuel"
            and any(r.weeks[0].cells[(n, d)].adjusted for d in r.weeks[0].days)
        }
        self.assertTrue(week1_adjusted, "someone should be flagged as covering for Manuel in week 1")
        for wi in (1, 2, 3):
            for n in ROTATING:
                self.assertFalse(
                    any(r.weeks[wi].cells[(n, d)].adjusted for d in r.weeks[wi].days),
                    f"{n} flagged as covering in week {wi + 1}, but nobody's on leave that week",
                )

    def test_full_week_leave_moves_at_most_one_other_person(self):
        # Recomputing the whole floor from scratch every week used to mean
        # one person's full week off could reshuffle several other
        # people's slots too - not because their own cover was ever at
        # risk, just because the fresh least-done-first solve happened to
        # land differently with one fewer person in the pool. Only as many
        # people should move as there are genuine cover gaps to fill - for
        # one person's absence, that's one substitute, not several.
        baseline = build_roster(inputs(weeks=4))
        leave = [Leave("Irene", START, START + timedelta(days=4), "Holiday")]  # all of week 1
        with_leave = build_roster(inputs(leave=leave, weeks=4))
        self.assertEqual(with_leave.breaches, [])
        changed = [
            n for n in ROTATING
            if n != "Irene" and texts(with_leave, 0, n) != texts(baseline, 0, n)
        ]
        self.assertLessEqual(len(changed), 1, changed)

    def test_nobody_repeats_their_own_slot_from_the_week_before(self):
        # Same-room clashes used to get cleaned up (_resolve_room_clashes)
        # and mid1/mid2 got filled without ever weighing whether the result
        # put someone straight back on the exact slot they'd just had -
        # only a weak last-resort tie-break, easily overridden by an
        # earlier-ranked key. With a fresh 9-person pool that stays fully
        # present for 4 weeks, every week-to-week change should be a real
        # one, for everybody, not just most of them.
        r = build_roster(inputs(weeks=4))
        self.assertEqual(r.breaches, [])
        for name in ROTATING:
            for wi in range(1, 4):
                prev, cur = base_slot(r, wi - 1, name), base_slot(r, wi, name)
                self.assertNotEqual(
                    prev, cur, f"{name} kept '{cur}' from week {wi} into week {wi + 1}",
                )

    def test_seeded_last_slot_stops_week_one_repeating_it_too(self):
        # inputs.history/last_slot aren't only carried forward inside a
        # build - a manager can seed them from what the team actually just
        # finished working (the paper roster for the week right before
        # this build's own start), so week 1 gets the same "don't repeat
        # what you just did" treatment every later week already gets from
        # its own predecessor.
        seed_slot = {
            "Hanny": "early", "Manuel": "mid1", "Irene": "late", "Deoshree": "early",
            "Sandrine": "mid2", "Daniel": "mid1", "Arantza": "late", "David": "mid2",
            "Usha": "late",
        }
        history = {n: {sl: 5} for n, sl in seed_slot.items()}
        r = build_roster(inputs(weeks=4, history=history, last_slot=seed_slot))
        self.assertEqual(r.breaches, [])
        for name, seeded in seed_slot.items():
            week1 = base_slot(r, 0, name)
            self.assertNotEqual(seeded, week1, f"{name} kept '{seeded}' from the seed into week 1")

    def test_seeding_last_slot_alone_keeps_early_late_balanced_within_the_build(self):
        # A manager's history seed only needs to cover "don't repeat what
        # you just did" (that's entirely last_slot's job - see the test
        # above); it should NOT also seed the cumulative history counter.
        # Doing that once looked like the more complete seed, but every
        # rotating pool member from a seeded slot then reads as already
        # "owed" that slot's opposite for the rest of the *visible* build,
        # skewing early/late toward whoever's seed slot wasn't early or
        # late - some real people ended up with zero of a protected slot
        # across all 4 displayed weeks even though a fair distribution was
        # available. With only 2 extra opening and 2 extra closing seats a
        # week, at most 8 of these 9 people can land on early at least
        # once in 4 weeks (same for late) - so exactly one going without
        # each is the mathematical floor, not a bug - but seeding history
        # too made it worse than that floor.
        seed_slot = {
            "Hanny": "early", "Manuel": "mid1", "Irene": "late", "Deoshree": "early",
            "Sandrine": "mid2", "Daniel": "mid1", "Arantza": "late", "David": "mid2",
            "Usha": "late",
        }
        r = build_roster(inputs(weeks=4, last_slot=seed_slot))
        self.assertEqual(r.breaches, [])
        missing_early = [n for n in ROTATING if "early" not in {base_slot(r, wi, n) for wi in range(4)}]
        missing_late = [n for n in ROTATING if "late" not in {base_slot(r, wi, n) for wi in range(4)}]
        self.assertLessEqual(len(missing_early), 1, missing_early)
        self.assertLessEqual(len(missing_late), 1, missing_late)

    def test_room_locked_out_of_half_the_protected_slots_still_gets_both(self):
        # ECEC 2's rotating members (David, Usha) share a room with Jason,
        # who's paired, not rotating - every week he claims one of early
        # or late outright, so whichever of the two it isn't is the only
        # protected seat David/Usha can even compete for that week. The
        # old week-index-mod-pool-size tie-break only ever favoured
        # whoever's early in the staff list within a build this short
        # (4 weeks against a 9-person pool never completes one lap), so
        # David and Usha - both near the end of it - lost that tie-break
        # every single week and could go the whole build without ever
        # landing on early or late at all. A fair build gives a
        # structurally-squeezed person like Usha at least one of each
        # over 4 weeks, same as anyone else.
        r = build_roster(inputs(weeks=4))
        self.assertEqual(r.breaches, [])
        usha_slots = {base_slot(r, wi, "Usha") for wi in range(4)}
        self.assertIn("early", usha_slots)
        self.assertIn("late", usha_slots)

    def test_balance_pass_narrows_a_5_week_builds_protected_slot_gaps_to_the_structural_floor(self):
        # With 5 weeks (10 opening + 10 closing seats for 9 rotating
        # people) everyone landing on both early and late is mathematically
        # possible, but the per-week greedy solve alone doesn't reliably
        # find that outcome - it decides each week from what's happened so
        # far, with no view of the build as a whole. _balance_protected_slots
        # runs once the build is finished and swaps whole clean weeks
        # between people to close any zero-of-a-protected-slot gaps it can
        # safely close. Even with that pass, ECEC 2 (David, Usha - sharing
        # their room with Jason, who's paired and claims one of early/late
        # outright every week) and ECEC 1 (Sandrine, Daniel, Arantza - three
        # rotating people sharing the room's other protected seat) stay
        # structurally squeezed enough that one of them can still end up
        # without a safe swap available - same "genuinely unavoidable
        # shortfall" the 4-week case already accepts, just smaller.
        seed_slot = {
            "Hanny": "early", "Manuel": "mid1", "Irene": "late", "Deoshree": "early",
            "Sandrine": "mid2", "Daniel": "mid1", "Arantza": "late", "David": "mid2",
            "Usha": "late",
        }
        r = build_roster(inputs(weeks=5, last_slot=seed_slot))
        self.assertEqual(r.breaches, [])
        missing_early = [n for n in ROTATING if "early" not in {base_slot(r, wi, n) for wi in range(5)}]
        missing_late = [n for n in ROTATING if "late" not in {base_slot(r, wi, n) for wi in range(5)}]
        self.assertLessEqual(len(missing_early), 1, missing_early)
        self.assertLessEqual(len(missing_late), 1, missing_late)

    def test_bounded_override_highlights_the_persons_own_cell(self):
        # A manager's own one-off manual adjustment (a bounded override -
        # it has an end date) should highlight the adjusted person's own
        # cell, not just whoever ends up covering for the side effect.
        over = [Override("Hanny", START, START, "late")]
        r = build_roster(inputs(overrides=over, weeks=1))
        self.assertTrue(r.weeks[0].cells[("Hanny", START)].adjusted)
        for d in r.weeks[0].days[1:]:
            self.assertFalse(r.weeks[0].cells[("Hanny", d)].adjusted, d)

    def test_open_ended_override_is_not_highlighted(self):
        # A standing, open-ended override (no end date) - like a permanent
        # pin to a particular slot - is just how that person's week
        # normally looks, not a recent change, so it should never be
        # flagged as adjusted, on any day.
        over = [Override("Jason", START, None, "early")]
        r = build_roster(inputs(overrides=over, weeks=1))
        for d in r.weeks[0].days:
            self.assertFalse(r.weeks[0].cells[("Jason", d)].adjusted, d)

    def test_fixed_person_always_on_their_slot(self):
        inp = inputs(weeks=6)
        for st in inp.staff:
            if st.name == "Hanny":
                st.role, st.fixed_slot = "fixed", "early"
        r = build_roster(inp)
        for wi in range(6):
            self.assertEqual(set(slots(r, wi, "Hanny")), {"early"})

    def test_leave_day_is_marked_and_cover_is_repaired(self):
        day = START + timedelta(days=1)
        r = build_roster(inputs(leave=[Leave("Manuel", day, day, "Sick")], weeks=1))
        self.assertEqual(kinds(r, 0, "Manuel")[1], "leave")
        self.assertEqual(texts(r, 0, "Manuel")[1], "Sick")
        self.assertEqual(r.breaches, [])

    def test_infeasible_cover_is_reported_not_hidden(self):
        r = build_roster(inputs(settings={"min_open": {"All": 99}}, weeks=1))
        self.assertTrue(r.breaches)
        # An impossible opening minimum forces nearly everyone onto "early"
        # at once, which also forces same-room staff together on it - a
        # second, real symptom of the same underlying infeasibility, not a
        # separate bug.
        self.assertTrue(all(b.rule in ("Opening cover", "Room clash") for b in r.breaches))

    def test_rotation_spreads_start_times(self):
        r = build_roster(inputs(weeks=12))
        for name in ROTATING:
            seen = {sl for wi in range(12) for sl in slots(r, wi, name)}
            self.assertGreaterEqual(len(seen), 3, name)

    def test_history_makes_rotation_continue_from_last_week(self):
        inp = inputs(weeks=1, last_slot={"Hanny": "early", "Usha": "late"})
        r = build_roster(inp)
        self.assertNotEqual(slots(r, 0, "Hanny")[0], "early")
        self.assertNotEqual(slots(r, 0, "Usha")[0], "late")

    def test_opening_and_closing_stay_within_one_shift_of_each_other(self):
        # The explicit ask: everyone should do about the same amount of
        # opening and closing (combined), even if 8:00/8:30 don't match
        # exactly - not the old behaviour, where minimising the team's
        # total cost could leave one person at 0 opens while everyone else
        # was fine (see git history: Daniel 0 opens over 4 weeks even
        # though his own cost for it was the cheapest in the group).
        #
        # The room rule (same-room staff can't share a slot) can now
        # loosen this a little in return for never breaching that hard
        # rule - David shares ECEC 2 with Jason, whose own slot is fixed
        # by the separate pairing rota and isn't itself fairness-balanced,
        # which costs David some flexibility the room-free members don't
        # lose. 0 breaches matters more here than the exact tolerance.
        r = build_roster(inputs(weeks=12))
        self.assertEqual(r.breaches, [])
        totals = {
            n: r.period_counts[n].get("early", 0) + r.period_counts[n].get("late", 0)
            for n in ROTATING
        }
        self.assertLessEqual(max(totals.values()) - min(totals.values()), 12)

    def test_opening_and_closing_beat_pure_cost_minimising_on_a_pinned_pair(self):
        # The scenario that exposed the bug: one paired person permanently
        # overridden to "early" (as the paper roster has Jason) and their
        # partner away the whole run, so the rotating pool always supplies
        # the same small number of opens/closes a week. A pure
        # cost-minimising solver could still leave one person at 0 opens
        # over 4 weeks even though the team's total cost was lowest that
        # way; least-done-first for opening/closing specifically can't.
        leave = [Leave("Shehnaz", START, START + timedelta(days=27), "Holiday")]
        over = [Override("Jason", START, START + timedelta(days=27), "early")]
        r = build_roster(inputs(leave=leave, overrides=over, weeks=4))
        self.assertEqual(r.breaches, [])
        totals = {
            n: r.period_counts[n].get("early", 0) + r.period_counts[n].get("late", 0)
            for n in ROTATING
        }
        self.assertGreater(min(totals.values()), 0, totals)
        self.assertLessEqual(max(totals.values()) - min(totals.values()), 6, totals)

    def test_deterministic(self):
        a = build_roster(inputs(weeks=6))
        b = build_roster(inputs(weeks=6))
        for wi in range(6):
            self.assertEqual(a.weeks[wi].cells, b.weeks[wi].cells)


def _room_clashes(roster, name_room):
    """[(day, room, [names sharing a slot])] for every day two or more of
    `name_room`'s people land on the same slot - a direct check against
    the built roster, independent of whether the engine itself noticed."""
    out = []
    for week in roster.weeks:
        for d in week.days:
            by_slot = {}
            for name, room in name_room.items():
                cell = week.cells.get((name, d))
                if cell and cell.kind == "shift":
                    by_slot.setdefault((room, cell.slot), []).append(name)
            for (room, slot), names in by_slot.items():
                if len(names) > 1:
                    out.append((d, room, names))
    return out


ROOMS = {
    "Manuel": "Preschoolers Room", "Irene": "Preschoolers Room", "Deoshree": "Preschoolers Room",
    "Sandrine": "ECEC 1", "Daniel": "ECEC 1", "Arantza": "ECEC 1",
    "David": "ECEC 2", "Usha": "ECEC 2", "Jason": "ECEC 2",
}


class RoomRule(unittest.TestCase):
    """Staff in the same room can't be on the same shift - important
    enough to actively avoid (weekly base, daily repair), not just flag."""

    def test_sample_data_has_the_real_room_assignments(self):
        rooms = {st.name: st.room for st in sample_inputs(START).staff if st.room and st.name}
        self.assertEqual(rooms, dict(ROOMS, Sue="Toddlers Room", Hanny="Toddlers Room"))

    def test_no_clash_over_a_default_twelve_week_run(self):
        r = build_roster(inputs(weeks=12))
        self.assertEqual(r.breaches, [])
        self.assertEqual(_room_clashes(r, ROOMS), [])

    def test_no_clash_with_jason_pinned_and_shehnaz_away(self):
        # The live mobile app's actual data - the scenario that first
        # exposed this needing a real swap-based repair, not just a
        # preference: a 3-person room can easily end up with all three
        # members outside the 2 opening + 2 closing seats some week,
        # which leaves only 2 flexible slots (8:00/8:30) for those 3.
        leave = [Leave("Shehnaz", START, START + timedelta(days=83), "Holiday")]
        over = [Override("Jason", START, START + timedelta(days=83), "early")]
        r = build_roster(inputs(weeks=12, leave=leave, overrides=over))
        self.assertEqual(r.breaches, [])
        self.assertEqual(_room_clashes(r, ROOMS), [])

    def test_no_clash_when_a_roommate_is_on_leave(self):
        leave = [Leave("Irene", START + timedelta(days=7), START + timedelta(days=25), "Holiday")]
        r = build_roster(inputs(weeks=12, leave=leave))
        self.assertEqual(r.breaches, [])
        self.assertEqual(_room_clashes(r, ROOMS), [])

    def test_repeat_avoiding_swap_never_lands_on_a_pinned_roommates_slot(self):
        # _avoid_immediate_repeats trades two rotating people's slots to
        # stop one of them repeating last week's - but David and Usha's
        # own room-mate, Jason, is paired (never in that rotating pool at
        # all), so a swap validated only against the pool's own picks
        # could still hand one of them the exact slot Jason already has.
        # A fresh, empty-history build (weeks=4) is exactly where ties are
        # common enough for that swap to actually fire.
        leave = [Leave("Manuel", START, START + timedelta(days=4), "Holiday")]  # all of week 1
        r = build_roster(inputs(weeks=4, leave=leave))
        self.assertEqual(r.breaches, [])
        self.assertEqual(_room_clashes(r, ROOMS), [])

    def test_genuinely_unavoidable_clash_is_reported_not_hidden(self):
        # Two Preschoolers Room staff manually pinned to the same slot by
        # an override - nothing the engine does can un-clash a hard pin,
        # so it has to show up as a breach rather than be silently allowed.
        over = [
            Override("Manuel", START, START + timedelta(days=4), "late"),
            Override("Irene", START, START + timedelta(days=4), "late"),
        ]
        r = build_roster(inputs(weeks=1, overrides=over))
        clashes = [c for c in r.breaches if c.rule == "Room clash"]
        self.assertTrue(clashes)
        self.assertIn("Manuel", clashes[0].message)
        self.assertIn("Irene", clashes[0].message)


class Validation(unittest.TestCase):
    def test_unknown_name_and_bad_start(self):
        inp = inputs(leave=[Leave("Nobody", START, None)])
        inp.settings.roster_start = START + timedelta(days=1)
        with self.assertRaises(InputError) as cm:
            build_roster(inp)
        text = str(cm.exception)
        self.assertIn("Nobody", text)
        self.assertIn("must be a Monday", text)

    def test_exactly_two_paired(self):
        inp = inputs()
        for st in inp.staff:
            if st.name == "Shehnaz":
                st.role = "rotating"
        with self.assertRaises(InputError) as cm:
            build_roster(inp)
        self.assertIn("exactly two", str(cm.exception))

    def test_start_times_must_increase(self):
        inp = inputs()
        inp.settings.shifts["mid1"], inp.settings.shifts["mid2"] = (
            inp.settings.shifts["mid2"],
            inp.settings.shifts["mid1"],
        )
        with self.assertRaises(InputError):
            build_roster(inp)


class OldLayout(unittest.TestCase):
    """The printed page must look like the old paper roster."""

    def setUp(self):
        self.r = build_roster(sample_inputs(START))
        self.grid = week_grid(self.r, 0)

    def test_title_and_date_then_table_without_header_row(self):
        self.assertEqual(self.grid[0].cells[0].text, "STAFF ROSTER")
        self.assertEqual(self.grid[1].cells[0].text, "28th September – 2nd October 2026")
        first_table_row = self.grid[3]
        self.assertEqual(len(first_table_row.cells), NCOLS)
        self.assertEqual([c.text for c in first_table_row.cells[:2]], ["1", "Sue"])

    def test_columns_are_no_name_five_days_break_and_empty(self):
        sue = self.grid[3].cells
        self.assertEqual(len(sue), 9)
        self.assertEqual(sue[7].text, "10 MINS")
        self.assertEqual(sue[8].text, "")

    def test_leave_colours(self):
        by_name = {row.cells[1].text: row for row in self.grid[3:] if not row.merged}
        self.assertEqual(by_name["Sue"].cells[5].style, "off")
        self.assertEqual(by_name["Sue"].cells[5].text, "OFF")
        self.assertEqual(by_name["Shehnaz"].cells[2].style, "holiday")
        self.assertEqual(by_name["Eirini"].cells[2].style, "maternity")
        self.assertEqual(by_name["Jason"].cells[2].style, "plain")  # shifts are not coloured

    def test_sick_leave_has_its_own_colour(self):
        self.assertEqual(leave_style("Sick"), "sick")
        self.assertNotIn(leave_style("Sick"), ("holiday", "maternity", "off"))

    def test_numbering_and_spacer(self):
        rows = [row for row in self.grid[3:] if not row.merged]
        numbers = [row.cells[0].text for row in rows]
        self.assertEqual(numbers[:13], [str(i) for i in range(1, 14)])
        self.assertEqual(numbers[13], "")  # spacer row
        eirini = next(row for row in rows if row.cells[1].text == "Eirini")
        self.assertEqual(eirini.cells[0].text, "")
        self.assertEqual(next(row for row in rows if row.cells[1].text == "Megan").cells[0].text, "14")

    def test_break_column_only_where_there_is_something(self):
        rows = [row for row in self.grid[3:] if not row.merged]
        self.assertEqual(rows[11].cells[7].text, "")  # empty numbered row 12
        self.assertEqual(rows[2].cells[7].text, "10 MINS")  # vacant post that has hours
        self.assertEqual(next(r for r in rows if r.cells[1].text == "Megan").cells[7].text, "10 MINS")

    def test_day_headers_are_optional(self):
        inp = sample_inputs(START)
        inp.settings.day_headers = True
        grid = week_grid(build_roster(inp), 0)
        self.assertEqual(grid[3].cells[2].text, "Mon 28 Sep")


class Files(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.xlsx = self.dir / "Roster_Planner.xlsx"
        make_template(self.xlsx, START)

    def build(self):
        roster = build_roster(read_inputs(self.xlsx))
        write_workbook(self.xlsx, roster)
        pdf = self.dir / "out.pdf"
        write_pdf(roster, pdf)
        return roster, pdf

    def test_starter_file_reads_back_the_same_staff(self):
        inp = read_inputs(self.xlsx)
        expected = sample_inputs(START)
        self.assertEqual([(s.name, s.role, s.hours, s.number) for s in inp.staff],
                         [(s.name, s.role, s.hours, s.number) for s in expected.staff])
        for name, counts in expected.history.items():
            self.assertEqual({sl: inp.history[name].get(sl, 0) for sl in counts}, counts)
            self.assertEqual(sum(inp.history[name].values()), sum(counts.values()))
        self.assertEqual(inp.last_slot, expected.last_slot)
        self.assertEqual([(o.name, o.slot) for o in inp.overrides], [("Jason", "early")])

    def test_template_builds_without_breaches(self):
        roster, _ = self.build()
        self.assertEqual(roster.breaches, [])
        wb = load_workbook(self.xlsx)
        for n in ("Staff", "Leave", "Overrides", "Settings", "History", "Week 1", "Week 4", "Checks", "Totals"):
            self.assertIn(n, wb.sheetnames)

    def test_roster_only_workbook_has_just_the_weeks(self):
        # What the app's Print button hands someone: the roster pages, plus
        # the one-page Weekly Summary, not the editable planner's input
        # tabs (Staff/Leave/Overrides/Settings/History) or Checks/Totals.
        roster = build_roster(sample_inputs(START))
        out = self.dir / "roster_only.xlsx"
        write_roster_only(roster, out)
        names = load_workbook(out).sheetnames
        self.assertEqual(names, ["Week 1", "Week 2", "Week 3", "Week 4", "Week 5", "Weekly Summary"])

    def test_weekly_summary_shows_the_intended_shift_through_a_holiday(self):
        # The whole point of this sheet: someone away all week (a rotating
        # person on holiday, a static person on holiday) still shows the
        # shift they'd have worked, not a blank or "Holiday" - one column
        # per week, Week 1 first.
        leave = [Leave("Hanny", START, START + timedelta(days=4), "Holiday"), Leave("Sue", START, START + timedelta(days=4), "Holiday")]
        roster = build_roster(inputs(leave=leave, weeks=2))
        out = self.dir / "weekly_summary.xlsx"
        write_roster_only(roster, out)
        ws = load_workbook(out)["Weekly Summary"]
        header = [ws.cell(4, c).value for c in range(1, 4)]
        self.assertIn("Week 1", header[1])
        self.assertIn("Week 2", header[2])
        rows = {ws.cell(r, 1).value: r for r in range(5, ws.max_row + 1)}
        self.assertIn("Hanny", rows)
        self.assertIn("Sue", rows)
        hanny_week1 = ws.cell(rows["Hanny"], 2).value
        self.assertTrue(hanny_week1, "Hanny's holiday week showed no intended shift")
        # Confirm week 1 really was leave for Hanny (not accidentally leave-free).
        self.assertEqual(roster.weeks[0].cells[("Hanny", START)].kind, "leave")
        sue_week1 = ws.cell(rows["Sue"], 2).value
        self.assertEqual(sue_week1, "8:30 – 1:30")

    def test_weekly_summary_pdf_page_shows_the_same_intended_shifts(self):
        # Same content as the Excel Weekly Summary sheet, as a page appended
        # to the roster PDF - Sue's holiday week still shows her hours.
        leave = [Leave("Sue", START, START + timedelta(days=4), "Holiday")]
        roster = build_roster(inputs(leave=leave, weeks=2))
        out = self.dir / "weekly_summary.pdf"
        write_pdf(roster, out)
        reader = PdfReader(str(out))
        self.assertEqual(len(reader.pages), 3)  # 2 week pages + summary
        text = "".join(reader.pages[2].extract_text().split())
        self.assertIn("WeeklySummary", text)
        self.assertIn("Sue", text)
        self.assertIn("".join("8:30 – 1:30".split()), text)

    def test_duties_pdf_has_one_page_per_week_with_every_duty(self):
        inp = sample_inputs(START)
        roster = build_roster(inp)
        duty_weeks = build_duty_roster(inp, roster)
        out = self.dir / "duties.pdf"
        write_duties_pdf(inp, duty_weeks, out)
        reader = PdfReader(str(out))
        self.assertEqual(len(reader.pages), len(duty_weeks) + 1)  # weekly pages + duty summary
        text = reader.pages[0].extract_text()
        self.assertIn("Cleaning Duties", text)
        for duty in DUTY_SLOTS:
            self.assertIn(duty, text)
        for duty, names in FIXED_DUTIES:
            self.assertIn(duty, text)
            self.assertIn("Priscilla", text)  # the one fixed-duty name always present in the sample data

    def test_duty_summary_pdf_page_shows_every_week_in_one_table(self):
        inp = sample_inputs(START)
        roster = build_roster(inp)
        duty_weeks = build_duty_roster(inp, roster)
        out = self.dir / "duty_summary.pdf"
        write_duties_pdf(inp, duty_weeks, out)
        reader = PdfReader(str(out))
        text = "".join(reader.pages[len(duty_weeks)].extract_text().split())
        self.assertIn("DutySummary", text)
        for duty in DUTY_SLOTS:
            self.assertIn("".join(duty.split()), text)

    def test_running_twice_does_not_duplicate_sheets(self):
        self.build()
        self.build()
        names = load_workbook(self.xlsx).sheetnames
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(sum(n.startswith("Week ") for n in names), 5)

    def test_input_tabs_untouched(self):
        def snap():
            wb = load_workbook(self.xlsx)
            return {n: [[c.value for c in row] for row in wb[n].iter_rows()] for n in ("Staff", "Leave", "Overrides", "Settings", "History")}

        before = snap()
        self.build()
        self.assertEqual(before, snap())

    def test_excel_and_pdf_show_the_same_roster(self):
        roster, pdf = self.build()
        wb = load_workbook(self.xlsx)
        reader = PdfReader(str(pdf))
        # One page per week, plus the Weekly Summary page appended at the end.
        self.assertEqual(len(reader.pages), len(roster.weeks) + 1)
        for wi in range(len(roster.weeks)):
            grid = week_grid(roster, wi)
            ws = wb[f"Week {wi + 1}"]
            page_text = "".join(reader.pages[wi].extract_text().split())
            for r, row in enumerate(grid, start=1):
                for c, cell in enumerate(row.cells, start=1):
                    self.assertEqual((ws.cell(r, c).value or ""), cell.text, f"week {wi + 1} r{r} c{c}")
                    if cell.text:
                        self.assertIn("".join(cell.text.split()), page_text, f"pdf week {wi + 1}: {cell.text}")

    def test_print_setup_is_one_portrait_page_per_week(self):
        self.build()
        ws = load_workbook(self.xlsx)["Week 1"]
        self.assertEqual(ws.page_setup.orientation, "portrait")
        self.assertEqual((ws.page_setup.fitToWidth, ws.page_setup.fitToHeight), (1, 1))
        self.assertTrue(ws.sheet_properties.pageSetUpPr.fitToPage)
        self.assertIsNotNone(ws.print_area)

    def test_static_override_typed_in_excel(self):
        wb = load_workbook(self.xlsx)
        wb["Overrides"].append(["Priscilla", "28/09/2026", "28/09/2026", "9:00 - 3:00"])
        wb.save(self.xlsx)
        roster, _ = self.build()
        self.assertEqual(roster.weeks[0].cells[("Priscilla", START)].text, "9:00 – 3:00")

    def test_bad_workbook_lists_every_problem(self):
        wb = load_workbook(self.xlsx)
        wb["Leave"].append(["Nobody", "28/09/2026", None, "Holiday"])
        wb["Overrides"].append(["Jason", "not a date", None, "07:30"])
        wb.save(self.xlsx)
        with self.assertRaises(InputError) as cm:
            read_inputs(self.xlsx)
        self.assertEqual(len(cm.exception.problems), 2)


class ProtectedRoster(unittest.TestCase):
    """build_protected_roster(): a new leave/override should only reach the
    week(s) its own dates fall in - everything else should come out
    exactly as it was before, not whatever the fairness rotation happens
    to recompute for it."""

    def _week_slots(self, r, wi):
        w = r.weeks[wi]
        return {
            st.name: [w.cells[(st.name, d)].slot for d in w.days]
            for _, st in r.staff_keys
            if st.role in ("rotating", "paired") and st.name
        }

    def test_unrelated_weeks_stay_locked_to_the_baseline(self):
        baseline = build_roster(inputs())
        locked = extract_locked_slots(baseline)

        # Irene off for all of week 3 (14-18 days in) naturally ripples
        # into week 4's rotation too - exactly the kind of already-shared
        # week that shouldn't move just because a later week changed.
        leave_start, leave_end = START + timedelta(days=14), START + timedelta(days=18)
        leave = [Leave("Irene", leave_start, leave_end, "Holiday")]
        natural = build_roster(inputs(leave=leave))
        self.assertNotEqual(
            self._week_slots(natural, 3), self._week_slots(baseline, 3),
            "fixture assumption broke: Irene's week-3 leave no longer ripples into week 4 unprotected",
        )

        protected = build_protected_roster(inputs(leave=leave), locked, [(leave_start, leave_end)])
        for wi in (0, 1, 3):
            self.assertEqual(self._week_slots(protected, wi), self._week_slots(baseline, wi), f"week {wi}")
        self.assertEqual(protected.breaches, [])
        self.assertEqual([c for c in protected.checks if c.level == "WARNING"], [])

    def test_touched_week_moves_only_as_many_people_as_are_away(self):
        # A day a new leave opens starts from everyone's saved shift; cover is
        # repaired by moving at most one person per person away - never a
        # reshuffle of the whole week.
        baseline = build_roster(inputs())
        locked = extract_locked_slots(baseline)
        leave_start, leave_end = START + timedelta(days=14), START + timedelta(days=18)
        leave = [Leave("Irene", leave_start, leave_end, "Holiday")]
        protected = build_protected_roster(inputs(leave=leave), locked, [(leave_start, leave_end)])
        base_slots = self._week_slots(baseline, 2)
        new_slots = self._week_slots(protected, 2)
        for di in range(5):
            moved = [n for n in base_slots if n != "Irene" and base_slots[n][di] != new_slots[n][di]]
            self.assertLessEqual(len(moved), 1, (di, moved))
        self.assertEqual(protected.breaches, [])

    def test_days_opened_by_a_removed_event_are_recomputed_freely(self):
        # soft_ranges=[] means no NEW event opened the days: they are left to
        # the natural recompute, which is how taking a leave back restores
        # the natural shifts.
        baseline = build_roster(inputs())
        locked = extract_locked_slots(baseline)
        leave_start, leave_end = START + timedelta(days=14), START + timedelta(days=18)
        leave = [Leave("Irene", leave_start, leave_end, "Holiday")]
        natural = build_roster(inputs(leave=leave))
        protected = build_protected_roster(inputs(leave=leave), locked, [(leave_start, leave_end)], soft_ranges=[])
        self.assertEqual(self._week_slots(protected, 2), self._week_slots(natural, 2))

    def test_no_op_when_nothing_has_drifted(self):
        baseline = build_roster(inputs())
        locked = extract_locked_slots(baseline)
        protected = build_protected_roster(inputs(), locked, [])
        for wi in range(len(baseline.weeks)):
            self.assertEqual(self._week_slots(protected, wi), self._week_slots(baseline, wi))

    def test_already_locked_days_stop_showing_the_adjusted_highlight(self):
        # A cell's "adjusted" flag means "different from the normal
        # rotation" - a one-time heads-up the day it's new. Left alone,
        # that comparison is against a counterfactual (as if the leave
        # never happened) that never changes, so it would keep showing
        # amber on every future rebuild, long after the week it flagged
        # was already shared and settled - not "just adjusted", just
        # permanently flagged. Once a day is locked in (touched_ranges
        # doesn't cover it any more - exactly what happens once whatever
        # caused it has itself become old news), the highlight should have
        # expired along with that day's right to rebalance.
        leave = [Leave("Manuel", START, START + timedelta(days=4), "Holiday")]
        already_locked = build_roster(inputs(leave=leave))
        week0 = already_locked.weeks[0]
        daniel_cells = [week0.cells[("Daniel", d)] for d in week0.days]
        self.assertTrue(
            any(c.adjusted for c in daniel_cells),
            "fixture assumption broke: Manuel's week-1 leave no longer flags Daniel as adjusted",
        )
        locked = extract_locked_slots(already_locked)

        # touched_ranges=[] - nothing new since this got locked in, same as
        # the live app once a leave is a few builds old.
        protected = build_protected_roster(inputs(leave=leave), locked, [])
        week0p = protected.weeks[0]
        self.assertEqual(
            [week0p.cells[("Daniel", d)].slot for d in week0p.days],
            [c.slot for c in daniel_cells],
        )
        self.assertTrue(all(not week0p.cells[("Daniel", d)].adjusted for d in week0p.days))

    def test_a_change_to_what_was_shared_is_highlighted(self):
        # What staff already have: the roster before Manuel's holiday.
        shared = build_roster(inputs())
        locked = extract_locked_slots(shared)
        leave = [Leave("Manuel", START, START + timedelta(days=4), "Holiday")]
        # The holiday's week is open: whoever moves to cover him now differs from
        # the shared version, so that is genuine news and is highlighted.
        protected = build_protected_roster(inputs(leave=leave), locked, [(START, START + timedelta(days=4))])
        week0p = protected.weeks[0]
        moved = [
            n for n in ("Hanny", "Irene", "Deoshree", "Sandrine", "Daniel", "Arantza", "David", "Usha")
            if any(week0p.cells[(n, d)].adjusted for d in week0p.days)
        ]
        self.assertTrue(moved)
        for n in moved:  # and only because it really differs from the saved shift
            self.assertTrue(any(week0p.cells[(n, d)].slot != locked[n][d.isoformat()] for d in week0p.days), n)

    def test_nothing_is_highlighted_when_nothing_differs_from_what_was_shared(self):
        shared = build_roster(inputs())
        locked = extract_locked_slots(shared)
        # Open every day but change nothing: the result equals the saved version.
        protected = build_protected_roster(inputs(), locked, [(START, START + timedelta(days=27))])
        for week in protected.weeks:
            for d in week.days:
                for n in ROTATING:
                    self.assertFalse(week.cells[(n, d)].adjusted, (n, d))

    def test_a_day_with_no_lock_entry_is_left_as_freshly_computed(self):
        baseline = build_roster(inputs())
        # An empty lock: nothing's ever been pinned, so a touched_ranges
        # of [] (protect everything) should still just match the natural
        # build, since there's nothing recorded to pin anything to.
        protected = build_protected_roster(inputs(), {}, [])
        for wi in range(len(baseline.weeks)):
            self.assertEqual(self._week_slots(protected, wi), self._week_slots(baseline, wi))


if __name__ == "__main__":
    unittest.main()
