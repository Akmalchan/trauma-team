# Trauma Team: Command — API (http://localhost:8088)

Every number comes from Elasticsearch ES|QL. Every response has `queries` (the ES|QL used) for the demo.
Indexes: `ems_incidents` (1.29M incidents 2019–2026, one doc per call), `ems_busy` (134,577 fifteen-minute
slots since 2023-01-01: how many ambulances were busy, from each MEDIC/PRIVATE unit's dispatch -> available).
"Crunch" = 32+ ambulances busy at once = busiest 5% of all moments since 2023 (p95 of `ems_busy`).

## GET /api/command/districts.geojson
SF supervisor district polygons (DataSF cqbw-m5m3, cached in data/districts.geojson).
Feature properties: `{"district": "10", "name": "D10 · Bayview / Visitacion Valley", "supervisor": "Shamann Walton"}`

## GET /api/command/overview?weekday=Mon&hour=18&fleet=20
```json
{"weekday":"Mon","hour":18,"fleet":20,
 "citywide_expected_calls_per_hour":7.3,
 "crunch":{"threshold_busy_ambulances":32,"typical_busy":24.0,"busy_p90":30.0,"crunch_risk_pct":5.5,"slots_in_history":804},
 "districts":[{"district":"1","name":"D1 · Richmond","hour":18,"expected_calls_per_hour":0.36,
   "worst_1_in_10_min":17.0,"slow_share":0.459,"calls_in_history":37,"recommended_ambulances":1}, "..."],
 "queries":["FROM ems_incidents | ..."]}
```
`slow_share` = share of life-threatening calls where the first ambulance took > 10 min from call received.

## GET /api/command/week
7x24 grid for a heatmap.
```json
{"threshold_busy_ambulances":32,
 "grid":[{"weekday":"Mon","hour":0,"crunch_risk_pct":0.0,"typical_busy":17.0,"expected_calls_per_hour":5.1}, "..."],
 "riskiest":[{"weekday":"Wed","hour":13,"crunch_risk_pct":30.9,"typical_busy":29.0,"expected_calls_per_hour":8.01}, "..."],
 "queries":["..."]}
```

## GET /api/command/plan?weekday=Mon&hour_from=16&hour_to=20&fleet=20
Per hour: split `fleet` ambulances over 11 districts (largest remainder, weight = expected calls x (1 + slow_share),
at least 1 per district when fleet >= 11). `moves` = changes between consecutive hours.
```json
{"hours":[{"hour":16,"allocation":[{"district":"1","name":"D1 · Richmond","ambulances":2,"expected_calls":0.4}, "..."]}],
 "moves":[{"at_hour":17,"from_district":"6","from_name":"D6 · SoMa / ...","to_district":"8","to_name":"D8 · Castro / Noe Valley","n":1}],
 "crunch":{"threshold_busy_ambulances":32,"by_hour":[{"hour":16,"crunch_risk_pct":17.0,"typical_busy":27.0,"busy_p90":31.0,"slots":"..."}]},
 "queries":["..."]}
```

## GET /api/command/backtest
2024 counts per weekday x hour (x district) used as the forecast for 2025.
```json
{"citywide_weekday_hour_accuracy_pct":94.8,
 "district_accuracy_pct":[{"district":"5","name":"D5 · Tenderloin / ...","accuracy_pct":89.1,"calls_2025":19109}, "..."],
 "crunch_check":{"threshold_busy_ambulances_2024_p95":31,"high_risk_hours_flagged_from_2024":32,
   "pct_2025_slots_in_crunch_when_flagged":24.0,"pct_2025_slots_in_crunch_when_not_flagged":1.9},
 "queries":["..."]}
```

## POST /api/command/briefing
Body: `{"weekday":"Thu","hour_from":12,"hour_to":16,"fleet":20,"lang":"en"|"es"}`
Mistral Large 4 writes a <=5-sentence briefing from the plan numbers only; Voxtral TTS speaks it (~10 s total).
```json
{"text":"These are suggestions from the city's dispatch history for Thursday 12:00 to 16:59. ...",
 "audio":"<base64 mp3>","numbers":{"start_allocation":{"D6 · SoMa / ...":3},"moves":["13:00 move 1 from ..."],"crunch_risk_pct_by_hour":{"13":30.0}},
 "models":["mistral-large-4 (briefing)","voxtral-mini-tts-3 (voice)"],"queries":["..."]}
```
Play in the browser: `new Audio("data:audio/mpeg;base64," + r.audio).play()`

## Existing routes (unchanged)
- `POST /api/wait {"address":"leland bayshore","hour":5}` — wait near an address + stage breakdown
- `GET /api/hoods` — neighborhoods ranked by worst-1-in-10 wait
- `POST /api/ask {"question":"...","conversation_id":null}` — Agent Builder agent (Mistral Small brain), returns answer + tool calls.
  Agent tools: find_address, response_near, slowest_neighborhoods, trend (CHANGE_POINT), park_here, crunch_risk, district_demand.
- `POST /api/coach {"lang":"es","minutes":11}` — CPR coach, Mistral Large 4 translation + Voxtral voice
