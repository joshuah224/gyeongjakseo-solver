#!/usr/bin/env python3
"""
경작서 자동생성기 — duty roster solver (Google OR-Tools CP-SAT)

Sections
  1. 근무 유형 (DUTY TYPES) — define duty types and their criteria, validate them,
     add / edit / remove them, and describe the fields for the website's settings page
  2. Loading soldiers and 열외 (exclusions)
  3. Solver
  4. Output
  5. Command line

Hard rules (always true)
  * Every shift of every duty type is fully staffed
  * No soldier is ever in two places at once, across ALL duty types,
    and always gets at least `min_rest_hours` off between shifts
  * 열외자 are never assigned while away
  * Each duty type's own criteria (roles, minimum rank, senior required, days active,
    max times per soldier, no same duty on consecutive days, excluded soldiers)
  * Max shifts per calendar day

Soft goals: shifts spread out (target_gap_hours), fair workload, fair late-night shifts,
otherwise random (use --seed to reproduce a roster).

Usage
  Generate a roster:
    python roster_solver.py --config config.json --soldiers soldiers.csv \
        --exclusions exclusions.csv --out roster [--seed 42]
  Manage duty types:
    python roster_solver.py duties list     --config config.json
    python roster_solver.py duties add      --config config.json      (asks questions)
    python roster_solver.py duties edit 당직 --config config.json
    python roster_solver.py duties remove CCTV --config config.json
    python roster_solver.py duties validate --config config.json [--soldiers soldiers.csv]
"""
import argparse
import csv
import json
import math
import random
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta

from ortools.sat.python import cp_model

RANK_ORDER = {"이병": 1, "일병": 2, "상병": 3, "병장": 4}
RANKS = list(RANK_ORDER)
SENIOR_MIN_RANK = 3  # 상병 and above
WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]  # date.weekday() order


# =====================================================================
# 1. 근무 유형 (DUTY TYPES)
# =====================================================================
@dataclass
class ShiftSlot:
    """One shift inside a duty type's day, e.g. 22:00 for 2 hours."""
    start: str                 # "HH:MM"
    hours: float
    points: int | None = None  # tiredness points; default = hours (rounded)
    people: int | None = None  # override the duty's people for this shift only

    @property
    def effective_points(self):
        return self.points if self.points is not None else max(1, round(self.hours))


@dataclass
class DutyType:
    name: str
    shifts: list                                   # list[ShiftSlot]
    people: int = 1                                # soldiers per shift
    days: list = field(default_factory=lambda: list(WEEKDAYS))  # weekdays this duty runs
    require_senior: bool = False                   # ≥1 상병/병장 when 2+ people
    min_rank: str = ""                             # lowest rank allowed ("" = any)
    allowed_roles: list = field(default_factory=list)   # only these roles ([] = all)
    excluded_roles: list = field(default_factory=list)  # never these roles
    excluded_soldiers: list = field(default_factory=list)  # soldier ids never on this duty
    max_per_soldier: int | None = None             # max times per soldier in the period
    no_consecutive_days: bool = False              # same soldier not on this duty 2 days running
    description: str = ""
    color: str = ""                                # for the website, e.g. "#46552a"


# Field descriptions the website uses to build the 근무 설정 form (GET /api/duty-schema).
DUTY_FIELDS = [
    {"key": "name", "label": "근무 이름", "type": "text", "required": True,
     "help": "예: 불침번, 위병소, CCTV, 당직, 탄약고 경계"},
    {"key": "people", "label": "근무당 인원", "type": "integer", "min": 1, "max": 10, "default": 1},
    {"key": "shifts", "label": "근무 시간대", "type": "shift_list", "required": True,
     "help": "시작 시각·시간·피로도 점수. 앞 시간보다 이른 시각은 다음 날로 넘어갑니다 (22:00 → 00:00 → 02:00)",
     "item_fields": [
         {"key": "start", "label": "시작", "type": "time"},
         {"key": "hours", "label": "시간", "type": "number", "min": 0.5, "max": 24},
         {"key": "points", "label": "피로도 점수", "type": "integer", "min": 0, "optional": True,
          "help": "비우면 근무 시간과 같음. 심야 근무는 높게"},
         {"key": "people", "label": "인원(예외)", "type": "integer", "min": 1, "optional": True},
     ]},
    {"key": "days", "label": "운영 요일", "type": "multi_select", "options": WEEKDAYS, "default": WEEKDAYS},
    {"key": "require_senior", "label": "상병 이상 1명 필수", "type": "boolean", "default": False,
     "help": "2인 이상 근무일 때 상병 또는 병장이 반드시 1명 포함"},
    {"key": "min_rank", "label": "최소 계급", "type": "select", "options": [""] + RANKS, "default": "",
     "help": "이 계급 미만은 배정하지 않음 (비우면 제한 없음)"},
    {"key": "allowed_roles", "label": "가능 보직", "type": "multi_select", "options_from": "soldier_roles",
     "default": [], "help": "선택하면 이 보직만 배정 (비우면 모든 보직)"},
    {"key": "excluded_roles", "label": "제외 보직", "type": "multi_select", "options_from": "soldier_roles",
     "default": [], "help": "예: 의무병은 불침번·위병소·당직 제외"},
    {"key": "excluded_soldiers", "label": "제외 병사", "type": "multi_select", "options_from": "soldiers",
     "default": [], "help": "이 근무에 영구적으로 배정하지 않을 병사"},
    {"key": "max_per_soldier", "label": "1인당 최대 횟수 (기간 내)", "type": "integer", "min": 1,
     "optional": True},
    {"key": "no_consecutive_days", "label": "연속 이틀 같은 근무 금지", "type": "boolean", "default": False},
    {"key": "description", "label": "설명", "type": "text", "optional": True},
    {"key": "color", "label": "표시 색상", "type": "color", "optional": True},
]


