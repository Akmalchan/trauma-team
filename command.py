"""Trauma Team: Command — EMS supervisor routes. Elastic computes every number; Mistral only writes and speaks."""
import json
import os

import requests
from fastapi import APIRouter
from pydantic import BaseModel

ES_URL = os.environ["ES_URL"]
ES_H = {"Authorization": f"ApiKey {os.environ['ES_API_KEY']}", "Content-Type": "application/json"}
MISTRAL_H = {"Authorization": f"Bearer {os.environ['MISTRAL_API_KEY']}", "Content-Type": "application/json"}
VOICES = {"es": "01a0f318-4afd-77a5-aa5e-f4d741c30187", "en": "01a0f6db-3095-7682-b70f-6a15ebfba70a"}
DATA = os.path.join(os.path.dirname(__file__), "data")
DISTRICT_NAMES = {
    "1": "Richmond", "2": "Marina / Pacific Heights", "3": "North Beach / Chinatown", "4": "Sunset",
    "5": "Tenderloin / Haight / Western Addition", "6": "SoMa / Mission Bay / Treasure Island",
    "7": "West of Twin Peaks / Lakeshore", "8": "Castro / Noe Valley", "9": "Mission / Bernal Heights",
    "10": "Bayview / Visitacion Valley", "11": "Excelsior / Ingleside / Outer Mission",
}
DISTRICTS = [str(i) for i in range(1, 12)]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

router = APIRouter(prefix="/api/command")


def esql(query, params=None):
    body = {"query": query}
    if params:
        body["params"] = [{k: v} for k, v in params.items()]
    r = requests.post(f"{ES_URL}/_query", headers=ES_H, json=body, timeout=90)
    if r.status_code != 200:
        raise RuntimeError(r.text[:500])
    d = r.json()
    cols = [c["name"] for c in d["columns"]]
    return [dict(zip(cols, row)) for row in d["values"]]


def name(d):
    return f"D{d} · {DISTRICT_NAMES.get(d, '')}"


# ---------- shared queries ----------
Q_DAYS = (
    "FROM ems_incidents | WHERE @timestamp >= NOW() - 2 years "
    "| EVAL day = DATE_TRUNC(1 day, @timestamp) | STATS days = COUNT_DISTINCT(day) BY weekday"
)
Q_DISTRICT_HOURS = (
    "FROM ems_incidents | WHERE life_threatening AND @timestamp >= NOW() - 2 years AND weekday == ?weekday "
    "AND hour >= ?hour_from AND hour <= ?hour_to AND supervisor_district IS NOT NULL "
    "| STATS calls = COUNT(*), worst_1_in_10_s = PERCENTILE(amb_total_s, 90), "
    "slow = SUM(CASE(amb_total_s > 600, 1, 0)), measured = COUNT(amb_total_s) BY supervisor_district, hour "
    "| LIMIT 10000"
)
Q_P95 = "FROM ems_busy | STATS p95 = PERCENTILE(busy_ambulances, 95), typical = MEDIAN(busy_ambulances), max_busy = MAX(busy_ambulances)"
Q_CRUNCH = (
    "FROM ems_busy | WHERE weekday == ?weekday AND hour >= ?hour_from AND hour <= ?hour_to "
    "| STATS slots = COUNT(*), crunch = SUM(CASE(busy_ambulances >= ?threshold, 1, 0)), "
    "typical_busy = MEDIAN(busy_ambulances), busy_p90 = PERCENTILE(busy_ambulances, 90) BY hour | SORT hour"
)
Q_WEEK_BUSY = (
    "FROM ems_busy | STATS slots = COUNT(*), crunch = SUM(CASE(busy_ambulances >= ?threshold, 1, 0)), "
    "typical_busy = MEDIAN(busy_ambulances) BY weekday, hour | LIMIT 1000"
)
Q_WEEK_CALLS = (
    "FROM ems_incidents | WHERE life_threatening AND @timestamp >= NOW() - 2 years "
    "| STATS calls = COUNT(*) BY weekday, hour | LIMIT 1000"
)

