"""
Run with:  pytest            (or the Testing panel in VS Code)
Each test solves real rosters, so the whole file takes about 30–60 seconds.
"""
import copy
import os

os.environ.setdefault("SOLVER_WORKERS", "1")  # test the low-CPU path that Render free uses

import pytest
from fastapi.testclient import TestClient

from app import roster_solver as rs
from app.main import app, load_sample
from app.validator import check_roster

client = TestClient(app)
FAST = 4  # seconds per solve in tests


@pytest.fixture
def sample():
    return load_sample()


def solve(payload, seed=1, time_limit=FAST):
    r = client.post("/api/solve", json={**payload, "seed": seed, "time_limit": time_limit})
    assert r.status_code == 200, r.text
    return r.json()


def assert_all_checks_pass(body):
    failed = [c for c in body.get("checks", []) if not c["passed"]]
    assert body["ok"], body.get("problems")
    assert not failed, failed


# ---------------------------------------------------------------- basic endpoints
def test_health():
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_sample_and_schema(sample):
    assert len(sample["soldiers"]) == 36
    assert {d["name"] for d in sample["config"]["duties"]} == {"불침번", "위병소", "CCTV", "당직"}
    schema = client.get("/api/duty-schema").json()
    assert any(f["key"] == "shifts" for f in schema["fields"])


# ---------------------------------------------------------------- solving
def test_solve_sample_passes_all_checks(sample):
    body = solve(sample, seed=1)
    assert_all_checks_pass(body)
    assert len(body["shifts"]) == 119
    full_week = [s for s in body["summary"] if not s["exclusions"]]
    points = [s["cumulative_points"] for s in full_week]
    assert max(points) - min(points) <= 6, "workload should be roughly even"
    gaps = [s["min_gap_hours"] for s in body["summary"] if s["min_gap_hours"] is not None]
    assert min(gaps) >= sample["config"]["min_rest_hours"]


def test_different_seeds_give_different_rosters(sample):
    a, b = solve(sample, seed=1), solve(sample, seed=2)
    assert_all_checks_pass(a)
    assert_all_checks_pass(b)
    roster = lambda body: [[p["id"] for p in sh["soldiers"]] for sh in body["shifts"]]
    assert roster(a) != roster(b)


def test_new_duty_criteria(sample):
    cfg = copy.deepcopy(sample["config"])
    cfg["duties"].append({
        "name": "탄약고 경계", "people": 2, "days": ["토", "일"], "min_rank": "일병",
        "allowed_roles": ["보병"], "max_per_soldier": 1,
        "shifts": [{"start": "08:00", "hours": 4}, {"start": "14:00", "hours": 4}],
    })
    for d in cfg["duties"]:
        if d["name"] == "당직":
            d["no_consecutive_days"] = True
            d["min_rank"] = "일병"
    body = solve({**sample, "config": cfg}, seed=3)
    assert_all_checks_pass(body)
    ammo = [sh for sh in body["shifts"] if sh["duty"] == "탄약고 경계"]
    assert len(ammo) == 4  # only Saturday and Sunday


def test_multicore_path(sample):
    """The CP-SAT improvement path used on normal PCs (SOLVER_WORKERS > 1)."""
    soldiers = [rs.Soldier(s["id"], s["name"], s["rank"], s["role"], s["prior_load"]) for s in sample["soldiers"]]
    excl = {}
    for e in sample["exclusions"]:
        excl.setdefault(e["soldier_id"], []).append(rs.Exclusion(
            rs.parse_when(e["start"], False), rs.parse_when(e["end"], True), e["reason"],
            tuple(x for x in e["duty"].split(";") if x)))
    assignment, shifts, info = rs.solve(sample["config"], soldiers, excl, 5, time_limit=FAST, num_workers=2)
    assert assignment is not None, info
    out = rs.build_outputs(assignment, shifts, soldiers, excl, [0, 6])
    checks = check_roster(sample["config"], sample["soldiers"], sample["exclusions"], out["shifts"])
    assert all(c["passed"] for c in checks), checks


