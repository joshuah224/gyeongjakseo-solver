/**
 * privacy.ts — pseudonymise roster data IN THE BROWSER before it is sent to the solver API,
 * and restore the real names in the answer.
 *
 * The solver only needs structure (who can stand which shift, when they are away), not identities.
 * So before sending, this replaces:
 *   soldier ids + names → random codes P001, P002 … (names are not sent at all)
 *   roles (보병, 의무병 …)  → R01, R02 …
 *   duty names (위병소 …)   → D01, D02 …   (descriptions and colours are not sent)
 *   all dates             → shifted 10–20 years into the past by a random whole number of weeks
 *                           (weekdays stay the same, so "토·일 only" duties still work)
 *   열외 reasons (휴가, 작전 …) → not sent
 * Ranks, shift times and fatigue points are sent as they are: the solver needs them.
 *
 * The key that maps codes back to real data stays in the browser's memory and is never sent.
 * A new random key is made for every request.
 *
 * Usage:
 *   const { payload, key } = pseudonymize({ config, soldiers, exclusions, seed });
 *   const res = await fetch(`${API}/api/solve`, { method: "POST",
 *     headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
 *   const body = restore(await res.json(), key);   // real names, duties and dates again
 */

export interface Soldier { id: string; name: string; rank: string; role: string; prior_load?: number }
export interface Exclusion { soldier_id: string; start: string; end: string; reason?: string; duty?: string }
export interface SolveRequest {
  config: any;
  soldiers: Soldier[];
  exclusions: Exclusion[];
  seed?: number;
  time_limit?: number;
}

export interface PrivacyKey {
  soldierByCode: Record<string, Soldier>;
  dutyByCode: Record<string, string>;
  roleByCode: Record<string, string>;
  shiftDays: number;          // coded date = real date + shiftDays (negative)
  codedStartYear: number;
  codedStart: string;
  original: SolveRequest;
}

// ---------------------------------------------------------------- helpers
const pad = (n: number, w: number) => String(n).padStart(w, "0");

function randomInt(maxExclusive: number): number {
  const a = new Uint32Array(1);
  crypto.getRandomValues(a);
  return a[0] % maxExclusive;
}

function shuffled<T>(items: T[]): T[] {
  const a = [...items];
  for (let i = a.length - 1; i > 0; i--) {
    const j = randomInt(i + 1);
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

/** Shift the leading YYYY-MM-DD of a string by whole days (time of day untouched). */
function shiftDate(s: string, days: number): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s);
  if (!m) return s;
  const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]) + days * 86_400_000);
  const ymd = `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1, 2)}-${pad(d.getUTCDate(), 2)}`;
  return ymd + s.slice(10);
}

function md(s: string): string {
  const [, m, d] = s.slice(0, 10).split("-");
  return `${+m}/${+d}`;
}

// ---------------------------------------------------------------- outgoing
export function pseudonymize(req: SolveRequest): { payload: SolveRequest; key: PrivacyKey } {
  const shiftDays = -7 * (520 + randomInt(520)); // 10–20 years back, whole weeks
  const width = Math.max(3, String(req.soldiers.length).length);

  const soldierCode: Record<string, string> = {};
  const soldierByCode: Record<string, Soldier> = {};
  shuffled(req.soldiers).forEach((s, i) => {
    const code = `P${pad(i + 1, width)}`;
    soldierCode[s.id] = code;
    soldierByCode[code] = s;
  });

  const roles = new Set<string>(req.soldiers.map(s => s.role));
  for (const d of req.config.duties) {
    (d.allowed_roles ?? []).forEach((r: string) => roles.add(r));
    (d.excluded_roles ?? []).forEach((r: string) => roles.add(r));
  }
  const roleCode: Record<string, string> = {};
  const roleByCode: Record<string, string> = {};
  shuffled([...roles]).forEach((r, i) => { roleCode[r] = `R${pad(i + 1, 2)}`; roleByCode[`R${pad(i + 1, 2)}`] = r; });

  const dutyCode: Record<string, string> = {};
  const dutyByCode: Record<string, string> = {};
  req.config.duties.forEach((d: any, i: number) => { dutyCode[d.name] = `D${pad(i + 1, 2)}`; dutyByCode[`D${pad(i + 1, 2)}`] = d.name; });

  const config = JSON.parse(JSON.stringify(req.config));
  config.start_date = shiftDate(config.start_date, shiftDays);
  for (const d of config.duties) {
    d.name = dutyCode[d.name];
    if (d.allowed_roles) d.allowed_roles = d.allowed_roles.map((r: string) => roleCode[r]);
    if (d.excluded_roles) d.excluded_roles = d.excluded_roles.map((r: string) => roleCode[r]);
    if (d.excluded_soldiers) d.excluded_soldiers = d.excluded_soldiers.filter((id: string) => soldierCode[id]).map((id: string) => soldierCode[id]);
    delete d.description;
    delete d.color;
  }

  const soldiers = shuffled(req.soldiers).map(s => ({
    id: soldierCode[s.id], name: "", rank: s.rank, role: roleCode[s.role], prior_load: s.prior_load ?? 0,
  }));

  const exclusions = req.exclusions
    .filter(e => soldierCode[e.soldier_id])
    .map(e => ({
      soldier_id: soldierCode[e.soldier_id],
      start: shiftDate(e.start, shiftDays),
      end: shiftDate(e.end, shiftDays),
      reason: "",
      duty: (e.duty ?? "").split(";").map(x => x.trim()).filter(x => dutyCode[x]).map(x => dutyCode[x]).join(";"),
    }));

  const payload: SolveRequest = { config, soldiers, exclusions };
  if (req.seed !== undefined) payload.seed = req.seed;
  if (req.time_limit !== undefined) payload.time_limit = req.time_limit;

  const key: PrivacyKey = {
    soldierByCode, dutyByCode, roleByCode, shiftDays,
    codedStart: config.start_date, codedStartYear: +config.start_date.slice(0, 4), original: req,
  };
  return { payload, key };
}

