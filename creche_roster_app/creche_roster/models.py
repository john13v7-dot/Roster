"""Plain data classes shared by every module. No logic beyond tiny helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
from typing import Dict, List, Optional, Tuple

# The four start-time slots that rotating staff share, earliest to latest.
SLOTS: Tuple[str, ...] = ("early", "mid1", "mid2", "late")
SLOT_LABELS = {"early": "Early", "mid1": "Mid 1", "mid2": "Mid 2", "late": "Late"}

ROLES: Tuple[str, ...] = ("rotating", "fixed", "paired", "static", "vacant", "blank")

NDAYS = 5  # Monday to Friday
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri")


class InputError(ValueError):
    """Raised when the input workbook is wrong. Carries every problem found."""

    def __init__(self, problems: List[str]):
        self.problems = list(problems)
        super().__init__("\n".join(f"- {p}" for p in self.problems))


def t12(t: time) -> str:
    """7:30, 1:30, 12:00 ... the way the printed roster shows times."""
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d}"


@dataclass(frozen=True)
class Shift:
    start: time
    end: time

    @property
    def label(self) -> str:
        return f"{t12(self.start)} – {t12(self.end)}"


@dataclass
class Settings:
    title: str
    roster_start: date  # must be a Monday
    weeks: int
    floors: List[str]
    shifts: Dict[str, Shift]  # keyed by SLOTS
    min_open: Dict[str, int]  # per floor: minimum staff on the early slot
    min_close: Dict[str, int]  # per floor: minimum staff on the late slot
    break_text: str = "10 MINS"
    day_headers: bool = False  # the old printed roster has no Mon..Fri header row
    fallback_closer: Optional[str] = None  # a static-hours person who closes when neither paired person does
    # The first Monday the newer scheduling rules apply to (age-group mix at
    # 8:00/8:30, strict cover, 9-week fairness window). Weeks before it are
    # built exactly as before. None = the older rules everywhere.
    new_rules_start: Optional[date] = None
    # Which rooms count as the younger / older age group (for the mix rule).
    younger_rooms: Tuple[str, ...] = ("Toddlers Room", "Preschoolers Room")
    older_rooms: Tuple[str, ...] = ("ECEC 1", "ECEC 2")
    fairness_weeks: int = 0  # 0 = worked out from the number of rotating staff (see auto_fairness_weeks)
    # Days the creche is closed (a bank holiday): {date: label}. Everyone shows
    # the label that day, and no cover, pairing or room rule applies to it.
    closure_days: Dict[date, str] = field(default_factory=dict)


@dataclass
class Staff:
    name: str
    floor: str
    role: str  # one of ROLES
    note: str = ""  # fixed: slot name or start time; static/vacant: hours text
    fixed_slot: Optional[str] = None  # resolved from note for role "fixed"
    hours: List[str] = field(default_factory=lambda: [""] * NDAYS)  # own hours Mon..Fri (static/vacant)
    number: str = ""  # printed row number: empty = automatic, "-" = none, "12" = set it
    start_date: Optional[date] = None  # joiner: not scheduled before this date
    end_date: Optional[date] = None  # leaver: not scheduled after this date
    room: str = ""  # the physical room (Toddlers, Preschoolers, ECEC 1, ECEC 2...); "" = not placed
    # A rotating person who starts on fixed hours (`note`) and joins the rotation
    # on this date (a Monday): before it they show their hours and take no part
    # in the rotation or the fairness counts.
    rotate_from: Optional[date] = None
    # Where this row shows on the printed roster and the screen. Display only:
    # the planner's own tie-break order (the staff list order) is untouched, so
    # moving a row never changes anyone's shifts or duties.
    display_order: Optional[float] = None
    # A room move: `room` applies from this Monday, `prev_room` before it - so
    # moving someone never rewrites the weeks that came before.
    room_from: Optional[date] = None
    prev_room: str = ""


@dataclass
class Leave:
    name: str
    start: date
    end: Optional[date]  # None = open ended (until the person is back)
    kind: str = "Leave"
    part: str = ""  # "" = whole day; "am" = morning off; "pm" = afternoon off

    def covers(self, d: date) -> bool:
        return self.start <= d and (self.end is None or d <= self.end)


@dataclass
class Override:
    name: str
    start: date
    end: Optional[date]  # None = open ended
    slot: Optional[str] = None  # one of SLOTS (everyone except static staff)
    text: str = ""  # free text hours (static staff only), e.g. "10:00 - 2:00" or "OFF"
    note: str = ""  # set for a manual swap / Adjust Shift: the cell is coloured and shows this

    def covers(self, d: date) -> bool:
        return self.start <= d and (self.end is None or d <= self.end)


@dataclass
class DutyOverride:
    """A manager's manual pick of a cleaning duty for one person, one week -
    the duty rota's equivalent of Override above. `week` is that week's
    Monday. Only takes effect if `duty` is still eligible for whatever
    slot `name` actually works that week (DUTY_ELIGIBLE_SLOTS in duties.py)
    - a pick that's gone stale (their shift changed since) is dropped
    silently rather than forced through or left to break the build."""
    name: str
    week: date
    duty: str


@dataclass
class Inputs:
    settings: Settings
    staff: List[Staff]
    leave: List[Leave] = field(default_factory=list)
    overrides: List[Override] = field(default_factory=list)
    duty_overrides: List[DutyOverride] = field(default_factory=list)
    # Days already worked on each start time before this roster (fairness memory).
    history: Dict[str, Dict[str, int]] = field(default_factory=dict)
    last_slot: Dict[str, str] = field(default_factory=dict)
    # Each rotating person's weekly slot for the weeks just before this
    # roster (oldest first; None = away that week), from the archive - so the
    # newer rules' rolling fairness window can see back past the start.
    prior_slots: Dict[str, List[Optional[str]]] = field(default_factory=dict)
    # {name: {iso_date: slot}}: on these days the person starts from this slot
    # (their saved shift) instead of the weekly rotation - but, unlike an
    # override, the daily cover repair may still move them. This is how a day
    # that a new leave opens keeps everyone else where they were and moves
    # only as many people as the cover rules truly need.
    soft_slots: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # Half-day leave (morning or afternoon off). Kept apart from `leave` because the
    # person is still at work: only the opening / closing cover is affected.
    part_leave: List[Leave] = field(default_factory=list)
    # {name: {iso_date: slot}}: the saved plan for the whole window, used only to
    # look ahead - e.g. not to pick someone for cover this week if they open
    # next week.
    lookahead: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # {name: {iso_date: [names]}}: who a saved cover shift was covering, so the
    # colour and the "covers X" note survive reloads.
    cover_notes: Dict[str, Dict[str, List[str]]] = field(default_factory=dict)


@dataclass
class Assignment:
    kind: str  # shift | leave | static | vacant | blank
    slot: Optional[str] = None
    text: str = ""
    overridden: bool = False
    adjusted: bool = False  # this day's slot was moved to cover for someone else's absence
    cover_for: List[str] = field(default_factory=list)  # who they are covering, when that is why it is highlighted
    note: str = ""  # "swapped with X" / "adjusted" for a manual change that is kept coloured
    part_label: str = ""  # e.g. "Holiday – morning off" for a half day (the shift cell then shows the hours worked)
    saved_cover: List[str] = field(default_factory=list)  # who this cover shift is covering (saved with the roster)


@dataclass
class Check:
    level: str  # INFO | WARNING | BREACH
    rule: str
    message: str
    day: Optional[date] = None
    week: Optional[int] = None  # 0-based week index


@dataclass
class WeekRoster:
    monday: date
    days: List[date]
    cells: Dict[Tuple[str, date], Assignment]  # keyed by (staff key, day)
    # Each rotating/paired person's slot this week if nobody had been away -
    # what they were "supposed" to work, for exports that show it even
    # through a holiday/sick week rather than blanking it out. Never used
    # to decide the real, leave-adjusted schedule above.
    full_base: Dict[str, str] = field(default_factory=dict)


@dataclass
class Roster:
    inputs: Inputs
    staff_keys: List[Tuple[str, Staff]]  # (unique key, staff) in display order
    weeks: List[WeekRoster]
    checks: List[Check]
    period_counts: Dict[str, Dict[str, int]]  # days per slot in THIS roster
    cumulative_counts: Dict[str, Dict[str, int]]  # history + this roster
    last_slot: Dict[str, str] = field(default_factory=dict)  # most recent slot per person

    @property
    def breaches(self) -> List[Check]:
        return [c for c in self.checks if c.level == "BREACH"]
