"""Trauma Team web app: Elastic computes the numbers, Mistral explains and speaks them."""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

ES_URL = os.environ["ES_URL"]
KB_URL = ES_URL.replace(".es.", ".kb.")
ES_H = {"Authorization": f"ApiKey {os.environ['ES_API_KEY']}", "Content-Type": "application/json"}
KB_H = {**ES_H, "kbn-xsrf": "true"}
MISTRAL_H = {"Authorization": f"Bearer {os.environ['MISTRAL_API_KEY']}", "Content-Type": "application/json"}
AGENT_MODEL = os.environ.get("AGENT_MODEL", "mistral-small-chat")
VOICES = {"es": "01a0f318-4afd-77a5-aa5e-f4d741c30187", "en": "01a0f6db-3095-7682-b70f-6a15ebfba70a"}

app = FastAPI()
from command import router  # noqa: E402
app.include_router(router)
HERE = os.path.dirname(__file__)


def esql(query, params=None):
    body = {"query": query}
    if params:
        body["params"] = [{k: v} for k, v in params.items()]
    r = requests.post(f"{ES_URL}/_query", headers=ES_H, json=body, timeout=60)
    r.raise_for_status()
    d = r.json()
    cols = [c["name"] for c in d["columns"]]
    return [dict(zip(cols, row)) for row in d["values"]], query, params


FIND = (
    'FROM ems_incidents | WHERE MATCH(address, ?text, {"operator": "AND"}) AND location IS NOT NULL '
    "| STATS calls = COUNT(*), lat = MEDIAN(ST_Y(location)), lon = MEDIAN(ST_X(location)), neighborhood = MAX(neighborhood) BY address.raw "
    "| SORT calls DESC | LIMIT 1"
)
NEAR = (
    "FROM ems_incidents | WHERE life_threatening AND amb_total_s IS NOT NULL AND @timestamp >= NOW() - 2 years "
    "AND hour >= ?hour_from AND hour <= ?hour_to "
    'AND ST_DISTANCE(location, TO_GEOPOINT(CONCAT("POINT(", TO_STRING(?lon), " ", TO_STRING(?lat), ")"))) < ?radius_m '
    "| STATS calls = COUNT(*), median_min = ROUND(MEDIAN(amb_total_s) / 60.0, 1), "
    "worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1), "
    "pct_within_10_of_dispatch = ROUND(100.0 * SUM(CASE(amb_within_10_of_dispatch, 1, 0)) / COUNT(amb_within_10_of_dispatch), 1), "
    "call_min = ROUND(MEDIAN(amb_call_s) / 60.0, 1), turnout_min = ROUND(MEDIAN(amb_turnout_s) / 60.0, 1), "
    "driving_min = ROUND(MEDIAN(amb_travel_s) / 60.0, 1)"
)
CITY = (
    "FROM ems_incidents | WHERE life_threatening AND amb_total_s IS NOT NULL AND @timestamp >= NOW() - 2 years "
    "AND hour >= ?hour_from AND hour <= ?hour_to "
    "| STATS calls = COUNT(*), median_min = ROUND(MEDIAN(amb_total_s) / 60.0, 1), worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1)"
)
HOODS = (
    "FROM ems_incidents | WHERE life_threatening AND amb_total_s IS NOT NULL AND @timestamp >= NOW() - 2 years AND neighborhood IS NOT NULL "
    "| STATS calls = COUNT(*), median_min = ROUND(MEDIAN(amb_total_s) / 60.0, 1), worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1) BY neighborhood "
    "| WHERE calls >= 200 | SORT worst_1_in_10_min DESC"
)


class WaitReq(BaseModel):
    address: str
    hour: int | None = None


@app.post("/api/wait")
def wait(req: WaitReq):
    hits, q1, p1 = esql(FIND, {"text": req.address.lower()})
    if not hits:
        return {"error": f"Couldn't find '{req.address}' in the city's call records. Try a cross street, e.g. 'leland bayshore'."}
    place = hits[0]
    hour = req.hour if req.hour is not None else datetime.now(ZoneInfo("America/Los_Angeles")).hour
    steps = [{"name": "find_address", "query": q1, "params": p1, "rows": hits}]
    # widen the hour window and radius until the sample is big enough
    for span, radius in [(1, 800), (2, 1000), (3, 1200), (12, 1200)]:
        params = {"lat": place["lat"], "lon": place["lon"], "radius_m": radius,
                  "hour_from": max(0, hour - span), "hour_to": min(23, hour + span)}
        rows, q2, p2 = esql(NEAR, params)
        if rows and rows[0]["calls"] >= 50:
            break
    city, q3, p3 = esql(CITY, {"hour_from": params["hour_from"], "hour_to": params["hour_to"]})
    steps += [{"name": "response_near", "query": q2, "params": p2, "rows": rows},
              {"name": "citywide_same_hours", "query": q3, "params": p3, "rows": city}]
    return {"place": place, "hour": hour, "window": params, "near": rows[0], "city": city[0], "steps": steps}


@app.get("/api/hoods")
def hoods():
    rows, q, _ = esql(HOODS)
    return {"rows": rows, "query": q}


class AskReq(BaseModel):
    question: str
    conversation_id: str | None = None


@app.post("/api/ask")
def ask(req: AskReq):
    body = {"agent_id": "eight-minutes", "inference_id": AGENT_MODEL, "input": req.question}
    if req.conversation_id:
        body["conversation_id"] = req.conversation_id
    r = requests.post(f"{KB_URL}/api/agent_builder/converse", headers=KB_H, json=body, timeout=180)
    d = r.json()
    steps = [
        {"tool": s.get("tool_id"), "params": s.get("params"), "results": s.get("results")}
        for s in d.get("steps", []) if s.get("type") == "tool_call"
    ]
    return {"answer": (d.get("response") or {}).get("message", d.get("message", "")),
            "steps": steps, "conversation_id": d.get("conversation_id"), "model": AGENT_MODEL}


