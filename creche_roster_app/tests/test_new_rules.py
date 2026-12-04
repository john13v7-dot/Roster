"""The newer scheduling rules, which apply from Settings.new_rules_start
(9 Nov 2026): strict cover (8:00 covers a missing opener, 8:30 a missing
closer), the 8:00 / 8:30 age-group mix, and a rolling 9-week fairness
window. Weeks before that date must come out exactly as they always have."""

import dataclasses
import unittest
from collections import Counter
from datetime import date, timedelta

from creche_roster.duties import _weekly_slot
from creche_roster.engine import build_roster
from creche_roster.models import Leave
from creche_roster.sample import sample_inputs

NEW = date(2026, 11, 9)
ROT = ["Hanny", "Manuel", "Irene", "Deoshree", "Sandrine", "Daniel", "Arantza", "David", "Usha"]
YOUNGER = {"Hanny", "Manuel", "Irene", "Deoshree"}
OLDER = {"Sandrine", "Daniel", "Arantza", "David", "Usha"}


def inputs(start=NEW, weeks=12, leave=(), new_start=NEW):
    inp = sample_inputs(start)
    inp.settings = dataclasses.replace(inp.settings, weeks=weeks, new_rules_start=new_start)
    # Shehnaz's open-ended holiday and Eirini's leave are part of the sample;
    # keep only what a test names so the week is a normal one.
    inp.leave = [lv for lv in inp.leave if lv.name == "Eirini"] + list(leave)
    inp.overrides = []
    return inp


def week_slot(roster, wi, name):
    return _weekly_slot_from_cells(roster.weeks[wi], name)


def _weekly_slot_from_cells(week, name):
    slots = [week.cells[(name, d)].slot for d in week.days if week.cells[(name, d)].kind == "shift"]
    return Counter(slots).most_common(1)[0][0] if slots else None


class OlderWeeksUnchanged(unittest.TestCase):
    def test_weeks_before_the_start_date_are_built_exactly_as_before(self):
        start = date(2026, 10, 12)
        old = build_roster(inputs(start, 5, new_start=None))
        mixed = build_roster(inputs(start, 5, new_start=NEW))
        for wi in range(4):  # 12 Oct .. 2 Nov
            for n in ROT + ["Jason", "Shehnaz"]:
                self.assertEqual(
                    [old.weeks[wi].cells[(n, d)].text for d in old.weeks[wi].days],
                    [mixed.weeks[wi].cells[(n, d)].text for d in mixed.weeks[wi].days],
                    (wi, n),
                )


class NewRulesFairnessAndMix(unittest.TestCase):
    def setUp(self):
        self.inp = inputs()
        self.roster = build_roster(self.inp)

    def test_cover_and_room_rules_hold_for_every_week(self):
        self.assertEqual([c for c in self.roster.checks if c.level == "BREACH"], [])

    def test_each_mid_group_has_a_younger_and_an_older_person(self):
        self.assertEqual([c for c in self.roster.checks if c.rule == "Age-group mix"], [])
        for wi, week in enumerate(self.roster.weeks):
            for mid in ("mid1", "mid2"):
                group = [n for n in ROT if week_slot(self.roster, wi, n) == mid]
                if len(group) >= 2:
                    self.assertTrue(YOUNGER & set(group), (wi, mid, group))
                    self.assertTrue(OLDER & set(group), (wi, mid, group))

    def test_openings_and_closings_are_shared_evenly_over_nine_weeks(self):
        for start in range(0, 4):
            window = range(start, start + 9)
            opens = Counter(week_slot(self.roster, wi, n) == "early" and n for wi in window for n in ROT)
            closes = Counter(week_slot(self.roster, wi, n) == "late" and n for wi in window for n in ROT)
            for n in ROT:
                # David and Usha share a room with Jason, so some of their seats
                # are blocked by design; everyone else stays within one of each other.
                if n not in ("David", "Usha"):
                    self.assertTrue(1 <= opens[n] <= 3, (start, n, opens[n]))
                    self.assertTrue(1 <= closes[n] <= 3, (start, n, closes[n]))

    def test_two_openers_and_two_closers_every_week(self):
        for wi in range(12):
            self.assertEqual(sum(week_slot(self.roster, wi, n) == "early" for n in ROT), 2)
            self.assertEqual(sum(week_slot(self.roster, wi, n) == "late" for n in ROT), 2)

    def test_prior_weeks_count_towards_fairness(self):
        # Everyone but Hanny opened in each of the last 8 weeks: she is owed.
        inp = inputs(weeks=1)
        inp.prior_slots = {n: ["early"] * 8 for n in ROT if n != "Hanny"}
        inp.prior_slots["Hanny"] = ["mid1"] * 8
        r = build_roster(inp)
        self.assertEqual(week_slot(r, 0, "Hanny"), "early")


