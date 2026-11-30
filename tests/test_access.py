import json
from collections import defaultdict
from pathlib import Path

import pytest

from app.access import (
    nearest_destination,
    reverse_adjacency,
    snap_destinations,
    summarise,
    weighted_percentile,
)

ROOT = Path(__file__).resolve().parent.parent
ACCESS = ROOT / 'docs/w3-access.json'


class FakeGraph:
    """A → B → C in a line, 100 m each; B → C is one-way, so C cannot walk back to B."""

    def __init__(self):
        edges = [('A', 'B', 100, True), ('B', 'C', 100, False)]
        self.adjacency = defaultdict(list)
        for a, b, length, both in edges:
            edge = {'length': length}
            self.adjacency[a].append((b, edge))
            if both:
                self.adjacency[b].append((a, edge))
        self.points = {'A': (25.0, 121.0), 'B': (25.0, 121.001), 'C': (25.0, 121.002)}

    def nearest(self, lat, lon, max_distance=250, limit=1):
        found = sorted(
            (abs(lon - plon) * 100_000, node)
            for node, (plat, plon) in self.points.items()
            if abs(lon - plon) * 100_000 <= max_distance
        )
        return found[:limit]


def test_search_follows_one_way_edges_backwards():
    graph = FakeGraph()
    reverse = reverse_adjacency(graph)
    # Destination at C: A and B can walk there; C is there.
    best = nearest_destination(reverse, {'C': (0.0, 'dest-C')})
    assert best['A'] == (200, 'dest-C')
    assert best['B'] == (100, 'dest-C')
    # Destination at A: C cannot reach it because B → C is one-way.
    best = nearest_destination(reverse, {'A': (5.0, 'dest-A')})
    assert best['B'] == (105, 'dest-A')
    assert 'C' not in best


def test_multi_source_picks_the_nearest_destination():
    reverse = reverse_adjacency(FakeGraph())
    best = nearest_destination(reverse, {'A': (0.0, 'a'), 'C': (30.0, 'c')})
    assert best['B'] == (100, 'a')  # 100 to A beats 100 + 30 to C


def test_snap_keeps_the_closest_site_per_node_and_reports_far_ones():
    graph = FakeGraph()
    sites = [
        {'id': 's1', 'lat': 25.0, 'lon': 121.0005},
        {'id': 's2', 'lat': 25.0, 'lon': 121.0001},
        {'id': 'far', 'lat': 25.0, 'lon': 121.01},
    ]
    sources, unsnapped = snap_destinations(graph, sites)
    assert sources['A'][1] == 's2'
    assert unsnapped == ['far']


def test_weighted_percentile():
    pairs = [(1, 1), (2, 1), (10, 2)]
    assert weighted_percentile(pairs, 0.5) == 2
    assert weighted_percentile(pairs, 0.95) == 10


def test_summarise_weights_by_population_and_counts_unreachable():
    entries = [
        {
            'boundary_code': '1',
            'district': 'D',
            'village': '甲',
            'registered_population': 300,
            'origins': [
                {'node': 'A', 'population': 100},
                {'node': 'B', 'population': 100},
                {'node': 'X', 'population': 100},  # not reachable
            ],
        }
    ]
    best = {'A': (1200, 'd'), 'B': (360, 'd')}  # 1.2 m/s: 16.7 min and 5 min
    rows, city = summarise(entries, best, 1.2)
    assert rows[0]['unreachable_population'] == 100
    assert rows[0]['share_within_5'] == round(100 / 300, 4)
    assert rows[0]['share_within_15'] == round(100 / 300, 4)
    assert city['unreachable_population'] == 100
    assert city['mean_minutes'] == round((1200 / 72 + 360 / 72) / 2, 2)


@pytest.mark.skipif(not ACCESS.exists(), reason='access analysis not run')
def test_access_results_are_consistent():
    data = json.loads(ACCESS.read_text(encoding='utf-8'))
    results = {(r['destinations'], r['origins'], r['speed']): r for r in data['results']}
    assert len(results) == 8
    for meta in data['destination_sets'].values():
        assert meta['unsnapped'] == []
    for (dest, origins, speed), r in results.items():
        city = r['city']
        assert city['population'] == 2_418_066
        assert city['share_within_5'] <= city['share_within_10'] <= city['share_within_15']
        if speed == 'walking':
            slow = results[(dest, origins, 'slow')]['city']
            assert slow['share_within_15'] <= city['share_within_15']
        if dest == 'refuge':
            wider = results[('refuge_with_school_grounds', origins, speed)]['city']
            assert wider['share_within_15'] >= city['share_within_15']
            served = sum(r['nearest_population_by_destination'].values())
            assert served == city['population'] - city['unreachable_population']
