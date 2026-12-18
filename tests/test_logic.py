"""Offline unit tests for the deterministic parts (no Elastic or Mistral calls)."""
import os
import sys

for k, v in {"ES_URL": "http://localhost:9200", "ES_API_KEY": "test", "MISTRAL_API_KEY": "test"}.items():
    os.environ.setdefault(k, v)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import command  # noqa: E402
from ingest import point  # noqa: E402
from ingest_weather import classify  # noqa: E402


def rows(weights):
    return [{"district": d, "expected_calls_per_hour": w, "slow_share": 0.0} for d, w in weights.items()]


def test_allocate_uses_whole_fleet_and_floor_of_one():
    alloc = command.allocate(rows({"6": 10.0, "9": 5.0, "1": 1.0}), 30)
    assert sum(alloc.values()) == 30
    assert all(n >= 1 for n in alloc.values())  # every district keeps at least one unit
    assert alloc["6"] > alloc["9"] > alloc["1"]  # busier districts get more


def test_allocate_small_fleet_has_no_floor():
    alloc = command.allocate(rows({"6": 1.0}), 5)
    assert sum(alloc.values()) == 5
    assert alloc["6"] == 5


def test_allocate_slow_share_adds_weight():
    r = [{"district": "1", "expected_calls_per_hour": 1.0, "slow_share": 1.0},
         {"district": "2", "expected_calls_per_hour": 1.0, "slow_share": 0.0}]
    alloc = command.allocate(r, 31)
    assert alloc["1"] > alloc["2"]


def test_moves_between_balances_exactly():
    prev = {d: 2 for d in command.DISTRICTS}
    cur = dict(prev, **{"6": 5, "1": 1, "4": 0})
    moves = command.moves_between(prev, cur, 13)
    moved_in = sum(m["n"] for m in moves if m["to_district"] == "6")
    assert moved_in == 3
    assert sum(m["n"] for m in moves) == 3
    assert all(m["at_hour"] == 13 for m in moves)


def test_moves_between_no_change_is_empty():
    same = {d: 3 for d in command.DISTRICTS}
    assert command.moves_between(same, same, 9) == []


def test_classify_weather():
    assert classify(25, 0, 15) == "storm"
    assert classify(0, 70, 15) == "storm"
    assert classify(6, 0, 15) == "rain"
    assert classify(0, 0, 30) == "heat"
    assert classify(None, None, None) == "calm"


def test_point_parses_and_rejects_outside_sf():
    assert point("POINT (-122.42 37.78)") == {"lat": 37.78, "lon": -122.42}
    assert point("POINT (-118.24 34.05)") is None  # Los Angeles
    assert point("") is None
    assert point(None) is None
