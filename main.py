import csv
import datetime as dt
import io
import random
import sqlite3
import zoneinfo
from contextlib import asynccontextmanager, contextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Response
from pydantic import BaseModel, Field

DB = "hydrowatt.db"

SEASON = "2026-kharif"
ZONE = {
    "name": "Doddaballapura pilot zone (cluster of villages: TODO choose and name them)",
    "taluk": "Doddaballapura",
    "district": "Bengaluru Rural (also listed as Bengaluru North)",
    "state": "Karnataka",
    "discom": "BESCOM",
    #the zone
    "centre_lat":13.2957,
    #villages' coordinates
    "centre_lng": 77.5364,
    "annual_rain_mm": 792.5,
#data for the moddeled years
    "season_rain_mm":485.0,
    "et0_season_mm": 580.0,
#modelled season
    "recharge_fraction": 0.10,
#the taluk
    "specific_yield": 0.02,
#report for the taluk
    "cost_of_supply_rs_kwh": 6.0,
#order
    "reported_stage_pct": None,
#for the taluk
    "area_ha": None,
}
DEMO_STAGE = 1.5

CROPS = {"ragi": 0.8, "vegetables": 0.85, "flowers": 0.9, "maize": 0.9, "mulberry": 1.0}
HEAD_RANGE_M = (45, 75)
EFFECTIVE_RAIN = 0.8
KWH_COEF = 0.00273
FARMER_SHARE = 0.5
PLATFORM_FEE = 0.10
GRID_EF = 0.675
SAFE_FRACTION = 0.9
NDVI_MIN = 0.45
MAX_GAP = 0.25
REQUIRE_WITHOUT_BUDGET = False

PLACEHOLDERS = [
    "ZONE: name and pilot villages", "ZONE: discom,", "ZONE: centre coordinates",
    "ZONE: annual_rain_mm", "ZONE: et0_season_mm", "ZONE: recharge_fraction and specific_yield",
    "ZONE: cost_of_supply_rs_kwh",
    "CROPS : crop list and Kc values","HEAD_RANGE_M: pump head",
    "GRID_EF: grid emission factor", "SAFE_FRACTION: safe-limit rule",
    "Farm records, baselines, satellite and electricity estimates: generated",
    ]

SCHEMA = """
CREATE TABLE IF NOT EXISTS villages(
id INTEGER PRIMARY KEY, name TEXT, aquifer_area_ha REAL,
rainfall_mm REAL, recharge_fraction REAL, specific_yield REAL,
  taluk TEXT, district TEXT, state TEXT, discom TEXT,
  season_rain_mm REAL, et0_season_mm REAL, cost_of_supply_rs_kwh REAL,
  reported_stage_of_extraction REAL, centre_lat REAL, centre_lng REAL,
  zone_note TEXT);
CREATE TABLE IF NOT EXISTS feeders(
  id INTEGER PRIMARY KEY, village_id INTEGER, supply_hours_default REAL);
CREATE TABLE IF NOT EXISTS farms(
  id INTEGER PRIMARY KEY, village_id INTEGER, feeder_id INTEGER, area_ha REAL,
  lat REAL, lng REAL, crop TEXT, irrigation_efficiency REAL, pump_head_m REAL,
  pump_efficiency REAL, source TEXT DEFAULT 'generated');
CREATE TABLE IF NOT EXISTS farm_season(
  farm_id INTEGER, season TEXT, et_mm REAL, rain_mm REAL, ndvi_mean REAL,
  water_m3 REAL, water_low REAL, water_high REAL, kwh REAL,
  sat_m3 REAL, elec_m3 REAL, flagged INTEGER, source TEXT DEFAULT 'generated',
  PRIMARY KEY(farm_id, season));
CREATE TABLE IF NOT EXISTS baselines(
  farm_id INTEGER PRIMARY KEY, baseline_m3 REAL, source TEXT DEFAULT 'generated');
CREATE TABLE IF NOT EXISTS well_levels(
  village_id INTEGER, date TEXT, level_m REAL, source TEXT DEFAULT 'generated');
CREATE TABLE IF NOT EXISTS feeder_schedule(feeder_id INTEGER, date TEXT, supply_hours REAL);
CREATE TABLE IF NOT EXISTS contests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, farm_id INTEGER, season TEXT,
  reason TEXT, status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS payouts_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, farm_id INTEGER, season TEXT,
  saved_m3 REAL, saved_kwh REAL, amount_rs REAL, status TEXT, reason TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(farm_id, season, status));
"""