class StrictCover(unittest.TestCase):
    def test_the_8_00_person_covers_a_missing_opener(self):
        base = build_roster(inputs(weeks=1))
        opener = next(n for n in ROT if week_slot(base, 0, n) == "early")
        away = NEW + timedelta(days=1)
        r = build_roster(inputs(weeks=1, leave=[Leave(opener, away, away, "Sick")]))
        moved = [n for n in ROT if r.weeks[0].cells[(n, away)].slot == "early" and week_slot(base, 0, n) != "early"]
        self.assertEqual(len(moved), 1)
        self.assertEqual(week_slot(base, 0, moved[0]), "mid1")
        self.assertEqual([c for c in r.checks if c.rule == "Cover (last resort)"], [])

    def test_a_whole_week_gap_is_covered_in_consecutive_blocks(self):
        # Five days of cover are split into blocks of at most three consecutive
        # days; nobody covers Mon, Wed and Fri.
        base = build_roster(inputs(weeks=1))
        opener = next(n for n in ROT if week_slot(base, 0, n) == "early")
        r = build_roster(inputs(weeks=1, leave=[Leave(opener, NEW, NEW + timedelta(days=4), "Sick")]))
        days_of = {}
        for i, d in enumerate(r.weeks[0].days):
            for n in ROT:
                if r.weeks[0].cells[(n, d)].slot == "early" and week_slot(base, 0, n) == "mid1":
                    days_of.setdefault(n, []).append(i)
        self.assertLessEqual(len(days_of), 3, days_of)
        for n, ds in days_of.items():
            self.assertEqual(ds, list(range(ds[0], ds[-1] + 1)), (n, ds))
            self.assertLessEqual(len(ds), 3, (n, ds))


if __name__ == "__main__":
    unittest.main()


class BankHoliday(unittest.TestCase):
    def test_a_closure_day_shows_its_label_for_everyone_and_raises_no_breach(self):
        inp = inputs(date(2026, 10, 26), 1, new_start=None)
        inp.settings = dataclasses.replace(inp.settings, closure_days={date(2026, 10, 26): "Bank Holiday"})
        inp.leave = []
        r = build_roster(inp)
        monday = date(2026, 10, 26)
        for key, st in r.staff_keys:
            if st.role in ("blank", "vacant"):
                continue
            self.assertEqual(r.weeks[0].cells[(key, monday)].text, "Bank Holiday", st.name)
        self.assertEqual([c for c in r.checks if c.level == "BREACH"], [])
        self.assertEqual([c for c in r.checks if c.rule == "Pairing policy"], [])
        # The rest of the week is still fully rostered.
        tuesday = date(2026, 10, 27)
        self.assertEqual(sum(r.weeks[0].cells[(n, tuesday)].slot == "early" for n in ROT + ["Jason", "Shehnaz"]), 3)


class JoiningTheRotation(unittest.TestCase):
    """A new person starts on fixed hours and joins the rotation on a set Monday."""

    def _inputs(self, start=date(2026, 10, 19), weeks=5, rotate_from=date(2026, 10, 26)):
        from creche_roster.models import Staff
        inp = inputs(start, weeks, new_start=NEW)
        inp.leave = []
        for st in inp.staff:
            if st.name == "Deoshree":
                st.room = "Toddlers Room"
        # the vacant post with hours becomes the newcomer
        post = next(st for st in inp.staff if st.role == "vacant" and st.note)
        post.name, post.role, post.room = "Alexandru", "rotating", "Preschoolers Room"
        post.start_date, post.rotate_from = date(2026, 10, 22), rotate_from
        return inp

    def test_fixed_hours_before_he_joins_then_rotates(self):
        r = build_roster(self._inputs())
        key = next(k for k, st in r.staff_keys if st.name == "Alexandru")
        week3, week4 = r.weeks[0], r.weeks[1]
        thu = date(2026, 10, 22)
        self.assertEqual(week3.cells[(key, thu)].text, "8:30 – 5:30")
        self.assertEqual(week3.cells[(key, date(2026, 10, 19))].text, "Not yet started")
        self.assertEqual(week3.cells[(key, thu)].kind, "static")
        slot = week_slot(r, 1, "Alexandru")
        self.assertIn(slot, ("early", "mid1", "mid2", "late"))
        self.assertEqual([c for c in r.checks if c.level == "BREACH"], [])

    def test_starting_the_rotation_does_not_move_the_weeks_before_it(self):
        base = build_roster(inputs(date(2026, 10, 19), 1, new_start=None))
        mine = build_roster(self._inputs(weeks=1))
        for n in ROT:
            if n == "Deoshree":
                continue  # her room changed, nothing else about her week
            self.assertEqual(week_slot(base, 0, n), week_slot(mine, 0, n), n)

    def test_he_joins_at_the_team_average_not_most_owed(self):
        inp = self._inputs(date(2026, 10, 12), 8)
        r = build_roster(inp)
        seats = Counter()
        for wi in range(3, 8):
            slot = week_slot(r, wi, "Alexandru")
            seats[slot] += 1
        # He is not handed every opening and closing at once.
        self.assertLessEqual(seats["early"] + seats["late"], 3, seats)

    def test_window_with_ten_rotating_staff_is_five_weeks(self):
        from creche_roster.engine import auto_fairness_weeks
        self.assertEqual(auto_fairness_weeks(10, 2, 2), 5)
        self.assertEqual(auto_fairness_weeks(9, 2, 2), 9)
        self.assertEqual(auto_fairness_weeks(8, 2, 2), 4)


