"""Load daily San Francisco weather (Open-Meteo, free, no key) into a lookup index keyed by local date."""
import os

import requests
from elasticsearch import Elasticsearch, helpers

es = Elasticsearch(os.environ["ES_URL"], api_key=os.environ["ES_API_KEY"], request_timeout=120)
INDEX = "sf_weather"
DAILY = "precipitation_sum,wind_gusts_10m_max,temperature_2m_max"
LOC = "latitude=37.7749&longitude=-122.4194&timezone=America%2FLos_Angeles"


def classify(rain, gust, tmax):
    if (rain or 0) >= 20 or (gust or 0) >= 65:
        return "storm"
    if (rain or 0) >= 5:
        return "rain"
    if (tmax or 0) >= 29:
        return "heat"
    return "calm"


def main():
    d = requests.get(f"https://archive-api.open-meteo.com/v1/archive?{LOC}&start_date=2019-01-01&end_date=2026-11-02&daily={DAILY}", timeout=120).json()["daily"]
    if es.indices.exists(index=INDEX):
        es.indices.delete(index=INDEX)
    es.indices.create(index=INDEX, settings={"index.mode": "lookup"}, mappings={"properties": {
        "day": {"type": "keyword"}, "rain_mm": {"type": "float"}, "gust_kmh": {"type": "float"},
        "tmax_c": {"type": "float"}, "weather_class": {"type": "keyword"}}})
    docs = []
    for i, day in enumerate(d["time"]):
        r, g, t = d["precipitation_sum"][i], d["wind_gusts_10m_max"][i], d["temperature_2m_max"][i]
        docs.append({"_index": INDEX, "_id": day, "_source": {"day": day, "rain_mm": r, "gust_kmh": g, "tmax_c": t, "weather_class": classify(r, g, t)}})
    print(helpers.bulk(es, docs))


if __name__ == "__main__":
    main()
