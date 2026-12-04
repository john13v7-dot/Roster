"""The roster engine. Pure function: build_roster(inputs) -> Roster.

HARD RULES (always enforced or reported as a BREACH, never silently traded off)
  1. Opening cover: each floor has at least `min_open` staff on the early start.
  2. Closing cover: each floor has at least `min_close` staff on the late start.
  3. Pairing: the two "paired" staff are always complementary.
     One on early (07:30) => the other on late (09:00), and vice versa.
     If one of them is on leave, the pairing is suspended for those days and the
     other one's start time is set manually in the Overrides tab.
     (An override on a paired person is ignored on days when the partner works.)

SOFT RULES
  - Fair rotation: opening and closing (the two shifts meant to be shared
    equally) go least-done-first, so nobody's opening/closing count can
    drift more than one shift apart from anyone else's over a run. 8:00
    and 8:30 are filled the same way from whoever's left, kept fair but
    looser, since they don't need to match each other exactly.
  - Recency: avoid repeating last week's start time.

How it works
  Weekly base:  fixed staff get their slot; the pair is decided together;
                each floor's rotating staff get opening/closing seats
                least-done-first, then 8:00/8:30 the same way from
                whoever's left.
  Daily pass:   leave and overrides are applied, then any floor that fell
                below its opening/closing minimum is repaired by moving the
                least disruptive rotating person. Anything still short is
                reported as a BREACH on the Checks tab.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from datetime import date, time, timedelta
from typing import Dict, List, Optional, Tuple

from .models import (
    NDAYS,
    t12,
    ROLES,
    SLOT_LABELS,
    SLOTS,
    Assignment,
    Check,
    InputError,
    Inputs,
    Override,
    Roster,
    Staff,
    WeekRoster,
)
from .parsing import fmt_day, fmt_days, is_off

W_FAIR = 10.0
W_RECENT = 3.0

# ---- newer rules (Settings.new_rules_start onwards) -----------------------
# Integer costs, shared digit for digit with mobile/engine.js, so both
# engines pick the same rota.
_N_FORBID = 10 ** 9
_N_CLASH = 10 ** 6
_N_MIX = 10 ** 5
_N_REPEAT = 300


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------
def validate(inputs: Inputs) -> List[str]:
    p: List[str] = []
    s = inputs.settings

    if s.roster_start.weekday() != 0:
        p.append(
            f"Settings: roster_start {s.roster_start:%d/%m/%Y} is a "
            f"{s.roster_start:%A}. It must be a Monday."
        )
    if not 1 <= s.weeks <= 12:
        p.append("Settings: weeks must be between 1 and 12.")
    if not s.floors:
        p.append("Settings: floors is empty.")
    if not s.title:
        p.append("Settings: title is empty.")

    shifts_ok = all(sl in s.shifts for sl in SLOTS)
    if not shifts_ok:
        p.append("Settings: every slot (early, mid1, mid2, late) needs a start and end time.")
    else:
        for sl in SLOTS:
            if s.shifts[sl].start >= s.shifts[sl].end:
                p.append(f"Settings: {sl} start must be before its end.")
        starts = [s.shifts[sl].start for sl in SLOTS]
        if any(a >= b for a, b in zip(starts, starts[1:])):
            p.append("Settings: start times must increase: early < mid1 < mid2 < late.")

    for f in s.floors:
        for label, table in (("min_open", s.min_open), ("min_close", s.min_close)):
            v = table.get(f)
            if v is None or v < 0:
                p.append(f"Settings: {label}_{f.lower().replace(' ', '_')} must be a number, 0 or more.")

    names = set()
    paired = []
    for st in inputs.staff:
        if st.role not in ROLES:
            p.append(f"Staff: '{st.name}' has role '{st.role}'. Use one of: {', '.join(ROLES)}.")
            continue
        if st.floor not in s.floors:
            p.append(f"Staff: '{st.name or st.role}' is on floor '{st.floor}', which is not in Settings floors ({', '.join(s.floors)}).")
        if st.role in ("vacant", "blank"):
            continue
        if not st.name:
            p.append("Staff: a row has no name.")
            continue
        if st.name.lower() in names:
            p.append(f"Staff: '{st.name}' appears more than once.")
        names.add(st.name.lower())
        if st.role == "paired":
            paired.append(st.name)
        if st.role == "fixed" and st.fixed_slot not in SLOTS:
            p.append(f"Staff: '{st.name}' is fixed but has no valid slot (use early, mid1, mid2, late or a start time).")
        if st.start_date and st.end_date and st.end_date < st.start_date:
            p.append(f"Staff: '{st.name}' has an End date before their Start date.")
    if len(paired) not in (0, 2):
        p.append(f"Staff: exactly two people must have role 'paired' (or none). Found {len(paired)}.")

    if s.fallback_closer:
        if s.fallback_closer.lower() not in names:
            p.append(f"Settings: fallback_closer '{s.fallback_closer}' is not in the Staff tab.")
        elif s.fallback_closer in paired:
            p.append(f"Settings: fallback_closer '{s.fallback_closer}' can't be one of the two paired staff.")

    exact = {st.name: st for st in inputs.staff if st.role not in ("vacant", "blank") and st.name}
    for lv in inputs.leave:
        if lv.name not in exact:
            p.append(f"Leave: '{lv.name}' is not in the Staff tab.")
        if lv.end is not None and lv.end < lv.start:
            p.append(f"Leave: {lv.name} ends before it starts.")
    for ov in inputs.overrides:
        if ov.name not in exact:
            p.append(f"Overrides: '{ov.name}' is not in the Staff tab.")
        elif exact[ov.name].role == "static":
            if not ov.text:
                p.append(f"Overrides: {ov.name} has own hours, so type the hours (e.g. 10:00 - 2:00) or OFF.")
        elif ov.slot not in SLOTS:
            p.append(f"Overrides: {ov.name} has an unknown start time.")
        if ov.end is not None and ov.end < ov.start:
            p.append(f"Overrides: {ov.name} ends before it starts.")
    return p


# --------------------------------------------------------------------------
# Fairness cost and the per-floor exact solver
# --------------------------------------------------------------------------
def _cost(hist: Dict[str, Counter], last_slot: Dict[str, str], name: str, slot: str) -> float:
    h = hist[name]
    total = sum(h.values())
    c = W_FAIR * h[slot] / (total + 1)
    if last_slot.get(name) == slot:
        c += W_RECENT
    return c


def _assign_weekly_base(
    members: List[str],
    pre_counts: Counter,
    need_open: int,
    need_close: int,
    hist: Dict[str, Counter],
    last_slot: Dict[str, str],
    week_index: int,
    room_of: Optional[Dict[str, str]] = None,
    taken_by_room: Optional[Dict[str, set]] = None,
    total_weeks: int = 1,
) -> Dict[str, str]:
    """Each rotating member's weekly base slot for one floor.

    Same-room staff can't share a slot (hard rule): `room_of` maps each
    candidate to their room, and `taken_by_room` starts with whichever
    slots that room already has claimed this week (fixed staff, the
    paired pair, manual overrides) and is extended in place as this
    function assigns people, so it also catches two members of the same
    room being assigned here. A candidate that would create a clash is
    only ever picked when every remaining candidate for that slot would -
    genuinely unavoidable that week - so it can be reported, not silently
    allowed.

    Opening and closing are the two shifts meant to be shared equally, so
    they're filled first, together, from a single least-done-first queue
    ranked by each person's combined opening+closing count so far -
    whoever is furthest behind on either gets the next open seat *or* the
    next close seat, whichever comes up, whichever they're most owed. With
    9 people and only 2 open + 2 close seats a week, nobody can get both
    every week, but treating them as one shared pool (rather than two
    separate ones) means a week someone misses opening puts them straight
    in line for closing, instead of two independent shortfalls being able
    to land on the same unlucky person, or on different people who then
    both end up behind rather than compensating each other.

    8:00/8:30 are filled from whoever's left the same way (least-done
    first, the two counted together since they don't need to match each
    other exactly) - fair, but looser than opening/closing on purpose.

    Genuine ties (everyone owed the same amount so far - the norm in the
    first week or two of a fresh team) are broken by list position, but
    rotated by the week index rather than fixed: a static tie-break would
    let the same person lose every tie, every week, for as long as the
    ties keep recurring - precisely how one person can end up with zero
    opens or closes over an otherwise well-balanced run.

    That rotation cycles through the whole pool once every `len(members)`
    weeks - fine for a build that long, but a short build (4 weeks, say,
    against a 9-person pool) never completes even one full lap: whoever's
    near the end of the staff list only ever sees the least-favoured end
    of the rotation, build after build, the same as a fixed tie-break
    would. `total_weeks` (the build's own length) sets a *second*,
    shorter lap on top of the full one - short enough to actually
    complete within the build - so everyone gets a real turn at the front
    of a tie before the build's over; the full-length lap only settles
    what's still tied after that.
    """
    remaining = list(members)
    result: Dict[str, str] = {}
    room_of = room_of or {}
    taken_by_room: Dict[str, set] = taken_by_room if taken_by_room is not None else {}
    # Snapshot before this pool claims anything of its own, so the later
    # swap passes can still tell "a non-rotating room-mate already has
    # this slot" apart from "one of our own picks already has it" - the
    # latter is exactly what those passes are trading between.
    external_taken: Dict[str, set] = {r: set(slots) for r, slots in taken_by_room.items()}

    def priority(n: str) -> Tuple[int, int]:
        idx = members.index(n)
        short = (idx - week_index) % max(1, min(total_weeks, len(members)))
        full = (idx - week_index) % len(members)
        return (short, full)

    def clashes(n: str, slot: str) -> bool:
        room = room_of.get(n)
        return bool(room) and slot in taken_by_room.get(room, ())

    def claim(n: str, slot: str) -> None:
        result[n] = slot
        room = room_of.get(n)
        if room:
            taken_by_room.setdefault(room, set()).add(slot)

    def take(slot: str, k: int) -> None:
        for _ in range(min(k, len(remaining))):
            # A room-mate already on this slot this week is only ever
            # accepted when there's no clash-free candidate left - a real
            # shortfall, not a preference to override.
            safe = [n for n in remaining if not clashes(n, slot)]
            pool = safe or remaining
            n = min(
                pool,
                key=lambda n: (
                    hist[n]["early"] + hist[n]["late"],
                    hist[n][slot],
                    sum(hist[n].values()),
                    1 if last_slot.get(n) == slot else 0,
                    priority(n),
                ),
            )
            remaining.remove(n)
            claim(n, slot)

    early_k = max(0, need_open - pre_counts.get("early", 0))
    late_k = max(0, need_close - pre_counts.get("late", 0))
    # Reserve enough of the pool for closing before greedily filling
    # opening, so an unreasonable opening requirement (or a genuinely
    # infeasible one) can't starve closing out entirely - it should still
    # report as its own shortfall, not cascade into a second one.
    early_k = min(early_k, max(0, len(remaining) - late_k))
    take("early", early_k)
    take("late", late_k)

    order = sorted(
        remaining,
        key=lambda n: (hist[n]["mid1"] + hist[n]["mid2"], sum(hist[n].values()), priority(n)),
    )
    mid_counts = {"mid1": 0, "mid2": 0}
    for n in order:
        # Each person's own 8:00 vs 8:30 balance decides first (so nobody
        # individually stacks up on one of the two), and this week's fill
        # level is only the tie-break - not the other way round, which let
        # an odd leftover (2-3 split, most weeks) stack the same slot for
        # whoever's left over across several weeks running. A room-mate
        # already on one of the two only rules it out when the other is
        # actually free to take instead.
        options = [sl for sl in ("mid1", "mid2") if not clashes(n, sl)] or ["mid1", "mid2"]
        target = min(
            options,
            key=lambda sl: (hist[n][sl], mid_counts[sl], 1 if last_slot.get(n) == sl else 0),
        )
        claim(n, target)
        mid_counts[target] += 1

    _resolve_room_clashes(result, room_of, hist, last_slot, external_taken)
    _avoid_immediate_repeats(result, room_of, hist, last_slot, external_taken)
    return result


# --------------------------------------------------------------------------
# Newer rules: whole-week planning with a rolling fairness window and the
# 8:00 / 8:30 age-group mix (weeks on or after Settings.new_rules_start)
# --------------------------------------------------------------------------
def auto_fairness_weeks(n_rotating: int, seats_open: int, seats_close: int) -> int:
    """The shortest number of weeks in which every rotating person can get
    exactly the same number of openings and of closings: the smallest w where
    both seats-per-week x w divide evenly by the number of rotating staff."""
    n = max(1, n_rotating)
    for w in range(1, 4 * n + 1):
        if (max(seats_open, 1) * w) % n == 0 and (max(seats_close, 1) * w) % n == 0:
            return w
    return 9


def _window_stats(recs, window_weeks: int):
    """Counts over the last `window_weeks` - 1 recorded weeks (the week being
    planned is the last of the window): openings, closings, weeks eligible to
    open / to close (a week the person was away, or whose room-mate already
    held that seat, doesn't count against them), and 8:00 / 8:30 counts."""
    o = c = wo = wc = 0
    mids: Counter = Counter()
    for slot, ob, cb in recs[-(window_weeks - 1):]:
        if slot is None:
            continue
        if not ob:
            wo += 1
        if not cb:
            wc += 1
        if slot == "early":
            o += 1
        elif slot == "late":
            c += 1
        else:
            mids[slot] += 1
    return o, c, wo, wc, mids


def _mid_group_cost(group: List[str], slot: str, room_of, group_of, external_taken) -> int:
    """Penalty for one 8:00 / 8:30 group: same-room clashes, then a missing
    age group. (A group of one can't mix, so is never penalised for it.)"""
    cost = 0
    rooms: Counter = Counter()
    for n in group:
        r = room_of.get(n)
        if r:
            rooms[r] += 1
            if slot in external_taken.get(r, ()):
                cost += _N_CLASH
    cost += sum(_N_CLASH * (k - 1) for k in rooms.values() if k > 1)
    if len(group) >= 2:
        kinds = {group_of.get(n) for n in group}
        if "Y" not in kinds:
            cost += _N_MIX
        if "O" not in kinds:
            cost += _N_MIX
    return cost


def _assign_weekly_base_v2(
    members: List[str],
    pre_counts: Counter,
    need_open: int,
    need_close: int,
    window,
    window_weeks: int,
    last_slot: Dict[str, str],
    week_index: int,
    room_of: Dict[str, str],
    taken_by_room: Dict[str, set],
    group_of: Dict[str, Optional[str]],
) -> Dict[str, str]:
    """One floor's weekly base slots, planned as a whole.

    Opening and closing seats go to whoever is furthest behind over the
    rolling fairness window (rate-based, so a week away neither counts
    against someone nor leaves them owing), as a minimum-cost matching
    (Hungarian) - never stacking two room-mates on one seat, and avoiding
    a seat a non-rotating room-mate already holds. Everyone left is split
    into 8:00 / 8:30 so that each group has a younger-room and an
    older-room person wherever the numbers allow (headcount first, then
    mix, then who has done which of the two less, then last week's slot).
    """
    from itertools import combinations
    from .duties import _min_cost_assignment

    external_taken = {r: set(sl) for r, sl in taken_by_room.items()}
    n_members = len(members)
    k_o = max(0, need_open - pre_counts.get("early", 0))
    k_c = max(0, need_close - pre_counts.get("late", 0))
    k_o = min(k_o, max(0, n_members - k_c))
    k_c = min(k_c, max(0, n_members - k_o))
    n_mid = n_members - k_o - k_c

    stats = {n: _window_stats(window.get(n, []), window_weeks) for n in members}
    weeks_present = {n: sum(1 for r in window.get(n, [])[-(window_weeks - 1):] if r[0] is not None) for n in members}
    pen: Dict[tuple, int] = {}

    def seat_cost(i: int, slot: str) -> int:
        n = members[i]
        o, c, wo, wc, _m = stats[n]
        base = (1000 * (o + c)) // (weeks_present[n] + 1)
        if slot == "early":
            cost = base + (600 * o) // (wo + 1) + (_N_MIX if o >= cap_o else 0)
        else:
            cost = base + (600 * c) // (wc + 1) + (_N_MIX if c >= cap_c else 0)
        if last_slot.get(n) == slot:
            cost += _N_REPEAT
        r = room_of.get(n)
        if r and slot in external_taken.get(r, ()):
            cost += _N_CLASH
        cost += (i - week_index) % max(1, n_members)
        cost += pen.get((n, slot), 0)
        return cost

    # No one should open (or close) more than their fair share of the window:
    # the seats across the whole window, shared out evenly, rounded up.
    cap_o = -(-(max(k_o, 1) * window_weeks) // max(1, n_members))
    cap_c = -(-(max(k_c, 1) * window_weeks) // max(1, n_members))
    seats = ["early"] * k_o + ["late"] * k_c + ["mid"] * n_mid
    picked: List[str] = []
    for _ in range(8):
        cost = [[0 if seats[j] == "mid" else seat_cost(i, seats[j]) for j in range(len(seats))] for i in range(n_members)]
        cols = _min_cost_assignment(cost)
        picked = [seats[c] for c in cols]
        clash = None
        for slot in ("early", "late"):
            seen: Dict[str, str] = {}
            for i, n in enumerate(members):
                if picked[i] != slot or not room_of.get(n):
                    continue
                if room_of[n] in seen:
                    clash = (n, slot)
                seen[room_of[n]] = n
        if clash:
            pen[clash] = pen.get(clash, 0) + _N_CLASH
            continue
        # The 8:00 and 8:30 groups each need a younger and an older person,
        # so opening and closing mustn't use up all but one of either age
        # group. Hold back the least-owed one if they do.
        over = None
        if n_mid >= 4:
            for kind in ("Y", "O"):
                have = [i for i, n in enumerate(members) if group_of.get(n) == kind]
                used = [i for i in have if picked[i] != "mid"]
                if len(have) - len(used) < 2:
                    worst = max(used, key=lambda i: (seat_cost(i, picked[i]), i))
                    over = worst
                    break
        if over is None:
            break
        for slot in ("early", "late"):
            pen[(members[over], slot)] = pen.get((members[over], slot), 0) + _N_MIX

    result: Dict[str, str] = {}
    mids: List[str] = []
    for i, n in enumerate(members):
        if picked[i] == "mid":
            mids.append(n)
        else:
            result[n] = picked[i]

    if mids:
        sizes = [len(mids) // 2, len(mids) - len(mids) // 2]
        if week_index % 2:
            sizes.reverse()
        best = None
        for size in dict.fromkeys(sizes):
            for combo in combinations(range(len(mids)), size):
                g1 = [mids[i] for i in combo]
                g2 = [mids[i] for i in range(len(mids)) if i not in combo]
                cost = _mid_group_cost(g1, "mid1", room_of, group_of, external_taken)
                cost += _mid_group_cost(g2, "mid2", room_of, group_of, external_taken)
                for n in g1:
                    cost += 10 * stats[n][4].get("mid1", 0) + (_N_REPEAT if last_slot.get(n) == "mid1" else 0)
                for n in g2:
                    cost += 10 * stats[n][4].get("mid2", 0) + (_N_REPEAT if last_slot.get(n) == "mid2" else 0)
                if best is None or cost < best[0]:
                    best = (cost, g1, g2)
        _c, g1, g2 = best
        for n in g1:
            result[n] = "mid1"
        for n in g2:
            result[n] = "mid2"
    return result


def _fix_mid_mix(result: Dict[str, str], room_of, group_of, external_taken) -> None:
    """After a leave patch, swap two people between 8:00 and 8:30 if that
    gives both groups a younger and an older person (or fewer clashes)."""
    ones = [n for n, sl in result.items() if sl == "mid1"]
    twos = [n for n, sl in result.items() if sl == "mid2"]

    def total(a, b):
        return (_mid_group_cost(a, "mid1", room_of, group_of, external_taken)
                + _mid_group_cost(b, "mid2", room_of, group_of, external_taken))

    cur = total(ones, twos)
    if cur == 0:
        return
    best = (cur, None)
    for a in ones:
        for b in twos:
            c = total([x for x in ones if x != a] + [b], [x for x in twos if x != b] + [a])
            if c < best[0]:
                best = (c, (a, b))
    if best[1]:
        a, b = best[1]
        result[a], result[b] = "mid2", "mid1"


def _patch_weekly_base(
    members: List[str],
    ideal_base: Dict[str, str],
    pre_counts: Counter,
    need_open: int,
    need_close: int,
    hist: Dict[str, Counter],
    last_slot: Dict[str, str],
    week_index: int,
    room_of: Optional[Dict[str, str]] = None,
    taken_by_room: Optional[Dict[str, set]] = None,
    total_weeks: int = 1,
    fill_gaps: bool = True,
) -> Dict[str, str]:
    """Start from what this floor's rotation would look like at full
    strength (`ideal_base` - everyone's slot as if this week's temporary
    absences hadn't happened) and move as few people off it as actually
    necessary to keep opening/closing cover met for who's really here.

    Recomputing the whole floor from scratch every week (what
    `_assign_weekly_base` does) is right when there's no baseline to
    diff against, but applied *every* week it means one person's leave
    can reshuffle several other people's slots too, just because the
    fresh least-done-first solve happened to land differently with one
    fewer person in the pool - not because those other people's cover
    was ever actually at risk. Patching from the full-strength baseline
    instead means everyone keeps their normal slot unless the absence
    genuinely leaves a cover gap, and even then only as many people move
    as there are gaps to fill - one absence, one substitute, not a
    cascade. Mirrors the daily repair pass's own donor rule: a mid1/mid2
    sitter is asked before anyone already covering the other protected
    slot, least fairness cost first, room-clash avoided unless every
    remaining donor would cause one, and any remaining tie broken the same
    short-build-aware way as `_assign_weekly_base` (see its docstring).
    """
    room_of = room_of or {}
    taken_by_room = {r: set(slots) for r, slots in (taken_by_room or {}).items()}
    # Claims that exist independently of this floor's rotating pool (fixed
    # staff, the pair, manual overrides) - captured before any of our own
    # members are seeded in, so a clash against one of *those* is
    # detectable, not silently absorbed as if it were this pool's own.
    external_taken = {r: set(slots) for r, slots in taken_by_room.items()}

    result: Dict[str, str] = {}
    displaced: List[str] = []
    for n in members:
        if n not in ideal_base:
            continue
        slot = ideal_base[n]
        room = room_of.get(n)
        # The room/slot picture outside this rotating pool isn't always the
        # same between the full-strength baseline and this real week (e.g.
        # a paired person's override only applies when their partner is
        # genuinely away, which can differ from the baseline's own
        # presence-only check) - so a member's ideal slot can land on a
        # slot someone outside the pool already holds *this* week, even
        # though it never clashed in the baseline itself. That has to be
        # caught here, not left for the end-of-function cleanup below,
        # which only ever looks at clashes between this pool's own members.
        if room and slot in external_taken.get(room, ()):
            displaced.append(n)
            continue
        result[n] = slot
        if room:
            taken_by_room.setdefault(room, set()).add(slot)

    # Anyone displaced that way needs a genuinely different slot picked
    # fresh - least fairness cost, still room-clash-free where at all
    # possible - not just whatever's left over.
    for n in displaced:
        room = room_of.get(n)
        options = [sl for sl in SLOTS if not (room and sl in taken_by_room.get(room, ()))]
        if not options:
            options = list(SLOTS)  # every slot in this room is already spoken for - unavoidable
        target = min(
            options,
            key=lambda sl: (hist[n][sl], sum(hist[n].values()), 1 if last_slot.get(n) == sl else 0),
        )
        result[n] = target
        if room:
            taken_by_room.setdefault(room, set()).add(target)

    need = {"early": need_open, "late": need_close}
    # Newer rules: an opening/closing gap isn't filled by one person for the
    # whole week - the daily cover step shares it out day by day instead.
    for target in (("early", "late") if fill_gaps else ()):
        while pre_counts.get(target, 0) + Counter(result.values())[target] < need[target]:
            cnt = Counter(result.values())
            donors = [
                n for n in result
                if result[n] != target
                and not (result[n] in need and pre_counts.get(result[n], 0) + cnt[result[n]] <= need[result[n]])
            ]
            if not donors:
                break
            safe = [n for n in donors if not (room_of.get(n) and target in taken_by_room.get(room_of[n], ()))]
            pool = safe or donors
            n = min(
                pool,
                key=lambda n: (
                    0 if result[n] in ("mid1", "mid2") else 1,
                    hist[n]["early"] + hist[n]["late"],
                    hist[n][target],
                    sum(hist[n].values()),
                    1 if last_slot.get(n) == target else 0,
                    (members.index(n) - week_index) % max(1, min(total_weeks, len(members))),
                    (members.index(n) - week_index) % len(members),
                ),
            )
            old = result[n]
            old_room = room_of.get(n)
            if old_room:
                taken_by_room.get(old_room, set()).discard(old)
            result[n] = target
            new_room = room_of.get(n)
            if new_room:
                taken_by_room.setdefault(new_room, set()).add(target)

    _resolve_room_clashes(result, room_of, hist, last_slot, external_taken)
    return result


def _room_clash_free(
    assignment: Dict[str, str],
    room_of: Dict[str, str],
    external_taken: Optional[Dict[str, set]] = None,
) -> bool:
    """True if nobody in `assignment` shares a room+slot with another
    member of `assignment`, NOR with a room's `external_taken` slots -
    whoever holds those (fixed staff, the paired pair, a manual override)
    isn't a rotating member of this pool and so never appears in
    `assignment` itself; skipping that check would let a swap land a
    rotating person on the exact slot their non-rotating room-mate (e.g.
    Jason) already has, the same hard rule this function exists to
    enforce."""
    seen: Dict[Tuple[str, str], Optional[str]] = {}
    for room, slots in (external_taken or {}).items():
        for slot in slots:
            seen[(room, slot)] = None
    for n, slot in assignment.items():
        room = room_of.get(n)
        if not room:
            continue
        key = (room, slot)
        if key in seen:
            return False
        seen[key] = n
    return True


def _resolve_room_clashes(
    result: Dict[str, str],
    room_of: Dict[str, str],
    hist: Dict[str, Counter],
    last_slot: Optional[Dict[str, str]] = None,
    external_taken: Optional[Dict[str, set]] = None,
) -> None:
    """Swap-based cleanup for whatever the least-done-first pass above
    couldn't avoid on its own - mainly a 3-person room whose members all
    land in the two flexible 8:00/8:30 slots the same week (only 2 slots
    for 3 people, so a clash there is arithmetically forced, not a bad
    pick). Trade one of the clashing pair with someone from a different
    room, in whichever direction - and with whichever swap partner -
    actually clears it at the lowest fairness cost, same as the daily
    repair pass's own W_RECENT nudge away from a straight repeat of
    whoever's own last-week slot. Candidates are tried in a fixed,
    alphabetical order rather than whatever order they happen to sit in
    `result` - the earlier pass always claims opening/closing seats
    before the flexible ones, so iterating in that same order would let
    whoever got picked first for opening or closing also win every tied
    swap, quietly undoing the fairness that pick was for. `external_taken`
    (a room's slots already held by someone outside this rotating pool -
    fixed staff, the paired pair, a manual override) is checked on every
    trial swap too, same as a clash against another rotating member - a
    swap that's clash-free within the pool can still hand someone the
    exact slot their non-rotating room-mate already has, which is just as
    much a violation of the same-room rule. A clash that can't be
    resolved this way (every candidate swap partner would just create a
    different clash) is left for the daily check to report, same as any
    other hard-rule shortfall that's genuinely unavoidable that week."""
    last_slot = last_slot or {}
    for _ in range(20):
        clash = None
        seen: Dict[Tuple[str, str], str] = {}
        for n, slot in result.items():
            room = room_of.get(n)
            if not room:
                continue
            key = (room, slot)
            if key in seen:
                clash = (n, seen[key])
                break
            seen[key] = n
        if not clash:
            return

        best: Optional[Tuple[float, str, str, str, str]] = None
        for mover in clash:
            cur = result[mover]
            for other in sorted(result):
                oslot = result[other]
                if other == mover or oslot == cur or room_of.get(other) == room_of.get(mover):
                    continue
                trial = dict(result)
                trial[mover], trial[other] = oslot, cur
                if not _room_clash_free(trial, room_of, external_taken):
                    continue
                cost = hist[mover][oslot] + hist[other][cur]
                if last_slot.get(mover) == oslot:
                    cost += W_RECENT
                if last_slot.get(other) == cur:
                    cost += W_RECENT
                if best is None or cost < best[0]:
                    best = (cost, mover, other, oslot, cur)
        if best is None:
            return  # genuinely unavoidable this week
        _, mover, other, oslot, cur = best
        result[mover], result[other] = oslot, cur


def _avoid_immediate_repeats(
    result: Dict[str, str],
    room_of: Dict[str, str],
    hist: Dict[str, Counter],
    last_slot: Dict[str, str],
    external_taken: Optional[Dict[str, set]] = None,
) -> None:
    """A last pass on top of `_resolve_room_clashes`: cover and same-room
    clashes are settled by then, but the least-done-first pass above only
    ever treats a straight repeat of someone's own last-week slot as a
    weak, final tie-break - not strong enough to stop it when the rest of
    the ranking already points at the same person again (e.g. two people
    tied on everything else since the pool was fresh a few weeks back).
    So make a second, explicit pass just for that: whoever's still sitting
    on exactly their own last-week slot trades with whoever it costs least
    to trade with - as long as that swap doesn't just hand the same
    problem to the person on the other end of it, and doesn't introduce a
    same-room clash (against another rotating member, or - `external_taken`
    - a non-rotating one, e.g. the paired staff, who never appears in
    `result` itself to be caught by an internal-only check) the earlier
    pass had already avoided. Purely a swap between two already-assigned
    people, never a new pick, so it can't change how many people land on
    any slot - opening/closing cover, already met before this runs, stays
    exactly as met afterwards. Some weeks nobody can be freed this way
    (their only clash-free, non-repeat swap partners are already claimed)
    - left as it is, same as any other genuinely unavoidable shortfall."""
    stuck = set()
    for _ in range(len(result)):
        n = next((n for n in sorted(result) if n not in stuck and last_slot.get(n) == result[n]), None)
        if n is None:
            return
        cur = result[n]
        best: Optional[Tuple[float, str, str]] = None
        for other in sorted(result):
            oslot = result[other]
            if other == n or oslot == cur or last_slot.get(other) == cur:
                continue
            trial = dict(result)
            trial[n], trial[other] = oslot, cur
            if not _room_clash_free(trial, room_of, external_taken):
                continue
            cost = hist[n][oslot] + hist[other][cur]
            if best is None or cost < best[0]:
                best = (cost, other, oslot)
        if best is None:
            stuck.add(n)
            continue
        _, other, oslot = best
        result[other] = cur
        result[n] = oslot


def _choose_pair(
    a: str, b: str, present_a: bool, present_b: bool, hist, last_slot
) -> Dict[str, str]:
    """Decide the pair's base slots for the week. Always complementary."""

    def share(name: str, slot: str) -> float:
        return hist[name][slot] / (sum(hist[name].values()) + 1)

    if not present_a and not present_b:
        return {}
    if present_a and present_b:
        ea, eb = share(a, "early"), share(b, "early")
        if abs(ea - eb) > 1e-9:
            a_early = ea < eb
        else:
            la, lb = last_slot.get(a), last_slot.get(b)
            if la == "late" and lb != "late":
                a_early = True
            elif lb == "late" and la != "late":
                a_early = False
            elif la == "early" and lb != "early":
                a_early = False
            elif lb == "early" and la != "early":
                a_early = True
            else:
                a_early = True
        return {a: "early", b: "late"} if a_early else {a: "late", b: "early"}
    # Only one of them works this week: the pairing is suspended. Whoever's in
    # always opens (7:30) automatically - not a fairness pick, and not
    # something that needs a manual override to hold. A manual override still
    # wins if one is set for a specific day (effective_override handles that
    # in the daily pass, same as any other rotating person's override).
    who = a if present_a else b
    return {who: "early"}


def _most_common_slot(slots: List[str]) -> str:
    c = Counter(slots)
    return max(c, key=lambda sl: (c[sl], SLOTS.index(sl)))


def _balance_protected_slots(
    weeks: List[WeekRoster],
    by_name: Dict[str, Staff],
    room_of: Dict[str, str],
    period: Dict[str, Counter],
    hist: Dict[str, Counter],
    last_slot: Dict[str, str],
    seed_last_slot: Dict[str, str],
    n_old: Optional[int] = None,
) -> None:
    """A whole-build fairness backstop, run once the entire roster is
    built. The week-by-week least-done-first solve is greedy - it decides
    each week using only what's happened so far, so a room permanently
    squeezed down to very few chances at a protected slot (early/late)
    can watch one of those rare chances go to someone from an
    unconstrained room instead, purely because that week's numbers
    happened to favour them - leaving the squeezed room's own person with
    none of that slot for the whole build, even though a fair split was
    available (e.g. ECEC 2: Jason, paired not rotating, claims one of
    early/late outright every week, so David and Usha are already down to
    one shared opportunity at the other - wasting it on an outsider costs
    one of them their only shot).

    This looks at the finished build as a whole: for anyone who ended up
    with zero of a protected slot across every week, it looks for another
    rotating person who can swap a whole week with them - never a partial
    week, so both keep a single, clean slot that week - subject to: the
    donor keeps at least one of their own slot elsewhere (never just hands
    their own zero-case to someone else), neither person's new slot
    clashes with a same-room colleague that week, and neither person ends
    up repeating their own adjacent week (or, at week one, a seeded
    last_slot) - the fix this pass makes never reopens the ones the
    normal week-to-week rotation and any seed already closed. A straight
    swap between two people's weeks never changes how many people cover
    any slot that week, so cover stays exactly as met as it already was.
    Some builds have nobody who can be freed this way - left as is, same
    as any other genuinely unavoidable shortfall.
    """
    pool = [n for n, st in by_name.items() if st.role == "rotating"]
    n_weeks = len(weeks)
    # Weeks on the newer rules plan their own fairness (a rolling window);
    # this older whole-build pass only ever looks at the weeks before them.
    n_old = n_weeks if n_old is None else n_old

    def week_slot(wi: int, name: str) -> Optional[str]:
        # A day with its own manual override is never touched here, even
        # if it happens to already match the week's uniform slot - it's
        # the manager's own explicit pick for that specific day, not this
        # week's ordinary rotation, and swapping it away would silently
        # undo it.
        week = weeks[wi]
        cells = [week.cells.get((name, d)) for d in week.days]
        if any(c is None or c.kind != "shift" or c.overridden for c in cells):
            return None
        slots = {c.slot for c in cells}
        return next(iter(slots)) if len(slots) == 1 else None

    def dominant_slot(wi: int, name: str) -> Optional[str]:
        # What actually shows on screen for this person that week, same
        # majority-of-days rule the roster view itself uses - unlike
        # week_slot (which only trusts a fully clean week, for deciding
        # whether it's *safe to swap*), a week with a day or two of leave
        # still very much reads as "early" or "late" to whoever's looking
        # at it, and the repeat check below has to see it that way too.
        week = weeks[wi]
        slots = [
            week.cells[(name, d)].slot
            for d in week.days
            if week.cells.get((name, d)) and week.cells[(name, d)].kind == "shift"
        ]
        return _most_common_slot(slots) if slots else None

    def room_clashes(week: WeekRoster, who: str, other: str, room: str, slot: str) -> bool:
        if not room:
            return False
        for name, st in by_name.items():
            if name in (who, other) or st.room != room:
                continue
            for d in week.days:
                cell = week.cells.get((name, d))
                if cell and cell.kind == "shift" and cell.slot == slot:
                    return True
        return False

    def would_repeat(name: str, wi: int, slot: str) -> bool:
        # Never trade someone straight into a repeat of their own
        # adjacent week - this pass exists to fix a fairness gap, not to
        # reopen the one this build's own week-to-week rotation (and any
        # seeded last_slot at week 0) already closes.
        prev = dominant_slot(wi - 1, name) if wi > 0 else seed_last_slot.get(name)
        if prev == slot:
            return True
        if wi < n_weeks - 1 and dominant_slot(wi + 1, name) == slot:
            return True
        return False

    def do_swap(wi: int, n: str, donor: str, target: str, n_slot: str) -> None:
        week = weeks[wi]
        for d in week.days:
            nc, dc = week.cells[(n, d)], week.cells[(donor, d)]
            week.cells[(n, d)] = Assignment("shift", target, dc.text)
            week.cells[(donor, d)] = Assignment("shift", n_slot, nc.text)
        period[n][n_slot] -= NDAYS
        period[n][target] += NDAYS
        period[donor][target] -= NDAYS
        period[donor][n_slot] += NDAYS
        hist[n][n_slot] -= NDAYS
        hist[n][target] += NDAYS
        hist[donor][target] -= NDAYS
        hist[donor][n_slot] += NDAYS
        if wi == n_weeks - 1:
            last_slot[n] = target
            last_slot[donor] = n_slot

    for target in ("early", "late"):
        missing = [n for n in pool if not any(week_slot(wi, n) == target for wi in range(n_old))]
        for n in missing:
            best: Optional[Tuple[float, int, str, str]] = None
            for wi in range(n_old):
                n_slot = week_slot(wi, n)
                if n_slot is None or n_slot == target:
                    continue
                week = weeks[wi]
                room_n = room_of.get(n)
                for donor in pool:
                    if donor == n or week_slot(wi, donor) != target:
                        continue
                    room_d = room_of.get(donor)
                    if room_n and room_n == room_d:
                        continue  # same room: not a real reassignment, skip rather than special-case it
                    if would_repeat(n, wi, target) or would_repeat(donor, wi, n_slot):
                        continue
                    donor_total = sum(1 for w2 in range(n_old) if week_slot(w2, donor) == target)
                    if donor_total < 2:
                        continue  # would just hand the donor a new zero-case
                    if room_clashes(week, n, donor, room_n, target) or room_clashes(week, donor, n, room_d, n_slot):
                        continue
                    cost = hist[n][target] + hist[donor][n_slot]
                    if best is None or cost < best[0]:
                        best = (cost, wi, donor, n_slot)
            if best is None:
                continue  # genuinely unavoidable
            _, wi, donor, n_slot = best
            do_swap(wi, n, donor, target, n_slot)


# --------------------------------------------------------------------------
# Main entry point
# --------------------------------------------------------------------------
def build_roster(inputs: Inputs) -> Roster:
    problems = validate(inputs)
    if problems:
        raise InputError(problems)

    s = inputs.settings
    staff_keys: List[Tuple[str, Staff]] = []
    for i, st in enumerate(inputs.staff):
        key = st.name if st.role not in ("vacant", "blank") else f"{st.role}#{i}"
        staff_keys.append((key, st))
    working = [(k, st) for k, st in staff_keys if st.role in ("rotating", "fixed", "paired", "static")]
    by_name: Dict[str, Staff] = {st.name: st for _, st in working}
    pair = [st.name for _, st in working if st.role == "paired"]

    room_of: Dict[str, str] = {n: st.room for n, st in by_name.items() if st.room}

    group_of: Dict[str, Optional[str]] = {
        n: ("Y" if st.room in s.younger_rooms else "O" if st.room in s.older_rooms else None)
        for n, st in by_name.items()
    }
    # Newer rules only: each rotating person's slot per week (oldest first,
    # starting with the archived weeks before this roster), and how many
    # days each person has been moved up/back to cover this build.
    window: Dict[str, list] = {
        n: [(sl, False, False) for sl in inputs.prior_slots.get(n, [])]
        for n, st in by_name.items() if st.role == "rotating"
    }
    cover_count: Counter = Counter()
    joined: set = set()  # rotators already given a team-average starting position
    n_rotating = sum(1 for st in by_name.values() if st.role == "rotating")
    n_pair = sum(1 for st in by_name.values() if st.role == "paired")
    window_weeks = s.fairness_weeks or auto_fairness_weeks(
        n_rotating, s.min_open[s.floors[0]] - (1 if n_pair else 0), s.min_close[s.floors[0]] - (1 if n_pair else 0)
    )

    def pre_rot(name: str, d: date) -> bool:
        st = by_name.get(name)
        return bool(st and st.role == "rotating" and st.rotate_from and d < st.rotate_from)

    new_start = s.new_rules_start
    n_old_weeks = sum(
        1 for wi in range(s.weeks)
        if not (new_start and s.roster_start + timedelta(weeks=wi) >= new_start)
    )

    hist: Dict[str, Counter] = {n: Counter(inputs.history.get(n, {})) for n in by_name}
    period: Dict[str, Counter] = {n: Counter() for n in by_name}
    last_slot: Dict[str, str] = {n: v for n, v in inputs.last_slot.items() if n in by_name}
    checks: List[Check] = []
    weeks: List[WeekRoster] = []

    def leave_kind(name: str, d: date) -> Optional[str]:
        if d in s.closure_days:
            return s.closure_days[d]  # closed for everyone (bank holiday)
        st = by_name.get(name)
        if st is not None:
            if st.start_date and d < st.start_date:
                return "Not yet started"
            if st.end_date and d > st.end_date:
                return "Left"
        for lv in inputs.leave:
            if lv.name == name and lv.covers(d):
                return lv.kind
        return None

    def credited_kind(name: str, d: date) -> Optional[str]:
        """Like leave_kind, but a leave request with a known end date
        doesn't count - only employment boundaries and open-ended leave do.
        Used only to work out who else's slot moved *because of* someone's
        temporary leave, for the "changed to cover" highlight - never for
        what's actually scheduled. Open-ended leave (no return date) is the
        team's new normal for this build, not a one-off to compare against,
        so it stays a real absence here too, same as leave_kind."""
        st = by_name.get(name)
        if st is not None:
            if st.start_date and d < st.start_date:
                return "Not yet started"
            if st.end_date and d > st.end_date:
                return "Left"
        for lv in inputs.leave:
            if lv.name == name and lv.covers(d) and lv.end is None:
                return lv.kind
        return None

    def override_slot(name: str, d: date) -> Optional[str]:
        found = None
        for ov in inputs.overrides:  # the last matching row wins
            if ov.name == name and ov.covers(d) and ov.slot:
                found = ov.slot
        return found

    def override_text(name: str, d: date) -> Optional[str]:
        found = None
        for ov in inputs.overrides:
            if ov.name == name and ov.covers(d) and ov.text:
                found = ov.text
        return found

    def bounded_override(name: str, d: date) -> bool:
        """True if the override in effect for this person on this day has a
        known end date - a temporary, one-off adjustment, as opposed to an
        open-ended standing pin (e.g. the paired person's permanent early
        slot). Only the former counts as a "changed today" highlight; a
        standing pin is just how that person's week normally looks, so
        flagging it every day would be noise, not signal."""
        found = None
        for ov in inputs.overrides:
            if ov.name == name and ov.covers(d) and (ov.slot or ov.text):
                found = ov
        return found is not None and found.end is not None

    def effective_override(name: str, d: date) -> Tuple[Optional[str], bool]:
        """(slot, ignored). An override on a paired person only applies on days
        when their partner is away; otherwise the pairing rule wins."""
        ov = override_slot(name, d)
        if ov and by_name[name].role == "paired":
            partner = pair[1] if name == pair[0] else pair[0]
            if not leave_kind(partner, d):
                return None, True
        return ov, False

    def cost_fn(name: str, slot: str) -> float:
        return _cost(hist, last_slot, name, slot)

    # A week the creche is closed on every day does not use up anyone's turn:
    # the rotation, the fairness memory and the tie-break order all carry on
    # from the last open week when it reopens. `rot_wi` counts open weeks.
    rot_wi = 0
    for wi in range(s.weeks):
        monday = s.roster_start + timedelta(weeks=wi)
        days = [monday + timedelta(days=i) for i in range(NDAYS)]
        fully_closed = all(d in s.closure_days for d in days)
        recent_cover: Dict[Tuple[str, str], Dict[str, list]] = {}  # per floor and cover slot: name -> [first day, last day, days in a row]
        present = {n: [d for d in days if not leave_kind(n, d) and not pre_rot(n, d)] for n in by_name}
        new_rules = bool(new_start and monday >= new_start)
        # A room move applies from its date; weeks before it keep the old room.
        for n, st0 in by_name.items():
            if st0.room_from:
                r0 = st0.room if monday >= st0.room_from else st0.prev_room
                if r0:
                    room_of[n] = r0
                else:
                    room_of.pop(n, None)
                group_of[n] = "Y" if r0 in s.younger_rooms else "O" if r0 in s.older_rooms else None
        # A person who joins the rotation this week starts at the team's
        # average (not at zero, which would make them the most "owed" and send
        # them every opening and closing at once).
        for n, st0 in by_name.items():
            if st0.role == "rotating" and st0.rotate_from and n not in joined and monday >= st0.rotate_from:
                joined.add(n)
                others = [o for o, so in by_name.items() if so.role == "rotating" and o != n and o in window and not pre_rot(o, monday)]
                if others:
                    for sl in SLOTS:
                        hist[n][sl] = round(sum(hist[o][sl] for o in others) / len(others))
                    stats = [_window_stats(window[o], window_weeks) for o in others]
                    avg_o = round(sum(x[0] for x in stats) / len(others))
                    avg_c = round(sum(x[1] for x in stats) / len(others))
                    avg_m1 = round(sum(x[4].get("mid1", 0) for x in stats) / len(others))
                    avg_m2 = round(sum(x[4].get("mid2", 0) for x in stats) / len(others))
                    window[n] = [(sl, False, False) for sl in ["early"] * avg_o + ["mid1"] * avg_m1 + ["late"] * avg_c + ["mid2"] * avg_m2]
        mix_days: Dict[tuple, list] = {}

        # ---- weekly base -------------------------------------------------
        def compute_base(
            present_map: Dict[str, List[date]], ideal_base: Optional[Dict[str, str]] = None,
        ) -> Dict[str, str]:
            # `ideal_base`, when given, is each rotating person's slot at full
            # strength (computed by a prior, baseline call to this same
            # function) - the real week's rotating assignments are then
            # patched from it (only as many people moved as this week's
            # actual absences require) rather than solved fresh, so one
            # person's leave doesn't reshuffle others who were never at risk.
            # Fixed staff, the pair, and manual overrides are unaffected -
            # those are already exact, not a fairness-driven solve.
            #
            # An override that covers every day someone's in this week
            # decides their base slot for the whole week, same as before -
            # that's what an open-ended override (e.g. a permanent pinned
            # shift) means. A shorter one - a single day, or any run that
            # doesn't reach every present day - only ever applies to the
            # specific day(s) it names, via effective_override() in the
            # daily pass below; it's deliberately NOT let anywhere near the
            # weekly base here, or it would silently drag every other day
            # that week along with it too, which is not what a one-day
            # manual adjustment means.
            manual: Dict[str, str] = {}
            for n, st in by_name.items():
                if st.role == "static" or not present_map[n]:
                    continue
                ovs = [o for o in (effective_override(n, d)[0] for d in present_map[n]) if o]
                if ovs and len(ovs) == len(present_map[n]):
                    c = Counter(ovs)
                    manual[n] = max(c, key=lambda sl: (c[sl], -SLOTS.index(sl)))

            base: Dict[str, str] = {}
            for n, st in by_name.items():
                if st.role == "fixed" and present_map[n]:
                    base[n] = manual.get(n, st.fixed_slot or "early")
            if pair:
                a, b = pair
                base.update(_choose_pair(a, b, bool(present_map[a]), bool(present_map[b]), hist, last_slot))
                for n, partner in ((a, b), (b, a)):
                    if n in manual and not present_map[partner]:
                        base[n] = manual[n]  # pairing is suspended all week: follow the override
            for floor in s.floors:
                floor_people = [st for st in by_name.values() if st.floor == floor]
                for st in floor_people:
                    if st.role == "rotating" and st.name in manual:
                        base[st.name] = manual[st.name]
                pre = Counter(base[st.name] for st in floor_people if st.name in base)
                members = [
                    st.name
                    for st in floor_people
                    if st.role == "rotating" and present_map[st.name] and st.name not in manual
                ]
                # If the pair isn't covering closing this week (both away, or
                # the one present is pinned elsewhere) and a fallback closer
                # is set for this floor, plan the base around them taking the
                # pair's spot - not stacking a full rotating close count on
                # top of them. Any day the fallback doesn't actually apply
                # (e.g. a shorter day) is still caught and topped back up by
                # the daily repair pass.
                min_close = s.min_close[floor]
                if (
                    s.fallback_closer
                    and pair
                    and by_name.get(s.fallback_closer)
                    and by_name[s.fallback_closer].floor == floor
                    and not any(base.get(p) == "late" for p in pair if by_name.get(p) and by_name[p].floor == floor)
                ):
                    min_close = max(0, min_close - 1)
                if members:
                    # Same-room staff can't share a slot: seed with whichever
                    # slots this room already has claimed by people decided
                    # before the rotating pool (fixed staff, the pair,
                    # manual overrides), so e.g. Jason's own slot rules it
                    # out for his ECEC 2 room-mates even though he isn't in
                    # `members`.
                    taken_by_room: Dict[str, set] = {}
                    for n, slot in base.items():
                        r = room_of.get(n)
                        if r:
                            taken_by_room.setdefault(r, set()).add(slot)
                    ext_taken = {r: set(v) for r, v in taken_by_room.items()}
                    if ideal_base is None:
                        if new_rules:
                            base.update(
                                _assign_weekly_base_v2(
                                    members, pre, s.min_open[floor], min_close, window, window_weeks,
                                    last_slot, rot_wi, room_of, taken_by_room, group_of,
                                )
                            )
                        else:
                            base.update(
                                _assign_weekly_base(
                                    members, pre, s.min_open[floor], min_close, hist, last_slot, rot_wi,
                                    room_of, taken_by_room, s.weeks,
                                )
                            )
                    else:
                        base.update(
                            _patch_weekly_base(
                                members, ideal_base, pre, s.min_open[floor], min_close, hist, last_slot, rot_wi,
                                room_of, taken_by_room, s.weeks, not new_rules,
                            )
                        )
                    if new_rules and ideal_base is None:
                        # Age-group mix is only a preference for the full-strength
                        # week; a week with absences is patched from it and is
                        # never reshuffled for the mix.
                        mine = {n: base[n] for n in members if n in base}
                        _fix_mid_mix(mine, room_of, group_of, ext_taken)
                        base.update(mine)
            return base

        # Two different counterfactuals, for two different jobs - keep them
        # separate rather than reusing one for both:
        #
        # `base_if_nobody_away`: bounded leave doesn't count as absence,
        # open-ended does (credited_kind) - used only to decide who's
        # "covering because of leave" for the highlight, below. Never feeds
        # the real schedule.
        #
        # `full_rotating_base`: the rotating pool at full strength (nobody
        # in it ever absent this week), but fixed hours and the pair's
        # presence are exactly the real week's - used as the patch baseline
        # for the real schedule itself. It has to match the real week's own
        # opening/closing requirements exactly (not credited_kind's - a
        # bounded absence elsewhere, e.g. suspending the pair, genuinely
        # changes how many the rotating pool needs to supply this week),
        # or "patch, don't reshuffle" ends up patching against the wrong
        # target and can under- or over-supply cover, or hand someone a
        # slot a real, non-rotating claim already holds. Only the rotating
        # pool itself is forced "present" here - that's the one absence
        # this patch is meant to absorb without disturbing anyone else.
        present_credit = {n: [d for d in days if not credited_kind(n, d) and not pre_rot(n, d)] for n in by_name}
        base_if_nobody_away = compute_base(present_credit)
        present_full_rotating = {
            n: ([d for d in days if not pre_rot(n, d)] if st.role == "rotating" else present[n])
            for n, st in by_name.items()
        }
        full_rotating_base = compute_base(present_full_rotating)
        base = compute_base(present, full_rotating_base)

        # `full_base`: like `full_rotating_base`, but the pair is forced
        # "present" too - a second, deliberately unused-by-the-real-build
        # counterfactual ("if literally nobody was away this week, what
        # would everyone's slot be"), kept only for exports that show a
        # person's intended shift straight through their own holiday/sick
        # week instead of blanking it. Computed separately from
        # `full_rotating_base` (which only forces the rotating pool) so
        # widening it here can never change what "patch, don't reshuffle"
        # patches the real schedule against.
        present_everyone_rotation_driven = {
            n: ([d for d in days if not pre_rot(n, d)] if st.role in ("rotating", "paired") else present[n])
            for n, st in by_name.items()
        }
        full_base = compute_base(present_everyone_rotation_driven)
        covering_because_of_leave = {
            n for n in base
            if by_name[n].role == "rotating"
            and n in base_if_nobody_away
            and base[n] != base_if_nobody_away[n]
        }

        # ---- daily pass --------------------------------------------------
        cells: Dict[Tuple[str, date], Assignment] = {}
        ignored_override: Dict[str, List[date]] = {}
        for d in days:
            slot_of: Dict[str, str] = {}
            overridden: set = set()
            bounded_overridden: set = set()  # subset of overridden with a known end date
            adjusted: set = set()  # names moved today to cover someone else's absence
            for key, st in staff_keys:
                if st.role == "blank":
                    cells[(key, d)] = Assignment("blank")
                    continue
                if st.role == "vacant":
                    cells[(key, d)] = Assignment("vacant", text=st.hours[d.weekday()] or st.note)
                    continue
                lk = leave_kind(st.name, d)
                if lk:
                    cells[(key, d)] = Assignment("leave", text=lk)
                    continue
                if pre_rot(st.name, d):
                    cells[(key, d)] = Assignment("static", text=st.hours[d.weekday()] or st.note)
                    continue
                if st.role == "static":
                    text = override_text(st.name, d) or st.hours[d.weekday()] or st.note
                    if is_off(text):
                        cells[(key, d)] = Assignment("leave", text="OFF")
                    else:
                        cells[(key, d)] = Assignment("static", text=text)
                    continue
                ov, ignored = effective_override(st.name, d)
                if ignored:
                    ignored_override.setdefault(st.name, []).append(d)
                if ov:
                    slot_of[st.name] = ov
                    overridden.add(st.name)
                    if bounded_override(st.name, d):
                        bounded_overridden.add(st.name)
                else:
                    soft = inputs.soft_slots.get(st.name, {}).get(d.isoformat()) if st.role == "rotating" else None
                    slot_of[st.name] = soft or base[st.name]

            if d in s.closure_days:
                continue  # closed: nobody works, so no cover, pairing or room rule applies

            # A day with someone away is judged on opening / closing cover only:
            # the age-group mix is not checked (or reported) on it.
            away_today = any(
                (key, d) in cells and cells[(key, d)].kind == "leave"
                and cells[(key, d)].text not in ("Bank Holiday", "OFF", "Maternity Leave")
                for key, st2 in staff_keys if st2.role in ("rotating", "paired")
            )

            fb = s.fallback_closer
            fb_assignment = cells.get((fb, d)) if fb else None
            # The fallback closer covers whenever they're actually working that
            # day (not on leave/OFF) - their own typed hours don't gate it, since
            # covering closing IS them working later than usual that day, not a
            # condition they either happen to meet or don't. Their displayed
            # hours are extended below to say so, rather than leave the roster
            # showing their normal (shorter) hours while they're relied on to
            # close.
            fb_available = (
                fb is not None
                and fb in by_name
                and fb_assignment is not None
                and fb_assignment.kind == "static"
            )

            # Half days: the person is at work, but a morning off means they are not
            # there for the opening and an afternoon off means they are not there
            # for the closing. For the cover counts only, such a person is treated
            # as on a middle shift and cannot be moved.
            part_today: Dict[str, Tuple[str, str]] = {}
            for lv in inputs.part_leave:
                if lv.covers(d) and lv.name in slot_of:
                    part_today[lv.name] = (lv.part, lv.kind)
            real_slot: Dict[str, str] = {}
            for n, (pt, _kind) in part_today.items():
                if pt == "am" and slot_of[n] == "early":
                    real_slot[n], slot_of[n] = "early", "mid1"
                elif pt == "pm" and slot_of[n] == "late":
                    real_slot[n], slot_of[n] = "late", "mid2"
            frozen = set(overridden) | set(real_slot)

            for floor in s.floors:
                need = _needs(floor, s)
                fallback_covering = False
                if fb_available and pair and by_name[fb].floor == floor and need.get("late", 0) > 0:
                    covered = any(
                        slot_of.get(p) == "late" for p in pair if by_name.get(p) and by_name[p].floor == floor
                    )
                    if not covered:
                        need = dict(need)
                        need["late"] = max(0, need["late"] - 1)
                        fallback_covering = True
                        checks.append(
                            Check(
                                "INFO",
                                "Closing fallback",
                                f"{fb} covers closing on {fmt_day(d)} because neither {pair[0]} nor {pair[1]} is closing.",
                                d,
                                wi,
                            )
                        )
                        # Their displayed hours stay exactly as typed - covering
                        # closing doesn't rewrite the roster sheet on their
                        # behalf. If the manager wants their hours to actually
                        # show as later that day, that's a manual override she
                        # types in herself, same as any other change.
                _repair_floor(d, floor, slot_of, frozen, by_name, s, cost_fn, checks, wi, need=need, room_of=room_of, adjusted=adjusted,
                              new_rules=new_rules, cover_count=cover_count, recent=recent_cover, lookahead=inputs.lookahead)
                if fallback_covering:
                    _cap_late_for_fallback(d, floor, slot_of, frozen, by_name, s, need, cost_fn, checks, wi, fb, room_of=room_of, adjusted=adjusted)
                _check_floor(d, floor, slot_of, by_name, s, checks, wi, need=need)
                if new_rules and not away_today:
                    for mid in ("mid1", "mid2"):
                        group = [n for n in slot_of if slot_of[n] == mid and by_name[n].floor == floor]
                        kinds = {group_of.get(n) for n in group}
                        if len(group) >= 2:
                            for kind, label in (("Y", "younger-room"), ("O", "older-room")):
                                if kind not in kinds:
                                    mix_days.setdefault((mid, label), []).append(d)

            # A half-day person is left out of the same-room check that day (they are
            # not there for that start).
            _check_rooms(d, {n: sl for n, sl in slot_of.items() if n not in real_slot}, room_of, s.shifts, checks, wi)
            for n, sl in real_slot.items():
                slot_of[n] = sl

            def away_today(slot_wanted):
                # rotating colleagues away today whose own slot is the one being covered
                # (all of them if none can be matched)
                away = [
                    o for o, so in by_name.items()
                    if so.role == "rotating" and (o, d) in cells and cells[(o, d)].kind == "leave"
                    and cells[(o, d)].text not in ("Bank Holiday", "OFF", "Maternity Leave")
                    and not cells[(o, d)].text.startswith("Closed")
                ]
                # (an absent person's own slot: this week's plan, else the saved plan)
                same = [o for o in away if (base.get(o) or inputs.lookahead.get(o, {}).get(d.isoformat())) == slot_wanted]
                part_gap = [o for o, rs in real_slot.items() if rs == slot_wanted]   # half day: not there for this opening / closing
                return same or part_gap or away

            for name, slot in slot_of.items():
                if name in adjusted:
                    note_cover = away_today(slot)
                else:
                    note_cover = list(inputs.cover_notes.get(name, {}).get(d.isoformat(), [])) \
                        if inputs.lookahead.get(name, {}).get(d.isoformat()) == slot else []
                text, part_label = s.shifts[slot].label, ""
                if name in part_today:
                    pt, pkind = part_today[name]
                    sh = s.shifts[slot]
                    start_min = sh.start.hour * 60 + sh.start.minute
                    end_min = sh.end.hour * 60 + sh.end.minute
                    if pt == "am":      # 4 hours' work, then an hour off: back 5 hours after the start
                        text = f"{t12(time((start_min + 300) // 60 % 24, (start_min + 300) % 60))} – {t12(sh.end)}"
                        part_label = f"{pkind} – morning off"
                    else:               # works the first 4 hours, then goes home
                        text = f"{t12(sh.start)} – {t12(time((start_min + 240) // 60 % 24, (start_min + 240) % 60))}"
                        part_label = f"{pkind} – afternoon off"
                cells[(name, d)] = Assignment(
                    "shift", slot, text,
                    part_label=part_label,
                    saved_cover=note_cover,
                    overridden=name in overridden,
                    # Highlighted whenever this cell isn't what the normal
                    # rotation would have given them: a same-day repair
                    # swap or weekly reshuffle to cover someone else's
                    # leave (adjusted / covering_because_of_leave), or a
                    # manager's own temporary manual pick for this day
                    # (bounded_overridden) - the person directly moved
                    # should read as changed just as much as whoever moved
                    # to cover them. An open-ended standing pin (no end
                    # date) doesn't count - that's just how that person's
                    # week normally looks, not a recent change.
                    adjusted=name in adjusted or name in covering_because_of_leave or name in bounded_overridden,
                )

        # ---- pairing report ---------------------------------------------
        if pair:
            _report_pairing(pair, days, cells, leave_kind, ignored_override, checks, wi, s.closure_days)

        weeks.append(WeekRoster(monday, days, cells, full_base=full_base))

        for (mid, label), mdays in mix_days.items():
            checks.append(
                Check(
                    "WARNING",
                    "Age-group mix",
                    f"The {t12(s.shifts[mid].start)} group has no {label} staff on {fmt_days(mdays)}.",
                    mdays[0],
                    wi,
                )
            )
        if not fully_closed:
            for n in window:
                r = room_of.get(n)
                held = {base[o] for o, st2 in by_name.items() if o in base and st2.role != "rotating" and room_of.get(o) == r} if r else set()
                window[n].append((base.get(n), "early" in held, "late" in held))

            # ---- update fairness memory ------------------------------------
            for n in by_name:
                slots = [cells[(n, d)].slot for d in days if cells[(n, d)].kind == "shift"]
                for sl in slots:
                    period[n][sl] += 1
                if slots:
                    last_slot[n] = _most_common_slot(slots)
                # hist (which decides *future* weeks' base-slot ordering) is
                # credited for the week's whole base slot, not just the days
                # actually worked - so a leave that doesn't empty the whole
                # week (the person still has a base slot that week) changes
                # only that person's own cells and whichever day(s) genuinely
                # need someone else to cover, via the daily repair pass above -
                # not everyone else's rotation in the weeks that follow, just
                # because the absent person's own count came out lower than a
                # full week would have given them. (A leave that empties the
                # whole week has no base slot to credit here, and needs the
                # rest of the team's real slots that week to genuinely change
                # to cover it - that part of the rebalancing is real and does
                # carry forward, same as it always has.) period (the Fairness
                # screen) stays truthful to days actually worked either way.
                if n in base:
                    hist[n][base[n]] += NDAYS
                    last_slot[n] = base[n]
                else:
                    for sl in slots:
                        hist[n][sl] += 1
            rot_wi += 1

    _balance_protected_slots(weeks, by_name, room_of, period, hist, last_slot, inputs.last_slot, n_old_weeks)

    # Output order only: rows may be moved for display without touching the
    # order the planner used.
    shown_keys = sorted(
        enumerate(staff_keys),
        key=lambda iks: (iks[1][1].display_order if iks[1][1].display_order is not None else iks[0], iks[0]),
    )
    return Roster(
        inputs=inputs,
        staff_keys=[ks for _, ks in shown_keys],
        weeks=weeks,
        checks=checks,
        period_counts={n: dict(c) for n, c in period.items()},
        cumulative_counts={n: dict(c) for n, c in hist.items()},
        last_slot=dict(last_slot),
    )


# --------------------------------------------------------------------------
# Protected (locked) weeks - keeping an already-shared roster from
# rippling when an unrelated later change comes in
# --------------------------------------------------------------------------
def extract_locked_slots(
    roster: Roster, days: Optional[set] = None
) -> Dict[str, Dict[str, str]]:
    """Each rotating/paired person's actual slot, keyed by ISO date, across
    `roster` - the shape settings/lockedRoster stores. `days` (a set of
    `date`), when given, limits this to just those calendar dates - the
    usual case, since the whole point of locking is that a day nobody
    asked to change keeps whatever it was already locked to, not whatever
    this particular build happened to compute."""
    out: Dict[str, Dict[str, str]] = {}
    for week in roster.weeks:
        for d in week.days:
            if days is not None and d not in days:
                continue
            for _, st in roster.staff_keys:
                if st.role not in ("rotating", "paired") or not st.name:
                    continue
                cell = week.cells.get((st.name, d))
                if cell is not None and cell.kind == "shift":
                    out.setdefault(st.name, {})[d.isoformat()] = cell.slot
    return out


def mark_cover(roster: Roster, overrides=()) -> None:
    """Also highlight a day where someone works a different shift from
    the rest of their own week while a colleague is away - they are
    covering. The colleague must have been working that week (a
    part-week absence) or the week before (a leave that has just begun),
    so a long-running leave does not colour everyone for months. This is
    in addition to "differs from the saved version" above: a cover shift
    that was saved along with the leave is still cover."""
    for week in roster.weeks:
        for cell in week.cells.values():
            if cell.kind == "shift" and cell.saved_cover:
                cell.adjusted = True
                cell.cover_for = list(cell.saved_cover)
    for wi, week in enumerate(roster.weeks):
        prev = roster.weeks[wi - 1] if wi > 0 else None

        def working(w, key) -> bool:
            return any((c := w.cells.get((key, dd))) is not None and c.kind == "shift" for dd in w.days)

        away_on: Dict[date, List[str]] = {}
        for d in week.days:
            away = []
            for key, st in roster.staff_keys:
                if st.role not in ("rotating", "paired") or not st.name:
                    continue
                c = week.cells.get((key, d))
                if c is None or c.kind != "leave" or c.text == "Bank Holiday" or c.text.startswith("Closed"):
                    continue
                if working(week, key) or (prev is not None and working(prev, key)):
                    away.append(st.name)
            if away:
                away_on[d] = away
        if not away_on:
            continue
        for key, st in roster.staff_keys:
            if st.role not in ("rotating", "paired") or not st.name:
                continue
            # A person's normal shift is the one they have on the days nobody
            # is away. Judging it by "most days of the week" goes wrong as
            # soon as someone covers on more days than they are normal.
            shifts = {d: week.cells[(key, d)].slot for d in week.days
                      if (key, d) in week.cells and week.cells[(key, d)].kind == "shift"}
            # Cover the roster itself recorded is exact; the guess below is only
            # for people with no recorded cover this week.
            if any(week.cells[(key, d)].saved_cover for d in shifts):
                continue
            # A day the manager changed by hand (a swap, an adjusted shift) says
            # nothing about the person's normal shift.
            manual_days = {d for o in overrides if o.note and o.name == st.name and o.end is not None
                           for d in week.days if o.covers(d)}
            clean = [shifts[d] for d in week.days if d in shifts and d not in away_on and d not in manual_days]
            pool = clean or list(shifts.values())
            if not pool:
                continue
            usual = max(dict.fromkeys(pool), key=pool.count)
            for d, slot in shifts.items():
                cell = week.cells[(key, d)]
                if d in away_on and not cell.adjusted and slot != usual:
                    cell.adjusted = True
                    cell.cover_for = list(away_on[d])


def extract_cover_notes(roster: Roster, days: Optional[set] = None) -> Dict[str, Dict[str, List[str]]]:
    """{name: {iso_date: [names covered]}} for every cover shift (the shape stored
    beside the locked slots), so the colour and "covers X" survive reloads."""
    out: Dict[str, Dict[str, List[str]]] = {}
    for week in roster.weeks:
        for d in week.days:
            if days is not None and d not in days:
                continue
            for _, st in roster.staff_keys:
                if not st.name or st.role not in ("rotating", "paired"):
                    continue
                cell = week.cells.get((st.name, d))
                if cell is not None and cell.kind == "shift" and cell.saved_cover:
                    out.setdefault(st.name, {})[d.isoformat()] = list(cell.saved_cover)
    return out


def mark_manual(roster: Roster, overrides) -> None:
    """Keep a manually swapped / adjusted shift coloured for as long as the
    adjustment exists (it is saved into the roster at once, so it would
    otherwise look unchanged). Only adjustments that carry a note are marked."""
    for o in overrides:
        if not o.note or not o.slot or o.end is None:
            continue
        for week in roster.weeks:
            for d in week.days:
                if not o.covers(d):
                    continue
                for key, st in roster.staff_keys:
                    if st.name != o.name:
                        continue
                    cell = week.cells.get((key, d))
                    if cell is not None and cell.kind == "shift" and cell.slot == o.slot:
                        cell.adjusted = True
                        cell.note = o.note


def build_protected_roster(
    inputs: Inputs,
    locked_roster: Dict[str, Dict[str, str]],
    touched_ranges: List[Tuple[date, date]],
    highlight_ranges: Optional[List[Tuple[date, date]]] = None,
    free_names: Optional[set] = None,
    free_ranges: Optional[List[Tuple[date, date]]] = None,
    soft_ranges: Optional[List[Tuple[date, date]]] = None,
    locked_covers: Optional[Dict[str, Dict[str, List[str]]]] = None,
) -> Roster:
    """Build the roster, then pin every rotating/paired person's day back
    to `locked_roster` (their last known-good slot: {name: {iso_date:
    slot}}) for any day that falls outside `touched_ranges` - so one new
    leave or override only ever changes the week(s) its own dates
    actually cover, never the fairness rebalancing rippling into weeks
    already shared with staff. `touched_ranges` is a list of (start, end)
    date pairs, inclusive both ends; an empty list protects every locked
    day, a single (date.min, date.max) pair opens everything (e.g. after
    a staff change, which can legitimately need to reach every week).

    A day with no entry in `locked_roster` yet (nothing's ever locked it)
    is left exactly as freshly computed - there's nothing to protect it
    against. A day inside `touched_ranges` is also left exactly as
    computed, for everyone, not just whoever's leave/override put it
    there - that's deliberate: a day genuinely open to a new change needs
    its normal cover-adjustment freedom (e.g. someone else picking up an
    opening shift the day a colleague's new leave falls on), not a
    half-protected state where the person on leave can move but nobody
    else can adjust around them.

    `soft_ranges` (default: all of `touched_ranges`) are the days a NEW event
    opened: they start from everyone's saved shift and only cover repair moves
    people. A day opened by a REMOVED event is recomputed freely instead, so
    taking a leave or swap back restores the natural shifts.

    `free_names` + `free_ranges` open a day for specific PEOPLE only (the
    person just added, or who just changed room): inside `free_ranges` they
    are planned freely while everyone else stays pinned to the saved shift,
    so a staff change moves the person it is about and nobody else.

    Callers that want this build's results to become the NEW lock for
    the days that were open should call extract_locked_slots(result,
    days=<the touched calendar dates>) and merge that into their stored
    lockedRoster - never the whole roster, which would just overwrite the
    lock with this build's output and silently stop protecting anything.

    Pinning one day's rotation back to its locked slot is itself a change
    to who's "already used" that slot that week, so it can nudge the
    rotating pool's room-clash/least-done-first logic to reassign some
    OTHER, previously-matching day away from its own locked slot - the
    same joint, non-decomposable behaviour that makes a partial override
    ripple in build_roster() generally. So this corrects in rounds: build,
    find every locked day that doesn't match, pin those via overrides,
    rebuild, and repeat until a round finds nothing left to fix. Each
    round's pins are cumulative (on top of every earlier round's), and the
    loop is capped (`_MAX_ROUNDS`) so a locked_roster that can never be
    fully honoured (e.g. it contradicts a hard pairing/cover rule for an
    open day) can't spin forever - that unlikely case returns the last
    round's roster, which is still a valid, checked build, just not a
    perfect match to every locked day.
    """

    def is_touched(d: date) -> bool:
        return any(a <= d <= b for a, b in touched_ranges)

    def find_corrections(roster: Roster) -> List[Override]:
        corrections: List[Override] = []
        for week in roster.weeks:
            for d in week.days:
                if is_touched(d):
                    continue
                for _, st in roster.staff_keys:
                    if st.role not in ("rotating", "paired") or not st.name:
                        continue
                    if free_names and st.name in free_names and any(a <= d <= b for a, b in (free_ranges or [])):
                        continue
                    locked_slot = locked_roster.get(st.name, {}).get(d.isoformat())
                    if locked_slot is None:
                        continue
                    cell = week.cells.get((st.name, d))
                    if cell is not None and cell.kind == "shift" and cell.slot != locked_slot:
                        corrections.append(Override(name=st.name, start=d, end=d, slot=locked_slot))
        return corrections

    def clear_stale_adjusted(roster: Roster) -> None:
        """A cell's `adjusted` highlight means "this is different from what
        the normal rotation would have given them" - a deliberate heads-up
        the day it's new. Left as the engine computes it, that comparison
        is against a fixed, never-changing counterfactual (this person's
        slot had no one ever gone on leave), so once a leave/override is a
        few builds old, every cell it ever touched would stay highlighted
        forever - not "just changed", just permanently flagged. A day
        outside touched_ranges is, by definition, already-shared old news
        (that's the whole point of locking it), so its highlight should
        have expired along with its right to rebalance; clear it in place
        rather than leave stale amber on a settled week.
        """
        # `highlight_ranges` (the days a real leave/override change covers)
        # decides what keeps its highlight; `touched_ranges` only decides
        # what's free to recompute. They differ when a structural edit
        # (a staff change) opens later weeks for recomputing without any
        # leave having changed there - nothing "changed to cover" anyone,
        # so nothing should be coloured.
        keep = touched_ranges if highlight_ranges is None else highlight_ranges
        for week in roster.weeks:
            for d in week.days:
                if any(a <= d <= b for a, b in keep):
                    continue
                for key, _ in roster.staff_keys:
                    cell = week.cells.get((key, d))
                    if cell is not None and cell.adjusted:
                        cell.adjusted = False

    def mark_changes(roster: Roster) -> None:
        """A cell is highlighted only when its shift differs from the version
        already saved (the lock) - that is, when it is genuinely a change to
        what was shared. The engine's own "adjusted" flag compares against a
        no-leave counterfactual instead, which is not what anyone saw, so it
        is replaced here. A day with no saved version is never highlighted."""
        for week in roster.weeks:
            for d in week.days:
                for key, st in roster.staff_keys:
                    if st.role not in ("rotating", "paired") or not st.name:
                        continue
                    cell = week.cells.get((key, d))
                    if cell is None or cell.kind != "shift":
                        continue
                    locked = locked_roster.get(st.name, {}).get(d.isoformat())
                    cell.adjusted = locked is not None and locked != cell.slot

    # A day a new change opens starts from everyone's saved shift (the repair
    # below still moves whoever cover truly needs), instead of a fresh weekly
    # solve that would reshuffle people who were never affected.
    soft: Dict[str, Dict[str, str]] = {}
    for week_i in range(inputs.settings.weeks):
        for off in range(NDAYS):
            d0 = inputs.settings.roster_start + timedelta(days=week_i * 7 + off)
            if not any(a <= d0 <= b for a, b in (touched_ranges if soft_ranges is None else soft_ranges)):
                continue
            for st0 in inputs.staff:
                if st0.role != "rotating" or not st0.name:
                    continue
                if free_names and st0.name in free_names and any(a <= d0 <= b for a, b in (free_ranges or [])):
                    continue
                sl0 = locked_roster.get(st0.name, {}).get(d0.isoformat())
                if sl0:
                    soft.setdefault(st0.name, {})[d0.isoformat()] = sl0
    inputs = dataclasses.replace(inputs, soft_slots=soft, lookahead=locked_roster, cover_notes=locked_covers or {})

    _MAX_ROUNDS = 10
    pins: List[Override] = []
    roster = build_roster(inputs)
    for _ in range(_MAX_ROUNDS):
        new_corrections = find_corrections(roster)
        if not new_corrections:
            clear_stale_adjusted(roster)
            mark_changes(roster)
            mark_cover(roster, inputs.overrides)
            mark_manual(roster, inputs.overrides)
            return roster
        pins = pins + new_corrections
        protected_inputs = dataclasses.replace(inputs, overrides=list(inputs.overrides) + pins)
        roster = build_roster(protected_inputs)
    clear_stale_adjusted(roster)
    mark_changes(roster)
    mark_cover(roster, inputs.overrides)
    mark_manual(roster, inputs.overrides)
    return roster


# --------------------------------------------------------------------------
# Daily repair and checks
# --------------------------------------------------------------------------
# Longest run of days one person covers for the same absence (a 5-day absence is
# then split between two people, each on consecutive days).
COVER_BLOCK_MAX = 3


def _needs(floor: str, s) -> Dict[str, int]:
    return {"early": s.min_open[floor], "late": s.min_close[floor]}


def _would_clash(n, target_slot, slot_of, room_of) -> bool:
    room = room_of.get(n) if room_of else None
    if not room:
        return False
    return any(
        other != n and room_of.get(other) == room and slot_of.get(other) == target_slot
        for other in slot_of
    )


def _repair_floor(d, floor, slot_of, overridden, by_name, s, cost_fn, checks, wi, need=None, room_of=None, adjusted=None,
                  new_rules=False, cover_count=None, recent=None, lookahead=None) -> None:
    need = _needs(floor, s) if need is None else need
    floor_names = [n for n in slot_of if by_name[n].floor == floor]
    for target in ("early", "late"):
        while Counter(slot_of[n] for n in floor_names)[target] < need[target]:
            cnt = Counter(slot_of[n] for n in floor_names)
            donors = []
            for n in floor_names:
                if by_name[n].role != "rotating" or n in overridden:
                    continue
                cur = slot_of[n]
                if cur == target:
                    continue
                if cur in need and cnt[cur] <= need[cur]:
                    continue  # moving them would break the other minimum
                donors.append(n)
            if not donors:
                break
            # A donor who'd clash with a room-mate already on `target` is
            # only picked when every donor would - same "avoid unless
            # genuinely unavoidable" rule as the weekly base.
            safe_donors = [n for n in donors if not _would_clash(n, target, slot_of, room_of)]
            donors = safe_donors or donors
            if new_rules:
                # Strict cover: the 8:00 person comes in early to cover a
                # missing opener, the 8:30 person stays late to cover a
                # missing closer. Cover is shared out - whoever has covered
                # least goes first, and the order turns over each day, so a
                # whole week's gap doesn't land on one person. Any other
                # slot is a last resort, and says so.
                pref = "mid1" if target == "early" else "mid2"
                other_mid = "mid2" if target == "early" else "mid1"
                # Cover days must not be scattered. Whoever covered yesterday
                # keeps it (up to COVER_BLOCK_MAX days in a row), then it passes
                # to someone who has not covered this week; a person who has
                # already had their block is only used again when nobody else
                # is free. Someone who opens/closes next week is not picked
                # for a new block.
                last = recent.get((floor, target), {}) if recent is not None else {}
                next_monday = (d + timedelta(days=7 - d.weekday())).isoformat()

                def block_group(n):
                    rec = last.get(n)
                    if rec is None:
                        return 1
                    return 0 if (rec[1] == d.toordinal() - 1 and rec[2] < COVER_BLOCK_MAX) else 2

                donors.sort(
                    key=lambda n: (
                        block_group(n),
                        1 if (lookahead or {}).get(n, {}).get(next_monday) == target else 0,
                        0 if slot_of[n] == pref else 1 if slot_of[n] == other_mid else 2,
                        cover_count[n] if cover_count is not None else 0,
                        (floor_names.index(n) - d.toordinal()) % max(1, len(floor_names)),
                        cost_fn(n, target),
                    )
                )
            else:
                donors.sort(
                    key=lambda n: (
                        0 if slot_of[n] in ("mid1", "mid2") else 1,
                        cost_fn(n, target),
                        floor_names.index(n),
                    )
                )
            n = donors[0]
            old = slot_of[n]
            slot_of[n] = target
            if adjusted is not None:
                adjusted.add(n)
            if new_rules and recent is not None:
                rec_map = recent.setdefault((floor, target), {})
                rec = rec_map.get(n)
                if rec is not None and rec[1] == d.toordinal() - 1:
                    rec[1], rec[2] = d.toordinal(), rec[2] + 1
                elif rec is None or rec[1] != d.toordinal():
                    rec_map[n] = [d.toordinal(), d.toordinal(), 1]
            if new_rules and cover_count is not None:
                cover_count[n] += 1
                if old != ("mid1" if target == "early" else "mid2"):
                    checks.append(
                        Check(
                            "WARNING",
                            "Cover (last resort)",
                            f"{n} moved from {t12(s.shifts[old].start)} to {t12(s.shifts[target].start)} on "
                            f"{fmt_day(d)}: nobody on the usual cover shift was free.",
                            d,
                            wi,
                        )
                    )
            what = "opening" if target == "early" else "closing"
            checks.append(
                Check(
                    "INFO",
                    "Cover adjusted",
                    f"{n} moved from {t12(s.shifts[old].start)} to {t12(s.shifts[target].start)} "
                    f"on {fmt_day(d)} to keep {floor} {what} cover.",
                    d,
                    wi,
                )
            )


def _cap_late_for_fallback(d, floor, slot_of, overridden, by_name, s, need, cost_fn, checks, wi, fb, room_of=None, adjusted=None) -> None:
    """When the fallback closer is covering (need['late'] was already reduced
    by one for them), keep the actual late headcount at that reduced number
    instead of leaving extra rotating staff on it anyway - otherwise the
    roster shows more people at closing than the rule calls for."""
    target = need.get("late")
    if target is None:
        return
    floor_names = [n for n in slot_of if by_name[n].floor == floor]
    other_slots = [sl for sl in SLOTS if sl != "late"]
    while Counter(slot_of[n] for n in floor_names)["late"] > target:
        candidates = [
            n for n in floor_names
            if slot_of[n] == "late" and by_name[n].role == "rotating" and n not in overridden
        ]
        if not candidates:
            break
        slot_counts = Counter(slot_of[n] for n in floor_names)
        # Every (person, slot-to-move-to) pairing that doesn't clash with a
        # room-mate, ranked by keeping the other slots balanced first and
        # cost second - same "unless genuinely unavoidable" fallback as
        # everywhere else this rule applies.
        options = [
            (n, sl) for n in candidates for sl in other_slots
            if not _would_clash(n, sl, slot_of, room_of)
        ]
        options = options or [(n, sl) for n in candidates for sl in other_slots]
        n, move_to = min(options, key=lambda ns: (slot_counts.get(ns[1], 0), cost_fn(ns[0], ns[1])))
        old = slot_of[n]
        slot_of[n] = move_to
        if adjusted is not None:
            adjusted.add(n)
        checks.append(
            Check(
                "INFO",
                "Cover adjusted",
                f"{n} moved from {t12(s.shifts[old].start)} to {t12(s.shifts[move_to].start)} "
                f"on {fmt_day(d)} so closing stays at {target + 1} with {fb} covering, not more.",
                d,
                wi,
            )
        )


def _check_floor(d, floor, slot_of, by_name, s, checks, wi, need=None) -> None:
    need = _needs(floor, s) if need is None else need
    cnt = Counter(slot_of[n] for n in slot_of if by_name[n].floor == floor)
    for slot, rule, what in (("early", "Opening cover", "opening"), ("late", "Closing cover", "closing")):
        if need[slot] > 0 and cnt[slot] < need[slot]:
            checks.append(
                Check(
                    "BREACH",
                    rule,
                    f"{floor} {what}: {cnt[slot]} on the {t12(s.shifts[slot].start)} start, "
                    f"minimum is {need[slot]} ({fmt_day(d)}).",
                    d,
                    wi,
                )
            )


def _check_rooms(d, slot_of, room_of, shifts, checks, wi) -> None:
    """Hard rule: two people in the same room can't be on the same slot.
    The weekly base and daily repair both actively avoid this already;
    this is the final check that catches whatever they couldn't (an
    override, a leave-driven change) so it's reported, not silently let
    through."""
    by_room: Dict[str, Dict[str, List[str]]] = {}
    for name, slot in slot_of.items():
        room = room_of.get(name)
        if not room:
            continue
        by_room.setdefault(room, {}).setdefault(slot, []).append(name)
    for room, by_slot in by_room.items():
        for slot, names in by_slot.items():
            if len(names) > 1:
                checks.append(
                    Check(
                        "BREACH",
                        "Room clash",
                        f"{room}: {', '.join(sorted(names))} are all on the {t12(shifts[slot].start)} "
                        f"start on {fmt_day(d)} - same-room staff can't share a shift.",
                        d,
                        wi,
                    )
                )


def _report_pairing(pair, days, cells, leave_kind, ignored_override, checks, wi, closure=()) -> None:
    a, b = pair
    suspended: Dict[str, List[date]] = {}
    both_away: List[date] = []
    for d in days:
        if d in closure:
            continue
        la, lb = leave_kind(a, d), leave_kind(b, d)
        if not la and not lb:
            sa, sb = cells[(a, d)].slot, cells[(b, d)].slot
            if {sa, sb} != {"early", "late"}:
                checks.append(
                    Check(
                        "BREACH",
                        "Pairing rule",
                        f"{a} and {b} are not complementary on {fmt_day(d)}.",
                        d,
                        wi,
                    )
                )
        elif la and not lb:
            suspended.setdefault(a, []).append(d)
        elif lb and not la:
            suspended.setdefault(b, []).append(d)
        else:
            both_away.append(d)

    if both_away:
        checks.append(
            Check(
                "WARNING",
                "Pairing policy",
                f"{a} and {b} are both away on {fmt_days(both_away)} — policy says they should "
                f"never be away at the same time. Double-check that leave.",
                None,
                wi,
            )
        )

    for absent, ds in suspended.items():
        partner = b if absent == a else a
        overridden_days = [d for d in ds if cells[(partner, d)].overridden]
        if not overridden_days:
            checks.append(
                Check(
                    "INFO",
                    "Pairing suspended",
                    f"{absent} is away: {fmt_days(ds)}. {partner} opens (7:30) automatically.",
                    None,
                    wi,
                )
            )
        elif len(overridden_days) < len(ds):
            checks.append(
                Check(
                    "INFO",
                    "Pairing suspended",
                    f"{absent} is away: {fmt_days(ds)}. {partner} opens (7:30) automatically, "
                    f"except {fmt_days(overridden_days)} where a manual start time is set in Overrides.",
                    None,
                    wi,
                )
            )
        else:
            checks.append(
                Check(
                    "INFO",
                    "Pairing suspended",
                    f"{absent} is away: {fmt_days(ds)}. {partner}'s start time is set manually in Overrides.",
                    None,
                    wi,
                )
            )
    for name, ds in ignored_override.items():
        partner = b if name == a else a
        checks.append(
            Check(
                "INFO",
                "Override ignored",
                f"Override for {name} ignored on {fmt_days(ds)} because {partner} is working: "
                f"the pairing rule applies. You can delete or end that Overrides row.",
                None,
                wi,
            )
        )