class SharedDuty(unittest.TestCase):
    def test_eleven_people_eleven_duties_each_does_one(self):
        # Bins and Back Garden are now two duties, so 11 people fill 11
        # duties one each; nothing needs sharing until there is a 12th.
        from creche_roster.duties import DUTY_SLOTS, build_duty_roster, duty_pool
        inp = inputs(date(2026, 11, 9), 6, new_start=NEW)
        inp.leave = []
        for st in inp.staff:
            if st.name == "Deoshree":
                st.room = "Toddlers Room"
        post = next(st for st in inp.staff if st.role == "vacant" and st.note)
        post.name, post.role, post.room = "Alexandru", "rotating", "Preschoolers Room"
        post.start_date = date(2026, 10, 22)
        r = build_roster(inp)
        self.assertEqual(len(duty_pool(inp)), 11)
        weeks = build_duty_roster(inp, r)
        for w in weeks:
            by = {a["duty"]: a["people"] for a in w["assignments"] if a["duty"] in DUTY_SLOTS}
            self.assertFalse([d for d, p in by.items() if len(p) == 2], by)
            everyone = [n for p in by.values() for n in p]
            self.assertEqual(len(everyone), len(set(everyone)))  # nobody does two
            self.assertLessEqual(len(w["unfilled"]), 1)  # only if the strict Bins / Back Garden shift is not there


class DisplayOrder(unittest.TestCase):
    def test_moving_a_row_changes_only_where_it_shows(self):
        a = inputs(date(2026, 10, 19), 3, new_start=None)
        b = inputs(date(2026, 10, 19), 3, new_start=None)
        names = [st.name for st in b.staff]
        i, j = names.index("Deoshree"), names.index("Usha")
        b.staff[i].display_order, b.staff[j].display_order = j, i
        ra, rb = build_roster(a), build_roster(b)
        shown = [st.name for _, st in rb.staff_keys]
        self.assertLess(shown.index("Usha"), shown.index("Deoshree"))
        self.assertEqual(shown.index("Usha"), names.index("Deoshree"))
        for wi in range(3):
            for n in ROT:
                self.assertEqual(week_slot(ra, wi, n), week_slot(rb, wi, n), (wi, n))


class MovedOffDay(unittest.TestCase):
    def test_a_fixed_hours_persons_off_day_can_move_within_a_week(self):
        from creche_roster.models import Override
        inp = inputs(date(2026, 10, 19), 1, new_start=None)
        inp.leave = []
        sue = next(st for st in inp.staff if st.name == "Sue")
        thu, wed = date(2026, 10, 22), date(2026, 10, 21)
        inp.overrides = [Override("Sue", thu, thu, text="8:30 – 1:30"), Override("Sue", wed, wed, text="OFF")]
        r = build_roster(inp)
        key = next(k for k, st in r.staff_keys if st.name == "Sue")
        cells = r.weeks[0].cells
        self.assertEqual(cells[(key, wed)].text, "OFF")
        self.assertEqual(cells[(key, wed)].kind, "leave")
        self.assertEqual(cells[(key, thu)].text, "8:30 – 1:30")
        self.assertEqual(cells[(key, thu)].kind, "static")
        self.assertEqual([c for c in r.checks if c.level == "BREACH"], [])


