"""
경작서 자동생성기 — web API

Run locally:   uvicorn app.main:app --reload        → http://127.0.0.1:8000/docs
Endpoints:
  GET  /api/health          is the server awake?
  GET  /api/sample          sample config, soldiers and 열외 (for first load / testing)
  GET  /api/duty-schema     field list for the 근무 설정 form
  POST /api/duties/validate check duty types while the user edits them
  POST /api/solve           generate a roster

The server is stateless: it keeps no soldier data. Everything arrives with each request
and is forgotten when the response is sent. Request bodies are never logged.
"""
import logging
import os
import random
import threading
import time
from datetime import date
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator

from . import roster_solver as rs
from .validator import check_roster

# ---------------------------------------------------------------- settings (environment variables)
# SOLVER_WORKERS: CPU threads for the solver. Use 1 on small servers (Render free = 0.1 CPU);
#                 1 switches to the fast local-search improvement step. 8 on a normal PC.
SOLVER_WORKERS = int(os.getenv("SOLVER_WORKERS", "8"))
DEFAULT_TIME_LIMIT = float(os.getenv("DEFAULT_TIME_LIMIT", "15"))   # seconds
MAX_TIME_LIMIT = float(os.getenv("MAX_TIME_LIMIT", "60"))
MAX_CONCURRENT_SOLVES = int(os.getenv("MAX_CONCURRENT_SOLVES", "1"))
# Which websites may call this API from the browser. Defaults allow Lovable sites and localhost.
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
ALLOWED_ORIGIN_REGEX = os.getenv(
    "ALLOWED_ORIGIN_REGEX",
    r"https://([a-z0-9-]+\.)*(lovable\.app|lovableproject\.com|lovable\.dev)|http://(localhost|127\.0\.0\.1)(:\d+)?",
)

MAX_SOLDIERS = 300
MAX_EXCLUSIONS = 2000
MAX_DAYS = 31
SAMPLE_DIR = Path(__file__).parent / "sample_data"

log = logging.getLogger("gyeongjakseo")
_solve_slots = threading.Semaphore(MAX_CONCURRENT_SOLVES)