# ---------------------------------------------------------------- bad input
def test_impossible_staffing_is_reported(sample):
    cfg = copy.deepcopy(sample["config"])
    cfg["duties"][0]["people"] = 50
    body = solve({**sample, "config": cfg})
    assert not body["ok"] and any("50명" in p for p in body["problems"])


def test_bad_exclusion_date(sample):
    bad = sample["exclusions"] + [{"soldier_id": "S01", "start": "2026-13-40", "end": "2026-12-20",
                                   "reason": "휴가", "duty": ""}]
    body = solve({**sample, "exclusions": bad})
    assert not body["ok"] and "날짜 형식" in body["problems"][0]


def test_unknown_rank_rejected(sample):
    soldiers = copy.deepcopy(sample["soldiers"])
    soldiers[0]["rank"] = "하사"
    r = client.post("/api/solve", json={**sample, "soldiers": soldiers})
    assert r.status_code == 422


def test_duty_validation_messages(sample):
    duties = copy.deepcopy(sample["config"]["duties"])
    duties.append({"name": "불침번", "people": 1, "shifts": [{"start": "25:00", "hours": 2}]})
    body = client.post("/api/duties/validate", json={"duties": duties, "soldiers": sample["soldiers"]}).json()
    assert not body["ok"]
    assert any("이미 있습니다" in e for e in body["errors"])
    assert any("25:00" in e for e in body["errors"])


# ---------------------------------------------------------------- the checker itself
def test_validator_catches_broken_roster(sample):
    body = solve(sample, seed=1)
    assert_all_checks_pass(body)
    shifts = copy.deepcopy(body["shifts"])
    medic = next(s for s in sample["soldiers"] if s["role"] == "의무병")
    night = next(sh for sh in shifts if sh["duty"] == "불침번")
    night["soldiers"][0] = {"id": medic["id"], "name": medic["name"], "rank": medic["rank"]}  # medic on 불침번
    on_leave = next(sh for sh in shifts if sh["start"].startswith("2026-12-15") and sh["duty"] == "CCTV")
    on_leave["soldiers"][0] = {"id": "S05", "name": "x", "rank": "병장"}                      # S05 is on 휴가
    shifts.pop()                                                                           # a missing shift
    checks = {c["rule"]: c for c in check_roster(sample["config"], sample["soldiers"], sample["exclusions"], shifts)}
    assert not checks["보직·계급·제외 병사 조건"]["passed"]
    assert not checks["열외자 근무 제외"]["passed"]
    assert not checks["모든 근무 인원 충족"]["passed"]


def test_pseudonymized_request(sample):
    """What the website sends when frontend/privacy.ts is used: no names, coded ids/roles/duties,
    no 열외 reasons, dates shifted back by whole weeks."""
    import datetime as dt
    shift = -7 * 600
    sh = lambda s: (dt.date.fromisoformat(s[:10]) + dt.timedelta(days=shift)).isoformat() + s[10:]
    ids = {s["id"]: f"P{n:03d}" for n, s in enumerate(sample["soldiers"], 1)}
    roles = {r: f"R{n:02d}" for n, r in enumerate(sorted({s["role"] for s in sample["soldiers"]}), 1)}
    duties = {d["name"]: f"D{n:02d}" for n, d in enumerate(sample["config"]["duties"], 1)}
    cfg = copy.deepcopy(sample["config"])
    cfg["start_date"] = sh(cfg["start_date"])
    for d in cfg["duties"]:
        d["name"] = duties[d["name"]]
        d["excluded_roles"] = [roles[r] for r in d.get("excluded_roles", [])]
    payload = {
        "config": cfg,
        "soldiers": [{"id": ids[s["id"]], "rank": s["rank"], "role": roles[s["role"]], "prior_load": s["prior_load"]}
                     for s in sample["soldiers"]],
        "exclusions": [{"soldier_id": ids[e["soldier_id"]], "start": sh(e["start"]), "end": sh(e["end"]),
                        "duty": ";".join(duties[x] for x in e["duty"].split(";") if x)} for e in sample["exclusions"]],
    }
    body = solve(payload, seed=4)
    assert_all_checks_pass(body)
    assert body["shifts"][0]["day"].startswith(cfg["start_date"][:4])
