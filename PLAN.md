# 8 Minutes — plan for the Elastic x Mistral hack night (Nov 3, 2026)

No code exists yet on purpose: all implementation happens at the event (5:30–7:30).
`data/` holds raw public DataSF downloads only (allowed: "you may bring your own dataset").

## The pitch (one line)
"If your grandma collapses tonight, how long until an ambulance reaches her door? In SF it depends on where she lives — up to 50% longer."

## Real numbers (DataSF nuek-vuh3, Nov 2025 – Nov 2026, life-threatening calls, final priority 3)
Counted per incident (dataset has one row per unit), time = call received -> unit on scene.
- 61,044 life-threatening incidents in 12 months
- First unit on scene: median 6.4 min, 90th percentile 10.1 min
- Ambulance (MEDIC or PRIVATE unit) on scene: median 8.4 min, 90th percentile 14.8 min
- Only 66.3% of ambulances arrived within 10 minutes
- Slowest (ambulance p90): Visitacion Valley 18.5, Lakeshore 18.3, Sunset/Parkside 17.3, Outer Richmond 16.6, Oceanview/Merced/Ingleside 16.4, Excelsior 16.2, Bayview 16.2
- Fastest: Mission 12.3, Hayes Valley 12.4, Tenderloin 12.6
- Worst hour: 5am (p90 16.5), then 5pm (16.1)

Caution: a second pass (2025, Medical Incident, original priority 3, city-style cleaning) got smaller gaps:
received -> ambulance on scene median 8.6, p90 14.6, 65% within 10 min; slowest p90 Lakeshore 14.8,
Visitacion Valley 14.6, Sunset 14.0; fastest Hayes Valley 8.9, Mission 9.1. Scope changes the numbers a lot,
so recompute at the event with ONE stated definition and label every number with its interval and filter.

## Official yardstick and context (research_notes/Eight minutes EMS/prior_art.md in auratab)
- SF target: ambulance Code 3 on scene within 10 min of DISPATCH, 90% of the time (engine 4.5 min).
  Last met: July 2023 (90.5%). 2025: 83.6–89.0%. 2026 so far 86.3–88.5%. Winter worst.
- "8 minutes" is the national NFPA 1710 ALS standard, not SF's. Say so.
- Hospital handoff ("wall time") averaged 43 min in Feb 2026, 34–36 min Apr–May (benchmark 30).
- City dashboards only show citywide monthly %. No current neighborhood x hour view exists = our gap.
- Closest prior project: Manav-Dalvi/sf-ems-travel-time (Oct 2026, LightGBM, only ~7% better than medians).
  So no ML: percentiles by area x hour, computed by Elastic, are the honest tool.

## Data rules (do these at ingest)
- Reduce to one doc per call (dataset = one row per unit per call; 7.49M rows = 3.48M calls).
- Use final_priority = 3 (original_priority "E" mostly ends as 3; filtering original = 3 drops them). State it.
- Show three intervals: city's (dispatch -> on scene), caller's (received -> on scene), first help (any unit).
- Drop: on_scene before dispatch, travel <= 10 s, > 60 min, null on_scene (say "covers units that arrived").
- Timestamps are local time with no offset; clocks fell back Nov 1 -> parse as America/Los_Angeles.
- Addresses are intersections / call boxes on purpose -> UI says "near the intersection", never "your door".
- Require a minimum count per cell (>= 100) and show n next to every p90.
- Use data.sf.gov (data.sfgov.org links stop Nov 20, 2026). Trends from 2015+ only.

## Framing
- System, not crews: staffing, hospital wait times, where ambulances end up. Show the stage breakdown.
- SF gap is mostly geography: the dense core near hospitals (Tenderloin, Mission) is fastest. Say it.
- No "slow ambulances kill people in X" claims; evidence is strongest only for cardiac arrest.
- Who it helps: caregivers in slow areas (realistic wait + learn CPR / find the nearest AED / PulsePoint),
  supervisors for budget hearings, journalists.

## Architecture (copied from Elastic-prize winners: Quota, Interlude, Hereafter, PHAROS)
Rule from the winners: Elastic does the math, the LLM only does language. Every answer cites records.

1. Ingest (Python, at the event): CSVs -> two indexes
   - `ems_units`: raw rows (time series; received/dispatch/on_scene timestamps, unit_type, priority, neighborhood, geo_point)
   - `ems_incidents`: one doc per incident (recv, first_on_scene_s, ambulance_on_scene_s, hour, weekday, neighborhood, supervisor_district, call_type, priority, geo_point, address text)
2. Address search (classic search, Philipp Krenn's favorite): resident types "Leland and Bayshore" or "my mom's on Ocean Ave" -> match against block-level address text + geo -> center point.
3. ES|QL tools in Agent Builder (read-only, parameterized, like Quota's 7 tools):
   - `response_near(lat, lon, radius_m, hour_from, hour_to)` -> median and p90 for first unit and ambulance, n
   - `slowest_neighborhoods(hour_from, hour_to)` -> ranked list
   - `trend(neighborhood)` -> monthly p90 since 2019 + CHANGE_POINT (when it got slower)
   - `compare(neighborhood_a, neighborhood_b)`
4. Agent: Mistral Large 4 (`mistral-large-4`) as the model if Agent Builder accepts it (test in minute one); fallback = Elastic built-in model, and Mistral writes the final plain-language answer (any language).
5. Workflow: weekly scheduled "slow zone watch": run CHANGE_POINT per neighborhood -> Mistral summary -> alert draft for the supervisor of that district. Trigger manually in the demo.
6. UI: one page — address box -> big number ("9 min 40 s at 2am") -> SF map colored by p90 -> hour chart -> "got slower since <month>" line -> "show the records" button.

## The measured moment for judges
"Citywide answer says 8.4 minutes. For Visitacion Valley at 5am, Elastic says the 90th percentile is X minutes, computed live over N calls." Show the ES|QL query and the agent's tool trace on screen.

## Timeline at the event
- 5:00–5:30 arrive, kickoff; ask Elastic mentor: does Agent Builder take a Mistral chat_completion endpoint? CHANGE_POINT on trial?
- 5:30–6:00 ingest 2019–2026 (start with last 12 months if wifi/ingest is slow)
- 6:00–6:30 the 4 ES|QL queries, tested in Kibana Discover/ES|QL editor
- 6:30–7:00 Agent Builder tools + agent; Mistral answer layer
- 7:00–7:20 one-page UI + map; record a backup video
- 7:20–7:30 rehearse the 90-second demo

## Cut order if behind
Workflow -> trend/CHANGE_POINT -> map (keep a table) . Never cut: response_near tool + agent answer with cited numbers.

## Say on stage (honesty)
- "Measured from when the call reaches fire dispatch to when the first unit arrives, from the city's own data."
- "Not a knock on paramedics — it shows where the city is short on ambulances."
- "Built from zero tonight; the data is public DataSF."