_cache = {}


def days_per_weekday():
    if "days" not in _cache:
        _cache["days"] = {r["weekday"]: r["days"] for r in esql(Q_DAYS)}
    return _cache["days"]


def busy_stats():
    if "p95" not in _cache:
        _cache["p95"] = esql(Q_P95)[0]
    return _cache["p95"]


def district_hours(weekday, hour_from, hour_to):
    rows = esql(Q_DISTRICT_HOURS, {"weekday": weekday, "hour_from": hour_from, "hour_to": hour_to})
    days = days_per_weekday().get(weekday, 104) or 104
    out = {}
    for r in rows:
        d = str(r["supervisor_district"]).split(".")[0]
        if d not in DISTRICT_NAMES:
            continue
        out[(d, r["hour"])] = {
            "district": d, "name": name(d), "hour": r["hour"],
            "expected_calls_per_hour": round(r["calls"] / days, 2),
            "worst_1_in_10_min": round((r["worst_1_in_10_s"] or 0) / 60, 1),
            "slow_share": round(r["slow"] / r["measured"], 3) if r["measured"] else 0.0,
            "calls_in_history": r["calls"],
        }
    return out


def allocate(rows, fleet):
    """Largest-remainder split of `fleet` ambulances, weight = expected calls * (1 + slow share)."""
    weights = {r["district"]: r["expected_calls_per_hour"] * (1 + r["slow_share"]) for r in rows}
    for d in DISTRICTS:
        weights.setdefault(d, 0.0)
    base = {d: 1 for d in DISTRICTS} if fleet >= 11 else {d: 0 for d in DISTRICTS}
    left = fleet - sum(base.values())
    total = sum(weights.values()) or 1
    raw = {d: left * w / total for d, w in weights.items()}
    alloc = {d: base[d] + int(raw[d]) for d in DISTRICTS}
    rest = fleet - sum(alloc.values())
    for d in sorted(DISTRICTS, key=lambda d: raw[d] - int(raw[d]), reverse=True)[:rest]:
        alloc[d] += 1
    return alloc


def moves_between(prev, cur, at_hour):
    give = [[d, prev[d] - cur[d]] for d in DISTRICTS if prev[d] > cur[d]]
    take = [[d, cur[d] - prev[d]] for d in DISTRICTS if cur[d] > prev[d]]
    out = []
    while give and take:
        n = min(give[0][1], take[0][1])
        out.append({"at_hour": at_hour, "from_district": give[0][0], "from_name": name(give[0][0]),
                    "to_district": take[0][0], "to_name": name(take[0][0]), "n": n})
        give[0][1] -= n
        take[0][1] -= n
        if give[0][1] == 0:
            give.pop(0)
        if take[0][1] == 0:
            take.pop(0)
    return out


def crunch(weekday, hour_from, hour_to):
    s = busy_stats()
    thr = int(s["p95"])
    rows = esql(Q_CRUNCH, {"weekday": weekday, "hour_from": hour_from, "hour_to": hour_to, "threshold": thr})
    for r in rows:
        r["crunch_risk_pct"] = round(100 * r["crunch"] / r["slots"], 1) if r["slots"] else 0.0
    return {"threshold_busy_ambulances": thr, "typical_busy_all_time": s["typical"], "max_busy_ever": s["max_busy"], "by_hour": rows}


# ---------- routes ----------
@router.get("/districts.geojson")
def districts_geojson():
    path = os.path.join(DATA, "districts.geojson")
    if not os.path.exists(path):
        r = requests.get("https://data.sf.gov/resource/cqbw-m5m3.geojson", timeout=60)
        r.raise_for_status()
        gj = r.json()
        for f in gj["features"]:
            d = str(f["properties"].get("sup_dist")).split(".")[0]
            f["properties"] = {"district": d, "name": name(d), "supervisor": f["properties"].get("sup_name")}
        with open(path, "w") as fh:
            json.dump(gj, fh)
    with open(path) as fh:
        return json.load(fh)