app = FastAPI(
    title="경작서 자동생성기 API",
    version="1.0.0",
    description="Duty roster solver (Google OR-Tools CP-SAT). Stateless: no soldier data is stored.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------- request models
class SoldierIn(BaseModel):
    id: str = Field(min_length=1, max_length=50)
    name: str = Field(default="", max_length=50,
                      description="optional — leave empty and send coded ids to keep names off the server")
    rank: str
    role: str = Field(default="", max_length=50)
    prior_load: int = Field(default=0, ge=0, le=10_000)

    @field_validator("rank")
    @classmethod
    def known_rank(cls, v):
        if v not in rs.RANK_ORDER:
            raise ValueError(f"계급은 {', '.join(rs.RANKS)} 중 하나여야 합니다")
        return v


class ExclusionIn(BaseModel):
    soldier_id: str
    start: str = Field(description='"YYYY-MM-DD" (whole day) or "YYYY-MM-DD HH:MM"')
    end: str = Field(description='"YYYY-MM-DD" (until the end of that day) or "YYYY-MM-DD HH:MM"')
    reason: str = ""
    duty: str = Field(default="", description='"" = all duties, or names joined by ";"')


class SolveRequest(BaseModel):
    config: dict
    soldiers: list[SoldierIn] = Field(max_length=MAX_SOLDIERS)
    exclusions: list[ExclusionIn] = Field(default_factory=list, max_length=MAX_EXCLUSIONS)
    seed: int | None = Field(default=None, description="same seed + same data = same roster")
    time_limit: float | None = Field(default=None, description="seconds (server default if empty)")


class ValidateDutiesRequest(BaseModel):
    duties: list[dict]
    soldiers: list[SoldierIn] = Field(default_factory=list, max_length=MAX_SOLDIERS)
    num_days: int = Field(default=7, ge=1, le=MAX_DAYS)


# ---------------------------------------------------------------- helpers
def config_problems(cfg):
    """Basic shape checks on the whole config (duty details are checked by validate_duties)."""
    problems = []
    try:
        date.fromisoformat(str(cfg.get("start_date", "")))
    except ValueError:
        problems.append("start_date는 YYYY-MM-DD 형식이어야 합니다.")
    n = cfg.get("num_days")
    if not isinstance(n, int) or not 1 <= n <= MAX_DAYS:
        problems.append(f"num_days는 1~{MAX_DAYS} 사이의 정수여야 합니다.")
    if not isinstance(cfg.get("duties"), list) or not cfg["duties"]:
        problems.append("근무 유형(duties)이 하나 이상 필요합니다.")
    for key, lo, hi in (("min_rest_hours", 0, 48), ("target_gap_hours", 0, 96), ("max_shifts_per_day", 1, 10)):
        v = cfg.get(key)
        if v is not None and (not isinstance(v, (int, float)) or not lo <= v <= hi):
            problems.append(f"{key}는 {lo}~{hi} 사이여야 합니다.")
    nh = cfg.get("night_hours")
    if nh is not None and (not isinstance(nh, list) or len(nh) != 2 or not all(isinstance(h, int) for h in nh)):
        problems.append("night_hours는 [시작시, 끝시] 형식이어야 합니다 (예: [0, 6]).")
    return problems


def to_soldiers(items):
    return [rs.Soldier(s.id, s.name, s.rank, s.role, s.prior_load) for s in items]


def to_exclusions(items, ids):
    """Convert API exclusions to solver objects. Returns (exclusions, problems, warnings)."""
    out, problems, warnings = {}, [], []
    for n, e in enumerate(items, 1):
        if e.soldier_id not in ids:
            warnings.append(f"열외 {n}번째 줄: 명단에 없는 병사 '{e.soldier_id}' — 무시했습니다.")
            continue
        try:
            st, en = rs.parse_when(e.start, False), rs.parse_when(e.end, True)
        except ValueError:
            problems.append(f"열외 {n}번째 줄({e.soldier_id}): 날짜 형식이 잘못되었습니다 — '{e.start}' ~ '{e.end}'")
            continue
        if en <= st:
            problems.append(f"열외 {n}번째 줄({e.soldier_id}): 종료가 시작보다 빠릅니다.")
            continue
        duties = tuple(d.strip() for d in e.duty.split(";") if d.strip())
        out.setdefault(e.soldier_id, []).append(rs.Exclusion(st, en, e.reason, duties))
    return out, problems, warnings


def load_sample():
    import json
    cfg = json.loads((SAMPLE_DIR / "config.json").read_text(encoding="utf-8"))
    soldiers = rs.read_csv(SAMPLE_DIR / "soldiers.csv")
    for s in soldiers:
        s["prior_load"] = int(s.get("prior_load") or 0)
    exclusions = rs.read_csv(SAMPLE_DIR / "exclusions.csv")
    return {"config": cfg, "soldiers": soldiers, "exclusions": exclusions}


# ---------------------------------------------------------------- endpoints
@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


@app.get("/try", include_in_schema=False)
def try_page():
    """A small built-in page that generates a roster from the sample data."""
    return FileResponse(Path(__file__).parent / "static" / "try.html")


@app.get("/api/health")
def health():
    return {"status": "ok", "solver_workers": SOLVER_WORKERS, "default_time_limit": DEFAULT_TIME_LIMIT}


@app.get("/api/sample")
def sample():
    return load_sample()


@app.get("/api/duty-schema")
def duty_schema():
    return {"fields": rs.DUTY_FIELDS, "ranks": rs.RANKS, "weekdays": rs.WEEKDAYS}


@app.post("/api/duties/validate")
def validate_duties(req: ValidateDutiesRequest):
    soldiers = to_soldiers(req.soldiers) if req.soldiers else None
    errors, warnings = rs.validate_duties(req.duties, soldiers, req.num_days)
    return {"ok": not errors, "errors": errors, "warnings": warnings}


@app.post("/api/solve")
def solve(req: SolveRequest):
    # Plain `def` (not async): FastAPI runs it in a worker thread, so the server stays
    # responsive to /api/health while a roster is being solved.
    cfg = req.config
    problems = config_problems(cfg)
    if problems:
        return {"ok": False, "problems": problems}

    soldiers = to_soldiers(req.soldiers)
    ids = [s.id for s in soldiers]
    if len(ids) != len(set(ids)):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        return {"ok": False, "problems": [f"병사 id가 중복됩니다: {', '.join(dup)}"]}
    exclusions, problems, warnings = to_exclusions(req.exclusions, set(ids))
    if problems:
        return {"ok": False, "problems": problems}

    duty_errors, duty_warnings = rs.validate_duties(cfg["duties"], soldiers, cfg["num_days"])
    if duty_errors:
        return {"ok": False, "problems": ["근무 설정 오류:"] + duty_errors}
    warnings += duty_warnings

    seed = req.seed if req.seed is not None else random.randrange(1_000_000)
    time_limit = min(max(req.time_limit or DEFAULT_TIME_LIMIT, 1.0), MAX_TIME_LIMIT)

    if not _solve_slots.acquire(timeout=MAX_TIME_LIMIT + 15):
        raise HTTPException(503, "다른 경작서를 생성하는 중입니다. 잠시 후 다시 시도하세요.")
    started = time.time()
    try:
        assignment, shifts, info = rs.solve(cfg, soldiers, exclusions, seed, time_limit, SOLVER_WORKERS)
    except Exception:  # never leak data or a stack trace to the browser
        log.exception("solver crashed (seed %s)", seed)
        return {"ok": False, "seed": seed, "problems": ["서버 내부 오류로 생성에 실패했습니다. 설정을 확인한 뒤 다시 시도하세요."]}
    finally:
        _solve_slots.release()
    elapsed = round(time.time() - started, 1)

    if assignment is None:
        return {"ok": False, "seed": seed, "solve_seconds": elapsed, "problems": info}

    out = rs.build_outputs(assignment, shifts, soldiers, exclusions, cfg.get("night_hours", [0, 6]))
    checks = check_roster(cfg, [s.model_dump() for s in req.soldiers],
                          [e.model_dump() for e in req.exclusions if e.soldier_id in set(ids)], out["shifts"])
    if not all(c["passed"] for c in checks):
        log.error("roster failed validation (seed %s): %s", seed, [c["rule"] for c in checks if not c["passed"]])
        return {"ok": False, "seed": seed, "checks": checks,
                "problems": ["생성된 경작서가 검증을 통과하지 못했습니다. 다른 seed로 다시 시도하세요."]}

    return {"ok": True, "status": info[0], "seed": seed, "solve_seconds": elapsed,
            "warnings": warnings, "checks": checks, **out}