class OnlyTheMoverMoves(unittest.TestCase):
    """A staff change moves the person it is about, and nobody else."""

    START = date(2026, 10, 12)

    def _locked_baseline(self):
        from creche_roster.engine import extract_locked_slots
        base = inputs(self.START, 4, new_start=None)
        base.leave = []
        return base, extract_locked_slots(build_roster(base))

    def test_adding_a_person_moves_nobody_else(self):
        from creche_roster.engine import build_protected_roster
        base, locked = self._locked_baseline()
        inp = inputs(self.START, 4, new_start=None)
        inp.leave = []
        post = next(st for st in inp.staff if st.role == "vacant" and st.note)
        post.name, post.role, post.room = "Newcomer", "rotating", "Preschoolers Room"
        post.start_date = post.rotate_from = date(2026, 10, 19)
        whole = [(self.START, date(2026, 11, 6))]
        r = build_protected_roster(inp, locked, [], None, {"Newcomer"}, whole)
        ref = build_roster(base)
        for wi in range(4):
            for n in ROT:
                self.assertEqual(week_slot(r, wi, n), week_slot(ref, wi, n), (wi, n))
        self.assertIsNotNone(week_slot(r, 1, "Newcomer"))
        self.assertEqual([c for c in r.checks if c.level == "BREACH" and c.rule != "Opening cover"], [])

    def test_a_room_move_moves_only_the_person_who_moved(self):
        from creche_roster.engine import build_protected_roster
        base, locked = self._locked_baseline()
        inp = inputs(self.START, 4, new_start=None)
        inp.leave = []
        mover = next(st for st in inp.staff if st.name == "Deoshree")
        mover.prev_room, mover.room, mover.room_from = mover.room, "Toddlers Room", date(2026, 10, 19)
        whole = [(self.START, date(2026, 11, 6))]
        r = build_protected_roster(inp, locked, [], None, {"Deoshree"}, whole)
        ref = build_roster(base)
        for wi in range(4):
            for n in ROT:
                if n != "Deoshree":
                    self.assertEqual(week_slot(r, wi, n), week_slot(ref, wi, n), (wi, n))
        # and the earlier week, before the room moved, is untouched for her too
        self.assertEqual(week_slot(r, 0, "Deoshree"), week_slot(ref, 0, "Deoshree"))
        self.assertEqual([c for c in r.checks if c.level == "BREACH"], [])


class CoverHighlight(unittest.TestCase):
    def test_cover_day_is_highlighted_even_when_nothing_changed_from_the_saved_week(self):
        from creche_roster.engine import build_protected_roster, extract_locked_slots
        inp = inputs(date(2026, 11, 9), 4, leave=[Leave("Arantza", date(2026, 11, 20), None, "Holiday")])
        base = build_roster(inp)
        locked = extract_locked_slots(base)
        # rebuild against its own lock: nothing differs from the saved version
        r = build_protected_roster(inp, locked, [])
        keys = {st.name: k for k, st in r.staff_keys}
        week = r.weeks[1]
        day = date(2026, 11, 20)
        flagged = [(n, week.cells[(k, day)].cover_for) for n, k in keys.items()
                   if (k, day) in week.cells and week.cells[(k, day)].adjusted]
        self.assertTrue(flagged, "someone covering Arantza on her first day away is highlighted")
        self.assertTrue(all(c == ["Arantza"] for _, c in flagged))
        # and not a single day is flagged where nobody is part-week away
        other = [(n, d) for n, k in keys.items() for d in r.weeks[0].days
                 if (k, d) in r.weeks[0].cells and r.weeks[0].cells[(k, d)].adjusted]
        self.assertEqual(other, [])


class OneAbsenceMovesLittle(unittest.TestCase):
    def test_a_day_off_does_not_reshuffle_anyone_who_cover_does_not_need(self):
        from creche_roster.engine import build_protected_roster, extract_locked_slots
        base_in = inputs(date(2026, 11, 9), 4)
        base = build_roster(base_in)
        locked = extract_locked_slots(base)
        keys = {st.name: k for k, st in base.staff_keys}
        day = date(2026, 11, 24)
        # someone on a middle shift (not an opener/closer) takes one day off
        who = next(n for n, k in keys.items()
                   if base.weeks[2].cells.get((k, day)) is not None
                   and base.weeks[2].cells[(k, day)].kind == "shift"
                   and base.weeks[2].cells[(k, day)].slot in ("mid1", "mid2")
                   and base_in.staff[[s.name for s in base_in.staff].index(n)].role == "rotating")
        leave = [Leave(who, day, day, "Holiday")]
        prot = build_protected_roster(inputs(date(2026, 11, 9), 4, leave=leave), locked, [(day, day)])
        moved = [n for n, k in keys.items() if n != who
                 and base.weeks[2].cells[(k, day)].kind == "shift"
                 and prot.weeks[2].cells[(k, day)].slot != base.weeks[2].cells[(k, day)].slot]
        self.assertEqual(moved, [], f"{who} off for a day moved {moved}")


class MixNotCheckedWhenSomeoneIsAway(unittest.TestCase):
    def test_no_age_group_warning_on_a_day_with_an_absence(self):
        inp = inputs(date(2026, 11, 9), 6, leave=[Leave("Daniel", date(2026, 11, 20), date(2026, 11, 23), "Holiday")])
        r = build_roster(inp)
        away_days = {date(2026, 11, 20), date(2026, 11, 23)}
        bad = [c for c in r.checks if c.rule == "Age-group mix" and c.day in away_days]
        self.assertEqual(bad, [])