def duty_from_dict(d):
    """dict (from config.json or the website) → DutyType. Raises ValueError on bad types."""
    if not isinstance(d, dict):
        raise ValueError("근무 유형은 객체(dict)여야 합니다")
    shifts = []
    for s in d.get("shifts") or []:
        shifts.append(ShiftSlot(
            start=str(s.get("start", "")).strip(),
            hours=float(s.get("hours", 0)),
            points=None if s.get("points") in (None, "") else int(s["points"]),
            people=None if s.get("people") in (None, "") else int(s["people"]),
        ))
    mps = d.get("max_per_soldier")
    return DutyType(
        name=str(d.get("name", "")).strip(),
        shifts=shifts,
        people=int(d.get("people", 1)),
        days=list(d.get("days") or WEEKDAYS),
        require_senior=bool(d.get("require_senior", False)),
        min_rank=d.get("min_rank") or "",
        allowed_roles=list(d.get("allowed_roles") or []),
        excluded_roles=list(d.get("excluded_roles") or []),
        excluded_soldiers=list(d.get("excluded_soldiers") or []),
        max_per_soldier=None if mps in (None, "", 0) else int(mps),
        no_consecutive_days=bool(d.get("no_consecutive_days", False)),
        description=d.get("description") or "",
        color=d.get("color") or "",
    )


def duty_to_dict(duty):
    """DutyType → compact dict for config.json (defaults left out)."""
    out = {"name": duty.name, "people": duty.people,
           "shifts": [{k: v for k, v in asdict(s).items() if v is not None} for s in duty.shifts]}
    for s in out["shifts"]:
        if float(s["hours"]).is_integer():
            s["hours"] = int(s["hours"])
    if sorted(duty.days, key=WEEKDAYS.index) != WEEKDAYS:
        out["days"] = sorted(duty.days, key=WEEKDAYS.index)
    for key in ("require_senior", "min_rank", "allowed_roles", "excluded_roles", "excluded_soldiers",
                "max_per_soldier", "no_consecutive_days", "description", "color"):
        v = getattr(duty, key)
        if v not in (None, "", [], False):
            out[key] = v
    return out


def shift_times(duty, day):
    """Concrete (start, end, slot) for one duty on one duty-day, applying the roll-over rule."""
    out, offset, prev = [], 0, None
    for slot in duty.shifts:
        h, m = map(int, slot.start.split(":"))
        if prev is not None and (h, m) < prev:
            offset += 1
        prev = (h, m)
        st = datetime.combine(day + timedelta(days=offset), datetime.min.time()).replace(hour=h, minute=m)
        out.append((st, st + timedelta(hours=slot.hours), slot))
    return out


def validate_duty(raw, other_names=(), soldiers=None):
    """Check one duty type. Returns (errors, warnings) as lists of Korean messages.
    other_names: names of the OTHER duty types (to catch duplicates).
    soldiers: optional list of Soldier — enables staffing checks."""
    errors, warnings = [], []
    try:
        d = duty_from_dict(raw)
    except (ValueError, TypeError) as e:
        return [f"입력 형식 오류: {e}"], []
    label = d.name or "(이름 없음)"

    if not d.name:
        errors.append("근무 이름을 입력하세요.")
    elif d.name in other_names:
        errors.append(f"'{d.name}' 이름의 근무가 이미 있습니다.")
    if d.people < 1:
        errors.append(f"[{label}] 근무당 인원은 1명 이상이어야 합니다.")
    if not d.shifts:
        errors.append(f"[{label}] 근무 시간대를 하나 이상 추가하세요.")
    for i, s in enumerate(d.shifts, 1):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s.start):
            errors.append(f"[{label}] {i}번째 시간대: 시작 시각 '{s.start}'은 HH:MM 형식이어야 합니다 (예: 22:00).")
        if not 0 < s.hours <= 24:
            errors.append(f"[{label}] {i}번째 시간대: 근무 시간은 0보다 크고 24시간 이하여야 합니다.")
        if s.points is not None and s.points < 0:
            errors.append(f"[{label}] {i}번째 시간대: 피로도 점수는 0 이상이어야 합니다.")
        if s.people is not None and s.people < 1:
            errors.append(f"[{label}] {i}번째 시간대: 인원은 1명 이상이어야 합니다.")
    bad_days = [x for x in d.days if x not in WEEKDAYS]
    if bad_days:
        errors.append(f"[{label}] 알 수 없는 요일: {', '.join(map(str, bad_days))} (월~일 중 선택)")
    if not d.days:
        errors.append(f"[{label}] 운영 요일을 하나 이상 선택하세요.")
    if d.min_rank and d.min_rank not in RANK_ORDER:
        errors.append(f"[{label}] 최소 계급은 {', '.join(RANKS)} 중 하나여야 합니다.")
    both = set(d.allowed_roles) & set(d.excluded_roles)
    if both:
        errors.append(f"[{label}] 같은 보직이 '가능 보직'과 '제외 보직'에 모두 있습니다: {', '.join(sorted(both))}")
    if d.max_per_soldier is not None and d.max_per_soldier < 1:
        errors.append(f"[{label}] 1인당 최대 횟수는 1 이상이어야 합니다.")
    if errors:
        return errors, warnings

    # shifts of the same duty overlapping each other on one day
    times = shift_times(d, date(2000, 1, 3))
    for (a1, b1, s1), (a2, b2, s2) in zip(times, times[1:]):
        if a2 < b1:
            warnings.append(f"[{label}] {s1.start}–{b1:%H:%M} 와 {s2.start} 시간대가 겹칩니다. 같은 병사는 동시에 설 수 없습니다.")
    if d.require_senior and d.people < 2 and all((s.people or d.people) < 2 for s in d.shifts):
        warnings.append(f"[{label}] '상병 이상 필수'는 2인 이상 근무에만 적용됩니다.")
    if d.min_rank and RANK_ORDER[d.min_rank] >= SENIOR_MIN_RANK and d.require_senior:
        warnings.append(f"[{label}] 최소 계급이 {d.min_rank}이므로 '상병 이상 필수'는 따로 설정하지 않아도 됩니다.")

    if soldiers is not None:
        eligible = [s for s in soldiers if soldier_can_do(s, d)]
        need = max((s.people or d.people) for s in d.shifts)
        if len(eligible) < need:
            errors.append(f"[{label}] 조건에 맞는 병사가 {len(eligible)}명뿐인데 근무당 {need}명이 필요합니다.")
        elif d.require_senior and need >= 2 and not any(s.senior for s in eligible):
            errors.append(f"[{label}] 조건에 맞는 상병·병장이 없습니다.")
        roles = {s.role for s in soldiers}
        for r in d.allowed_roles + d.excluded_roles:
            if r not in roles:
                warnings.append(f"[{label}] 보직 '{r}'인 병사가 명단에 없습니다.")
        ids = {s.id for s in soldiers}
        for sid in d.excluded_soldiers:
            if sid not in ids:
                warnings.append(f"[{label}] 제외 병사 '{sid}'가 명단에 없습니다.")
        if d.max_per_soldier and eligible:
            per_day = sum((s.people or d.people) for s in d.shifts)
            # rough weekly demand vs capacity
            demand = per_day * len(d.days)
            if d.max_per_soldier * len(eligible) < demand:
                errors.append(f"[{label}] 1인당 최대 {d.max_per_soldier}회 × 가능 인원 {len(eligible)}명 = "
                              f"{d.max_per_soldier * len(eligible)}회로, 주간 필요 {demand}회를 채울 수 없습니다.")
    return errors, warnings


