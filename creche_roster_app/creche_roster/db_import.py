"""Build Inputs from a JSON export of the mobile preview's live database
(the staff / leave / transfers collections the Add Staff, Transfer, Add
Holiday and Add Maternity Leave buttons write to), so a change made
through the app is picked up automatically the next time the roster is
rebuilt - no hand-patching a script required.

Settings, fairness history and last-slot aren't editable through the app
yet, so they still come from wherever the caller's baseline Inputs came
from (sample_inputs today); only staff/leave/transfers are replaced.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from .models import SLOTS, DutyOverride, Inputs, Leave, Override, Settings, Staff
from .parsing import parse_date


def _staff_from_doc(doc: Dict[str, Any]) -> Staff:
    role = doc.get("role") or "blank"
    fixed_slot = None
    if role == "fixed":
        note = doc.get("note") or ""
        fixed_slot = note if note in SLOTS else "early"
    hours = doc.get("hours") or ["", "", "", "", ""]
    return Staff(
        name=doc.get("name") or "",
        floor=doc.get("floor") or "All",
        role=role,
        note=doc.get("note") or "",
        fixed_slot=fixed_slot,
        hours=list(hours),
        number=doc.get("number") or "",
        start_date=parse_date(doc["startDate"]) if doc.get("startDate") else None,
        end_date=parse_date(doc["endDate"]) if doc.get("endDate") else None,
        room=doc.get("room") or "",
        rotate_from=parse_date(doc["rotateFrom"]) if doc.get("rotateFrom") else None,
        display_order=doc.get("displayOrder"),
        room_from=parse_date(doc["roomFrom"]) if doc.get("roomFrom") else None,
        prev_room=doc.get("prevRoom") or "",
    )


def _leave_from_doc(doc: Dict[str, Any]) -> Leave:
    return Leave(
        name=doc["name"],
        start=parse_date(doc["start"]),
        end=parse_date(doc["end"]) if doc.get("end") else None,
        kind=doc.get("kind") or "Leave",
        part=doc.get("part") or "",
    )


def _override_from_transfer_doc(doc: Dict[str, Any]) -> Override:
    return Override(
        name=doc["name"],
        start=parse_date(doc["start"]),
        end=parse_date(doc["end"]) if doc.get("end") else None,
        slot=doc.get("slot") or None,
        text=doc.get("text") or "",
        note=(f"swapped with {doc['swapWith']}" if doc.get("swap") and doc.get("swapWith") else "adjusted" if doc.get("manual") else ""),
    )


def _duty_override_from_doc(doc: Dict[str, Any]) -> DutyOverride:
    return DutyOverride(name=doc["name"], week=parse_date(doc["week"]), duty=doc["duty"])


def _seed_new_joiner_history(
    staff: List[Staff], history: Dict[str, Dict[str, int]]
) -> Dict[str, Dict[str, int]]:
    """A brand-new staff member (added since history was last recorded) has
    no entry and would otherwise start at zero on every slot - looking, to
    the fairness solver, like they're owed every slot at once, and getting
    pulled disproportionately toward whichever one the team has done least.
    Seed them at the team's rounded average per slot instead, same as
    anyone already in the rotation."""
    scheduled = {"rotating", "fixed", "paired"}
    counted_names = [
        s.name for s in staff if s.role in scheduled and s.name and s.name in history
    ]
    if counted_names:
        avg = {
            slot: round(sum(history[n].get(slot, 0) for n in counted_names) / len(counted_names))
            for slot in SLOTS
        }
    else:
        avg = {slot: 0 for slot in SLOTS}
    seeded = dict(history)
    for st in staff:
        if st.role in scheduled and st.name and st.name not in seeded:
            seeded[st.name] = dict(avg)
    return seeded


def closure_days_from_docs(docs: List[Dict[str, Any]]) -> Dict[date, str]:
    """{date: label} for every weekday the creche is closed: from each
    closure doc's `start` up to the day before `reopens`. The label (shown on
    every day cell and printed) is "Closed - <reason>"."""
    out: Dict[date, str] = {}
    for doc in docs or []:
        if not doc.get("start") or not doc.get("reopens"):
            continue
        start, reopens = parse_date(doc["start"]), parse_date(doc["reopens"])
        reason = (doc.get("reason") or "").strip()
        label = "Closed \u2013 " + reason if reason else "Closed"
        d = start
        while d < reopens:
            if d.weekday() < 5:
                out[d] = label
            d += timedelta(days=1)
    return out


def build_inputs_from_db(
    settings: Settings,
    staff_docs: List[Dict[str, Any]],
    leave_docs: List[Dict[str, Any]],
    transfer_docs: List[Dict[str, Any]],
    history: Dict[str, Dict[str, int]],
    last_slot: Dict[str, str],
    duty_override_docs: Optional[List[Dict[str, Any]]] = None,
    prior_slots: Optional[Dict[str, List[Optional[str]]]] = None,
) -> Inputs:
    ordered = sorted(staff_docs, key=lambda d: d.get("order", 0))
    staff = [_staff_from_doc(d) for d in ordered]
    all_leave = [_leave_from_doc(d) for d in leave_docs]
    leave = [lv for lv in all_leave if not lv.part]
    part_leave = [lv for lv in all_leave if lv.part]
    history = _seed_new_joiner_history(staff, history)

    # "transfers" carries two different request shapes from the app: a
    # slot/text override (e.g. Jason covering 7:30, seeded from the paper
    # roster) and a floor-change request (from the Transfer button, keyed
    # by "newFloor"). Only the former maps to a scheduling Override today;
    # a floor change has no engine effect until floors are split, so it's
    # left out of Inputs here (the mobile page still lists it as a pending
    # transfer either way).
    overrides = [
        _override_from_transfer_doc(d) for d in transfer_docs if d.get("slot") or d.get("text")
    ]
    duty_overrides = [_duty_override_from_doc(d) for d in (duty_override_docs or [])]

    return Inputs(
        settings=settings,
        staff=staff,
        leave=leave,
        part_leave=part_leave,
        overrides=overrides,
        duty_overrides=duty_overrides,
        history=history,
        last_slot=last_slot,
        prior_slots=prior_slots or {},
    )
