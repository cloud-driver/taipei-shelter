import json
import math
from pathlib import Path

import pytest

from app.population import (
    VillageIndex,
    area_km2,
    boundary_code,
    contains,
    polygons,
    read_boundaries,
    read_qa,
    read_villages,
    twd97_tm2,
)
from app.scenarios import base_name, capacity_counted, destinations, same_place

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope='module')
def villages():
    return read_villages()


@pytest.fixture(scope='module')
def boundaries():
    return read_boundaries()


@pytest.fixture(scope='module')
def catalog():
    return json.loads((ROOT / 'data/public/catalog.json').read_text(encoding='utf-8'))


# ---------------------------------------------------------------- pure helpers


def test_boundary_code_rule_and_rejection():
    assert boundary_code('63000070015') == '6300700015'
    assert boundary_code('63000010002') == '6300100002'
    with pytest.raises(ValueError):
        boundary_code('6300007001')
    with pytest.raises(ValueError):
        boundary_code('63000O70015')


def test_tm2_projection_origin_and_scale():
    assert twd97_tm2(121.0, 0.0) == pytest.approx((250000.0, 0.0), abs=1e-6)
    # Along the central meridian one degree of latitude near Taipei is ~110.8 km (× k0).
    _, south = twd97_tm2(121.0, 24.5)
    _, north = twd97_tm2(121.0, 25.5)
    assert north - south == pytest.approx(110_800, rel=2e-3)
    # East of the central meridian gives larger eastings.
    assert twd97_tm2(121.5, 25.0)[0] > 250000


def square(lon, lat, size, hole=None):
    ring = [[lon, lat], [lon + size, lat], [lon + size, lat + size], [lon, lat + size], [lon, lat]]
    rings = [ring] + ([hole] if hole else [])
    return {'type': 'Polygon', 'coordinates': rings}


def test_area_point_in_polygon_and_holes():
    hole = [[121.502, 25.002], [121.504, 25.002], [121.504, 25.004], [121.502, 25.004]]
    hole.append(hole[0])
    shape = square(121.5, 25.0, 0.01, hole)
    full = area_km2(square(121.5, 25.0, 0.01))
    # 0.01° ≈ 1.009 km east–west at 25°N and ≈ 1.108 km north–south.
    expected = (0.01 * 111.32 * math.cos(math.radians(25.005))) * (0.01 * 110.8)
    assert full == pytest.approx(expected, rel=5e-3)
    assert area_km2(shape) == pytest.approx(full * (1 - 0.04), rel=1e-3)
    assert contains(shape, 121.501, 25.001)
    assert not contains(shape, 121.503, 25.003)  # inside the hole
    assert not contains(shape, 121.52, 25.001)


def test_geometry_collection_ignores_stray_lines():
    polygon = square(121.5, 25.0, 0.01)
    collection = {
        'type': 'GeometryCollection',
        'geometries': [polygon, {'type': 'LineString', 'coordinates': [[121.5, 25], [121.6, 25]]}],
    }
    assert polygons(collection) == [polygon['coordinates']]
    assert area_km2(collection) == pytest.approx(area_km2(polygon))


# ---------------------------------------------------------------- delivered 2026-10 package


def test_village_table_matches_official_totals(villages):
    qa = read_qa()
    official = {q['district']: q for q in qa['district_checks']}
    assert len(villages) == 456
    assert (
        sum(v['registered_population'] for v in villages) == official['總計']['official_population']
    )
    daan = [v for v in villages if v['district'] == '大安區']
    assert len(daan) == 53 and sum(v['registered_population'] for v in daan) == 279535
    assert sum(v['population_65_plus'] for v in villages) == 603311
    assert all(boundary_code(v['population_code']) == v['boundary_code'] for v in villages)
    assert all(isinstance(v['population_code'], str) for v in villages)  # leading digits kept


def test_recomputed_areas_agree_with_gdal(boundaries):
    worst = max(abs(area_km2(f['geometry']) / f['properties']['area_km2'] - 1) for f in boundaries)
    assert worst < 1e-4


def test_known_points_fall_in_expected_districts(boundaries):
    index = VillageIndex(boundaries)
    assert index.locate(121.5354, 25.0326)['district'] == '大安區'  # 大安森林公園 area
    assert index.locate(121.5645, 25.0340)['district'] == '信義區'  # 臺北101 area
    assert index.locate(121.30, 25.00) is None  # Taoyuan, outside Taipei