class CoverColouringInvariant(unittest.TestCase):
    """The colour for "covering" must follow one rule, whatever the leave:
    a coloured day is a day someone is away, the person's slot then differs
    from the slot they hold on the days nobody is away, and every name shown
    is really away that day. A shift they hold on a normal day is never
    coloured (the Usha bug: covering 3 days made her normal Monday look odd)."""

    def check(self, leave, start=date(2026, 11, 9), weeks=4):
        from creche_roster.engine import build_protected_roster, extract_locked_slots
        base = build_roster(inputs(start, weeks))
        locked = extract_locked_slots(base)
        inp = inputs(start, weeks, leave=leave)
        ranges = [(l.start, l.end or start + timedelta(days=weeks * 7)) for l in leave]
        r = build_protected_roster(inp, locked, ranges)
        problems = []
        for wi, w in enumerate(r.weeks):
            away_names = {}
            for k, st in r.staff_keys:
                if st.role not in ("rotating", "paired") or not st.name:
                    continue
                for d in w.days:
                    c = w.cells[(k, d)]
                    if c.kind == "leave" and c.text not in ("Bank Holiday", "OFF"):
                        away_names.setdefault(d, set()).add(st.name)
            for k, st in r.staff_keys:
                if st.role not in ("rotating", "paired") or not st.name:
                    continue
                clean = [w.cells[(k, d)].slot for d in w.days
                         if w.cells[(k, d)].kind == "shift" and d not in away_names]
                for d in w.days:
                    c = w.cells[(k, d)]
                    if not c.cover_for:
                        continue
                    if d not in away_names:
                        problems.append((wi, st.name, d, "coloured on a day nobody is away"))
                    if clean and c.slot in clean:
                        problems.append((wi, st.name, d, "coloured but it is their normal shift"))
                    if not set(c.cover_for) <= away_names.get(d, set()):
                        problems.append((wi, st.name, d, "names someone who is not away"))
        return problems

    def test_usha_case_cover_days_outnumber_normal_days(self):
        leave = [Leave("Arantza", date(2026, 11, 9), date(2026, 11, 11), "Holiday"),
                 Leave("Irene", date(2026, 11, 9), date(2026, 11, 12), "Holiday")]
        self.assertEqual(self.check(leave), [])

    def test_assorted_leave_patterns(self):
        import itertools
        names = ["Hanny", "Manuel", "Irene", "Arantza", "Daniel", "David", "Usha", "Sandrine"]
        starts = [date(2026, 11, 9), date(2026, 11, 10), date(2026, 11, 16), date(2026, 11, 18)]
        lens = [0, 1, 3, 4]
        for i, (n1, n2) in enumerate(itertools.combinations(names, 2)):
            leave = [Leave(n1, starts[i % 4], starts[i % 4] + timedelta(days=lens[i % 4]), "Holiday"),
                     Leave(n2, starts[(i + 1) % 4], starts[(i + 1) % 4] + timedelta(days=lens[(i + 2) % 4]), "Holiday")]
            self.assertEqual(self.check(leave), [], leave)


class CoverColouringUshaCase(unittest.TestCase):
    def test_the_slot_held_on_normal_days_is_never_coloured(self):
        from creche_roster.engine import mark_cover
        base = build_roster(inputs(date(2026, 11, 9), 1))
        w = base.weeks[0]
        keys = {st.name: k for k, st in base.staff_keys}
        for n in ("Usha", "Irene", "Arantza"):
            for d in w.days:
                w.cells[(keys[n], d)].adjusted = False
        from creche_roster.models import Assignment
        # Irene away Mon-Thu, Arantza Mon-Wed; Usha closes Tue-Thu to cover,
        # and is on her normal mid2 on Mon and Fri.
        for d in w.days[:4]:
            w.cells[(keys["Irene"], d)] = Assignment("leave", text="Holiday")
        for d in w.days[:3]:
            w.cells[(keys["Arantza"], d)] = Assignment("leave", text="Holiday")
        for i, d in enumerate(w.days):
            w.cells[(keys["Usha"], d)] = Assignment("shift", "late" if i in (1, 2, 3) else "mid2", "x")
        mark_cover(base)
        flags = [w.cells[(keys["Usha"], d)].adjusted for d in w.days]
        self.assertEqual(flags, [False, True, True, True, False])
        self.assertEqual(w.cells[(keys["Usha"], w.days[1])].cover_for, ["Irene", "Arantza"])


