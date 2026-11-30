"""W3 supply–demand gap: registry capacity versus demand, nearest first, within a walking limit.

Cases: shelter (indoor, opening 100 / 70 / 50 %) and refuge (open space, capacity load), each at
evacuation rates 10 / 30 / 50 %, walking limits 15 and 30 minutes, and walking speeds 1.2 and
0.7 m/s. Partial opening draws ``SEEDS`` reproducible random subsets of sites. Start points are
the residential-first village origins. See ``app/supply.py`` for the allocation rule.

Usage::

    python scripts/analyze_supply.py --output docs/w3-supply.json \\
        --villages-csv docs/w3-supply-villages.csv
"""

import argparse
import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.access import reverse_adjacency
from app.osm_graph import WalkingGraph
from app.population import POPULATION_DIR, STAT_MONTH
from app.scenarios import (
    EVACUATION_RATES,
    SHELTER_OPENING_RATES,
    SLOW_WALKING_SPEED_MPS,
    WALKING_SPEED_MPS,
    capacity_counted,
    destinations,
)
from app.supply import allocate_nearest_first, candidate_pairs, opened_sites, site_reach

LIMITS_MIN = (15, 30)
SPEEDS = {'walking': WALKING_SPEED_MPS, 'slow': SLOW_WALKING_SPEED_MPS}
SEEDS = range(20)
MAP_RATE, MAP_LIMIT = 0.10, 15


def run(pairs, origins, rate, capacity, speed, limit_min):
    demand = [o['population'] * rate for o in origins]
    placed, used, distance_people = allocate_nearest_first(
        pairs, demand, capacity, speed * limit_min * 60
    )
    total, got = sum(demand), sum(placed)
    full = sum(1 for s, c in capacity.items() if c > 0 and used.get(s, 0) >= c - 1e-6)
    return (
        demand,
        placed,
        {
            'demand': round(total),
            'placed': round(got),
            'unplaced': round(total - got),
            'unplaced_share': round((total - got) / total, 4),
            'capacity_open': round(sum(capacity.values())),
            'sites_open': len(capacity),
            'sites_full': full,
            'mean_minutes_placed': round(distance_people / got / speed / 60, 2) if got else None,
        },
    )


