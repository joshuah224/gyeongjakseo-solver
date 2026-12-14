"""
Independent roster checker.

Re-checks a finished roster against the raw config, soldier list and 열외 list.
It deliberately does NOT reuse the solver's model or eligibility code: it rebuilds the
expected shift list itself, so a bug in the solver cannot hide from it.
The API never returns a roster unless every check here passes.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta

RANKS = {"이병": 1, "일병": 2, "상병": 3, "병장": 4}
WEEKDAYS = ["월", "화", "수", "목", "금", "토", "일"]
MAX_DETAILS = 5  # how many example violations to show per rule


def _when(text, is_end):
    text = text.strip().replace("T", " ")
    if " " in text:
        return datetime.strptime(text[:16], "%Y-%m-%d %H:%M")
    d = date.fromisoformat(text)
    return datetime.combine(d + timedelta(days=1 if is_end else 0), datetime.min.time())


def _expected_shifts(cfg):
    """(duty name, start datetime) → {duty_day, end, people} rebuilt from the config."""
    out = {}
    start_date = date.fromisoformat(cfg["start_date"])
    for n in range(cfg["num_days"]):
        day = start_date + timedelta(days=n)
        for duty in cfg["duties"]:
            if WEEKDAYS[day.weekday()] not in (duty.get("days") or WEEKDAYS):
                continue
            offset, prev = 0, None
            for slot in duty["shifts"]:
                h, m = map(int, slot["start"].split(":"))
                if prev is not None and (h, m) < prev:
                    offset += 1
                prev = (h, m)
                st = datetime.combine(day + timedelta(days=offset), datetime.min.time()).replace(hour=h, minute=m)
                out[(duty["name"], st)] = {
                    "duty_day": day,
                    "end": st + timedelta(hours=float(slot["hours"])),
                    "people": int(slot.get("people") or duty.get("people", 1)),
                }
    return out


def _label(name, st):
    return f"{st.month}/{st.day} {st:%H:%M} {name}"


def check_roster(cfg, soldiers, exclusions, shifts):
    """
    cfg:        config dict (start_date, num_days, duties, min_rest_hours, max_shifts_per_day)
    soldiers:   [{"id", "name", "rank", "role", ...}]
    exclusions: [{"soldier_id", "start", "end", "duty"}]   (duty: "" = all, or "a;b")
    shifts:     [{"duty", "start", "end", "soldiers": [{"id", ...}]}]  — the roster to check
    Returns a list of {"rule", "passed", "detail"} in Korean.
    """
    duties = {d["name"]: d for d in cfg["duties"]}
    people = {s["id"]: s for s in soldiers}
    rest = timedelta(hours=float(cfg.get("min_rest_hours", 8)))
    max_per_day = int(cfg.get("max_shifts_per_day", 2))
    expected = _expected_shifts(cfg)

    fails = defaultdict(list)

    def nm(i):
        p = people.get(i) or {}
        return p.get("name") or i

    def fail(rule, msg):
        fails[rule].append(msg)

    R_FILL = "모든 근무 인원 충족"
    R_OVERLAP = f"근무 중복 없음 · 최소 휴식 {rest.total_seconds() / 3600:g}시간"
    R_EXCL = "열외자 근무 제외"
    R_ELIG = "보직·계급·제외 병사 조건"
    R_SENIOR = "상병 이상 동반 (2인 근무)"
    R_DAY = f"하루 최대 {max_per_day}회"
    R_MAX = "1인당 최대 횟수"
    R_CONSEC = "연속 이틀 같은 근무 금지"
    rules = [R_FILL, R_OVERLAP, R_EXCL, R_ELIG, R_SENIOR, R_DAY, R_MAX, R_CONSEC]

    seen = set()
    per_soldier = defaultdict(list)       # id → [(start, end, label)]
    per_day = defaultdict(int)            # (id, calendar date) → count
    per_duty = defaultdict(int)           # (id, duty) → count
    duty_days = defaultdict(set)          # (id, duty) → {duty_day}

    excl = defaultdict(list)
    for e in exclusions:
        names = [x.strip() for x in (e.get("duty") or "").split(";") if x.strip()]
        excl[e["soldier_id"]].append((_when(e["start"], False), _when(e["end"], True), names))

    for sh in shifts:
        name = sh["duty"]
        st, en = datetime.fromisoformat(sh["start"]), datetime.fromisoformat(sh["end"])
        lab = _label(name, st)
        key = (name, st)
        ids = [p["id"] for p in sh["soldiers"]]
        if key not in expected:
            fail(R_FILL, f"{lab}: 설정에 없는 근무")
            continue
        if key in seen:
            fail(R_FILL, f"{lab}: 같은 근무가 두 번 있음")
        seen.add(key)
        exp = expected[key]
        if en != exp["end"]:
            fail(R_FILL, f"{lab}: 종료 시각이 설정과 다름")
        if len(ids) != exp["people"] or len(set(ids)) != len(ids):
            fail(R_FILL, f"{lab}: {exp['people']}명 필요, {len(set(ids))}명 배정")
        duty = duties[name]

        if duty.get("require_senior") and exp["people"] >= 2:
            if not any(RANKS.get(people.get(i, {}).get("rank"), 0) >= 3 for i in ids):
                fail(R_SENIOR, f"{lab}: 상병·병장 없음")

        for i in ids:
            p = people.get(i)
            if p is None:
                fail(R_ELIG, f"{lab}: 명단에 없는 병사 {i}")
                continue
            who = f"{p.get('rank', '')} {p.get('name') or i}".strip()
            allowed = duty.get("allowed_roles") or []
            if allowed and p.get("role") not in allowed:
                fail(R_ELIG, f"{lab}: {who}({p.get('role')}) — 가능 보직 아님")
            if p.get("role") in (duty.get("excluded_roles") or []):
                fail(R_ELIG, f"{lab}: {who}({p.get('role')}) — 제외 보직")
            if duty.get("min_rank") and RANKS.get(p.get("rank"), 0) < RANKS[duty["min_rank"]]:
                fail(R_ELIG, f"{lab}: {who} — {duty['min_rank']} 미만")
            if i in (duty.get("excluded_soldiers") or []):
                fail(R_ELIG, f"{lab}: {who} — 제외 병사")
            for es, ee, names in excl.get(i, []):
                if (not names or name in names) and st < ee and en > es:
                    fail(R_EXCL, f"{lab}: {who} — 열외 기간 중")
            per_soldier[i].append((st, en, lab))
            per_day[(i, st.date())] += 1
            per_duty[(i, name)] += 1
            duty_days[(i, name)].add(exp["duty_day"])

    for key, exp in expected.items():
        if key not in seen:
            fail(R_FILL, f"{_label(*key)}: 근무가 비어 있음")

    for i, items in per_soldier.items():
        items.sort()
        for (s1, e1, l1), (s2, e2, l2) in zip(items, items[1:]):
            if s2 < e1:
                fail(R_OVERLAP, f"{nm(i)}: {l1} 와 {l2} 시간 겹침")
            elif s2 < e1 + rest:
                fail(R_OVERLAP, f"{nm(i)}: {l1} 후 휴식 {(s2 - e1).total_seconds() / 3600:g}시간")
    for (i, d), c in per_day.items():
        if c > max_per_day:
            fail(R_DAY, f"{nm(i)}: {d.month}/{d.day} {c}회")
    for (i, name), c in per_duty.items():
        mx = duties[name].get("max_per_soldier")
        if mx and c > int(mx):
            fail(R_MAX, f"{nm(i)}: {name} {c}회 (최대 {mx}회)")
    for (i, name), days in duty_days.items():
        if duties[name].get("no_consecutive_days"):
            for d in days:
                nxt = d + timedelta(days=1)
                if nxt in days:
                    fail(R_CONSEC, f"{nm(i)}: {name} {d.month}/{d.day}–{nxt.month}/{nxt.day} 연속")

    out = []
    for r in rules:
        msgs = fails.get(r, [])
        detail = "; ".join(msgs[:MAX_DETAILS]) + (f" 외 {len(msgs) - MAX_DETAILS}건" if len(msgs) > MAX_DETAILS else "")
        out.append({"rule": r, "passed": not msgs, "detail": detail})
    return out
