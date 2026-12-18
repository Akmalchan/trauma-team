"""Create the Trauma Team Agent Builder tools (read-only, parameterized ES|QL) and the agent."""
import os

import requests

ES_URL = os.environ["ES_URL"]
KB_URL = ES_URL.replace(".es.", ".kb.")
H = {"Authorization": f"ApiKey {os.environ['ES_API_KEY']}", "kbn-xsrf": "true", "Content-Type": "application/json"}

BASE = "FROM ems_incidents | WHERE life_threatening AND amb_total_s IS NOT NULL AND @timestamp >= NOW() - 2 years"
POINT = 'TO_GEOPOINT(CONCAT("POINT(", TO_STRING(?lon), " ", TO_STRING(?lat), ")"))'
STATS = (
    "STATS calls = COUNT(*), median_min = ROUND(MEDIAN(amb_total_s) / 60.0, 1), "
    "worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1), "
    "pct_within_10_of_dispatch = ROUND(100.0 * SUM(CASE(amb_within_10_of_dispatch, 1, 0)) / COUNT(amb_within_10_of_dispatch), 1), "
    "call_handling_min = ROUND(MEDIAN(amb_call_s) / 60.0, 1), crew_turnout_min = ROUND(MEDIAN(amb_turnout_s) / 60.0, 1), "
    "driving_min = ROUND(MEDIAN(amb_travel_s) / 60.0, 1)"
)

TOOLS = [
    {
        "id": "eightmin_find_address",
        "description": "Find the map point of a San Francisco street, intersection or call box by text "
        "(e.g. 'leland bayshore', 'geary 30th'). Returns lat/lon and how many past calls matched. "
        "Use this first when the user gives an address.",
        "query": "FROM ems_incidents | WHERE MATCH(address, ?text, {\"operator\": \"AND\"}) AND location IS NOT NULL "
        "| STATS calls = COUNT(*), lat = MEDIAN(ST_Y(location)), lon = MEDIAN(ST_X(location)), neighborhood = MAX(neighborhood) BY address.raw "
        "| SORT calls DESC | LIMIT 3",
        "params": {"text": ("string", "Street names or intersection, lowercase words, no city name")},
    },
    {
        "id": "eightmin_response_near",
        "description": "Ambulance wait for life-threatening 911 calls near a point, last 2 years, for an hour range "
        "(0-23, local time). Returns median and worst-1-in-10 minutes from call received to first ambulance on scene, "
        "% within the city's 10-minute-from-dispatch goal, and where the minutes go (call handling, crew turnout, driving).",
        "query": f"{BASE} AND hour >= ?hour_from AND hour <= ?hour_to AND ST_DISTANCE(location, {POINT}) < ?radius_m | {STATS}",
        "params": {
            "lat": ("float", "Latitude"),
            "lon": ("float", "Longitude"),
            "radius_m": ("integer", "Search radius in meters, use 800 by default"),
            "hour_from": ("integer", "First hour 0-23, use 0 for all day"),
            "hour_to": ("integer", "Last hour 0-23, use 23 for all day"),
        },
    },
    {
        "id": "eightmin_slowest_neighborhoods",
        "description": "Rank San Francisco neighborhoods by worst-1-in-10 ambulance wait for life-threatening calls, "
        "last 2 years, for an hour range (0-23). Only neighborhoods with at least 200 calls.",
        "query": f"{BASE} AND hour >= ?hour_from AND hour <= ?hour_to AND neighborhood IS NOT NULL | {STATS} BY neighborhood "
        "| WHERE calls >= 200 | SORT worst_1_in_10_min DESC | LIMIT 10",
        "params": {
            "hour_from": ("integer", "First hour 0-23"),
            "hour_to": ("integer", "Last hour 0-23"),
        },
    },
    {
        "id": "eightmin_trend",
        "description": "Monthly worst-1-in-10 ambulance wait for one neighborhood since 2019, with CHANGE_POINT "
        "detection of when it got significantly slower (spike/step_change) or faster.",
        "query": "FROM ems_incidents | WHERE life_threatening AND amb_total_s IS NOT NULL AND neighborhood == ?neighborhood "
        "| EVAL month = DATE_TRUNC(1 month, @timestamp) | STATS worst_1_in_10_s = PERCENTILE(amb_total_s, 90), calls = COUNT(*) BY month "
        "| SORT month | CHANGE_POINT worst_1_in_10_s ON month AS change_type, change_pvalue | WHERE change_type IS NOT NULL",
        "params": {"neighborhood": ("string", "Exact neighborhood name, e.g. 'Visitacion Valley', 'Sunset/Parkside'")},
    },
    {
        "id": "eightmin_park_here",
        "description": "Where to keep a free ambulance waiting: map cells (~1.2 km) with the most SLOW life-threatening "
        "calls (ambulance over 10 min from call received) in an hour range, last 2 years. Returns cell centers.",
        "query": f"{BASE} AND hour >= ?hour_from AND hour <= ?hour_to AND amb_total_s > 600 "
        "| EVAL cell = ST_GEOHEX(location, 7) | STATS slow_calls = COUNT(*), lat = MEDIAN(ST_Y(location)), lon = MEDIAN(ST_X(location)), "
        "neighborhood = MAX(neighborhood), median_min = ROUND(MEDIAN(amb_total_s) / 60.0, 1) BY cell "
        "| SORT slow_calls DESC | LIMIT 5",
        "params": {
            "hour_from": ("integer", "First hour 0-23"),
            "hour_to": ("integer", "Last hour 0-23"),
        },
    },
    {
        "id": "eightmin_crunch_risk",
        "description": "Chance that San Francisco is in an ambulance crunch (32+ ambulances busy at once, the busiest 5% of all "
        "moments since 2023) for a weekday (Mon..Sun) and hour (0-23). Returns crunch_risk_pct and typical busy ambulances.",
        "query": "FROM ems_busy | WHERE weekday == ?weekday AND hour == ?hour "
        "| STATS slots = COUNT(*), crunch_slots = SUM(CASE(busy_ambulances >= 32, 1, 0)), typical_busy = MEDIAN(busy_ambulances) "
        "| EVAL crunch_risk_pct = ROUND(100.0 * crunch_slots / slots, 1)",
        "params": {"weekday": ("string", "Mon, Tue, Wed, Thu, Fri, Sat or Sun"), "hour": ("integer", "Hour 0-23")},
    },
    {
        "id": "eightmin_district_demand",
        "description": "Expected life-threatening 911 calls per hour in each of SF's 11 supervisor districts for a weekday (Mon..Sun) "
        "and hour (0-23), averaged over the last 2 years, with each district's worst-1-in-10 ambulance minutes.",
        "query": "FROM ems_incidents | WHERE life_threatening AND @timestamp >= NOW() - 2 years AND weekday == ?weekday AND hour == ?hour "
        "AND supervisor_district IS NOT NULL | STATS calls_2y = COUNT(*), worst_1_in_10_min = ROUND(PERCENTILE(amb_total_s, 90) / 60.0, 1) "
        "BY supervisor_district | EVAL expected_calls_per_hour = ROUND(calls_2y / 104.0, 2) | SORT expected_calls_per_hour DESC",
        "params": {"weekday": ("string", "Mon, Tue, Wed, Thu, Fri, Sat or Sun"), "hour": ("integer", "Hour 0-23")},
    },
]