def village_rows(origins, demand, placed):
    rows = defaultdict(lambda: [0.0, 0.0])
    for o, d, p in zip(origins, demand, placed, strict=True):
        rows[o['code']][0] += d
        rows[o['code']][1] += p
    return rows


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--villages-csv', type=Path, required=True)
    args = parser.parse_args()

    graph = WalkingGraph.load(root / 'data/public/walking-graph.json.gz')
    reverse = reverse_adjacency(graph)
    catalog = json.loads((root / 'data/public/catalog.json').read_text(encoding='utf-8'))
    origin_data = json.loads((POPULATION_DIR / f'origins-{STAT_MONTH}.json').read_text('utf-8'))
    origins = [
        {'node': o['node'], 'population': o['population'], 'code': e['boundary_code']}
        for e in origin_data['entries']
        for o in e['origins']
    ]
    villages = {e['boundary_code']: e for e in origin_data['entries']}
    max_m = max(SPEEDS.values()) * max(LIMITS_MIN) * 60

    results, site_meta, village_cases = [], {}, {}
    for scenario in ('shelter', 'refuge'):
        sites = destinations(catalog, scenario)['usable']
        known = {s['id']: capacity_counted(s, scenario) for s in sites}
        reaches = {s['id']: site_reach(graph, reverse, s, max_m) for s in sites}
        pairs = candidate_pairs(origins, reaches)
        site_meta[scenario] = {
            'sites': len(sites),
            'capacity_total': sum(c for c in known.values() if c),
            'capacity_unknown_counted_as_zero': sorted(k for k, c in known.items() if c is None),
            'unsnapped': sorted(k for k, r in reaches.items() if not r),
        }
        opening_rates = SHELTER_OPENING_RATES if scenario == 'shelter' else (1.0,)
        for rate in EVACUATION_RATES:
            for opening in opening_rates:
                for speed_key, speed in SPEEDS.items():
                    for limit in LIMITS_MIN:
                        runs = []
                        for seed in SEEDS if opening < 1 else (0,):
                            ids = opened_sites(list(known), opening, seed)
                            capacity = {i: float(known[i] or 0) for i in ids}
                            demand, placed, summary = run(
                                pairs, origins, rate, capacity, speed, limit
                            )
                            runs.append(summary)
                            if seed == 0 and opening == 1.0 and speed_key == 'walking':
                                village_cases[(scenario, rate, limit)] = village_rows(
                                    origins, demand, placed
                                )
                        shares = [r['unplaced_share'] for r in runs]
                        result = {
                            'scenario': scenario,
                            'evacuation_rate': rate,
                            'opening_rate': opening,
                            'speed': speed_key,
                            'limit_min': limit,
                            'runs': len(runs),
                            **runs[0],
                        }
                        if len(runs) > 1:
                            result.update(
                                unplaced=round(statistics.mean(r['unplaced'] for r in runs)),
                                unplaced_share=round(statistics.mean(shares), 4),
                                unplaced_share_min=min(shares),
                                unplaced_share_max=max(shares),
                                placed=round(statistics.mean(r['placed'] for r in runs)),
                                sites_full=round(statistics.mean(r['sites_full'] for r in runs), 1),
                                capacity_open=round(
                                    statistics.mean(r['capacity_open'] for r in runs)
                                ),
                                mean_minutes_placed=round(
                                    statistics.mean(r['mean_minutes_placed'] for r in runs), 2
                                ),
                            )
                        results.append(result)

    district_tables = {}
    for scenario in ('shelter', 'refuge'):
        district = defaultdict(lambda: [0.0, 0.0, 0.0])
        for code, (dem, got) in village_cases[scenario, MAP_RATE, MAP_LIMIT].items():
            d = district[villages[code]['district']]
            d[0] += villages[code]['registered_population']
            d[1] += dem
            d[2] += got
        district_tables[scenario] = {
            k: {
                'registered_population': round(v[0]),
                'demand': round(v[1]),
                'unplaced': round(v[1] - v[2]),
                'unplaced_share': round((v[1] - v[2]) / v[1], 4),
            }
            for k, v in sorted(district.items(), key=lambda kv: -(kv[1][1] - kv[1][2]) / kv[1][1])
        }
    report = {
        'stat_month': STAT_MONTH,
        'method': '就近優先：所有「起點–場所」依步行距離由近到遠排序後依序填滿容量；超過步行上限仍沒有位置的需求為未安置',
        'origins': f'origins-{STAT_MONTH}.json',
        'seeds_for_partial_opening': len(SEEDS),
        'sites': site_meta,
        'results': results,
        'districts_map_case': {
            'case': {
                'evacuation_rate': MAP_RATE,
                'opening_rate': 1.0,
                'speed': 'walking',
                'limit_min': MAP_LIMIT,
            },
            'districts': district_tables,
        },
        'limits': [
            '名冊容量是規劃值，不是即時空位；收容處所要由區公所開設。',
            '開設 70%／50% 時哪些場所開設是隨機抽樣，不代表實際開設順序。',
            '就近優先是簡化：沒有考慮排隊、資訊落差、家人同行或特殊需求。',
            '容量未知的場所不計容量。',
        ],
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1) + '\n', 'utf-8')

    fields = ['boundary_code', 'district', 'village', 'registered_population']
    rows = {code: {k: e.get(k) for k in fields} for code, e in villages.items()}
    for (scenario, rate, limit), table in sorted(village_cases.items()):
        prefix = f'{scenario}_{round(rate * 100)}pct_{limit}min'
        for code, (dem, got) in table.items():
            rows[code][f'{prefix}_demand'] = round(dem, 1)
            rows[code][f'{prefix}_unplaced'] = round(dem - got, 1)
    with args.villages_csv.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(next(iter(rows.values())).keys()))
        writer.writeheader()
        writer.writerows(rows.values())

    print(json.dumps(site_meta, ensure_ascii=False))
    for r in results:
        if r['speed'] == 'walking':
            print(
                r['scenario'],
                r['evacuation_rate'],
                r['opening_rate'],
                r['limit_min'],
                r['demand'],
                r['unplaced'],
                r['unplaced_share'],
                r.get('unplaced_share_min'),
                r.get('unplaced_share_max'),
                r['sites_full'],
                r['mean_minutes_placed'],
            )


if __name__ == '__main__':
    main()
