"""Build the mobile preview (roster_preview.html filled in with real data)
plus the matching Excel/PDF, from a JSON export of the live database that
the preview's own Add Staff / Transfer / Add Holiday / Add Maternity Leave
buttons write to (staff / leave / transfers collections).

The db export itself isn't fetched by this script - it has no network
access of its own - so pass it in as a file (see --db-export). Settings
aren't editable through the app yet, so they still come from
sample_inputs(). Fairness history and last-slot default to empty - each
build's own 4 weeks stay balanced among themselves, matching the app's
own Fairness screen, which only ever shows these same 4 weeks - unless
the export's "settings" collection carries a "startingHistory" doc
({"history": {name: {slot: count}}, "lastSlot": {name: slot}}), which
seeds them instead: what the team actually just finished working (the
paper roster for the week right before this build's own start, say), so
week 1 doesn't blindly repeat it.

Usage:
    python -m mobile.build_preview --db-export db_export.json --out-dir out/
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openpyxl import load_workbook  # noqa: F401  (excel_io needs it importable)

from creche_roster.db_import import build_inputs_from_db, closure_days_from_docs
from creche_roster.duties import build_duty_roster, duty_fairness, duty_pool
from creche_roster.engine import build_roster
from creche_roster.excel_io import write_roster_only
from creche_roster.models import NDAYS, SLOTS
from creche_roster.pdf_out import write_duties_pdf, write_pdf
from creche_roster.sample import sample_inputs

HERE = Path(__file__).parent
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri"]

# A shift someone was actually moved, or an automatic fallback (Priscilla
# closing), to hold the opening/closing ratio - the visible proof cover and
# fairness were respected when someone's away. Surfaced up front in the
# preview, not buried with the other, less actionable INFO checks.
ADJUSTMENT_RULES = {"Cover adjusted", "Closing fallback"}


def _prior_slots(db_export: dict, settings) -> dict:
    """Each rotating person's weekly slot for the archived weeks before the
    window (oldest first; None = away), read back from the shift times saved
    in rosterHistory - what the newer rules' rolling fairness window sees."""
    from creche_roster.models import SLOTS
    label_to_slot = {settings.shifts[sl].label: sl for sl in SLOTS}
    out: dict = {}
    docs = sorted(
        (d for d in db_export.get("rosterHistory", []) if d.get("monday") and d.get("people")),
        key=lambda d: d["monday"],
    )
    for d in docs:
        if d["monday"] >= settings.roster_start.isoformat():
            continue
        for p in d["people"]:
            if not p.get("name") or p.get("role") != "rotating":
                continue
            counts: dict = {}
            best = None
            for c in p.get("days", []):
                sl = label_to_slot.get(c.get("text"))
                if sl:
                    counts[sl] = counts.get(sl, 0) + 1
                    if best is None or counts[sl] > counts[best]:
                        best = sl
            out.setdefault(p["name"], []).append(best)
    return out


def build(db_export: dict, roster_start: date) -> tuple:
    base = sample_inputs(roster_start)
    # Days the creche is closed (bank holidays), same as the live page's settings.
    closures = {date(2026, 10, 26): "Bank Holiday"}
    closures.update(closure_days_from_docs(db_export.get("closures", [])))
    base.settings = dataclasses.replace(base.settings, closure_days=closures)
    # No carried-over history by default: each build's own 4 weeks are the
    # whole fairness picture, balanced among themselves - not skewed by
    # whatever was worked before the window (the Fairness screen only ever
    # shows these same 4 weeks, so the schedule itself should be fair
    # within them) - unless the export's own settings/startingHistory doc
    # says otherwise (see module docstring).
    starting_history = next(
        (d for d in db_export.get("settings", []) if d.get("id") == "startingHistory"), {}
    )
    inputs = build_inputs_from_db(
        base.settings, db_export["staff"], db_export["leave"], db_export["transfers"],
        starting_history.get("history", {}), starting_history.get("lastSlot", {}),
        db_export.get("dutyOverrides"),
        _prior_slots(db_export, base.settings),
    )
    return inputs, build_roster(inputs)


def summary_json(inputs, roster) -> dict:
    weeks_out = []
    for wi, week in enumerate(roster.weeks):
        breaches = [c.message for c in roster.checks if c.week == wi and c.level == "BREACH"]
        warnings = [c.message for c in roster.checks if c.week == wi and c.level == "WARNING"]
        adjustments = [c.message for c in roster.checks if c.week == wi and c.rule in ADJUSTMENT_RULES]
        infos = [
            c.message for c in roster.checks
            if c.week == wi and c.level == "INFO" and c.rule not in ADJUSTMENT_RULES
        ]
        working, people = [], []
        for key, st in roster.staff_keys:
            if st.role == "blank":
                continue
            label = st.name or ("Vacant post" if st.role == "vacant" else "")
            if not label:
                continue
            days_out = [
                {
                    "text": week.cells[(key, d)].text,
                    "kind": week.cells[(key, d)].kind,
                    "adjusted": week.cells[(key, d)].adjusted,
                }
                for d in week.days
            ]
            people.append({"name": label, "role": st.role, "days": days_out})
            if st.role != "vacant" and any(week.cells[(key, d)].kind in ("shift", "static") for d in week.days):
                working.append(st.name)
        weeks_out.append({
            "label": f"{week.days[0]:%d %b} – {week.days[-1]:%d %b %Y}",
            "monday": week.monday.isoformat(), "day_names": DAY_NAMES,
            "breaches": breaches, "warnings": warnings, "adjustments": adjustments, "notes": infos,
            "working": working, "people": people,
        })
    return {"title": inputs.settings.title, "weeks": weeks_out}


