"""Load SF Fire/EMS dispatch CSVs (DataSF nuek-vuh3) into Elasticsearch, one doc per incident.

The dataset has one row per unit per call. We reduce to one doc per incident and keep the
first ambulance (MEDIC or PRIVATE) to arrive, split into stages:
  call   = received -> that unit dispatched   (911 / dispatch handling)
  turnout= dispatched -> en route              (crew getting rolling)
  travel = en route -> on scene                (driving)
Timestamps are local Pacific time without offset; we attach America/Los_Angeles.
"""
import glob
import os
import sys
from zoneinfo import ZoneInfo

import duckdb
from elasticsearch import Elasticsearch, helpers

INDEX = "ems_incidents"
DATA = os.path.join(os.path.dirname(__file__), "data")

es = Elasticsearch(os.environ["ES_URL"], api_key=os.environ["ES_API_KEY"], request_timeout=120)

MAPPING = {
    "properties": {
        "@timestamp": {"type": "date"},
        "incident_number": {"type": "keyword"},
        "call_type": {"type": "keyword"},
        "call_type_group": {"type": "keyword"},
        "final_priority": {"type": "keyword"},
        "original_priority": {"type": "keyword"},
        "life_threatening": {"type": "boolean"},
        "neighborhood": {"type": "keyword"},
        "supervisor_district": {"type": "keyword"},
        "battalion": {"type": "keyword"},
        "station_area": {"type": "keyword"},
        "zipcode": {"type": "keyword"},
        "address": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
        "location": {"type": "geo_point"},
        "year": {"type": "integer"},
        "hour": {"type": "integer"},
        "weekday": {"type": "keyword"},
        "units": {"type": "integer"},
        "first_unit_s": {"type": "float"},
        "amb_unit_type": {"type": "keyword"},
        "amb_call_s": {"type": "float"},
        "amb_turnout_s": {"type": "float"},
        "amb_travel_s": {"type": "float"},
        "amb_total_s": {"type": "float"},
        "amb_dispatch_to_scene_s": {"type": "float"},
        "amb_within_10_of_dispatch": {"type": "boolean"},
    }
}

SQL = """
WITH u AS (
  SELECT
    incident_number, call_type, call_type_group, final_priority, original_priority,
    neighborhoods_analysis_boundaries AS neighborhood, supervisor_district, battalion,
    station_area, zipcode_of_incident AS zipcode, address, case_location, unit_type,
    CAST(received_dttm AS TIMESTAMP) AS recv,
    CAST(dispatch_dttm AS TIMESTAMP) AS disp,
    CAST(response_dttm AS TIMESTAMP) AS resp,
    CAST(on_scene_dttm AS TIMESTAMP) AS scene
  FROM read_csv({files}, all_varchar=true, header=true, union_by_name=true)
),
clean AS (
  SELECT *,
    CASE WHEN scene > disp AND date_diff('second', disp, scene) > 10
              AND date_diff('second', recv, scene) BETWEEN 1 AND 3600 THEN scene END AS scene_ok
  FROM u
),
amb AS (
  SELECT incident_number, unit_type, recv, disp, resp, scene_ok,
         row_number() OVER (PARTITION BY incident_number ORDER BY scene_ok) AS rn
  FROM clean
  WHERE unit_type IN ('MEDIC', 'PRIVATE') AND scene_ok IS NOT NULL
),
inc AS (
  SELECT incident_number,
    any_value(call_type) AS call_type, any_value(call_type_group) AS call_type_group,
    max(final_priority) AS final_priority, any_value(original_priority) AS original_priority,
    any_value(neighborhood) AS neighborhood, any_value(supervisor_district) AS supervisor_district,
    any_value(battalion) AS battalion, any_value(station_area) AS station_area,
    any_value(zipcode) AS zipcode, any_value(address) AS address,
    any_value(case_location) AS case_location,
    min(recv) AS recv, count(*) AS units, min(scene_ok) AS first_scene
  FROM clean GROUP BY incident_number
)
SELECT inc.*, amb.unit_type AS amb_unit_type,
  date_diff('second', inc.recv, inc.first_scene) AS first_unit_s,
  date_diff('second', amb.recv, amb.disp) AS amb_call_s,
  date_diff('second', amb.disp, amb.resp) AS amb_turnout_s,
  date_diff('second', amb.resp, amb.scene_ok) AS amb_travel_s,
  date_diff('second', inc.recv, amb.scene_ok) AS amb_total_s,
  date_diff('second', amb.disp, amb.scene_ok) AS amb_dispatch_to_scene_s
FROM inc LEFT JOIN amb ON amb.incident_number = inc.incident_number AND amb.rn = 1
WHERE inc.recv IS NOT NULL
"""