@router.get("/overview")
def overview(weekday: str = "Mon", hour: int = 18, fleet: int = 20):
    dh = district_hours(weekday, hour, hour)
    rows = sorted(dh.values(), key=lambda r: int(r["district"]))
    alloc = allocate(rows, fleet)
    for r in rows:
        r["recommended_ambulances"] = alloc[r["district"]]
    c = crunch(weekday, hour, hour)
    h = c["by_hour"][0] if c["by_hour"] else {}
    return {
        "weekday": weekday, "hour": hour, "fleet": fleet, "districts": rows,
        "citywide_expected_calls_per_hour": round(sum(r["expected_calls_per_hour"] for r in rows), 1),
        "crunch": {"threshold_busy_ambulances": c["threshold_busy_ambulances"], "typical_busy": h.get("typical_busy"),
                   "busy_p90": h.get("busy_p90"), "crunch_risk_pct": h.get("crunch_risk_pct"), "slots_in_history": h.get("slots")},
        "queries": [Q_DISTRICT_HOURS, Q_DAYS, Q_P95, Q_CRUNCH],
    }


@router.get("/week")
def week():
    thr = int(busy_stats()["p95"])
    busy = esql(Q_WEEK_BUSY, {"threshold": thr})
    calls = {(r["weekday"], r["hour"]): r["calls"] for r in esql(Q_WEEK_CALLS)}
    days = days_per_weekday()
    grid = []
    for r in busy:
        grid.append({"weekday": r["weekday"], "hour": r["hour"],
                     "crunch_risk_pct": round(100 * r["crunch"] / r["slots"], 1) if r["slots"] else 0.0,
                     "typical_busy": r["typical_busy"],
                     "expected_calls_per_hour": round(calls.get((r["weekday"], r["hour"]), 0) / (days.get(r["weekday"], 104) or 104), 2)})
    grid.sort(key=lambda g: (WEEKDAYS.index(g["weekday"]), g["hour"]))
    top = sorted(grid, key=lambda g: g["crunch_risk_pct"], reverse=True)[:5]
    return {"threshold_busy_ambulances": thr, "grid": grid, "riskiest": top, "queries": [Q_P95, Q_WEEK_BUSY, Q_WEEK_CALLS, Q_DAYS]}


def build_plan(weekday, hour_from, hour_to, fleet):
    dh = district_hours(weekday, hour_from, hour_to)
    hours, prev, moves = [], None, []
    for h in range(hour_from, hour_to + 1):
        rows = [dh[(d, h)] for d in DISTRICTS if (d, h) in dh]
        alloc = allocate(rows, fleet)
        hours.append({"hour": h, "allocation": [{"district": d, "name": name(d), "ambulances": alloc[d],
                                                 "expected_calls": next((r["expected_calls_per_hour"] for r in rows if r["district"] == d), 0)}
                                                for d in DISTRICTS]})
        if prev:
            moves += moves_between(prev, alloc, h)
        prev = alloc
    return {"weekday": weekday, "hour_from": hour_from, "hour_to": hour_to, "fleet": fleet, "hours": hours, "moves": moves,
            "crunch": crunch(weekday, hour_from, hour_to), "queries": [Q_DISTRICT_HOURS, Q_DAYS, Q_P95, Q_CRUNCH]}


@router.get("/plan")
def plan(weekday: str = "Mon", hour_from: int = 16, hour_to: int = 20, fleet: int = 20):
    return build_plan(weekday, hour_from, hour_to, fleet)


Q_BT_CALLS = (
    "FROM ems_incidents | WHERE life_threatening AND (year == 2024 OR year == 2025) AND supervisor_district IS NOT NULL "
    "| STATS calls = COUNT(*) BY year, weekday, hour, supervisor_district | LIMIT 10000"
)
Q_BT_P95 = "FROM ems_busy | WHERE year == 2024 | STATS p95 = PERCENTILE(busy_ambulances, 95)"
Q_BT_BUSY = (
    "FROM ems_busy | WHERE year == 2024 OR year == 2025 "
    "| STATS slots = COUNT(*), crunch = SUM(CASE(busy_ambulances >= ?threshold, 1, 0)) BY year, weekday, hour | LIMIT 1000"
)