class ManualAdjustmentStaysColoured(unittest.TestCase):
    def test_swap_and_adjust_shift_cells_are_coloured_and_say_why(self):
        from creche_roster.engine import build_protected_roster, extract_locked_slots
        from creche_roster.models import Override
        inp = inputs(date(2026, 11, 9), 2)
        base = build_roster(inp)
        locked = extract_locked_slots(base)
        d = date(2026, 11, 13)
        keys = {st.name: k for k, st in base.staff_keys}
        a, b = "Hanny", "Deoshree"
        sa = base.weeks[0].cells[(keys[a], d)].slot
        sb = base.weeks[0].cells[(keys[b], d)].slot
        self.assertNotEqual(sa, sb)
        ov = [Override(a, d, d, sb, note=f"swapped with {b}"), Override(b, d, d, sa, note=f"swapped with {a}")]
        # the swap is already saved into the lock, as it is after Apply
        locked[a][d.isoformat()] = sb
        locked[b][d.isoformat()] = sa
        r = build_protected_roster(dataclasses.replace(inp, overrides=ov), locked, [])
        ca, cb = r.weeks[0].cells[(keys[a], d)], r.weeks[0].cells[(keys[b], d)]
        self.assertEqual((ca.slot, cb.slot), (sb, sa))
        self.assertTrue(ca.adjusted and cb.adjusted)
        self.assertEqual(ca.note, f"swapped with {b}")
        # and an unrelated day of the same people is not coloured
        other = r.weeks[0].cells[(keys[a], date(2026, 11, 12))]
        self.assertFalse(other.adjusted)


class SwapDoesNotColourTheRestOfTheWeek(unittest.TestCase):
    def test_a_swapped_friday_is_not_taken_as_the_persons_normal_shift(self):
        from creche_roster.engine import mark_cover
        from creche_roster.models import Assignment, Override
        base = build_roster(inputs(date(2026, 11, 9), 1))
        w = base.weeks[0]
        keys = {st.name: k for k, st in base.staff_keys}
        for n in ("David", "Irene", "Arantza"):
            for d in w.days:
                w.cells[(keys[n], d)].adjusted = False
        for d in w.days[:3]:
            w.cells[(keys["Irene"], d)] = Assignment("leave", text="Holiday")
        for i, d in enumerate(w.days):
            w.cells[(keys["David"], d)] = Assignment("shift", "late" if i >= 3 else "early", "x")
        swap = [Override("David", w.days[3], w.days[4], "late", note="swapped with Irene")]
        mark_cover(base, swap)
        flags = [w.cells[(keys["David"], d)].adjusted for d in w.days]
        # Mon-Wed he is on his normal early shift while Irene is away: not coloured
        # as "covering" just because the two swapped days happen to be late.
        self.assertEqual(flags, [False] * 5)


class CreCheClosure(unittest.TestCase):
    """A creche closure pauses the rotation: when it reopens, everyone's turn is
    exactly where it would have been had the closed weeks not existed."""

    def _closed(self, inp, mondays):
        closure = {}
        for m in mondays:
            for i in range(5):
                closure[m + timedelta(days=i)] = "Closed – Storm"
        return dataclasses.replace(inp, settings=dataclasses.replace(inp.settings, closure_days=closure))

    def test_rotation_and_duties_resume_where_they_stopped(self):
        from creche_roster.duties import build_duty_roster
        start = date(2026, 11, 9)
        short = inputs(start, 4)
        long_ = self._closed(inputs(start, 6), [start + timedelta(weeks=2), start + timedelta(weeks=3)])
        rs, rl = build_roster(short), build_roster(long_)
        names = [(k, st) for k, st in rs.staff_keys if st.role in ("rotating", "paired") and st.name]
        for (k, st), (k2, st2) in zip(names, [(k, st) for k, st in rl.staff_keys if st.role in ("rotating", "paired") and st.name]):
            for a, b in ((0, 0), (1, 1), (2, 4), (3, 5)):
                sa = [rs.weeks[a].cells[(k, d)].slot for d in rs.weeks[a].days]
                sb = [rl.weeks[b].cells[(k2, d)].slot for d in rl.weeks[b].days]
                self.assertEqual(sa, sb, (st.name, a, b))
        ds, dl = build_duty_roster(short, rs), build_duty_roster(long_, rl)
        pick = lambda w: {a["duty"]: a["people"] for a in w["assignments"]}
        self.assertEqual(pick(ds[2]), pick(dl[4]))
        self.assertEqual(pick(ds[3]), pick(dl[5]))

    def test_closed_days_show_the_reason_for_everyone(self):
        start = date(2026, 11, 9)
        r = build_roster(self._closed(inputs(start, 3), [start + timedelta(weeks=1)]))
        w = r.weeks[1]
        for k, st in r.staff_keys:
            if st.role in ("rotating", "paired", "fixed", "static") and st.name:
                for d in w.days:
                    c = w.cells[(k, d)]
                    self.assertEqual((c.kind, c.text), ("leave", "Closed – Storm"), (st.name, d))

    def test_closed_days_never_look_like_cover(self):
        from creche_roster.engine import build_protected_roster, extract_locked_slots
        start = date(2026, 11, 9)
        inp = self._closed(inputs(start, 3), [start + timedelta(weeks=1)])
        locked = extract_locked_slots(build_roster(inputs(start, 3)))
        r = build_protected_roster(inp, locked, [])
        for w in r.weeks:
            for k, st in r.staff_keys:
                for d in w.days:
                    self.assertEqual(w.cells[(k, d)].cover_for, [], (st.name, d))


