# 경작서 자동생성기 — Solver API

The back end of the 경작서 자동생성기: your OR-Tools roster solver wrapped in a small web API.
The website (built in Lovable or any other tool) sends soldiers, 열외 and duty settings here and
gets a finished, rule-checked roster back.

```
gyeongjakseo-solver/
├── app/
│   ├── main.py            web API (FastAPI)
│   ├── roster_solver.py   the solver: duty types, OR-Tools model, low-CPU local search
│   ├── validator.py       independent checker — every roster is re-checked before it is returned
│   ├── static/try.html    built-in test page (/try)
│   └── sample_data/       config.json, soldiers.csv, exclusions.csv (made-up example data)
├── frontend/privacy.ts    for the WEBSITE: codes names/roles/duties/dates before sending, decodes the answer
├── tests/test_api.py      12 tests (pytest)
├── examples/solve_request.json   a full request you can paste into /docs
├── requirements.txt
├── render.yaml            free hosting on Render
└── .vscode/               run/debug buttons and test settings for VS Code
```

---

## 1. Install the tools (once)

1. **Python 3.11 or newer** — https://www.python.org/downloads/
   On Windows, tick **"Add python.exe to PATH"** in the installer.
2. **VS Code** — https://code.visualstudio.com/ — then install the **Python** extension
   (VS Code will suggest it when you open this folder).
3. **Git** — https://git-scm.com/ (needed to put the code on GitHub for Render).

## 2. Open the project and install packages

Open this folder in VS Code (**File → Open Folder**), then open a terminal (**Terminal → New Terminal**):

**Windows**
```powershell
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```
If PowerShell says scripts are disabled, run this once and try again:
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`

**Mac / Linux**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

When VS Code asks "We noticed a new environment… select it for the workspace?", click **Yes**.

## 3. Run the server

Either press **F5** and choose **"API 서버 실행 (uvicorn)"**, or in the terminal:
```bash
uvicorn app.main:app --reload
```
Then open:
- **http://127.0.0.1:8000/try** — click **예시 데이터로 생성** to see a roster in the browser
- **http://127.0.0.1:8000/docs** — every endpoint, with a **Try it out** button.
  For `POST /api/solve`, paste the contents of `examples/solve_request.json`.

## 4. Run the tests

Click the flask icon (**Testing**) in the left bar and press ▶, or:
```bash
pytest
```
All 12 should pass (about 30–60 seconds; each one solves real rosters).

## 5. Put the code on GitHub

In VS Code: **Source Control** (left bar) → **Publish to GitHub** → choose **Private repository**.
(The repo contains only made-up sample data. Never commit a real soldier list.)

## 6. Put the API online for free (Render)

1. Sign up at https://render.com with your GitHub account.
2. **New → Web Service** → pick this repository → fill in:
   | Setting | Value |
   |---|---|
   | Runtime | Python 3 |
   | Build command | `pip install -r requirements.txt` |
   | Start command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT` |
   | Instance type | **Free** |
   | Environment variables | `PYTHON_VERSION` = `3.12.8`, `SOLVER_WORKERS` = `1`, `DEFAULT_TIME_LIMIT` = `20` |
   | Health check path | `/api/health` |

   (Or choose **New → Blueprint** and Render reads all of this from `render.yaml`.)
3. Wait for **Live**, then open `https://<your-service>.onrender.com/try` and generate a roster.

**About the free plan:** it has 0.1 CPU and sleeps after 15 minutes without requests.
- The first request after a sleep takes about a minute to wake the server.
- With `SOLVER_WORKERS=1` the solver uses a fast local-search mode made for small CPUs:
  OR-Tools finds a valid roster in under a second of CPU time, then the local search evens out
  workload, late-night shifts and spacing. A roster takes about 20 seconds.
- On a normal PC (`SOLVER_WORKERS=8`), OR-Tools does the improvement itself instead.

**Updating:** change code → run `pytest` → commit and push. Render redeploys automatically.

## 7. Connect the website

Give your website builder the API address, e.g. `https://gyeongjakseo-solver.onrender.com`.
Lovable sites (`*.lovable.app`, `*.lovableproject.com`) and `localhost` are already allowed to call it.
For another domain, add an environment variable on Render:
`ALLOWED_ORIGINS` = `https://your-site.com` (comma-separate several).

Copy `frontend/privacy.ts` into the website project (Lovable: paste it as `src/lib/privacy.ts`)
and always send data through it, so real names never reach the server (see **Privacy** below).
Wake the server as soon as the site opens, so it is ready by the time someone presses 생성:

```ts
import { pseudonymize, restore } from "@/lib/privacy";
const API = "https://gyeongjakseo-solver.onrender.com";

// on app start
fetch(`${API}/api/health`).catch(() => {});

// on 생성
const { payload, key } = pseudonymize({ config, soldiers, exclusions, seed });   // key stays in the browser
const res = await fetch(`${API}/api/solve`, {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(payload),
});
const body = restore(await res.json(), key);       // real names, duties and dates again
if (!body.ok) showErrors(body.problems);           // Korean messages, show as-is
else showRoster(body.shifts, body.summary, body.checks, body.warnings);
```

---

## API reference

| Method | Path | What it does |
|---|---|---|
| GET | `/api/health` | `{"status":"ok"}` — also wakes a sleeping server |
| GET | `/api/sample` | sample `config`, `soldiers`, `exclusions` |
| GET | `/api/duty-schema` | field list (Korean labels, types, help) for the 근무 설정 form |
| POST | `/api/duties/validate` | `{duties, soldiers?, num_days?}` → `{ok, errors, warnings}` |
| POST | `/api/solve` | generate a roster (below) |

**POST /api/solve — request**
```json
{
  "config": { "start_date": "2026-12-14", "num_days": 7, "min_rest_hours": 8, "...": "...", "duties": [ ... ] },
  "soldiers": [ { "id": "S01", "name": "김민준", "rank": "병장", "role": "보병", "prior_load": 0 } ],
  "exclusions": [ { "soldier_id": "S05", "start": "2026-12-14", "end": "2026-12-18", "reason": "휴가", "duty": "" } ],
  "seed": 42,
  "time_limit": 20
}
```
- Exclusion dates: `"YYYY-MM-DD"` (whole day; `end` means the end of that day) or `"YYYY-MM-DD HH:MM"`.
- `duty`: `""` = excluded from all duties, or names joined by `;` (e.g. `"위병소;불침번"`).
- `rank`: 이병 / 일병 / 상병 / 병장.

**Response (success)**
```json
{
  "ok": true, "status": "...", "seed": 42, "solve_seconds": 19.8,
  "warnings": [],
  "checks": [ { "rule": "근무 중복 없음 · 최소 휴식 8시간", "passed": true, "detail": "" } ],
  "shifts": [ { "duty": "불침번", "day": "2026-12-14", "start": "2026-12-15T00:00:00", "end": "2026-12-15T02:00:00",
                "soldiers": [ { "id": "S07", "name": "…", "rank": "상병" } ] } ],
  "summary": [ { "id": "S01", "label": "병장 김민준", "shifts": 5, "night_shifts": 1, "points": 18,
                 "cumulative_points": 18, "min_gap_hours": 22.0, "by_duty": { "불침번": 2 }, "exclusions": "" } ]
}
```
`day` is the duty day: the 00:00 불침번 shift belongs to the night of the 14th even though it starts on the 15th.

**Response (failure)** — HTTP 200 with `{"ok": false, "problems": ["…Korean message…"]}`.
Invalid fields (e.g. an unknown rank) return HTTP 422 with details.

## Managing duty types without the website
```bash
python -m app.roster_solver duties list     --config app/sample_data/config.json
python -m app.roster_solver duties add      --config app/sample_data/config.json --soldiers app/sample_data/soldiers.csv
python -m app.roster_solver duties validate --config app/sample_data/config.json --soldiers app/sample_data/soldiers.csv
```

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `SOLVER_WORKERS` | 8 | CPU threads. **1** = local-search mode for tiny servers |
| `DEFAULT_TIME_LIMIT` | 15 | seconds per roster when the request gives none |
| `MAX_TIME_LIMIT` | 60 | upper limit a request can ask for |
| `MAX_CONCURRENT_SOLVES` | 1 | rosters solved at the same time (others wait) |
| `ALLOWED_ORIGINS` | – | extra websites allowed to call the API |

## Privacy

**What the server receives when the website uses `frontend/privacy.ts`:**

| Real data (stays in the browser) | Sent to the server |
|---|---|
| 병장 김민준, id S01 | `{"id": "P012", "name": "", "rank": "병장"}` (random code, new every request) |
| 보직: 의무병 | `R02` |
| 근무: 위병소, its description | `D02` (no description, no colour) |
| 열외: 휴가 2026-12-14 ~ 12-18 | `2013-04-01 ~ 2013-04-05`, no reason |

Dates are moved back 10–20 years by a random whole number of weeks, so weekdays still match.
The key that turns codes back into names is made fresh for each request and never leaves the browser.

**What the server still sees:** ranks, how many soldiers there are, shift times and lengths,
and when each coded soldier is unavailable. That pattern can still say something about how a unit
stands guard, so:

- The server stores nothing and never logs request bodies, and HTTPS encrypts everything in transit.
- For the contest demo, made-up sample data is the safest choice.
- **Before using real unit data on any internet server, ask your unit's 정보보호담당관.** Military rules
  on personnel and guard-duty information may not allow an outside cloud server at all, however the
  data is coded. The fully safe option is running this API on a unit computer (no internet needed
  once installed), where nothing leaves the unit.