// ---------------------------------------------------------------- incoming
/** Put real names, duty names, roles and dates back into any text the server returned. */
export function restoreText(text: string, key: PrivacyKey): string {
  if (!text) return text;
  const codedStart = Date.UTC(+key.codedStart.slice(0, 4), +key.codedStart.slice(5, 7) - 1, +key.codedStart.slice(8, 10));
  return text
    .replace(/\b\d{4}-\d{2}-\d{2}/g, m => shiftDate(m, -key.shiftDays))
    .replace(/\b(\d{1,2})\/(\d{1,2})\b/g, (m, mo, da) => {
      // "M/D" in server messages is a coded date: find its year next to the coded start date
      let t = Date.UTC(key.codedStartYear, +mo - 1, +da);
      if (t < codedStart - 180 * 86_400_000) t = Date.UTC(key.codedStartYear + 1, +mo - 1, +da);
      const iso = new Date(t).toISOString().slice(0, 10);
      return md(shiftDate(iso, -key.shiftDays));
    })
    .replace(/\bP\d{3,}\b/g, c => {
      const s = key.soldierByCode[c];
      return s ? `${s.rank} ${s.name}` : c;
    })
    .replace(/\bD\d{2,}\b/g, c => key.dutyByCode[c] ?? c)
    .replace(/\bR\d{2,}\b/g, c => key.roleByCode[c] ?? c);
}

export function restore(body: any, key: PrivacyKey): any {
  const real = (code: string) => key.soldierByCode[code];
  const out: any = { ...body };
  const fix = (t: string) => restoreText(t, key);

  if (Array.isArray(body.problems)) out.problems = body.problems.map(fix);
  if (Array.isArray(body.warnings)) out.warnings = body.warnings.map(fix);
  if (Array.isArray(body.checks)) out.checks = body.checks.map((c: any) => ({ ...c, detail: fix(c.detail) }));
  if (typeof body.status === "string") out.status = fix(body.status);

  if (Array.isArray(body.shifts)) {
    out.shifts = body.shifts.map((sh: any) => ({
      ...sh,
      duty: key.dutyByCode[sh.duty] ?? sh.duty,
      day: shiftDate(sh.day, -key.shiftDays),
      start: shiftDate(sh.start, -key.shiftDays),
      end: shiftDate(sh.end, -key.shiftDays),
      soldiers: sh.soldiers.map((p: any) => {
        const s = real(p.id);
        return s ? { id: s.id, name: s.name, rank: s.rank } : p;
      }),
    }));
  }

  if (Array.isArray(body.summary)) {
    const exclText = (id: string) => key.original.exclusions
      .filter(e => e.soldier_id === id)
      .map(e => `${e.reason ?? ""} ${md(e.start)}~${md(e.end)}${e.duty ? ` (${e.duty.split(";").join(",")})` : ""}`.trim())
      .join("; ");
    out.summary = body.summary.map((r: any) => {
      const s = real(r.id);
      if (!s) return r;
      const byDuty: Record<string, number> = {};
      for (const [k, v] of Object.entries(r.by_duty ?? {})) byDuty[key.dutyByCode[k] ?? k] = v as number;
      return { ...r, id: s.id, label: `${s.rank} ${s.name}`, role: s.role, by_duty: byDuty, exclusions: exclText(s.id) };
    });
    // keep the original soldier order
    const order = new Map(key.original.soldiers.map((s, i) => [s.id, i]));
    out.summary.sort((a: any, b: any) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0));
  }
  return out;
}