class CoverDaysFollowEachOther(unittest.TestCase):
    """When someone covers an absence, their changed days are consecutive:
    never Mon, Tue and Thu (the staggered pattern staff complained about).
    Judged on the first week, against the same week with nobody away."""

    START = date(2026, 11, 9)

    def gaps(self, leave):
        base = build_roster(inputs(self.START, 1))
        r = build_roster(inputs(self.START, 1, leave=leave))
        bw, w = base.weeks[0], r.weeks[0]
        bad = []
        for k, st in r.staff_keys:
            if st.role != "rotating" or not st.name:
                continue
            diff = [i for i, d in enumerate(w.days)
                    if w.cells[(k, d)].kind == "shift" and w.cells[(k, d)].slot != bw.cells[(k, d)].slot]
            if diff and diff[-1] - diff[0] + 1 != len(diff) and all(
                w.cells[(k, w.days[j])].kind == "shift" for j in range(diff[0], diff[-1] + 1)
            ):
                bad.append((st.name, diff))
        return bad

    def test_one_absence_mid_week(self):
        self.assertEqual(self.gaps([Leave("David", self.START + timedelta(days=2), self.START + timedelta(days=4), "Holiday")]), [])

    def test_two_overlapping_absences(self):
        leave = [Leave("Irene", self.START, self.START + timedelta(days=3), "Holiday"),
                 Leave("Arantza", self.START, self.START + timedelta(days=2), "Holiday")]
        self.assertEqual(self.gaps(leave), [])

    def test_assorted_absences(self):
        import itertools
        names = ["Hanny", "Manuel", "Irene", "Arantza", "Daniel", "David", "Usha", "Sandrine"]
        for i, (n1, n2) in enumerate(itertools.combinations(names, 2)):
            a0, a1 = i % 3, (i + 1) % 4
            leave = [Leave(n1, self.START + timedelta(days=a0), self.START + timedelta(days=min(4, a0 + (i % 3))), "Holiday"),
                     Leave(n2, self.START + timedelta(days=a1), self.START + timedelta(days=min(4, a1 + (i + 1) % 4)), "Holiday")]
            self.assertEqual(self.gaps(leave), [], leave)


class CoverNotesAndLookahead(unittest.TestCase):
    def _setup(self, weeks=2):
        from creche_roster.engine import build_protected_roster, extract_locked_slots
        base_in = inputs(date(2026, 11, 9), weeks)
        base = build_roster(base_in)
        locked = extract_locked_slots(base)
        opener = next(n for n in ROT if week_slot(base, 0, n) == "early")
        leave = [Leave(opener, date(2026, 11, 9), date(2026, 11, 13), "Sick")]
        return build_protected_roster, base_in, locked, leave

    def test_cover_notes_survive_a_rebuild(self):
        from creche_roster.engine import extract_cover_notes
        bpr, base_in, locked, leave = self._setup()
        rng = [(date(2026, 11, 9), date(2026, 11, 13))]
        r1 = bpr(inputs(date(2026, 11, 9), 2, leave=leave), locked, rng)
        notes = extract_cover_notes(r1)
        self.assertTrue(notes, "the cover shifts are recorded")
        # a later rebuild that no longer re-plans those days still shows who was covered
        locked2 = {n: dict(v) for n, v in locked.items()}
        for n, days in r1.weeks[0].cells.items():
            pass
        from creche_roster.engine import extract_locked_slots
        locked2 = extract_locked_slots(r1)
        r2 = bpr(inputs(date(2026, 11, 9), 2, leave=leave), locked2, [], locked_covers=notes)
        for name, days in notes.items():
            for iso, who in days.items():
                d = date.fromisoformat(iso)
                cell = r2.weeks[0].cells[(name, d)]
                self.assertEqual(cell.cover_for, who, (name, iso))
                self.assertTrue(cell.adjusted)

    def test_someone_who_opens_next_week_is_not_picked_to_start_the_cover(self):
        bpr, base_in, locked, leave = self._setup()
        rng = [(date(2026, 11, 9), date(2026, 11, 13))]
        r1 = bpr(inputs(date(2026, 11, 9), 2, leave=leave), locked, rng)

        def monday_coverer(r):
            d = r.weeks[0].days[0]
            return next(st.name for k, st in r.staff_keys
                        if st.role == "rotating" and st.name and r.weeks[0].cells[(k, d)].cover_for)

        first = monday_coverer(r1)
        locked2 = {n: dict(v) for n, v in locked.items()}
        locked2[first][date(2026, 11, 16).isoformat()] = "early"   # they open next week
        r2 = bpr(inputs(date(2026, 11, 9), 2, leave=leave), locked2, rng)
        self.assertNotEqual(monday_coverer(r2), first)


