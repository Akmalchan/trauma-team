"""Busy ambulances per 15-minute slot (from each MEDIC/PRIVATE unit's dispatch -> available) into `ems_busy`."""
import glob
import os
from zoneinfo import ZoneInfo

import duckdb
from elasticsearch import Elasticsearch, helpers

INDEX = "ems_busy"
DATA = os.path.join(os.path.dirname(__file__), "data")
PACIFIC = ZoneInfo("America/Los_Angeles")
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

es = Elasticsearch(os.environ["ES_URL"], api_key=os.environ["ES_API_KEY"], request_timeout=120)

SQL = """
WITH u AS (
  SELECT DISTINCT unit_id, unit_type,
    CAST(dispatch_dttm AS TIMESTAMP) AS disp, CAST(available_dttm AS TIMESTAMP) AS avail
  FROM read_csv({files}, all_varchar=true, header=true, union_by_name=true)
  WHERE unit_type IN ('MEDIC', 'PRIVATE') AND dispatch_dttm IS NOT NULL AND available_dttm IS NOT NULL
),
ok AS (
  SELECT * FROM u WHERE avail > disp AND avail < disp + INTERVAL 6 HOUR AND disp >= TIMESTAMP '2023-01-01'
),
slots AS (
  SELECT unit_id, unit_type,
    unnest(generate_series(time_bucket(INTERVAL 15 MINUTE, disp), avail - INTERVAL 1 SECOND, INTERVAL 15 MINUTE)) AS slot
  FROM ok
)
SELECT slot,
  count(DISTINCT unit_id) AS busy,
  count(DISTINCT CASE WHEN unit_type = 'MEDIC' THEN unit_id END) AS busy_sffd,
  count(DISTINCT CASE WHEN unit_type = 'PRIVATE' THEN unit_id END) AS busy_private
FROM slots GROUP BY slot ORDER BY slot
"""


def main():
    files = sorted(f for f in glob.glob(os.path.join(DATA, "calls_20*.csv")) if any(y in f for y in ("2023", "2024", "2025", "2026")))
    rows = duckdb.connect().execute(SQL.format(files=files)).fetchall()
    print("slots:", len(rows), flush=True)
    if es.indices.exists(index=INDEX):
        es.indices.delete(index=INDEX)
    es.indices.create(index=INDEX, mappings={"properties": {
        "@timestamp": {"type": "date"}, "weekday": {"type": "keyword"}, "hour": {"type": "integer"},
        "minute": {"type": "integer"}, "year": {"type": "integer"}, "busy_ambulances": {"type": "integer"},
        "busy_sffd": {"type": "integer"}, "busy_private": {"type": "integer"}}})

    def docs():
        for slot, busy, sffd, priv in rows:
            ts = slot.replace(tzinfo=PACIFIC)
            yield {"_index": INDEX, "_id": ts.isoformat(), "_source": {
                "@timestamp": ts.isoformat(), "weekday": WEEKDAYS[ts.weekday()], "hour": ts.hour,
                "minute": ts.minute, "year": ts.year, "busy_ambulances": busy, "busy_sffd": sffd, "busy_private": priv}}

    ok = 0
    for success, info in helpers.parallel_bulk(es, docs(), chunk_size=5000, thread_count=8, raise_on_error=False):
        ok += success
        if not success:
            print("ERR", info, flush=True)
    print("done:", ok, flush=True)


if __name__ == "__main__":
    main()