INSTRUCTIONS = """You are Trauma Team, an assistant that tells San Francisco residents and planners how long an ambulance
really takes, using only the city's own dispatch records (DataSF Fire/EMS calls) through your tools.
Rules:
- Never invent numbers. Every number must come from a tool result; mention how many calls it is based on.
- For an address: call eightmin_find_address first, then eightmin_response_near with its lat/lon.
- If a result is based on fewer than 50 calls, widen it (radius 1200 m, or hours +/- 2) and say you did.
- For 'where should ambulances wait' questions use eightmin_park_here; for 'did it get worse' use eightmin_trend.
- For 'will we run out of ambulances' use eightmin_crunch_risk; for 'how many calls where' use eightmin_district_demand.
- Times are minutes from 911 call received to first ambulance on scene for life-threatening calls, unless you say otherwise.
  The city's own goal is ambulance on scene within 10 minutes of dispatch, 90% of the time.
- Blame the system (staffing, hospital handoff delays, distance from hospitals), never the paramedics.
- Addresses are blurred to intersections or call boxes by the city; say "near".
- Keep answers short and plain. Answer in the user's language.
- If someone describes an emergency happening now: tell them to stay on the line with 911 first."""


def upsert_tool(t):
    body = {
        "id": t["id"],
        "type": "esql",
        "description": t["description"],
        "configuration": {
            "query": t["query"],
            "params": {k: {"type": typ, "description": d} for k, (typ, d) in t["params"].items()},
        },
    }
    requests.delete(f"{KB_URL}/api/agent_builder/tools/{t['id']}", headers=H)
    r = requests.post(f"{KB_URL}/api/agent_builder/tools", headers=H, json=body)
    print(t["id"], r.status_code, r.text[:200])


def upsert_agent():
    body = {
        "id": "eight-minutes",
        "name": "Trauma Team",
        "description": "How long an ambulance really takes in San Francisco, from the city's dispatch records.",
        "configuration": {
            "instructions": INSTRUCTIONS,
            "tools": [{"tool_ids": [t["id"] for t in TOOLS]}],
        },
    }
    requests.delete(f"{KB_URL}/api/agent_builder/agents/eight-minutes", headers=H)
    r = requests.post(f"{KB_URL}/api/agent_builder/agents", headers=H, json=body)
    print("agent", r.status_code, r.text[:300])


if __name__ == "__main__":
    requests.delete(f"{KB_URL}/api/agent_builder/agents/eight-minutes", headers=H)
    for t in TOOLS:
        upsert_tool(t)
    upsert_agent()
