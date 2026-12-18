# Trauma Team

**Predicts when and where San Francisco will need ambulances, and tells the EMS supervisor where to put them before the calls come in.**

🏆 **Top 5 of ~470 registered** at the Elastic × Mistral "Make SF Better" hack night (Nov 3, 2026, Elastic SF office). Built in ~2 hours.

## What it does
- **Command board** — SF supervisor districts colored by worst-1-in-10 ambulance wait, emergency rooms, ambulances to keep per district, hour-by-hour move orders.
- **Forecast** — day / week / month views of expected urgent calls and run-out risk; weather effect (heat days +20% calls); "days the city prepares for vs days that broke the system".
- **Mistral decision engine** — Mistral Large 4 reasons over Elastic's numbers (extra crews, priority districts, approve/reject moves); the district IDs and moves in every decision are checked against Elastic's facts, and mismatches are flagged.
- **History** — replay any real day hour by hour.
- **Agent** — Elastic Agent Builder agent (Mistral brain) with 7 read-only ES|QL tools; also exposed over MCP.
- **Field** — wait time near an address + hands-only CPR voice coach (Mistral Large 4 translation + Voxtral TTS).
- **CLI** — `./tt risk Wed 13`, `./tt decide Wed 11 15`, `./tt day 2024-10-01`, `./tt mcp`.

## Key results (DataSF, 2019–2026)
- 1,293,952 emergencies (2.64M dispatch rows), 134,577 fifteen-minute fleet-load slots, 2,863 days of weather.
- Demand forecast built on 2024, tested on 2025: 94.8% accurate citywide (77–89% per district).
- Hours flagged as high run-out risk ran out 24.0% of the time in 2025 vs 1.9% otherwise (~13×).
- Riskiest hour: Wednesday 13:00 (30.9%). July 4th 2025: −25% urgent calls vs a normal day; Feb 5 2024 storm: +81%.

## Stack
- **Elastic** (Serverless 9.7): ES|QL `PERCENTILE`, `MEDIAN`, `ST_DISTANCE`, `ST_GEOHEX`, `CHANGE_POINT`, `LOOKUP JOIN`, `MATCH`; Agent Builder (7 tools, MCP endpoint); Mistral inference endpoints.
- **Mistral**: `mistral-small` (agent brain via Elastic inference), `mistral-large-4` (decision engine, translation), `voxtral-mini-tts-3` (voice).
- Python (FastAPI, DuckDB), Leaflet. Data: DataSF Fire/EMS dispatch (`nuek-vuh3`), supervisor districts, hospital list; Open-Meteo weather.

## Run
```bash
pip install -r requirements.txt
set -a; source .env; set +a   # ES_URL, ES_API_KEY, MISTRAL_API_KEY
# put DataSF Fire/EMS dispatch (nuek-vuh3) CSV exports in data/ as calls_<year>.csv
# needs an Elastic inference endpoint named mistral-small-chat (the agent's model)
python ingest.py && python ingest_units.py && python ingest_weather.py && python agent_setup.py
uvicorn server:app --port 8088   # open http://localhost:8088/trauma
pytest -q                        # offline unit tests, no keys needed
```

## Honest limits
- Run-out = 32+ ambulances busy at once (busiest 5% since 2023); actual shift size isn't public.
- Loaded from DataSF CSV exports (DataSF updates daily); not a live CAD feed.
- Day bucketing uses a fixed UTC−8 offset, so it is off by one hour during daylight saving time.
- Extreme storms are under-predicted (Dec 14 2024: 297 predicted vs 469 actual).
- Response time ≠ survival; this measures the system, never the crews.