def test_population_checker_passes():
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, str(ROOT / 'scripts/check_population.py')],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-2000:]
    assert json.loads(result.stdout)['status'] == 'PASS'


# ---------------------------------------------------------------- scenarios


def test_catalog_keeps_indoor_outdoor_fields(catalog):
    shelters = [s for s in catalog if s['kind'] == 'shelter']
    assert all('indoor' in s and 'outdoor' in s and 'facility_type' in s for s in shelters)
    assert all(
        s['indoor'] is False and s['outdoor'] is True for s in catalog if s['kind'] == 'park'
    )
    assert not any('phone' in s or 'contact' in s for s in catalog)


def test_refuge_counts_each_park_once_and_skips_closed(catalog):
    result = destinations(catalog, 'refuge')
    names = [s['name'] for s in result['usable']]
    assert names.count('大安森林公園') == 1
    assert all(s['status'] != 'closed' and s['lat'] is not None for s in result['usable'])
    reasons = {e['reason'].split(':')[0] for e in result['excluded']}
    assert reasons <= {'duplicate_of', 'closed', 'unlocated'}
    assert all(s.get('outdoor') or s['kind'] == 'park' for s in result['usable'])


def test_shelter_scenario_is_indoor_only(catalog):
    result = destinations(catalog, 'shelter')
    assert result['usable'] and all(s['indoor'] for s in result['usable'])
    assert not any(s['kind'] == 'park' for s in result['usable'])


def test_school_grounds_add_access_but_not_capacity(catalog):
    base = destinations(catalog, 'refuge')
    wider = destinations(catalog, 'refuge', include_school_grounds=True)
    assert len(wider['usable']) > len(base['usable'])
    assert wider['capacity_total'] == base['capacity_total']
    school = next(s for s in wider['usable'] if s.get('facility_type') == '學校')
    assert capacity_counted(school, 'refuge') is None
    assert capacity_counted(school, 'shelter') == school['capacity']
    with pytest.raises(ValueError):
        destinations(catalog, 'shelter', include_school_grounds=True)
    with pytest.raises(ValueError):
        destinations(catalog, 'flood')


def _site(name, district='松山區', lat=25.0619, lon=121.5575, kind='shelter'):
    return {'name': name, 'district': district, 'lat': lat, 'lon': lon, 'kind': kind}


def test_base_name_drops_only_a_trailing_latin_suffix():
    assert base_name('民權公園A') == '民權公園'
    assert base_name('民權公園Ａ') == '民權公園'  # full-width letter
    assert base_name('景勤2號公園') == '景勤2號公園'
    assert base_name('臺北市立民權公園') == '民權公園'


def test_same_place_needs_district_distance_and_similar_name():
    park = _site('民權公園A', lat=25.0619106, lon=121.5591736, kind='park')
    assert same_place(_site('民權公園'), park)  # about 170 m apart
    assert not same_place(_site('民權公園', district='中山區'), park)
    assert not same_place(_site('民權公園', lon=121.5550), park)  # about 420 m
    assert not same_place(_site('民生公園'), park)
    assert not same_place(_site('民權公園', lat=None, lon=None), park)
    # An exact name match is the same place even without coordinates (the earlier rule).
    assert same_place(_site('民權公園A', lat=None, lon=None), park)


def test_minquan_park_is_counted_once(catalog):
    result = destinations(catalog, 'refuge')
    reasons = {e['id']: e['reason'] for e in result['excluded']}
    assert reasons['SA105-0005'] == 'duplicate_of:park-07'
    assert [s['id'] for s in result['usable'] if '民權公園' in s['name']] == ['park-07']
    # 19 sites before W2, plus 21 park coordinates confirmed by a person on 2026-11-30.
    assert len(result['usable']) == 40
    assert result['capacity_total'] == 153_961


def test_same_school_listed_twice_is_not_merged(catalog):
    # 雙永國小 has two registry rows with different service areas and capacities. They are
    # separate allocations, not a cross-source duplicate, so both stay.
    ids = {s['id'] for s in destinations(catalog, 'shelter')['usable']}
    assert {'SA110-0009', 'SA110-0012'} <= ids
