"""Independently re-check the 2026-10 village population package and join it to the catalog.

No network and no GIS libraries. Checks:

1. Table: 456 villages, unique codes, the population→boundary code rule, 65+ ≤ population,
   ratios and densities recomputed from the stored counts and areas.
2. Totals: every district and the city equal the official figures recorded in the QA file.
3. Geometry: CSV and GeoJSON attributes agree; areas recomputed in EPSG:3826 from the WGS84
   rings agree with the GDAL areas.
4. Catalog: each located earthquake shelter falls inside a village polygon whose district and
   name match the catalog's own district/village fields.
5. Scenarios: destination counts, exclusions and capacity per district (``app.scenarios``).

Usage::

    python scripts/check_population.py --output docs/population-check.json
"""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.population import (
    STAT_MONTH,
    VillageIndex,
    area_km2,
    boundary_code,
    read_boundaries,
    read_qa,
    read_villages,
)
from app.public_data import DISTRICTS
from app.scenarios import capacity_counted, destinations

EXPECTED_VILLAGES = 456
# GDAL computed the stored areas from the TWD97 source; we recompute from rounded WGS84 rings.
AREA_TOLERANCE = 1e-4
RATIO_TOLERANCE = 1e-6


class Checks:
    def __init__(self):
        self.failures = []

    def require(self, condition, message):
        if not condition:
            self.failures.append(message)


def check_table(rows, checks):
    checks.require(len(rows) == EXPECTED_VILLAGES, f'expected {EXPECTED_VILLAGES} villages')
    for key in ('population_code', 'boundary_code'):
        checks.require(len({r[key] for r in rows}) == len(rows), f'{key} is not unique')
    names = Counter((r['district'], r['village']) for r in rows)
    checks.require(max(names.values()) == 1, 'duplicate district/village name')
    for r in rows:
        tag = f'{r["district"]}{r["village"]}'
        checks.require(r['stat_month'] == STAT_MONTH, f'{tag}: wrong statistics month')
        checks.require(boundary_code(r['population_code']) == r['boundary_code'], f'{tag}: code')
        checks.require(0 <= r['population_65_plus'] <= r['registered_population'], f'{tag}: 65+')
        checks.require(r['area_km2'] > 0, f'{tag}: area')
        if r['registered_population']:
            share = r['population_65_plus'] / r['registered_population']
            checks.require(abs(share - r['share_65_plus']) < RATIO_TOLERANCE, f'{tag}: share')
        density = r['registered_population'] / r['area_km2']
        checks.require(abs(density / r['people_per_km2'] - 1) < RATIO_TOLERANCE, f'{tag}: density')


def check_totals(rows, qa, checks):
    joined = Counter()
    villages = Counter()
    for r in rows:
        joined[r['district']] += r['registered_population']
        villages[r['district']] += 1
    checks.require(set(joined) == set(DISTRICTS), 'district set differs from the 12 districts')
    official = {q['district']: q for q in qa['district_checks']}
    for district in DISTRICTS:
        q = official.get(district)
        checks.require(q is not None, f'{district}: missing from QA file')
        if q:
            checks.require(joined[district] == q['official_population'], f'{district}: total')
            checks.require(villages[district] == q['official_villages'], f'{district}: count')
    city = official.get('總計', {})
    checks.require(sum(joined.values()) == city.get('official_population'), 'city total')
    return joined, villages


def check_geometry(rows, features, checks):
    by_code = {r['boundary_code']: r for r in rows}
    checks.require(len(features) == len(rows), 'feature count differs from table rows')
    worst = 0.0
    non_polygon = []
    for feature in features:
        props = feature['properties']
        row = by_code.get(props['boundary_code'])
        checks.require(row is not None, f'{props["boundary_code"]}: feature without table row')
        if row is None:
            continue
        for key, value in row.items():
            checks.require(props.get(key) == value, f'{props["village"]}: attribute {key}')
        if feature['geometry']['type'] != 'Polygon':
            members = [m['type'] for m in feature['geometry'].get('geometries', [])]
            non_polygon.append(
                {'village': props['district'] + props['village'], 'members': members}
            )
        worst = max(worst, abs(area_km2(feature['geometry']) / props['area_km2'] - 1))
    checks.require(worst < AREA_TOLERANCE, f'recomputed area differs by {worst:.2e}')
    return {'max_relative_area_difference': round(worst, 8), 'non_polygon_features': non_polygon}