def validate_duties(duty_dicts, soldiers=None, num_days=7):
    """Check every duty type plus whole-roster staffing. Returns (errors, warnings)."""
    errors, warnings = [], []
    names = [str((d or {}).get("name", "")).strip() for d in duty_dicts]
    if not duty_dicts:
        errors.append("근무 유형이 하나도 없습니다.")
    for i, d in enumerate(duty_dicts):
        e, w = validate_duty(d, names[:i] + names[i + 1:], soldiers)
        errors += e
        warnings += w
    if soldiers and not errors:
        duties = [duty_from_dict(d) for d in duty_dicts]
        # person-hours of duty over the period (each duty only on its active weekdays)
        hours = sum(s.hours * (s.people or d.people) * len(d.days) for d in duties for s in d.shifts) * num_days / 7
        per_soldier = hours / len(soldiers)
        if per_soldier > 7 * 12:
            errors.append(f"병사 1명당 주 {per_soldier:.0f}시간 근무가 필요합니다. 인원에 비해 근무가 너무 많습니다.")
        elif per_soldier > 7 * 6:
            warnings.append(f"병사 1명당 평균 주 {per_soldier:.0f}시간 근무입니다. 휴식 조건 때문에 배정이 실패할 수 있습니다.")
    return errors, warnings


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def add_duty(cfg, duty_dict, soldiers=None):
    """Validate and append a duty type. Returns warnings; raises ValueError with all errors."""
    names = [d["name"] for d in cfg.get("duties", [])]
    errors, warnings = validate_duty(duty_dict, names, soldiers)
    if errors:
        raise ValueError("\n".join(errors))
    cfg.setdefault("duties", []).append(duty_to_dict(duty_from_dict(duty_dict)))
    return warnings


def update_duty(cfg, name, duty_dict, soldiers=None):
    """Replace the duty called `name` (it may be renamed). Returns warnings."""
    duties = cfg.get("duties", [])
    idx = next((i for i, d in enumerate(duties) if d["name"] == name), None)
    if idx is None:
        raise ValueError(f"'{name}' 근무를 찾을 수 없습니다.")
    others = [d["name"] for i, d in enumerate(duties) if i != idx]
    errors, warnings = validate_duty(duty_dict, others, soldiers)
    if errors:
        raise ValueError("\n".join(errors))
    duties[idx] = duty_to_dict(duty_from_dict(duty_dict))
    return warnings


def remove_duty(cfg, name):
    before = len(cfg.get("duties", []))
    cfg["duties"] = [d for d in cfg.get("duties", []) if d["name"] != name]
    if len(cfg["duties"]) == before:
        raise ValueError(f"'{name}' 근무를 찾을 수 없습니다.")


def describe_duty(d):
    """One readable line per duty for lists and the CLI."""
    slots = ", ".join(f"{s.start}({s.hours:g}h{'' if s.points is None else f'·{s.points}점'}"
                      f"{'' if s.people is None else f'·{s.people}명'})" for s in d.shifts)
    rules = []
    if d.days != WEEKDAYS:
        rules.append("요일 " + "".join(sorted(d.days, key=WEEKDAYS.index)))
    if d.require_senior:
        rules.append("상병 이상 1명 필수")
    if d.min_rank:
        rules.append(f"{d.min_rank} 이상")
    if d.allowed_roles:
        rules.append("가능 보직 " + ",".join(d.allowed_roles))
    if d.excluded_roles:
        rules.append("제외 보직 " + ",".join(d.excluded_roles))
    if d.excluded_soldiers:
        rules.append("제외 병사 " + ",".join(d.excluded_soldiers))
    if d.max_per_soldier:
        rules.append(f"1인당 최대 {d.max_per_soldier}회")
    if d.no_consecutive_days:
        rules.append("연속일 금지")
    return f"{d.name} · {d.people}명 · {slots}" + (f"\n    조건: {' / '.join(rules)}" if rules else "")


# =====================================================================
# 2. Soldiers and 열외
# =====================================================================
@dataclass
class Soldier:
    id: str
    name: str
    rank: str
    role: str
    prior_load: int = 0

    @property
    def senior(self):
        return RANK_ORDER.get(self.rank, 0) >= SENIOR_MIN_RANK

    @property
    def label(self):
        return f"{self.rank} {self.name or self.id}"


def soldier_can_do(soldier, duty):
    """Static eligibility of a soldier for a duty type (ignores 열외 and timing)."""
    if duty.allowed_roles and soldier.role not in duty.allowed_roles:
        return False
    if soldier.role in duty.excluded_roles:
        return False
    if duty.min_rank and RANK_ORDER.get(soldier.rank, 0) < RANK_ORDER[duty.min_rank]:
        return False
    if soldier.id in duty.excluded_soldiers:
        return False
    return True