@router.get("/backtest")
def backtest():
    if "bt" in _cache:
        return _cache["bt"]
    rows = esql(Q_BT_CALLS)
    c = {}
    for r in rows:
        d = str(r["supervisor_district"]).split(".")[0]
        c[(r["year"], r["weekday"], r["hour"], d)] = r["calls"]
    # citywide per weekday x hour (168 cells): 2024 count predicts 2025 count (both ~52 weeks)
    city_err = city_act = 0
    dist = {d: [0, 0] for d in DISTRICTS}
    for wd in WEEKDAYS:
        for h in range(24):
            p = sum(c.get((2024, wd, h, d), 0) for d in DISTRICTS)
            a = sum(c.get((2025, wd, h, d), 0) for d in DISTRICTS)
            city_err += abs(p - a)
            city_act += a
            for d in DISTRICTS:
                pd_, ad = c.get((2024, wd, h, d), 0), c.get((2025, wd, h, d), 0)
                dist[d][0] += abs(pd_ - ad)
                dist[d][1] += ad
    # district totals per weekday (coarser, what a supervisor plans with)
    thr = int(esql(Q_BT_P95)[0]["p95"])
    busy = esql(Q_BT_BUSY, {"threshold": thr})
    rate = {(r["year"], r["weekday"], r["hour"]): (r["crunch"], r["slots"]) for r in busy}
    flagged = [(wd, h) for wd in WEEKDAYS for h in range(24) if rate.get((2024, wd, h), (0, 1))[0] / max(1, rate.get((2024, wd, h), (0, 1))[1]) >= 0.15]
    f_cr = sum(rate.get((2025, wd, h), (0, 0))[0] for wd, h in flagged)
    f_sl = sum(rate.get((2025, wd, h), (0, 0))[1] for wd, h in flagged)
    o_cr = sum(v[0] for k, v in rate.items() if k[0] == 2025 and (k[1], k[2]) not in flagged)
    o_sl = sum(v[1] for k, v in rate.items() if k[0] == 2025 and (k[1], k[2]) not in flagged)
    result = {
        "method": "2024 counts per weekday x hour (x district) used as the forecast for 2025; error = sum|forecast-actual| / sum actual",
        "citywide_weekday_hour_accuracy_pct": round(100 * (1 - city_err / city_act), 1) if city_act else None,
        "district_accuracy_pct": [{"district": d, "name": name(d), "accuracy_pct": round(100 * (1 - e / a), 1) if a else None, "calls_2025": a}
                                  for d, (e, a) in dist.items()],
        "crunch_check": {
            "threshold_busy_ambulances_2024_p95": thr,
            "high_risk_hours_flagged_from_2024": len(flagged),
            "pct_2025_slots_in_crunch_when_flagged": round(100 * f_cr / f_sl, 1) if f_sl else None,
            "pct_2025_slots_in_crunch_when_not_flagged": round(100 * o_cr / o_sl, 1) if o_sl else None,
        },
        "queries": [Q_BT_CALLS, Q_BT_P95, Q_BT_BUSY],
    }
    _cache["bt"] = result
    return result


class BriefReq(BaseModel):
    weekday: str = "Mon"
    hour_from: int = 16
    hour_to: int = 20
    fleet: int = 20
    lang: str = "en"


