import gzip
import json
from pathlib import Path

import pytest

from app.origins import (
    METHOD_ALL_NODES,
    METHOD_NEAREST,
    METHOD_RESIDENTIAL,
    build_origins,
    farthest_point_sample,
    largest_component,
    split_whole,
)
from app.osm_areas import outer_rings, stitch
from app.population import read_villages

ROOT = Path(__file__).resolve().parent.parent
ORIGINS = ROOT / 'data/public/population/origins-2026-10.json'
ALL_NODES = ROOT / 'data/public/population/origins-all-nodes-2026-10.json'


# ---------------------------------------------------------------- polygons


def test_stitch_joins_split_outer_ring_in_any_direction():
    a = [[0, 0], [1, 0]]
    b = [[1, 1], [1, 0]]  # reversed relative to the ring
    c = [[1, 1], [0, 1], [0, 0]]
    rings = stitch([a, b, c])
    assert len(rings) == 1
    ring = rings[0]
    assert ring[0] == ring[-1] and len(ring) == 5
    assert stitch([[[0, 0], [1, 0]]]) == []  # never closes


def test_outer_rings_from_way_and_relation():
    way = {
        'type': 'way',
        'geometry': [{'lon': x, 'lat': y} for x, y in [(0, 0), (1, 0), (1, 1), (0, 0)]],
    }
    assert len(outer_rings(way)) == 1
    relation = {
        'type': 'relation',
        'members': [
            {'role': 'outer', 'geometry': [{'lon': 0, 'lat': 0}, {'lon': 1, 'lat': 0}]},
            {'role': 'outer', 'geometry': [{'lon': 1, 'lat': 0}, {'lon': 1, 'lat': 1}]},
            {'role': 'outer', 'geometry': [{'lon': 1, 'lat': 1}, {'lon': 0, 'lat': 0}]},
            {'role': 'inner', 'geometry': [{'lon': 0.2, 'lat': 0.2}, {'lon': 0.3, 'lat': 0.2}]},
        ],
    }
    assert len(outer_rings(relation)) == 1
    # Relations downloaded with ``out tags`` have no member geometry: nothing, not a crash.
    assert outer_rings({'type': 'relation', 'tags': {}}) == []


# ---------------------------------------------------------------- origin rules


def test_split_whole_keeps_totals():
    assert split_whole(10, 3) == [4, 3, 3]
    assert split_whole(2, 5) == [1, 1, 0, 0, 0]
    assert sum(split_whole(12_345, 7)) == 12_345


def test_farthest_point_sample_spreads_and_is_deterministic():
    points = [{'lon': 121.5 + i * 0.0001, 'lat': 25.0} for i in range(50)]
    picked = farthest_point_sample(points, 3)
    assert picked == farthest_point_sample(points, 3)
    lons = sorted(p['lon'] for p in picked)
    assert lons[0] == points[0]['lon'] and lons[-1] == points[-1]['lon']
    assert farthest_point_sample(points[:2], 10) == points[:2]


def test_largest_component_drops_islands():
    nodes = [{'id': str(i)} for i in range(5)]
    edges = [{'a': '0', 'b': '1'}, {'a': '1', 'b': '2'}, {'a': '3', 'b': '4'}]
    assert largest_component(nodes, edges) == {'0', '1', '2'}


def _square(x0, y0, size):
    return [[x0, y0], [x0 + size, y0], [x0 + size, y0 + size], [x0, y0 + size], [x0, y0]]


def test_build_origins_prefers_residential_then_falls_back():
    villages = [
        {'boundary_code': 'A', 'district': 'D', 'village': 'A里', 'registered_population': 101},
        {'boundary_code': 'B', 'district': 'D', 'village': 'B里', 'registered_population': 50},
        {'boundary_code': 'C', 'district': 'D', 'village': 'C里', 'registered_population': 7},
    ]
    features = [
        {'properties': {'boundary_code': code}, 'geometry': {'type': 'Polygon', 'coordinates': [r]}}
        for code, r in [
            ('A', _square(121.50, 25.00, 0.01)),
            ('B', _square(121.52, 25.00, 0.01)),
            ('C', _square(121.54, 25.00, 0.01)),
        ]
    ]
    nodes = [
        {'id': 'a1', 'lon': 121.502, 'lat': 25.002},  # A, residential
        {'id': 'a2', 'lon': 121.508, 'lat': 25.008},  # A, not residential
        {'id': 'b1', 'lon': 121.525, 'lat': 25.005},  # B, no residential mapped
        {'id': 'x', 'lon': 121.539, 'lat': 25.005},  # outside every village, near C
        {'id': 'island', 'lon': 121.545, 'lat': 25.005},  # inside C but not connected
    ]
    edges = [{'a': 'a1', 'b': 'a2'}, {'a': 'a2', 'b': 'b1'}, {'a': 'b1', 'b': 'x'}]
    residential = [_square(121.500, 25.000, 0.004)]
    result = {
        e['boundary_code']: e for e in build_origins(villages, features, nodes, edges, residential)
    }
    assert result['A']['method'] == METHOD_RESIDENTIAL
    assert [o['node'] for o in result['A']['origins']] == ['a1']
    assert result['B']['method'] == METHOD_ALL_NODES
    assert result['C']['method'] == METHOD_NEAREST
    assert [o['node'] for o in result['C']['origins']] == ['x']  # island is not routable
    for code, village in result.items():
        expected = next(v['registered_population'] for v in villages if v['boundary_code'] == code)
        assert sum(o['population'] for o in village['origins']) == expected


# ---------------------------------------------------------------- built files


@pytest.fixture(scope='module')
def graph_ids():
    with gzip.open(ROOT / 'data/public/walking-graph.json.gz', 'rt', encoding='utf-8') as f:
        return {n['id'] for n in json.load(f)['nodes']}


@pytest.mark.parametrize('path', [ORIGINS, ALL_NODES])
def test_origin_files_preserve_population_and_use_graph_nodes(path, graph_ids):
    data = json.loads(path.read_text(encoding='utf-8'))
    villages = {v['boundary_code']: v for v in read_villages()}
    assert data['villages'] == len(villages) == 456
    assert {e['boundary_code'] for e in data['entries']} == set(villages)
    for entry in data['entries']:
        assert 1 <= len(entry['origins']) <= data['max_origins_per_village']
        total = sum(o['population'] for o in entry['origins'])
        assert total == villages[entry['boundary_code']]['registered_population']
        assert all(o['node'] in graph_ids for o in entry['origins'])
    assert data['registered_population'] == 2_418_066


def test_comparison_file_ignores_residential():
    data = json.loads(ALL_NODES.read_text(encoding='utf-8'))
    assert data['residential_used'] is False
    assert set(data['methods']) <= {METHOD_ALL_NODES, METHOD_NEAREST}