PACIFIC = ZoneInfo("America/Los_Angeles")
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def pos(v):
    return float(v) if v is not None and v >= 0 else None


def point(wkt):
    # "POINT (-122.42 37.78)"
    if not wkt or not wkt.startswith("POINT"):
        return None
    lon, lat = wkt[wkt.index("(") + 1 : wkt.index(")")].split()
    lat, lon = float(lat), float(lon)
    if not (37.6 < lat < 37.9 and -122.6 < lon < -122.3):
        return None
    return {"lat": lat, "lon": lon}


def docs(cur, cols):
    while True:
        rows = cur.fetchmany(20000)
        if not rows:
            return
        for r in rows:
            d = dict(zip(cols, r))
            recv = d["recv"]
            disp_scene = pos(d["amb_dispatch_to_scene_s"])
            src = {
                "@timestamp": recv.replace(tzinfo=PACIFIC).isoformat(),
                "incident_number": d["incident_number"],
                "call_type": d["call_type"],
                "call_type_group": d["call_type_group"],
                "final_priority": d["final_priority"],
                "original_priority": d["original_priority"],
                "life_threatening": d["final_priority"] == "3",
                "neighborhood": d["neighborhood"],
                "supervisor_district": d["supervisor_district"],
                "battalion": d["battalion"],
                "station_area": d["station_area"],
                "zipcode": (d["zipcode"] or "").split(".")[0] or None,
                "address": d["address"],
                "location": point(d["case_location"]),
                "year": recv.year,
                "hour": recv.hour,
                "weekday": WEEKDAYS[recv.weekday()],
                "units": d["units"],
                "first_unit_s": pos(d["first_unit_s"]),
                "amb_unit_type": d["amb_unit_type"],
                "amb_call_s": pos(d["amb_call_s"]),
                "amb_turnout_s": pos(d["amb_turnout_s"]),
                "amb_travel_s": pos(d["amb_travel_s"]),
                "amb_total_s": pos(d["amb_total_s"]),
                "amb_dispatch_to_scene_s": disp_scene,
                "amb_within_10_of_dispatch": None if disp_scene is None else disp_scene <= 600,
            }
            yield {"_index": INDEX, "_id": d["incident_number"], "_source": src}


def main():
    files = sorted(glob.glob(os.path.join(DATA, "calls_20*.csv")))
    if len(sys.argv) > 1:
        files = [f for f in files if any(y in f for y in sys.argv[1:])]
    print("files:", [os.path.basename(f) for f in files])
    if not es.indices.exists(index=INDEX):
        es.indices.create(index=INDEX, mappings=MAPPING)
    con = duckdb.connect()
    cur = con.execute(SQL.format(files=files))
    cols = [c[0] for c in cur.description]
    ok = 0
    for success, info in helpers.parallel_bulk(es, docs(cur, cols), chunk_size=2000, thread_count=6, raise_on_error=False):
        if success:
            ok += 1
            if ok % 100000 == 0:
                print(ok, "docs", flush=True)
        else:
            print("ERR", info, flush=True)
    print("done:", ok)


if __name__ == "__main__":
    main()