@router.post("/briefing")
def briefing(req: BriefReq):
    p = build_plan(req.weekday, req.hour_from, req.hour_to, req.fleet)
    first = p["hours"][0]["allocation"]
    numbers = {
        "shift": f"{req.weekday} {req.hour_from}:00-{req.hour_to}:59", "fleet": req.fleet,
        "start_allocation": {a["name"]: a["ambulances"] for a in first if a["ambulances"]},
        "moves": [f"{m['at_hour']}:00 move {m['n']} from {m['from_name']} to {m['to_name']}" for m in p["moves"]][:6],
        "crunch_risk_pct_by_hour": {r["hour"]: r["crunch_risk_pct"] for r in p["crunch"]["by_hour"]},
        "crunch_means": f"{p['crunch']['threshold_busy_ambulances']}+ ambulances busy at once (busiest 5% of all moments since 2023)",
    }
    lang = "Spanish" if req.lang == "es" else "English"
    r = requests.post("https://api.mistral.ai/v1/chat/completions", headers=MISTRAL_H, timeout=90, json={
        "model": "mistral-large-4", "reasoning_effort": "low",
        "messages": [{"role": "system", "content": f"You are a San Francisco EMS shift supervisor's assistant. Write a spoken shift briefing in {lang}, max 5 short sentences. "
                      "Use ONLY the numbers provided. Mention where ambulances start, the key moves, and the hour with the highest crunch risk. "
                      "Say these are suggestions from the city's dispatch history."},
                     {"role": "user", "content": json.dumps(numbers)}]})
    content = r.json()["choices"][0]["message"]["content"]
    text = content if isinstance(content, str) else "".join(x.get("text", "") for x in content if x.get("type") == "text")
    t = requests.post("https://api.mistral.ai/v1/audio/speech", headers=MISTRAL_H, timeout=90, json={
        "model": "voxtral-mini-tts-3", "input": text, "voice_id": VOICES.get(req.lang, VOICES["en"]), "response_format": "mp3"})
    return {"text": text, "audio": t.json().get("audio_data"), "numbers": numbers,
            "models": ["mistral-large-4 (briefing)", "voxtral-mini-tts-3 (voice)"], "queries": p["queries"]}


SURPRISE_TOP = (
    'FROM ems_incidents | WHERE @timestamp >= "2023-01-01" AND life_threatening '
    '| EVAL day = DATE_FORMAT("yyyy-MM-dd EEE", @timestamp) | STATS calls = COUNT(*) BY day | SORT calls DESC | LIMIT 6'
)
SURPRISE_AVG = (
    'FROM ems_incidents | WHERE @timestamp >= "2023-01-01" AND life_threatening '
    '| EVAL day = DATE_TRUNC(1 day, @timestamp) | STATS c = COUNT(*) BY day | STATS avg_per_day = ROUND(AVG(c), 0)'
)
FAMOUS = {
    "2025-07-04": "July 4th", "2024-10-31": "Halloween", "2025-05-18": "Bay to Breakers",
    "2025-08-09": "Outside Lands Sat", "2025-06-29": "Pride Sunday", "2025-01-01": "New Year's Day",
}
SURPRISE_FAMOUS = (
    'FROM ems_incidents | WHERE life_threatening AND DATE_FORMAT("yyyy-MM-dd", @timestamp) IN ('
    + ", ".join(f'"{d}"' for d in FAMOUS) + ') '
    '| EVAL day = DATE_FORMAT("yyyy-MM-dd", @timestamp) | STATS calls = COUNT(*) BY day | SORT calls ASC'
)
# causes recalled from news coverage, not from the dataset; shown as "likely"
LIKELY = {"2024-02-05": "storm", "2023-01-05": "bomb-cyclone storm", "2024-12-14": "storm + tornado warning",
          "2023-03-21": "windstorm", "2024-02-04": "storm"}


@router.get("/surprises")
def surprises():
    avg = esql(SURPRISE_AVG)[0]["avg_per_day"]
    top = esql(SURPRISE_TOP)
    famous = esql(SURPRISE_FAMOUS)
    for r in top:
        r["vs_normal_pct"] = round(100 * (r["calls"] / avg - 1))
        r["likely_cause"] = LIKELY.get(r["day"][:10])
    for r in famous:
        r["event"] = FAMOUS.get(r["day"])
        r["vs_normal_pct"] = round(100 * (r["calls"] / avg - 1))
    return {"avg_per_day": avg, "busiest": top, "famous": famous,
            "queries": [SURPRISE_AVG, SURPRISE_TOP, SURPRISE_FAMOUS]}