CPR_EN = (
    "Stay on the line with 911. Help is on the way. "
    "If the person is not breathing normally, start hands-only CPR. "
    "Put the heel of your hand in the center of the chest, your other hand on top. "
    "Push hard and fast, about two inches deep, two times per second. "
    "Count with me: one, two, three, four, five, six, seven, eight, nine, ten. "
    "Keep going. Do not stop until the paramedics take over. "
    "If someone can, send them to find the nearest defibrillator."
)


class CoachReq(BaseModel):
    lang: str = "es"
    minutes: float | None = None


@app.post("/api/coach")
def coach(req: CoachReq):
    text = CPR_EN
    if req.minutes:
        text = f"The ambulance usually takes about {round(req.minutes)} minutes here. These minutes matter. " + text
    if req.lang != "en":
        r = requests.post("https://api.mistral.ai/v1/chat/completions", headers=MISTRAL_H, timeout=60, json={
            "model": "mistral-large-4", "reasoning_effort": "low",
            "messages": [{"role": "system", "content": "Translate for a bystander during a medical emergency. Natural, calm, spoken style. Output only the translation."},
                         {"role": "user", "content": f"Translate to {req.lang}:\n{text}"}]})
        content = r.json()["choices"][0]["message"]["content"]
        # Large 4 returns a list of parts (thinking + text); keep only the text
        text = content if isinstance(content, str) else "".join(p.get("text", "") for p in content if p.get("type") == "text")
    r = requests.post("https://api.mistral.ai/v1/audio/speech", headers=MISTRAL_H, timeout=90, json={
        "model": "voxtral-mini-tts-3", "input": text, "voice_id": VOICES.get(req.lang, VOICES["en"]), "response_format": "mp3"})
    audio = r.json()["audio_data"]
    return {"text": text, "audio": audio, "models": ["mistral-large-4 (translate)", "voxtral-mini-tts-3 (voice)"]}


CELLS = (
    "FROM ems_incidents | WHERE life_threatening AND amb_total_s IS NOT NULL AND @timestamp >= NOW() - 2 years "
    "AND hour >= ?hour_from AND hour <= ?hour_to AND location IS NOT NULL "
    "| EVAL cell = ST_GEOHEX(location, 7), slow = CASE(amb_total_s > 600, 1, 0) "
    "| STATS calls = COUNT(*), slow_calls = SUM(slow), lat = MEDIAN(ST_Y(location)), lon = MEDIAN(ST_X(location)), "
    "neighborhood = MAX(neighborhood), worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1) BY cell "
    "| WHERE calls >= 20 | SORT slow_calls DESC | LIMIT 300"
)


def km(a, b):
    from math import asin, cos, radians, sin, sqrt
    dlat, dlon = radians(b["lat"] - a["lat"]), radians(b["lon"] - a["lon"])
    h = sin(dlat / 2) ** 2 + cos(radians(a["lat"])) * cos(radians(b["lat"])) * sin(dlon / 2) ** 2
    return 6371 * 2 * asin(sqrt(h))


@app.get("/api/plan")
def plan(hour_from: int = 16, hour_to: int = 19, k: int = 3, radius_km: float = 2.0):
    cells, q1, p1 = esql(CELLS, {"hour_from": hour_from, "hour_to": hour_to})
    # greedy: take the cell with the most slow calls not yet within radius of a chosen spot
    spots, remaining = [], [dict(c) for c in cells]
    for _ in range(k):
        for c in remaining:
            c["gain"] = 0 if any(km(c, s) < radius_km for s in spots) else sum(
                o["slow_calls"] for o in remaining if km(c, o) < radius_km and not any(km(o, s) < radius_km for s in spots))
        best = max(remaining, key=lambda c: c["gain"], default=None)
        if not best or best["gain"] == 0:
            break
        spots.append(best)
    total_slow = sum(c["slow_calls"] for c in cells)
    covered = sum(c["slow_calls"] for c in cells if any(km(c, s) < radius_km for s in spots))
    facts = {
        "hours": f"{hour_from}:00-{hour_to}:59", "slow_calls_total": total_slow, "slow_calls_near_spots": covered,
        "spots": [{"neighborhood": s["neighborhood"], "lat": round(s["lat"], 5), "lon": round(s["lon"], 5),
                   "slow_calls_within_2km": s["gain"], "worst_1_in_10_min": s["worst_1_in_10_min"]} for s in spots],
    }
    r = requests.post("https://api.mistral.ai/v1/chat/completions", headers=MISTRAL_H, timeout=90, json={
        "model": "mistral-large-4", "reasoning_effort": "low",
        "messages": [{"role": "system", "content": "You write a 4-sentence shift briefing for a San Francisco EMS supervisor. "
                      "Use ONLY the numbers given. Name the neighborhoods. Say these are suggestions from 2 years of the city's dispatch records, not orders. Plain words."},
                     {"role": "user", "content": str(facts)}]})
    content = r.json()["choices"][0]["message"]["content"]
    briefing = content if isinstance(content, str) else "".join(p.get("text", "") for p in content if p.get("type") == "text")
    return {"cells": cells, "spots": spots, "facts": facts, "briefing": briefing, "query": q1, "params": p1}


@app.get("/")
def index():
    return FileResponse(os.path.join(HERE, "index.html"))


@app.get("/command")
def command_page():
    return FileResponse(os.path.join(HERE, "command.html"))


@app.get("/trauma")
def trauma_page():
    return FileResponse(os.path.join(HERE, "trauma.html"))