class HalfDayLeave(unittest.TestCase):
    """4 hours' work, an hour off: a morning off means back 5 hours after the
    start; an afternoon off means the first 4 hours, then home. Only the
    opening (morning off) or closing (afternoon off) cover is affected."""

    def _roster(self, name, part, day_index=2, weeks=1):
        inp = inputs(date(2026, 11, 9), weeks)
        d = date(2026, 11, 9) + timedelta(days=day_index)
        inp.part_leave = [Leave(name, d, d, "Holiday", part)]
        return inp, build_roster(inp), d

    def _who(self, base, slot, wi=0):
        return [n for n in ROT if week_slot(base, wi, n) == slot]

    def test_morning_off_for_the_early_shift_is_back_at_12_30_and_opening_is_covered(self):
        base = build_roster(inputs(date(2026, 11, 9), 1))
        opener = self._who(base, "early")[0]
        inp, r, d = self._roster(opener, "am")
        cell = r.weeks[0].cells[(opener, d)]
        self.assertEqual((cell.kind, cell.text, cell.part_label), ("shift", "12:30 – 4:30", "Holiday – morning off"))
        # nobody breaches opening cover: someone else moved up to 7:30 that day
        self.assertFalse([c for c in r.checks if c.level == "BREACH" and c.day == d])
        movers = [n for n in ROT if n != opener and r.weeks[0].cells[(n, d)].slot == "early"
                  and base.weeks[0].cells[(n, d)].slot != "early"]
        self.assertEqual(len(movers), 1, movers)

    def test_afternoon_off_for_the_late_shift_works_9_to_1_and_closing_is_covered(self):
        base = build_roster(inputs(date(2026, 11, 9), 1))
        closer = self._who(base, "late")[0]
        inp, r, d = self._roster(closer, "pm")
        cell = r.weeks[0].cells[(closer, d)]
        self.assertEqual((cell.kind, cell.text, cell.part_label), ("shift", "9:00 – 1:00", "Holiday – afternoon off"))
        self.assertFalse([c for c in r.checks if c.level == "BREACH" and c.day == d])
        movers = [n for n in ROT if n != closer and r.weeks[0].cells[(n, d)].slot == "late"
                  and base.weeks[0].cells[(n, d)].slot != "late"]
        self.assertEqual(len(movers), 1, movers)

    def test_a_half_day_on_a_middle_shift_changes_nobody_else(self):
        base = build_roster(inputs(date(2026, 11, 9), 1))
        mid = self._who(base, "mid1")[0]
        inp, r, d = self._roster(mid, "am")
        self.assertEqual(r.weeks[0].cells[(mid, d)].text, "1:00 – 5:00")      # 8:00 start, back at 13:00
        for n in ROT:
            for dd in r.weeks[0].days:
                self.assertEqual(r.weeks[0].cells[(n, dd)].slot, base.weeks[0].cells[(n, dd)].slot, (n, dd))

    def test_the_rest_of_the_rotation_is_not_touched(self):
        base = build_roster(inputs(date(2026, 11, 9), 3))
        mid = self._who(base, "mid1")[0]
        inp, r, d = self._roster(mid, "pm", weeks=3)
        self.assertEqual(r.weeks[0].cells[(mid, d)].text, "8:00 – 12:00")
        for wi in (1, 2):
            for n in ROT:
                self.assertEqual(week_slot(r, wi, n), week_slot(base, wi, n), (wi, n))


class HalfDayCoverNote(unittest.TestCase):
    def test_the_cover_for_a_half_day_names_the_person_who_is_part_away(self):
        base = build_roster(inputs(date(2026, 11, 9), 1))
        opener = next(n for n in ROT if week_slot(base, 0, n) == "early")
        inp = inputs(date(2026, 11, 9), 1)
        d = date(2026, 11, 11)
        inp.part_leave = [Leave(opener, d, d, "Sick", "am")]
        r = build_roster(inp)
        from creche_roster.engine import mark_cover
        mark_cover(r, [])
        who = [n for n in ROT if n != opener and r.weeks[0].cells[(n, d)].slot == "early"
               and base.weeks[0].cells[(n, d)].slot != "early"]
        self.assertEqual(len(who), 1)
        self.assertEqual(r.weeks[0].cells[(who[0], d)].saved_cover, [opener])