@router.get("/stats")
def stats():
    out = {}
    for idx in ("ems_incidents", "ems_busy"):
        r = requests.get(f"{ES_URL}/{idx}/_count", headers=ES_H, timeout=30)
        out[idx] = r.json().get("count")
    q = "FROM ems_incidents | STATS since = MIN(@timestamp), until = MAX(@timestamp), with_ambulance = COUNT(amb_total_s), life_threatening = SUM(CASE(life_threatening, 1, 0))"
    out.update(esql(q)[0])
    out["queries"] = [q]
    return out


WEATHER_IMPACT = (
    'FROM ems_incidents | WHERE life_threatening AND @timestamp >= "2023-01-01" AND @timestamp < "2026-11-01" '
    '| EVAL day = DATE_FORMAT("yyyy-MM-dd", @timestamp - 8 hours) | STATS calls = COUNT(*) BY day '
    "| LOOKUP JOIN sf_weather ON day "
    "| STATS days = COUNT(*), avg_calls = ROUND(AVG(calls), 0), max_calls = MAX(calls) BY weather_class | SORT avg_calls DESC"
)


def weather_class(rain, gust, tmax):
    if (rain or 0) >= 20 or (gust or 0) >= 65:
        return "storm"
    if (rain or 0) >= 5:
        return "rain"
    if (tmax or 0) >= 29:
        return "heat"
    return "calm"


REPLAY_ACTUAL = (
    "FROM ems_incidents | WHERE life_threatening AND @timestamp >= ?start AND @timestamp < ?end "
    '| EVAL day = DATE_FORMAT("yyyy-MM-dd", @timestamp - 8 hours) | STATS actual_calls = COUNT(*) BY day '
    "| LOOKUP JOIN sf_weather ON day | SORT day"
)


@router.get("/weather")
def weather(fleet: int = 20, replay: str | None = None):
    impact = esql(WEATHER_IMPACT)
    by = {r["weather_class"]: r for r in impact}
    calm = by.get("calm", {}).get("avg_calls") or 1
    for r in impact:
        r["vs_calm_pct"] = round(100 * (r["avg_calls"] / calm - 1))
    if replay:
        from datetime import date, timedelta
        start = date.fromisoformat(replay)
        rows = esql(REPLAY_ACTUAL, {"start": f"{start}T08:00:00Z", "end": f"{start + timedelta(days=7)}T08:00:00Z"})
        days = []
        for r in rows:
            cls = r["weather_class"]
            mult = (by.get(cls, {}).get("avg_calls") or calm) / calm
            days.append({"day": r["day"], "rain_mm": r["rain_mm"], "gust_kmh": r["gust_kmh"], "tmax_c": r["tmax_c"],
                         "weather_class": cls, "expected_calls": round(calm * mult), "actual_calls": r["actual_calls"],
                         "vs_calm_pct": round(100 * (mult - 1)), "extra_ambulances": max(0, round(fleet * (mult - 1)))})
        return {"impact": impact, "forecast": days, "replay": replay, "queries": [WEATHER_IMPACT, REPLAY_ACTUAL]}
    f = requests.get(
        "https://api.open-meteo.com/v1/forecast?latitude=37.7749&longitude=-122.4194&timezone=America%2FLos_Angeles"
        "&daily=precipitation_sum,wind_gusts_10m_max,temperature_2m_max&forecast_days=7", timeout=30).json()["daily"]
    days = []
    for i, day in enumerate(f["time"]):
        rain, gust, tmax = f["precipitation_sum"][i], f["wind_gusts_10m_max"][i], f["temperature_2m_max"][i]
        cls = weather_class(rain, gust, tmax)
        mult = (by.get(cls, {}).get("avg_calls") or calm) / calm
        days.append({"day": day, "rain_mm": rain, "gust_kmh": gust, "tmax_c": tmax, "weather_class": cls,
                     "expected_calls": round(calm * mult), "vs_calm_pct": round(100 * (mult - 1)),
                     "extra_ambulances": max(0, round(fleet * (mult - 1)))})
    return {"impact": impact, "forecast": days, "source": "Open-Meteo archive + forecast", "queries": [WEATHER_IMPACT]}