@contextmanager
def db():
    con = sqlite3.connect(DB)          # reads the module-level DB each call (tests can change it)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def r2(x):
    return round(float(x), 2)

#MATHS
def kwh_per_m3(head_m, pump_eff):
    return KWH_COEF * head_m / pump_eff


def kwh_from_water(m3, head_m, pump_eff):
    return m3 * kwh_per_m3(head_m, pump_eff)


def water_from_kwh(kwh, head_m, pump_eff):
    return kwh / kwh_per_m3(head_m, pump_eff)


def water_estimate(area_ha, crop, irr_eff, rain_mm, et0_mm):
    """Virtual meter: ET = Kc*ET0; net irrigation = ET - effective rain; pumped = net/eff."""
    et = CROPS[crop] * et0_mm
    net_mm = max(et - EFFECTIVE_RAIN * rain_mm, 0.0)
    return et, net_mm * area_ha * 10 / irr_eff       # 1 mm over 1 ha = 10 m3


#SEED
def seed():
    """Create tables and, on first run, fill them with the zone row and generated farms."""
    with db() as con:
        con.executescript(SCHEMA)
        if con.execute("SELECT COUNT(*) FROM farms").fetchone()[0]:
            return
        z = ZONE
        rnd = random.Random(42)
        farm_rows, season_rows, base_rows = [], [], []
        for i in range(1, 51):
            area = round(rnd.uniform(1, 5), 2)
            crop = rnd.choice(list(CROPS))
            irr_eff = rnd.uniform(0.5, 0.7)
            head = rnd.uniform(*HEAD_RANGE_M)
            peff = rnd.uniform(0.25, 0.4)
            farm_rows.append((i, 1, rnd.randint(1, 3), area,
                              z["centre_lat"] + rnd.uniform(-.05, .05),
                              z["centre_lng"] + rnd.uniform(-.05, .05),
                              crop, irr_eff, head, peff, "generated"))
            rain = z["season_rain_mm"]
            et, modelled = water_estimate(area, crop, irr_eff, rain, z["et0_season_mm"])
            baseline = modelled * rnd.uniform(0.95, 1.3)  # fake 3-year average
            used = modelled * rnd.uniform(0.7, 1.05)  # "true" use this season (hidden)
            ndvi = rnd.uniform(0.55, 0.8)
            # two independent, noisy estimates of the same use (the virtual-meter cross-check)
            sat = used * (1 + rnd.gauss(0, 0.05))
            kwh = kwh_from_water(used, head, peff) * (1 + rnd.gauss(0, 0.05))
            elec = water_from_kwh(kwh, head, peff)
            # demo cases so every status appears
            if i == 7:
                ndvi = 0.38  # stressed crop -> payout held
            if i == 12:
                sat *= 1.45  # estimates disagree -> manual review
            fused = (sat + elec) / 2
            gap = abs(sat - elec) / fused
            unc = max(abs(sat - elec) / 2, 0.06 * fused)  # band widens when estimates disagree
            season_rows.append((i, SEASON, et, rain, ndvi, fused, fused - unc, fused + unc, kwh,
                                sat, elec, int(gap > MAX_GAP), "generated"))
            base_rows.append((i, baseline, "generated"))

        # The generated farms stand in for ALL pumping in the zone. Unless a real zone area is
        # set, pick the area so modelled extraction is DEMO_STAGE times the safe limit. With the
        # placeholder settings this gives a water table falling about 1.1 m a year.
        extraction = sum(r[5] for r in season_rows)
        rain_m = z["annual_rain_mm"] / 1000
        area_ha = z["area_ha"] or extraction / (
                DEMO_STAGE * SAFE_FRACTION * rain_m * 10000 * z["recharge_fraction"])
        note = ("Generated farms stand in for all pumping in the zone. "
                + ("Zone area is a real value." if z["area_ha"] else
                   "Zone area is calibrated for the demo, not measured."))
        con.execute(
            "INSERT INTO villages(id,name,aquifer_area_ha,rainfall_mm,recharge_fraction,"
            "specific_yield,taluk,district,state,discom,season_rain_mm,et0_season_mm,"
            "cost_of_supply_rs_kwh,reported_stage_of_extraction,centre_lat,centre_lng,zone_note) "
            "VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (z["name"], area_ha, z["annual_rain_mm"], z["recharge_fraction"], z["specific_yield"],
             z["taluk"], z["district"], z["state"], z["discom"], z["season_rain_mm"],
             z["et0_season_mm"], z["cost_of_supply_rs_kwh"], z["reported_stage_pct"],
             z["centre_lat"], z["centre_lng"], note))
        for f in range(1, 4):
            con.execute("INSERT INTO feeders VALUES(?,?,?)", (f, 1, 8))
        con.executemany("INSERT INTO farms VALUES(?,?,?,?,?,?,?,?,?,?,?)", farm_rows)
        con.executemany("INSERT INTO farm_season VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", season_rows)
        con.executemany("INSERT INTO baselines VALUES(?,?,?)", base_rows)
        # fake falling water table (depth to water, metres). Replace with real readings:
        #   python main.py load-wells wells.csv
        for y, lvl in zip(range(2019, 2027), [18, 19.2, 20.1, 21.5, 22.4, 23.8, 24.5, 25.9]):
            con.execute("INSERT INTO well_levels VALUES(1,?,?,'generated')", (f"{y}-06-01", lvl))
        # a farmer complaint that is still open -> that payout is held
        con.execute("INSERT INTO contests(farm_id,season,reason) VALUES(20,?,?)",
                    (SEASON, "Demo: plot boundary looks wrong"))

    def load_wells_csv(path, village_id=1):
        """Replace the generated well levels with real readings.

        CSV columns: date (YYYY-MM-DD), level_m (depth to water in metres, bigger = deeper).
        Several wells on the same date are averaged into one zone value.
        """
        with open(path, newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        if not rows or not {"date", "level_m"} <= set(rows[0]):
            raise ValueError("CSV needs the columns: date,level_m")
        by_date = {}
        for row in rows:
            try:
                day = dt.date.fromisoformat(row["date"].strip()).isoformat()
                level = float(row["level_m"])
            except ValueError:
                raise ValueError(f"bad row: {row}")
            if level < 0:
                raise ValueError(f"depth cannot be negative: {row}")
            by_date.setdefault(day, []).append(level)
        clean = [(village_id, d, sum(v) / len(v)) for d, v in sorted(by_date.items())]
        with db() as con:
            con.execute("DELETE FROM well_levels WHERE village_id=?", (village_id,))
            con.executemany("INSERT INTO well_levels VALUES(?,?,?,'real')", clean)
        return len(clean)

@asynccontextmanager
async def lifespan(app : FastAPI):
    seed()
    yield

app = FastAPI(title="Hydrowatt API", lifespan=lifespan)


#helpers
def village_budget_pool(con, village_id=1):
    v = con.execute("SELECT * FROM villages WHERE id=?", (village_id,)).fetchone()
    if not v:
        raise HTTPException(404, "village not found")
    recharge = v["rainfall_mm"] / 1000 * v["aquifer_area_ha"] * 10000 * v["recharge_fraction"]
    return v, recharge, recharge * SAFE_FRACTION


def farm_budget(con, farm_id, season):
    """Split the safe limit by area share (swap in crop need / smallholder rule later)."""
    farm = con.execute("SELECT * FROM farms WHERE id=?", (farm_id,)).fetchone()
    if not farm:
        raise HTTPException(404, "farm not found")
    fs = con.execute("SELECT * FROM farm_season WHERE farm_id=? AND season=?",
                     (farm_id, season)).fetchone()
    if not fs:
        raise HTTPException(404, "no data for this farm and season")
    _, _, safe = village_budget_pool(con, farm["village_id"])
    total_area = con.execute("SELECT SUM(area_ha) FROM farms WHERE village_id=?",
                             (farm["village_id"],)).fetchone()[0]
    return farm, fs, safe * farm["area_ha"] / total_area


def compute_payout(con, farm_id, season, share):
    farm, fs, allocated = farm_budget(con, farm_id, season)
    row = con.execute("SELECT baseline_m3 FROM baselines WHERE farm_id=?", (farm_id,)).fetchone()
    if not row:
        raise HTTPException(404, "no baseline for this farm")
    base = row["baseline_m3"]
    open_contest = con.execute(
        "SELECT 1 FROM contests WHERE farm_id=? AND season=? AND status='open'",
        (farm_id, season)).fetchone() is not None
    over_budget = fs["water_high"] > allocated

    if open_contest:
        status, reason = "held", "open_contest"
    elif fs["ndvi_mean"] < NDVI_MIN:
        status, reason = "held", "crop_stress"
    elif fs["flagged"]:
        status, reason = "review", "estimate_gap"
    elif REQUIRE_WITHIN_BUDGET and over_budget:
        status, reason = "held", "over_budget"
    else:
        status, reason = "ok", ""

    saved_m3 = max(base - fs["water_high"], 0.0)          # cautious end of the range
    saved_kwh = kwh_from_water(saved_m3, farm["pump_head_m"], farm["pump_efficiency"])
    price = con.execute("SELECT cost_of_supply_rs_kwh FROM villages WHERE id=?",
                        (farm["village_id"],)).fetchone()[0]
    value = saved_kwh * price
    would_pay = value * share
    return {
        "farm_id": farm_id, "season": season, "status": status, "reason": reason,
        "baseline_m3": r2(base), "verified_use_m3": r2(fs["water_high"]),
        "saved_m3": r2(saved_m3), "saved_kwh": r2(saved_kwh),
        "co2_avoided_kg": r2(saved_kwh * GRID_EF), "avoided_cost_rs": r2(value),
        "farmer_share": share, "would_pay_rs": r2(would_pay),
        "farmer_payout_rs": r2(would_pay if status == "ok" else 0.0),
        "platform_fee_rs": r2(value * PLATFORM_FEE),
        "discom_net_rs": r2(value * (1 - share - PLATFORM_FEE)),
        "over_budget": over_budget, "allocated_m3": r2(allocated),
        "ndvi_mean": r2(fs["ndvi_mean"]),
    }

#farms
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/farms")
def list_farms():
    with db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM farms")]


@app.get("/farms/{farm_id}")
def get_farm(farm_id: int):
    with db() as con:
        r = con.execute("SELECT * FROM farms WHERE id=?", (farm_id,)).fetchone()
        if not r:
            raise HTTPException(404, "farm not found")
        return dict(r)


@app.get("/farms/{farm_id}/water")
def farm_water(farm_id: int, season: str = SEASON):
    with db() as con:
        _, fs, _ = farm_budget(con, farm_id, season)
        gap = abs(fs["sat_m3"] - fs["elec_m3"]) / fs["water_m3"]
        return {"farm_id": farm_id, "season": season, "water_m3": r2(fs["water_m3"]),
                "low": r2(fs["water_low"]), "high": r2(fs["water_high"]),
                "sat_m3": r2(fs["sat_m3"]), "elec_m3": r2(fs["elec_m3"]),
                "estimate_gap": round(gap, 3), "kwh": r2(fs["kwh"]),
                "ndvi_mean": r2(fs["ndvi_mean"]), "flagged": bool(fs["flagged"])}


@app.get("/farms/{farm_id}/budget")
def get_budget(farm_id: int, season: str = SEASON):
    with db() as con:
        _, fs, allocated = farm_budget(con, farm_id, season)
        used = fs["water_m3"]
        return {"farm_id": farm_id, "season": season, "allocated_m3": r2(allocated),
                "used_m3": r2(used), "remaining_m3": r2(allocated - used),
                "status": "over" if used > allocated else "ok"}


@app.get("/farms/{farm_id}/payout")
def get_payout(farm_id: int, season: str = SEASON,
               share: float = Query(FARMER_SHARE, ge=0.0, le=0.9)):
    with db() as con:
        return compute_payout(con, farm_id, season, share)


@app.post("/payouts/run")
def run_payouts(season: str = SEASON, share: float = Query(FARMER_SHARE, ge=0.0, le=0.9)):
    """Write payouts (simulated UPI/DBT) and 'held'/'review' rows into the ledger.

    Safe to re-run: UNIQUE(farm_id, season, status) stops duplicates, and a farm that
    was already paid is skipped. A held farm that is later cleared gets a new paid row.
    """
    created = {"paid": 0, "held": 0, "review": 0}
    with db() as con:
        for r in con.execute("SELECT id FROM farms").fetchall():
            p = compute_payout(con, r["id"], season, share)
            if p["saved_m3"] <= 0:
                continue                                  # nothing to pay or hold
            already_paid = con.execute(
                "SELECT 1 FROM payouts_ledger WHERE farm_id=? AND season=? "
                "AND status='simulated_paid'", (r["id"], season)).fetchone()
            if already_paid:
                continue
            if p["status"] == "ok":
                status, amount = "simulated_paid", p["farmer_payout_rs"]
            else:
                status, amount = p["status"], 0.0
            cur = con.execute(
                "INSERT OR IGNORE INTO payouts_ledger"
                "(farm_id,season,saved_m3,saved_kwh,amount_rs,status,reason) VALUES(?,?,?,?,?,?,?)",
                (r["id"], season, p["saved_m3"], p["saved_kwh"], amount, status, p["reason"]))
            if cur.rowcount:
                created["paid" if status == "simulated_paid" else p["status"]] += 1
        return {"season": season, "created": created}


#contests
class Contest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


@app.post("/farms/{farm_id}/contest")
def contest(farm_id: int, body: Contest, season: str = SEASON):
    with db() as con:
        if not con.execute("SELECT 1 FROM farms WHERE id=?", (farm_id,)).fetchone():
            raise HTTPException(404, "farm not found")
        cur = con.execute("INSERT INTO contests(farm_id,season,reason) VALUES(?,?,?)",
                          (farm_id, season, body.reason))
        return {"status": "received", "contest_id": cur.lastrowid, "farm_id": farm_id}


@app.get("/contests")
def list_contests(status: Optional[str] = None):
    with db() as con:
        if status:
            rows = con.execute("SELECT * FROM contests WHERE status=? ORDER BY id", (status,))
        else:
            rows = con.execute("SELECT * FROM contests ORDER BY id")
        return [dict(r) for r in rows]


@app.post("/contests/{contest_id}/resolve")
def resolve_contest(contest_id: int):
    with db() as con:
        cur = con.execute("UPDATE contests SET status='resolved' WHERE id=?", (contest_id,))
        if not cur.rowcount:
            raise HTTPException(404, "contest not found")
        return {"contest_id": contest_id, "status": "resolved"}


# ---------------------------------------------------------------- village / aquifer
@app.get("/villages/{village_id}/aquifer")
def aquifer(village_id: int, season: str = SEASON):
    with db() as con:
        v, recharge, safe = village_budget_pool(con, village_id)
        extraction = con.execute(
            "SELECT SUM(fs.water_m3) FROM farm_season fs JOIN farms f ON f.id=fs.farm_id "
            "WHERE f.village_id=? AND fs.season=?", (village_id, season)).fetchone()[0] or 0
        wells = [dict(r) for r in con.execute(
            "SELECT date, level_m FROM well_levels WHERE village_id=? ORDER BY date",
            (village_id,))]
        per_metre = v["aquifer_area_ha"] * 10000 * v["specific_yield"]   # m3 per metre of level
        depth_change = (extraction - recharge) / per_metre              # + = deeper (worse)
        return {"village_id": village_id, "season": season,
                "recharge_m3": r2(recharge), "safe_limit_m3": r2(safe),
                "extraction_m3": r2(extraction), "over_safe_limit_m3": r2(extraction - safe),
                "implied_depth_change_m_per_year": r2(depth_change), "well_levels": wells}


class Plan(BaseModel):
    extraction_m3: float = Field(..., ge=0)


@app.post("/villages/{village_id}/forecast")
def forecast(village_id: int, plan: Plan, years: int = Query(5, ge=1, le=30)):
    """Toy forecast: constant recharge every year (no drought years)."""
    with db() as con:
        v, recharge, _ = village_budget_pool(con, village_id)
        last = con.execute("SELECT level_m FROM well_levels WHERE village_id=? "
                           "ORDER BY date DESC LIMIT 1", (village_id,)).fetchone()
        if not last:
            raise HTTPException(404, "no well readings for this village")
        per_metre = v["aquifer_area_ha"] * 10000 * v["specific_yield"]
        depth, out = last["level_m"], []                  # depth to water (bigger = worse)
        for y in range(1, years + 1):
            depth = max(0.0, depth + (plan.extraction_m3 - recharge) / per_metre)
            out.append({"year": y, "depth_to_water_m": r2(depth)})
        return out


# ---------------------------------------------------------------- meta + validation
@app.get("/meta")
def meta():
    """What zone this is and what is still generated or a placeholder."""
    with db() as con:
        zone = dict(con.execute("SELECT * FROM villages WHERE id=1").fetchone())
        sources = {}
        for table in ("farms", "farm_season", "baselines", "well_levels"):   # fixed names
            sources[table] = {r["source"]: r["n"] for r in con.execute(
                f"SELECT source, COUNT(*) AS n FROM {table} GROUP BY source")}
    return {"zone": zone, "data_sources": sources, "placeholders": PLACEHOLDERS}


@app.get("/villages/{village_id}/validation")
def validation(village_id: int, season: str = SEASON):
    """Compare the model's stage of extraction with the official figure for the taluk."""
    with db() as con:
        v, _, safe = village_budget_pool(con, village_id)
        extraction = con.execute(
            "SELECT SUM(fs.water_m3) FROM farm_season fs JOIN farms f ON f.id=fs.farm_id "
            "WHERE f.village_id=? AND fs.season=?", (village_id, season)).fetchone()[0] or 0
    implied = extraction / safe * 100          # extraction / annual extractable resource
    reported = v["reported_stage_of_extraction"]
    out = {"village_id": village_id, "season": season,
           "implied_stage_of_extraction_pct": r2(implied),
           "reported_stage_of_extraction_pct": reported}
    if reported is None:
        out["note"] = ("No official value set. Fill ZONE['reported_stage_pct'] from the Dynamic "
                       "Ground Water Resources report for the taluk, then reseed.")
    else:
        out["difference_points"] = r2(implied - reported)
    return out


# ---------------------------------------------------------------- feeders
@app.get("/feeders")
def feeders():
    with db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM feeders")]


@app.get("/feeders/{feeder_id}/schedule")
def schedule(feeder_id: int):
    """Placeholder: default hours. Replace with the PuLP optimiser later."""
    with db() as con:
        f = con.execute("SELECT * FROM feeders WHERE id=?", (feeder_id,)).fetchone()
        if not f:
            raise HTTPException(404, "feeder not found")
        return {"feeder_id": feeder_id, "supply_hours": f["supply_hours_default"],
                "preferred_window": "10:00-18:00 (solar hours)"}


# ---------------------------------------------------------------- impact + ledger
@app.get("/impact/summary")
def impact(season: str = SEASON, share: float = Query(FARMER_SHARE, ge=0.0, le=0.9)):
    """Impact counts only farms whose savings are verified (status 'ok')."""
    tot = {"water_saved_m3": 0.0, "kwh_saved": 0.0, "co2_avoided_kg": 0.0,
           "farmer_payouts_rs": 0.0, "discom_net_rs": 0.0}
    counts = {"ok": 0, "held": 0, "review": 0}
    over_budget = 0
    with db() as con:
        for r in con.execute("SELECT id FROM farms").fetchall():
            p = compute_payout(con, r["id"], season, share)
            counts[p["status"]] += 1
            over_budget += p["over_budget"]
            if p["status"] == "ok":
                tot["water_saved_m3"] += p["saved_m3"]
                tot["kwh_saved"] += p["saved_kwh"]
                tot["co2_avoided_kg"] += p["co2_avoided_kg"]
                tot["farmer_payouts_rs"] += p["farmer_payout_rs"]
                tot["discom_net_rs"] += p["discom_net_rs"]
    return {**{k: r2(v) for k, v in tot.items()}, "farms_by_status": counts,
            "farms_over_budget": over_budget}


@app.get("/ledger")
def ledger(season: Optional[str] = None, limit: int = Query(100, ge=1, le=1000),
           offset: int = Query(0, ge=0)):
    with db() as con:
        if season:
            rows = con.execute("SELECT * FROM payouts_ledger WHERE season=? "
                               "ORDER BY id DESC LIMIT ? OFFSET ?", (season, limit, offset))
        else:
            rows = con.execute("SELECT * FROM payouts_ledger ORDER BY id DESC LIMIT ? OFFSET ?",
                               (limit, offset))
        return [dict(r) for r in rows]


@app.get("/ledger/export")
def ledger_export():
    """The whole ledger as a CSV file, for auditors."""
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM payouts_ledger ORDER BY id")]
    buf = io.StringIO()
    fields = ["id", "farm_id", "season", "saved_m3", "saved_kwh", "amount_rs",
              "status", "reason", "created_at"]
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=ledger.csv"})


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "load-wells":
        seed()
        print(f"Loaded {load_wells_csv(sys.argv[2])} well readings (averaged per date).")
    else:
        print("usage: python main.py load-wells wells.csv")