@dataclass
class Shift:
    duty: DutyType
    day: date        # the duty-day this shift belongs to (불침번 00:00 belongs to the night before)
    start: datetime
    end: datetime
    size: int
    points: int

    @property
    def label(self):
        return f"{self.start:%m/%d %H:%M}-{self.end:%H:%M} {self.duty.name}"

    def is_night(self, night_start, night_end):
        return night_start <= self.start.hour < night_end


@dataclass
class Exclusion:
    start: datetime
    end: datetime
    reason: str
    duties: tuple  # empty = all duties


def read_csv(path):
    with open(path, encoding="utf-8-sig") as f:
        return [{(k or "").strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def load_soldiers(path):
    return [Soldier(r["id"], r["name"], r["rank"], r["role"], int(r.get("prior_load") or 0))
            for r in read_csv(path)]


def parse_when(text, is_end):
    """'2026-12-16 09:00' → that moment. '2026-12-16' → start of day (start) or end of day (end)."""
    text = text.strip().replace("T", " ")
    if " " in text:
        return datetime.strptime(text[:16], "%Y-%m-%d %H:%M")
    d = date.fromisoformat(text)
    return datetime.combine(d + timedelta(days=1 if is_end else 0), datetime.min.time())


def load_exclusions(path, ids):
    """exclusions.csv: soldier_id, start, end, reason, duty
    start/end: 'YYYY-MM-DD' (whole day) or 'YYYY-MM-DD HH:MM'
    duty: blank = all duties, or names separated by ';' (e.g. '위병소;불침번')"""
    out = defaultdict(list)
    if not path:
        return out
    for r in read_csv(path):
        sid = r["soldier_id"]
        if sid not in ids:
            print(f"  ! exclusion for unknown soldier id {sid} skipped")
            continue
        st = parse_when(r.get("start") or r["start_date"], False)
        en = parse_when(r.get("end") or r["end_date"], True)
        if en <= st:
            print(f"  ! exclusion for {sid} ends before it starts — skipped")
            continue
        duties = tuple(d.strip() for d in (r.get("duty") or "").split(";") if d.strip())
        out[sid].append(Exclusion(st, en, r.get("reason", ""), duties))
    return out


def build_shifts(cfg):
    start_date = date.fromisoformat(cfg["start_date"])
    duties = [duty_from_dict(d) for d in cfg["duties"]]
    shifts = []
    for n in range(cfg["num_days"]):
        day = start_date + timedelta(days=n)
        for duty in duties:
            if WEEKDAYS[day.weekday()] not in duty.days:
                continue
            for st, en, slot in shift_times(duty, day):
                shifts.append(Shift(duty, day, st, en, slot.people or duty.people, slot.effective_points))
    return shifts


def blocked(soldier, shift, exclusions):
    return any((not e.duties or shift.duty.name in e.duties) and shift.start < e.end and shift.end > e.start
               for e in exclusions.get(soldier.id, []))


def interval_cliques(intervals):
    """intervals: list of (start, end, key). Returns groups of keys whose intervals all
    share a common point — 'at most one of these' covers every pairwise overlap."""
    groups = []
    for p in sorted({st for st, _, _ in intervals}):
        g = [k for st, en, k in intervals if st <= p < en]
        if len(g) > 1:
            groups.append(g)
    return groups


def polish_roster(shifts, soldiers, eligible, assignment, cfg, avail, seed, time_budget):
    """Fast local search used on low-CPU servers (e.g. Render free, 0.1 CPU).
    Starts from a valid roster and only makes moves that keep every hard rule,
    lowering the same penalties the CP-SAT objective uses: shifts too close together,
    unequal workload points and unequal late-night shifts."""
    rng = random.Random(seed)
    w = {"spacing": 40, "fairness": 30, "fairness_total": 3, "night_fairness": 30,
         "night_fairness_total": 10, **cfg.get("weights", {})}
    rest = cfg.get("min_rest_hours", 8)
    gap = cfg.get("target_gap_hours", 20)
    max_per_day = cfg.get("max_shifts_per_day", 2)
    night_start, night_end = cfg.get("night_hours", [0, 6])
    t0 = min(sh.start for sh in shifts)
    st = [(sh.start - t0).total_seconds() / 3600 for sh in shifts]
    en = [(sh.end - t0).total_seconds() / 3600 for sh in shifts]
    day = [sh.start.date() for sh in shifts]
    dday = [sh.day for sh in shifts]
    duty = [sh.duty.name for sh in shifts]
    pts = [sh.points for sh in shifts]
    night = [sh.is_night(night_start, night_end) for sh in shifts]
    need_senior = [sh.duty.require_senior and sh.size >= 2 for sh in shifts]
    maxper = {sh.duty.name: sh.duty.max_per_soldier for sh in shifts}
    nocons = {sh.duty.name: sh.duty.no_consecutive_days for sh in shifts}
    senior = {s.id for s in soldiers if s.senior}
    prior = {s.id: s.prior_load for s in soldiers}
    elig = [[sid for sid in eligible[k]] for k in range(len(shifts))]

    slots = {k: list(v) for k, v in assignment.items()}
    mine = {s.id: [] for s in soldiers}
    for k, ids in slots.items():
        for i in ids:
            mine[i].append(k)

    total_p = sum(sh.points * sh.size for sh in shifts) + sum(prior.values())
    total_n = sum(sh.size for sh, n in zip(shifts, night) if n)
    total_avail = sum(avail.values()) or 1
    fair = [s.id for s in soldiers if avail[s.id]]
    tp = {i: round(total_p * avail[i] / total_avail) for i in fair}
    tn = {i: round(total_n * avail[i] / total_avail) for i in fair}

    def spacing_pen(i):
        ks = sorted(mine[i], key=st.__getitem__)
        return sum(1 for a, b in zip(ks, ks[1:]) if st[b] < en[a] + gap)

    def devs(i):
        if i not in tp:
            return 0, 0
        load = prior[i] + sum(pts[k] for k in mine[i])
        nn = sum(1 for k in mine[i] if night[k])
        return abs(load - tp[i]), abs(nn - tn[i])

    sp = {i: spacing_pen(i) for i in mine}
    dp, dn = {}, {}
    for i in mine:
        dp[i], dn[i] = devs(i)

    def total():
        return (w["spacing"] * sum(sp.values()) + w["fairness"] * max(dp.values(), default=0)
                + w["fairness_total"] * sum(dp.values()) + w["night_fairness"] * max(dn.values(), default=0)
                + w["night_fairness_total"] * sum(dn.values()))

    def can_take(b, k, ignore=None):
        same_day = same_duty = 0
        for j in mine[b]:
            if j == ignore:
                continue
            if st[k] < en[j] + rest and st[j] < en[k] + rest:
                return False
            if day[j] == day[k]:
                same_day += 1
            if duty[j] == duty[k]:
                same_duty += 1
                if nocons[duty[k]] and abs((dday[j] - dday[k]).days) == 1:
                    return False
        if same_day + 1 > max_per_day:
            return False
        if maxper[duty[k]] and same_duty + 1 > maxper[duty[k]]:
            return False
        return True

    def senior_ok(ids, k):
        return not need_senior[k] or any(i in senior for i in ids)

    def rescore(ids):
        for i in ids:
            sp[i] = spacing_pen(i)
            dp[i], dn[i] = devs(i)

    cur = total()
    best, best_slots = cur, {k: list(v) for k, v in slots.items()}
    deadline = time.time() + time_budget
    n_shifts = len(shifts)
    temp0, it = 15.0, 0
    temp = temp0 + 0.3
    while True:
        it += 1
        if it % 200 == 0:
            left = deadline - time.time()
            if left <= 0:
                break
            temp = 0.3 + temp0 * left / max(time_budget, 1e-9)   # cool down over time
        k = rng.randrange(n_shifts)
        a = rng.choice(slots[k])
        if rng.random() < 0.5:
            # move: replace a with another eligible soldier b
            b = rng.choice(elig[k])
            if b in slots[k]:
                continue
            new_ids = [b if i == a else i for i in slots[k]]
            if not senior_ok(new_ids, k):
                continue
            mine[a].remove(k)
            if not can_take(b, k):
                mine[a].append(k)
                continue
            mine[b].append(k)
            old = (sp[a], dp[a], dn[a], sp[b], dp[b], dn[b])
            rescore((a, b))
            new = total()
            if new <= cur or rng.random() < math.exp((cur - new) / temp):
                slots[k] = new_ids
                cur = new
            else:
                mine[b].remove(k)
                mine[a].append(k)
                sp[a], dp[a], dn[a], sp[b], dp[b], dn[b] = old
        else:
            # swap: a (on k) and b (on k2) trade shifts
            k2 = rng.randrange(n_shifts)
            if k2 == k:
                continue
            b = rng.choice(slots[k2])
            if a == b or b in slots[k] or a in slots[k2] or b not in eligible[k] or a not in eligible[k2]:
                continue
            ids1 = [b if i == a else i for i in slots[k]]
            ids2 = [a if i == b else i for i in slots[k2]]
            if not senior_ok(ids1, k) or not senior_ok(ids2, k2):
                continue
            mine[a].remove(k)
            mine[b].remove(k2)
            if not can_take(a, k2) or not can_take(b, k):
                mine[a].append(k)
                mine[b].append(k2)
                continue
            mine[a].append(k2)
            mine[b].append(k)
            old = (sp[a], dp[a], dn[a], sp[b], dp[b], dn[b])
            rescore((a, b))
            new = total()
            if new <= cur or rng.random() < math.exp((cur - new) / temp):
                slots[k], slots[k2] = ids1, ids2
                cur = new
            else:
                mine[a].remove(k2)
                mine[b].remove(k)
                mine[a].append(k)
                mine[b].append(k2)
                sp[a], dp[a], dn[a], sp[b], dp[b], dn[b] = old
        if cur < best:
            best, best_slots = cur, {kk: list(v) for kk, v in slots.items()}
    return best_slots, it



class _EligView(dict):
    """eligible[k] supports both `sid in eligible[k]` (set) and iteration in a fixed order."""
    def __init__(self, sets, lists):
        super().__init__({k: _OrderedSet(sets[k], lists[k]) for k in sets})


class _OrderedSet(list):
    def __init__(self, as_set, as_list):
        super().__init__(as_list)
        self._set = as_set

    def __contains__(self, item):
        return item in self._set

# =====================================================================
# 3. Solver
# =====================================================================
def solve(cfg, soldiers, exclusions, seed, time_limit=30, num_workers=8):
    errors, _ = validate_duties(cfg.get("duties", []), soldiers, cfg.get("num_days", 7))
    if errors:
        return None, [], ["근무 설정 오류:"] + errors

    shifts = build_shifts(cfg)
    min_rest = timedelta(hours=cfg.get("min_rest_hours", 8))
    gap = timedelta(hours=cfg.get("target_gap_hours", 20))
    max_per_day = cfg.get("max_shifts_per_day", 2)
    night_start, night_end = cfg.get("night_hours", [0, 6])
    w = {"spacing": 40, "fairness": 30, "fairness_total": 3, "night_fairness": 30,
         "night_fairness_total": 10, "randomness": 1, **cfg.get("weights", {})}
    rng = random.Random(seed)

    m = cp_model.CpModel()
    x = {}
    for k, sh in enumerate(shifts):
        for s in soldiers:
            if soldier_can_do(s, sh.duty) and not blocked(s, sh, exclusions):
                x[s.id, k] = m.NewBoolVar(f"x_{s.id}_{k}")

    # 1. every shift fully staffed (+ senior rule)
    problems = []
    for k, sh in enumerate(shifts):
        cands = [x[s.id, k] for s in soldiers if (s.id, k) in x]
        if len(cands) < sh.size:
            problems.append(f"{sh.label}: needs {sh.size}, only {len(cands)} available")
        m.Add(sum(cands) == sh.size)
        if sh.duty.require_senior and sh.size >= 2:
            seniors = [x[s.id, k] for s in soldiers if s.senior and (s.id, k) in x]
            if not seniors:
                problems.append(f"{sh.label}: no 상병/병장 available")
            m.Add(sum(seniors) >= 1)
    if problems:
        return None, shifts, ["Not enough people for some shifts:"] + problems

    # 2. no overlap across ALL duty types + minimum rest (hard); spacing (soft)
    hard = interval_cliques([(sh.start, sh.end + min_rest, k) for k, sh in enumerate(shifts)])
    soft = interval_cliques([(sh.start, sh.end + gap, k) for k, sh in enumerate(shifts)])
    spacing_pen = []
    for s in soldiers:
        for g in hard:
            vs = [x[s.id, k] for k in g if (s.id, k) in x]
            if len(vs) > 1:
                m.Add(sum(vs) <= 1)
        for g in soft:
            vs = [x[s.id, k] for k in g if (s.id, k) in x]
            if len(vs) > 1:
                over = m.NewIntVar(0, len(vs), "")
                m.Add(over >= sum(vs) - 1)
                spacing_pen.append(over)

    # 3. max shifts per calendar day
    for s in soldiers:
        per_day = defaultdict(list)
        for k, sh in enumerate(shifts):
            if (s.id, k) in x:
                per_day[sh.start.date()].append(x[s.id, k])
        for vs in per_day.values():
            if len(vs) > max_per_day:
                m.Add(sum(vs) <= max_per_day)

    # 4. per-duty criteria: max times per soldier, no same duty on consecutive days
    by_duty_day = defaultdict(lambda: defaultdict(list))  # duty name → day → [k]
    for k, sh in enumerate(shifts):
        by_duty_day[sh.duty.name][sh.day].append(k)
    duty_by_name = {d["name"]: duty_from_dict(d) for d in cfg["duties"]}
    for name, days_map in by_duty_day.items():
        duty = duty_by_name[name]
        for s in soldiers:
            if duty.max_per_soldier:
                vs = [x[s.id, k] for ks in days_map.values() for k in ks if (s.id, k) in x]
                if len(vs) > duty.max_per_soldier:
                    m.Add(sum(vs) <= duty.max_per_soldier)
            if duty.no_consecutive_days:
                for d in days_map:
                    nxt = d + timedelta(days=1)
                    if nxt in days_map:
                        vs = [x[s.id, k] for k in days_map[d] + days_map[nxt] if (s.id, k) in x]
                        if len(vs) > 1:
                            m.Add(sum(vs) <= 1)

    # 5. fairness relative to availability (days not on an all-duty exclusion)
    days = [date.fromisoformat(cfg["start_date"]) + timedelta(days=d) for d in range(cfg["num_days"])]

    def avail_days(s):
        return sum(1 for d in days
                   if not any(not e.duties and e.start <= datetime.combine(d, datetime.min.time()) + timedelta(hours=12) < e.end
                              for e in exclusions.get(s.id, [])))
    avail = {s.id: avail_days(s) for s in soldiers}
    total_avail = sum(avail.values()) or 1

    def balance(name, value_of, total):
        max_dev = m.NewIntVar(0, max(total, 1), f"maxdev_{name}")
        devs = []
        for s in soldiers:
            if not avail[s.id]:
                continue
            target = round(total * avail[s.id] / total_avail)
            d = m.NewIntVar(0, max(total, 1), "")
            m.Add(d >= value_of(s) - target)
            m.Add(d >= target - value_of(s))
            m.Add(max_dev >= d)
            devs.append(d)
        return max_dev, devs

    total_points = sum(sh.points * sh.size for sh in shifts) + sum(s.prior_load for s in soldiers)
    max_dev, devs = balance(
        "points",
        lambda s: s.prior_load + sum(sh.points * x[s.id, k] for k, sh in enumerate(shifts) if (s.id, k) in x),
        total_points)
    night_idx = [k for k, sh in enumerate(shifts) if sh.is_night(night_start, night_end)]
    max_night_dev, night_devs = balance(
        "night",
        lambda s: sum(x[s.id, k] for k in night_idx if (s.id, k) in x),
        sum(shifts[k].size for k in night_idx))

    # 6. randomness: small random preference per (soldier, shift)
    rand_terms = [rng.randint(0, 10) * v for v in x.values()]

    objective = (
        w["spacing"] * sum(spacing_pen)
        + w["fairness"] * max_dev
        + w["fairness_total"] * sum(devs)
        + w["night_fairness"] * max_night_dev
        + w["night_fairness_total"] * sum(night_devs)
        - w["randomness"] * sum(rand_terms)
    )

    # Phase 1: find ANY valid roster fast (hard rules only, no objective).
    # On slow machines (e.g. a free 0.1-CPU server) the full model may not find a first
    # roster in time, but this phase does in well under a second of CPU.
    started = time.time()
    p1 = cp_model.CpSolver()
    p1.parameters.max_time_in_seconds = max(1.0, time_limit * 0.5)
    p1.parameters.num_workers = num_workers
    p1.parameters.random_seed = seed % (2**31)
    p1.parameters.randomize_search = True
    status1 = p1.Solve(m)
    if status1 == cp_model.INFEASIBLE:
        return None, shifts, ["No valid roster exists with these rules (INFEASIBLE). "
                              "Lower min_rest_hours / raise max_shifts_per_day, relax duty criteria, or check 열외자."]
    if status1 not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, shifts, [f"No valid roster found in time ({p1.StatusName(status1)}). Try a longer time limit."]

    phase1 = {k: [s.id for s in soldiers if (s.id, k) in x and p1.Value(x[s.id, k])] for k in range(len(shifts))}

    if num_workers <= 1:
        # Low-CPU server: CP-SAT's improvement search needs several cores, so polish the
        # phase-1 roster with a fast local search that keeps every hard rule.
        eligible = {k: {s.id for s in soldiers if (s.id, k) in x} for k in range(len(shifts))}
        eligible_list = {k: sorted(v) for k, v in eligible.items()}
        remaining = max(0.5, time_limit - (time.time() - started))
        assignment, moves = polish_roster(shifts, soldiers, _EligView(eligible, eligible_list),
                                          phase1, cfg, avail, seed, remaining)
        return assignment, shifts, [f"Status: FEASIBLE (local search, {moves} moves) in "
                                    f"{time.time() - started:.1f}s (seed {seed})"]

    # Phase 2 (multi-core): improve spacing and fairness with CP-SAT, starting from phase 1.
    for v in x.values():
        m.AddHint(v, p1.Value(v))
    m.Minimize(objective)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(0.5, time_limit - (time.time() - started))
    solver.parameters.num_workers = num_workers
    solver.parameters.random_seed = seed % (2**31)
    status = solver.Solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return phase1, shifts, [f"Status: FEASIBLE (not optimised) in {time.time() - started:.1f}s (seed {seed})"]
    assignment = {k: [s.id for s in soldiers if (s.id, k) in x and solver.Value(x[s.id, k])]
                  for k in range(len(shifts))}
    return assignment, shifts, [f"Status: {solver.StatusName(status)} in {time.time() - started:.1f}s (seed {seed})"]


# =====================================================================
# 4. Output
# =====================================================================
def build_outputs(assignment, shifts, soldiers, exclusions, night):
    """Roster as plain Python dicts (for the website API)."""
    by_id = {s.id: s for s in soldiers}
    js = [{"duty": sh.duty.name, "day": sh.day.isoformat(), "start": sh.start.isoformat(), "end": sh.end.isoformat(),
           "soldiers": [{"id": i, "name": by_id[i].name, "rank": by_id[i].rank} for i in assignment[k]]}
          for k, sh in enumerate(shifts)]
    per = defaultdict(list)
    for k, sh in enumerate(shifts):
        for i in assignment[k]:
            per[i].append(sh)
    summary = []
    for s in soldiers:
        mine = sorted(per[s.id], key=lambda sh: sh.start)
        gaps = [(b.start - a.end).total_seconds() / 3600 for a, b in zip(mine, mine[1:])]
        summary.append({
            "id": s.id, "label": s.label, "role": s.role, "shifts": len(mine),
            "night_shifts": sum(sh.is_night(*night) for sh in mine),
            "points": sum(sh.points for sh in mine),
            "cumulative_points": s.prior_load + sum(sh.points for sh in mine),
            "min_gap_hours": round(min(gaps), 1) if gaps else None,
            "by_duty": {name: sum(1 for sh in mine if sh.duty.name == name)
                        for name in dict.fromkeys(sh.duty.name for sh in shifts)},
            "exclusions": "; ".join(f"{e.reason} {e.start:%m/%d %H:%M}~{e.end:%m/%d %H:%M}"
                                    + (f" ({','.join(e.duties)})" if e.duties else "")
                                    for e in exclusions.get(s.id, [])),
        })
    return {"shifts": js, "summary": summary}


def write_outputs(prefix, assignment, shifts, soldiers, exclusions, night):
    out = build_outputs(assignment, shifts, soldiers, exclusions, night)
    by_id = {s.id: s for s in soldiers}
    rows = [[sh.start.strftime("%Y-%m-%d (%a)"), sh.duty.name, f"{sh.start:%H:%M}-{sh.end:%H:%M}",
             " / ".join(by_id[i].label for i in assignment[k])] for k, sh in enumerate(shifts)]
    with open(f"{prefix}.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["날짜", "근무", "시간", "근무자"])
        w.writerows(sorted(rows, key=lambda r: (r[0], r[2], r[1])))
    duty_names = list(dict.fromkeys(sh.duty.name for sh in shifts))
    with open(f"{prefix}_summary.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "병사", "보직", "근무횟수", "심야근무", "이번주 점수", "누적 점수", "최소 휴식(시간)"]
                   + duty_names + ["열외"])
        for r in out["summary"]:
            w.writerow([r["id"], r["label"], r["role"], r["shifts"], r["night_shifts"], r["points"],
                        r["cumulative_points"], "" if r["min_gap_hours"] is None else r["min_gap_hours"]]
                       + [r["by_duty"][n] for n in duty_names] + [r["exclusions"]])
    with open(f"{prefix}.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return out["summary"]


# =====================================================================
# 5. Command line
# =====================================================================
def ask(prompt, default=None, parse=str, allow_empty=False):
    shown = f" [{default}]" if default not in (None, "") else ""
    while True:
        raw = input(f"{prompt}{shown}: ").strip()
        if not raw:
            if default is not None:
                raw = str(default)
            elif allow_empty:
                return None
        try:
            return parse(raw)
        except (ValueError, TypeError) as e:
            print(f"  다시 입력하세요 ({e})")


def parse_list(raw):
    return [x.strip() for x in re.split(r"[,\s]+", raw or "") if x.strip()]


def parse_yes(raw):
    if raw.lower() in ("y", "yes", "예", "ㅇ", "true", "1"):
        return True
    if raw.lower() in ("n", "no", "아니오", "ㄴ", "false", "0", ""):
        return False
    raise ValueError("y 또는 n")


def parse_shift_specs(raw):
    """'22:00/2, 00:00/2/3, 02:00/2/3/1' → list of shift dicts (start/hours[/points[/people]])."""
    out = []
    for part in [p.strip() for p in raw.split(",") if p.strip()]:
        bits = part.split("/")
        if len(bits) < 2:
            raise ValueError(f"'{part}' → 시작/시간 형식 (예: 22:00/2)")
        s = {"start": bits[0].zfill(5), "hours": float(bits[1])}
        if len(bits) > 2 and bits[2]:
            s["points"] = int(bits[2])
        if len(bits) > 3 and bits[3]:
            s["people"] = int(bits[3])
        out.append(s)
    if not out:
        raise ValueError("시간대를 하나 이상 입력")
    return out


def interactive_duty(existing=None):
    """Ask for every field of a duty type in Korean; existing values are the defaults."""
    e = duty_from_dict(existing) if existing else None
    spec = ", ".join(f"{s.start}/{s.hours:g}" + (f"/{s.points}" if s.points is not None else "")
                     + (f"/{s.people}" if s.people is not None else "") for s in e.shifts) if e else None
    print("\n근무 유형 입력 (Enter = 괄호 안의 값 사용)")
    d = {
        "name": ask("근무 이름", e.name if e else None),
        "people": ask("근무당 인원", e.people if e else 1, int),
        "shifts": ask("근무 시간대 (시작/시간[/점수[/인원]], 쉼표로 구분, 예: 22:00/2, 00:00/2/3)", spec, parse_shift_specs),
        "days": ask("운영 요일 (예: 월 화 수 목 금, 전체=월~일)", " ".join(e.days) if e else "월 화 수 목 금 토 일", parse_list),
        "require_senior": ask("상병 이상 1명 필수? (y/n)", ("y" if e.require_senior else "n") if e else "n", parse_yes),
        "min_rank": ask(f"최소 계급 ({'/'.join(RANKS)}, 없으면 Enter)", e.min_rank if e else "", str, True) or "",
        "allowed_roles": ask("가능 보직 (없으면 Enter = 전체)", " ".join(e.allowed_roles) if e else "", parse_list, True) or [],
        "excluded_roles": ask("제외 보직 (예: 의무병)", " ".join(e.excluded_roles) if e else "", parse_list, True) or [],
        "excluded_soldiers": ask("제외 병사 id (예: S03 S17)", " ".join(e.excluded_soldiers) if e else "", parse_list, True) or [],
        "max_per_soldier": ask("1인당 최대 횟수 (없으면 Enter)", (e.max_per_soldier or "") if e else "",
                               lambda v: int(v) if v else None, True),
        "no_consecutive_days": ask("연속 이틀 같은 근무 금지? (y/n)", ("y" if e.no_consecutive_days else "n") if e else "n", parse_yes),
        "description": ask("설명 (선택)", e.description if e else "", str, True) or "",
    }
    return d


def duties_cli(argv):
    ap = argparse.ArgumentParser(prog="roster_solver.py duties", description="근무 유형 관리")
    ap.add_argument("action", choices=["list", "add", "edit", "remove", "validate", "schema"])
    ap.add_argument("name", nargs="?")
    ap.add_argument("--config", required=True)
    ap.add_argument("--soldiers")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    soldiers = load_soldiers(a.soldiers) if a.soldiers else None

    if a.action == "schema":
        print(json.dumps(DUTY_FIELDS, ensure_ascii=False, indent=2))
        return
    if a.action == "list":
        for i, d in enumerate(cfg.get("duties", []), 1):
            print(f"{i}. {describe_duty(duty_from_dict(d))}")
        return
    if a.action == "validate":
        errors, warnings = validate_duties(cfg.get("duties", []), soldiers, cfg.get("num_days", 7))
        for e in errors:
            print("✖", e)
        for wmsg in warnings:
            print("!", wmsg)
        print("문제 없음" if not errors and not warnings else f"오류 {len(errors)}건, 경고 {len(warnings)}건")
        sys.exit(1 if errors else 0)
    if a.action == "remove":
        if not a.name:
            sys.exit("삭제할 근무 이름을 입력하세요.")
        remove_duty(cfg, a.name)
        save_config(cfg, a.config)
        print(f"'{a.name}' 삭제됨")
        return
    existing = None
    if a.action == "edit":
        existing = next((d for d in cfg.get("duties", []) if d["name"] == a.name), None)
        if not existing:
            sys.exit(f"'{a.name}' 근무를 찾을 수 없습니다.")
    while True:
        d = interactive_duty(existing)
        try:
            warnings = update_duty(cfg, a.name, d, soldiers) if existing else add_duty(cfg, d, soldiers)
            break
        except ValueError as e:
            print("\n✖ " + str(e).replace("\n", "\n✖ "))
            existing = d if existing else None
            if not ask("다시 입력할까요? (y/n)", "y", parse_yes):
                return
    for wmsg in warnings:
        print("!", wmsg)
    save_config(cfg, a.config)
    print("저장됨 →", describe_duty(duty_from_dict(d)))


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "duties":
        return duties_cli(sys.argv[2:])

    ap = argparse.ArgumentParser(description="경작서 자동생성기 (OR-Tools CP-SAT)")
    ap.add_argument("--config", required=True)
    ap.add_argument("--soldiers", required=True)
    ap.add_argument("--exclusions")
    ap.add_argument("--out", default="roster")
    ap.add_argument("--seed", type=int, default=None, help="same seed = same roster")
    ap.add_argument("--time-limit", type=float, default=30)
    a = ap.parse_args()

    cfg = load_config(a.config)
    soldiers = load_soldiers(a.soldiers)
    exclusions = load_exclusions(a.exclusions, {s.id for s in soldiers})
    seed = a.seed if a.seed is not None else random.randrange(1_000_000)

    _, warnings = validate_duties(cfg.get("duties", []), soldiers, cfg.get("num_days", 7))
    for wmsg in warnings:
        print("!", wmsg)
    assignment, shifts, info = solve(cfg, soldiers, exclusions, seed, a.time_limit)
    print("\n".join(info))
    if assignment is None:
        raise SystemExit(1)
    summary = write_outputs(a.out, assignment, shifts, soldiers, exclusions, cfg.get("night_hours", [0, 6]))
    active = [r for r in summary if r["shifts"]]
    gaps = [r["min_gap_hours"] for r in active if r["min_gap_hours"] is not None]
    print(f"Shifts filled: {len(shifts)}")
    print(f"Shifts per soldier: {min(r['shifts'] for r in active)}–{max(r['shifts'] for r in active)} | "
          f"late-night: {min(r['night_shifts'] for r in active)}–{max(r['night_shifts'] for r in active)} | "
          f"shortest rest anyone gets: {min(gaps) if gaps else '-'}h")
    print(f"Wrote {a.out}.csv, {a.out}_summary.csv, {a.out}.json")


if __name__ == "__main__":
    main()