ERS = [  # SF hospital emergency departments; coordinates from DataSF jhsu-2pka except where marked approx
    {"name": "Zuckerberg SF General", "note": "Level I trauma center", "lat": 37.75606, "lon": -122.40772},
    {"name": "UCSF Parnassus", "note": "Emergency dept", "lat": 37.76337, "lon": -122.45857},
    {"name": "UCSF Benioff Children's (Mission Bay)", "note": "Pediatric emergency (approx. location)", "lat": 37.7679, "lon": -122.3903},
    {"name": "CPMC Van Ness", "note": "Emergency dept (approx. location)", "lat": 37.7859, "lon": -122.4216},
    {"name": "CPMC Mission Bernal", "note": "Emergency dept", "lat": 37.74804, "lon": -122.42125},
    {"name": "CPMC Davies", "note": "Emergency dept", "lat": 37.76905, "lon": -122.43582},
    {"name": "Saint Francis Memorial", "note": "Emergency dept", "lat": 37.78957, "lon": -122.41707},
    {"name": "St. Mary's Medical Center", "note": "Emergency dept", "lat": 37.77380, "lon": -122.45441},
    {"name": "Kaiser SF Medical Center", "note": "Emergency dept", "lat": 37.78268, "lon": -122.44371},
    {"name": "SF VA Medical Center", "note": "Veterans emergency (approx. location)", "lat": 37.7822, "lon": -122.5050},
]


@router.get("/ers")
def ers():
    return {"ers": ERS}


def local_day_bounds(d):
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Los_Angeles")
    s = datetime.fromisoformat(d).replace(tzinfo=tz)
    e = s + timedelta(days=1)
    f = lambda x: x.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f(s), f(e)


H_DIST = ("FROM ems_incidents | WHERE @timestamp >= ?start AND @timestamp < ?end AND supervisor_district IS NOT NULL "
          "| STATS calls = COUNT(*), urgent = SUM(CASE(life_threatening, 1, 0)), "
          "worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1) BY supervisor_district | SORT supervisor_district")
H_HOUR = ("FROM ems_incidents | WHERE @timestamp >= ?start AND @timestamp < ?end "
          "| STATS calls = COUNT(*), urgent = SUM(CASE(life_threatening, 1, 0)) BY hour | SORT hour")
H_BUSY = ("FROM ems_busy | WHERE @timestamp >= ?start AND @timestamp < ?end "
          "| STATS busy = MAX(busy_ambulances) BY hour | SORT hour")
H_WX = "FROM sf_weather | WHERE day == ?day | KEEP day, rain_mm, gust_kmh, tmax_c, weather_class"


@router.get("/history")
def history(date: str = "2024-10-01"):
    s, e = local_day_bounds(date)
    p = {"start": s, "end": e}
    dist = esql(H_DIST, p)
    hours = esql(H_HOUR, p)
    busy = esql(H_BUSY, p)
    wx = esql(H_WX, {"day": date})
    total = sum(r["urgent"] or 0 for r in dist)
    return {"date": date, "urgent_total": total, "calls_total": sum(r["calls"] for r in dist),
            "districts": dist, "hours": hours, "busy": busy, "weather": wx[0] if wx else None,
            "crunch_threshold": 32, "queries": [H_DIST, H_HOUR, H_BUSY, H_WX]}


M_DAYS = ('FROM ems_incidents | WHERE life_threatening AND @timestamp >= ?start AND @timestamp < ?end '
          '| EVAL day = DATE_FORMAT("yyyy-MM-dd", @timestamp - 8 hours) | STATS urgent = COUNT(*) BY day '
          "| LOOKUP JOIN sf_weather ON day | SORT day")