def duties_json(inputs, duty_weeks) -> list:
    """The printed cleaning-duty table, one entry per week, in the same
    label format as the roster weeks."""
    weeks_out = []
    for dw in duty_weeks:
        days = [dw["monday"] + timedelta(days=i) for i in range(NDAYS)]
        weeks_out.append({
            "label": f"{days[0]:%d %b} – {days[-1]:%d %b %Y}",
            "monday": dw["monday"].isoformat(),
            "assignments": dw["assignments"],
            "unfilled": dw["unfilled"],
            "repeat_picks": dw.get("repeat_picks", []),
        })
    return weeks_out


def fairness_json(inputs, roster, duty_weeks) -> dict:
    """Shift-slot fairness (opening/8:00/8:30/closing) for the rotating
    staff, and duty-count fairness for the duty rota pool (rotating staff
    plus Jason) - what the Fairness screen shows. Management (Jason,
    Shehnaz, Priscilla), the cook (Laura), Sue, Megan and Eirini don't
    rotate shifts, so they're left off the shift table; Sue and
    Shehnaz/Priscilla are fixed to their own duty, so they're left off the
    duty table too.

    Shift counts are for this build's own weeks only (period_counts) -
    the 4 forthcoming weeks the roster actually covers, not blended with
    whatever history the roster happened to be seeded with. That's the
    number a manager looking at this roster wants: what these 4 weeks
    actually contain.
    """
    rotating_names = [st.name for st in inputs.staff if st.role == "rotating" and st.name]
    shift_rows = [
        {
            "name": name,
            "early": roster.period_counts.get(name, {}).get("early", 0),
            "mid1": roster.period_counts.get(name, {}).get("mid1", 0),
            "mid2": roster.period_counts.get(name, {}).get("mid2", 0),
            "late": roster.period_counts.get(name, {}).get("late", 0),
        }
        for name in rotating_names
    ]
    totals = duty_fairness(inputs, duty_weeks)
    duty_rows = [{"name": name, "duties": totals[name]} for name in duty_pool(inputs)]
    return {"shifts": shift_rows, "duties": duty_rows}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db-export", required=True, help="JSON file: {staff: [...], leave: [...], transfers: [...]}")
    ap.add_argument(
        "--start", default=None,
        help="Roster start Monday, YYYY-MM-DD. Defaults to the export's settings/rosterWindow.start "
        "(set by the app's own 'Start next week' button), or 2026-09-28 if that's not there either.",
    )
    ap.add_argument("--out-dir", default="out", help="Where to write the html/xlsx/pdf")
    args = ap.parse_args()

    db_export = json.loads(Path(args.db_export).read_text())
    start_arg = args.start
    if start_arg is None:
        window_doc = next(
            (d for d in db_export.get("settings", []) if d.get("id") == "rosterWindow"), None
        )
        start_arg = (window_doc or {}).get("start") or "2026-09-28"
    roster_start = date.fromisoformat(start_arg)
    inputs, roster = build(db_export, roster_start)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    xlsx = out_dir / "Roster_Planner.xlsx"
    pdf = out_dir / "Roster_Planner.pdf"
    duties_pdf = out_dir / "Duty_Rota.pdf"
    html = out_dir / "roster_preview.html"

    write_roster_only(roster, xlsx)
    write_pdf(roster, pdf)

    # Archived weeks (rosterHistory), so the duty rota's no-repeat rule
    # sees back past the start of this window, same as the live app.
    prior_weeks = {
        d["monday"]: {a["duty"]: a["people"] for a in (d.get("duties") or [])}
        for d in db_export.get("rosterHistory", []) if d.get("monday")
    }
    duty_weeks = build_duty_roster(inputs, roster, prior_weeks)
    write_duties_pdf(inputs, duty_weeks, duties_pdf)

    summary = summary_json(inputs, roster)
    summary["duties"] = duties_json(inputs, duty_weeks)
    summary["fairness"] = fairness_json(inputs, roster, duty_weeks)
    template = (HERE / "roster_preview.html").read_text(encoding="utf-8")
    html.write_text(template.replace("__ROSTER_JSON__", json.dumps(summary)), encoding="utf-8")

    print(f"wrote {html}, {xlsx}, {pdf}")
    for w in summary["weeks"]:
        print(f"  {w['label']}: {len(w['breaches'])} breaches, {len(w['warnings'])} warnings, "
              f"{len(w['adjustments'])} cover adjustments")


if __name__ == "__main__":
    main()
