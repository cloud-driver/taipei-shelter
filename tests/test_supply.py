import json
from pathlib import Path

import pytest

from app.supply import allocate_nearest_first, candidate_pairs, opened_sites

ROOT = Path(__file__).resolve().parent.parent
SUPPLY = ROOT / 'docs/w3-supply.json'


def test_candidate_pairs_are_sorted_and_cover_shared_nodes():
    origins = [{'node': 'n1'}, {'node': 'n2'}, {'node': 'n1'}]
    reaches = {'s1': {'n1': 300.0, 'n2': 100.0}, 's2': {'n1': 50.0}}
    assert candidate_pairs(origins, reaches) == [
        (50.0, 0, 's2'),
        (50.0, 2, 's2'),
        (100.0, 1, 's1'),
        (300.0, 0, 's1'),
        (300.0, 2, 's1'),
    ]


def test_nearest_first_fills_closest_pairs_and_respects_capacity_and_limit():
    pairs = [(50, 0, 'A'), (100, 1, 'A'), (200, 1, 'B'), (900, 0, 'B')]
    demand = [10.0, 10.0]
    placed, used, distance_people = allocate_nearest_first(
        pairs, demand, {'A': 12.0, 'B': 5.0}, limit_m=500
    )
    # Origin 0 takes 10 at A (50 m); origin 1 gets the last 2 at A, then 5 at B.
    assert placed == [10.0, 7.0]
    assert used == {'A': 12.0, 'B': 5.0}
    assert distance_people == 10 * 50 + 2 * 100 + 5 * 200


def test_closed_or_unknown_sites_take_nobody():
    pairs = [(10, 0, 'closed'), (20, 0, 'open')]
    placed, used, _ = allocate_nearest_first(pairs, [5.0], {'open': 1.0}, limit_m=100)
    assert placed == [1.0] and used == {'open': 1.0}


def test_opened_sites_is_reproducible():
    ids = [f's{i}' for i in range(10)]
    assert opened_sites(ids, 1.0, 0) == ids
    assert opened_sites(ids, 0.5, 3) == opened_sites(ids, 0.5, 3)
    assert len(opened_sites(ids, 0.7, 1)) == 7
    assert opened_sites(ids, 0.5, 1) != opened_sites(ids, 0.5, 2)


@pytest.mark.skipif(not SUPPLY.exists(), reason='supply analysis not run')
def test_supply_results_are_consistent():
    data = json.loads(SUPPLY.read_text(encoding='utf-8'))
    results = {
        (r['scenario'], r['evacuation_rate'], r['opening_rate'], r['speed'], r['limit_min']): r
        for r in data['results']
    }
    assert len(results) == 3 * 3 * 2 * 2 + 3 * 2 * 2  # shelter + refuge
    for (scenario, rate, opening, speed, limit), r in results.items():
        # Nobody can be placed beyond the open capacity.
        assert r['placed'] <= r['capacity_open'] + 1
        assert r['unplaced'] >= r['demand'] - r['capacity_open'] - 1
        if limit == 15:
            longer = results[(scenario, rate, opening, speed, 30)]
            assert longer['unplaced'] <= r['unplaced']
        if speed == 'walking':
            slow = results[(scenario, rate, opening, 'slow', limit)]
            assert slow['unplaced'] >= r['unplaced']
        if scenario == 'shelter' and opening < 1:
            full = results[(scenario, rate, 1.0, speed, limit)]
            assert r['unplaced_share'] >= full['unplaced_share']
            assert r['runs'] == data['seeds_for_partial_opening']
    assert data['sites']['shelter']['capacity_total'] == 60_672
    assert data['sites']['refuge']['capacity_unknown_counted_as_zero'] == ['park-03']