@router.get("/month")
def month(month: str = "2024-10"):
    from datetime import date as _d
    y, m = map(int, month.split("-"))
    s = local_day_bounds(f"{y:04d}-{m:02d}-01")[0]
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    e = local_day_bounds(f"{ny:04d}-{nm:02d}-01")[0]
    rows = [r for r in esql(M_DAYS, {"start": s, "end": e}) if r["day"].startswith(month)]
    return {"month": month, "days": rows, "first_weekday": _d(y, m, 1).weekday(), "queries": [M_DAYS]}


class DecideReq(BaseModel):
    weekday: str = "Wed"
    hour_from: int = 11
    hour_to: int = 15
    fleet: int = 20


DECIDE_SYSTEM = """You are the decision engine of an SF EMS command center. You receive facts computed by Elasticsearch
(expected urgent calls, worst-1-in-10 ambulance wait, share of slow arrivals per district, run-out risk per hour,
and a proposed hour-by-hour allocation with moves). You do NOT compute new numbers: only reason over the given ones.
Decide like a shift supervisor. Return JSON only:
{"call_in_extra_crews": {"decision": true|false, "count": int, "from_hour": int, "to_hour": int, "because": str},
 "priority_districts": [{"district": "<id>", "rank": int, "because": str}],   (top 3)
 "moves": [{"at_hour": int, "from_district": "<id>", "to_district": "<id>", "decision": "approve"|"reject", "because": str}],
 "watch": [str],   (max 3 short risks to monitor)
 "summary": str}   (2 sentences, plain words)
Every "because" must cite a number from the facts."""


@router.post("/decide")
def decide(req: DecideReq):
    import time
    t0 = time.time()
    pl = build_plan(req.weekday, req.hour_from, req.hour_to, req.fleet)
    ov = overview(req.weekday, (req.hour_from + req.hour_to) // 2, req.fleet)
    facts = {
        "window": f"{req.weekday} {req.hour_from}:00-{req.hour_to}:59", "fleet": req.fleet,
        "crunch_line_busy_ambulances": ov["crunch"]["threshold_busy_ambulances"],
        "run_out_risk_by_hour": [{"hour": h["hour"], "risk_pct": h["crunch_risk_pct"], "typical_busy": h["typical_busy"]} for h in pl["crunch"]["by_hour"]],
        "districts": [{"district": d["district"], "name": d["name"], "expected_calls_per_hour": d["expected_calls_per_hour"],
                       "worst_1_in_10_min": d["worst_1_in_10_min"], "slow_share": d["slow_share"]} for d in ov["districts"]],
        "proposed_moves": [{k: m[k] for k in ("at_hour", "from_district", "to_district", "n")} for m in pl["moves"]],
    }
    r = requests.post("https://api.mistral.ai/v1/chat/completions", headers=MISTRAL_H, timeout=120, json={
        "model": "mistral-large-4", "reasoning_effort": "medium", "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": DECIDE_SYSTEM}, {"role": "user", "content": json.dumps(facts)}]})
    content = r.json()["choices"][0]["message"]["content"]
    parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
    text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
    thinking = " ".join(t.get("text", "") for p in parts if p.get("type") == "thinking" for t in (p.get("thinking") or []))
    d = json.loads(text[text.index("{"): text.rindex("}") + 1])
    # verification: every district id and move must exist in Elastic's facts
    ids = {x["district"] for x in facts["districts"]}
    proposed = {(m["at_hour"], m["from_district"], m["to_district"]) for m in facts["proposed_moves"]}
    checks = []
    for p in d.get("priority_districts", []):
        checks.append({"item": f"priority D{p.get('district')}", "ok": str(p.get("district")) in ids})
    for m in d.get("moves", []):
        checks.append({"item": f"move {m.get('at_hour')}:00 D{m.get('from_district')}→D{m.get('to_district')}",
                       "ok": (m.get("at_hour"), str(m.get("from_district")), str(m.get("to_district"))) in proposed})
    return {"decision": d, "facts": facts, "verification": checks, "verified": all(c["ok"] for c in checks),
            "reasoning": thinking[:1500], "model": "mistral-large-4 (reasoning: medium)", "seconds": round(time.time() - t0, 1),
            "queries": pl["queries"]}
