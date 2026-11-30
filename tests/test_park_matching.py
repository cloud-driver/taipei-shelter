import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    'match_osm_parks', ROOT / 'scripts/match_osm_parks.py'
)
match = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(match)


def test_name_match_kinds():
    assert match.name_match('美崙公園', ['美崙公園']) == ('exact', '美崙公園')
    assert match.name_match('金泰(公8)公園', ['金泰公園'])[0] == 'exact'
    assert match.name_match('景勤1號公園', ['景勤一號公園'])[0] == 'core'
    assert match.name_match('北投一公園', ['北投公園'])[0] == 'partial'
    assert match.name_match('青年公園棒球場', ['青年公園運動園區棒球場'])[0] == 'subsequence'
    assert match.name_match('民生公園', ['民族公園']) is None


def test_listed_villages_splits_shared_field():
    assert match.listed_villages('中心、林泉、長安、溫泉里') == {
        '中心里',
        '林泉里',
        '長安里',
        '溫泉里',
    }
    assert match.listed_villages(None) == set()


def test_representative_point_is_inside_an_l_shape():
    # An L-shaped park whose centroid falls outside it.
    ring = [
        [121.500, 25.000],
        [121.510, 25.000],
        [121.510, 25.001],
        [121.501, 25.001],
        [121.501, 25.010],
        [121.500, 25.010],
        [121.500, 25.000],
    ]
    area, point, method = match.representative_point([ring])
    assert area > 0 and method == 'inside_grid_point'
    assert match.contains({'type': 'Polygon', 'coordinates': [ring]}, *point)


def test_only_person_confirmed_coordinates_reach_the_catalog():
    candidates = json.loads((ROOT / 'docs/w2-park-candidates.json').read_text(encoding='utf-8'))
    reviewed = json.loads(
        (ROOT / 'data/public/reviewed-coordinates.json').read_text(encoding='utf-8')
    )['sites']
    catalog = json.loads((ROOT / 'data/public/catalog.json').read_text(encoding='utf-8'))
    by_id = {s['id']: s for s in catalog}
    decisions = {s['id']: s for s in reviewed}
    # Every site in the W2 candidate list has a recorded decision (a rerun of the matcher after
    # review lists only the sites still without coordinates).
    assert {s['id'] for s in candidates['sites']} <= set(decisions)
    for sid, decision in decisions.items():
        site = by_id[sid]
        if decision['decision'] == 'adopted':
            assert (site['lat'], site['lon']) == (decision['lat'], decision['lon'])
            assert site['coordinate_source'] == 'osm_reviewed'
            assert decision['osm'] in site['coordinate_method']
        else:
            assert site['lat'] is None
    # Nothing else in the catalog uses the reviewed source.
    assert {s['id'] for s in catalog if s['coordinate_source'] == 'osm_reviewed'} == {
        sid for sid, d in decisions.items() if d['decision'] == 'adopted'
    }