def check_catalog(catalog, features):
    """Compare each located earthquake shelter's catalog village with the polygon it falls in."""
    index = VillageIndex(features)
    names = {(f['properties']['district'], f['properties']['village']) for f in features}
    report = Counter()
    mismatches, outside, unknown_names = [], [], []
    for site in catalog:
        if not site['earthquake']:
            continue
        listed = (site['district'], site.get('village') or '')
        if site['kind'] == 'shelter' and listed not in names:
            unknown_names.append({'id': site['id'], 'district': listed[0], 'village': listed[1]})
        if site['lat'] is None:
            report['unlocated'] += 1
            continue
        found = index.locate(site['lon'], site['lat'])
        if found is None:
            report['outside_all_villages'] += 1
            outside.append({'id': site['id'], 'name': site['name']})
            continue
        place = (found['district'], found['village'])
        if site['kind'] == 'park':
            report['park_district_match' if place[0] == listed[0] else 'park_other'] += 1
        elif place[0] == listed[0] and place[1] in listed_villages(listed[1]):
            report['same_village'] += 1
        elif place[0] == listed[0]:
            report['same_district_other_village'] += 1
            mismatches.append(_mismatch(site, place))
        else:
            report['other_district'] += 1
            mismatches.append(_mismatch(site, place))
    return {
        'counts': dict(report),
        'catalog_village_names_not_in_boundaries': unknown_names,
        'located_outside_all_villages': outside,
        'point_in_other_village': mismatches,
    }


def listed_villages(field):
    """'正得、正守里' → {'正得里', '正守里'}; a single name is returned as itself."""
    parts = [p.strip() for p in re.split('[、,，]', field or '') if p.strip()]
    return {p if p.endswith('里') else p + '里' for p in parts}


def _mismatch(site, place):
    return {
        'id': site['id'],
        'name': site['name'],
        'catalog': site['district'] + site['village'],
        'point_in': place[0] + place[1],
        'coordinate_source': site['coordinate_source'],
    }


def scenario_summary(catalog, population, villages):
    summary = {}
    cases = [('refuge', 'refuge', False), ('refuge_with_school_grounds', 'refuge', True)]
    cases.append(('shelter', 'shelter', False))
    for label, key, schools in cases:
        result = destinations(catalog, key, include_school_grounds=schools)
        by_district = defaultdict(lambda: {'sites': 0, 'capacity': 0})
        for site in result['usable']:
            by_district[site['district']]['sites'] += 1
            by_district[site['district']]['capacity'] += capacity_counted(site, key) or 0
        summary[label] = {
            'usable_sites': len(result['usable']),
            'capacity_total': result['capacity_total'],
            'capacity_unknown': result['capacity_unknown'],
            'excluded_by_reason': dict(
                Counter(e['reason'].split(':')[0] for e in result['excluded'])
            ),
            'excluded': result['excluded'],
            'districts': {
                d: {
                    **by_district[d],
                    'registered_population': population[d],
                    'villages': villages[d],
                    'capacity_per_100_residents': round(
                        100 * by_district[d]['capacity'] / population[d], 2
                    ),
                }
                for d in DISTRICTS
            },
        }
    return summary


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()

    checks = Checks()
    rows = read_villages()
    features = read_boundaries()
    qa = read_qa()
    catalog = json.loads((root / 'data/public/catalog.json').read_text(encoding='utf-8'))

    check_table(rows, checks)
    population, villages = check_totals(rows, qa, checks)
    geometry = check_geometry(rows, features, checks)
    report = {
        'status': 'FAIL' if checks.failures else 'PASS',
        'failures': checks.failures,
        'stat_month': STAT_MONTH,
        'villages': len(rows),
        'registered_population': sum(r['registered_population'] for r in rows),
        'population_65_plus': sum(r['population_65_plus'] for r in rows),
        'name_exceptions': qa['name_discrepancies'],
        'geometry': geometry,
        'catalog_join': check_catalog(catalog, features),
        'scenarios': scenario_summary(catalog, population, villages),
        'limits': [
            '戶籍人口不是日間在場人口，也不是實際避難需求。',
            '名冊容量不是即時空位；收容處所需經區公所開設。',
            '各區容量／人口只是盤點，未考慮步行距離與跨區共享；W3 以路網分配取代。',
            '官方總數取自同一資料包的 QA 檔（民政局各行政區人口數），本程式不連網重新下載。',
        ],
    }
    text = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        args.output.write_text(text, encoding='utf-8')
    print(text if not args.output else f'{report["status"]} → {args.output}')
    return 1 if checks.failures else 0


if __name__ == '__main__':
    sys.exit(main())
