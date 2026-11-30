"""W3 walking access: residential start points → nearest refuge destination.

Runs every combination of destination set (registry refuge sites; plus school grounds),
start-point version (residential-first; all graph nodes) and walking speed (1.2 and 0.7 m/s),
and writes a JSON summary and a village table. See ``app/access.py`` for the method and
``docs/SCENARIOS.md`` for the definitions.

Usage::

    python scripts/analyze_access.py --output docs/w3-access.json \\
        --villages-csv docs/w3-access-villages.csv
"""

import argparse
import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.access import (
    SNAP_LIMIT_M,
    THRESHOLDS_MIN,
    nearest_destination,
    reverse_adjacency,
    snap_destinations,
    summarise,
)
from app.osm_graph import WalkingGraph
from app.population import POPULATION_DIR, STAT_MONTH
from app.scenarios import SLOW_WALKING_SPEED_MPS, WALKING_SPEED_MPS, destinations

DESTINATION_SETS = {
    'refuge': {'include_school_grounds': False, 'label': '立即避險（名冊室外場所＋防災公園）'},
    'refuge_with_school_grounds': {
        'include_school_grounds': True,
        'label': '敏感度：加上學校操場',
    },
}
ORIGIN_FILES = {
    'residential': f'origins-{STAT_MONTH}.json',
    'all_nodes': f'origins-all-nodes-{STAT_MONTH}.json',
}
SPEEDS = {'walking': WALKING_SPEED_MPS, 'slow': SLOW_WALKING_SPEED_MPS}
BASE = ('refuge', 'residential', 'walking')


def district_summary(rows):
    totals = defaultdict(lambda: defaultdict(float))
    for r in rows:
        t = totals[r['district']]
        t['population'] += r['registered_population']
        t['weighted_minutes'] += (r['mean_minutes'] or 0) * r['registered_population']
        for m in THRESHOLDS_MIN:
            t[f'within_{m}'] += (r[f'share_within_{m}'] or 0) * r['registered_population']
    out = {}
    for district, t in totals.items():
        out[district] = {
            'population': int(t['population']),
            'mean_minutes': round(t['weighted_minutes'] / t['population'], 2),
            **{
                f'share_within_{m}': round(t[f'within_{m}'] / t['population'], 4)
                for m in THRESHOLDS_MIN
            },
        }
    return out


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--villages-csv', type=Path, required=True)
    args = parser.parse_args()

    graph = WalkingGraph.load(root / 'data/public/walking-graph.json.gz')
    reverse = reverse_adjacency(graph)
    catalog = json.loads((root / 'data/public/catalog.json').read_text(encoding='utf-8'))
    origins = {
        k: json.loads((POPULATION_DIR / f).read_text(encoding='utf-8'))
        for k, f in ORIGIN_FILES.items()
    }
    daytime = json.loads(
        (POPULATION_DIR / f'daytime-mrt-{STAT_MONTH}.json').read_text(encoding='utf-8')
    )
    day_pop = {
        r['boundary_code']: r['daytime_sensitivity_population_500'] for r in daytime['villages']
    }

    results, village_tables, destination_meta = [], {}, {}
    for set_key, spec in DESTINATION_SETS.items():
        sites = destinations(catalog, 'refuge', spec['include_school_grounds'])['usable']
        sources, unsnapped = snap_destinations(graph, sites)
        gaps = sorted(g for g, _ in sources.values())
        best = nearest_destination(reverse, sources)
        destination_meta[set_key] = {
            'label': spec['label'],
            'sites': len(sites),
            'snapped': len(sites) - len(unsnapped),
            'unsnapped': unsnapped,
            'max_snap_gap_m': round(gaps[-1], 1) if gaps else None,
        }
        for origin_key, origin_data in origins.items():
            for speed_key, speed in SPEEDS.items():
                rows, city = summarise(origin_data['entries'], best, speed)
                served = defaultdict(int)
                for entry in origin_data['entries']:
                    for o in entry['origins']:
                        found = best.get(o['node'])
                        if found:
                            served[found[1]] += o['population']
                result = {
                    'destinations': set_key,
                    'origins': origin_key,
                    'speed': speed_key,
                    'speed_mps': speed,
                    'city': city,
                    'districts': district_summary(rows),
                }
                if set_key == 'refuge':
                    result['nearest_population_by_destination'] = dict(
                        sorted(served.items(), key=lambda kv: -kv[1])
                    )
                if (set_key, origin_key) == ('refuge', 'residential'):
                    total = sum(day_pop.values())
                    result['city']['daytime_mrt_weighted'] = {
                        f'share_within_{m}': round(
                            sum(
                                (r[f'share_within_{m}'] or 0) * day_pop[r['boundary_code']]
                                for r in rows
                            )
                            / total,
                            4,
                        )
                        for m in THRESHOLDS_MIN
                    }
                results.append(result)
                village_tables[(set_key, origin_key, speed_key)] = rows

    base_rows = village_tables[BASE]
    farthest = sorted(base_rows, key=lambda r: -(r['mean_minutes'] or 0))[:10]
    report = {
        'stat_month': STAT_MONTH,
        'method': '反向路網多起點 Dijkstra；時間＝步行距離÷速度，不含等待、擁擠、樓梯或受損',
        'walking_graph_timestamp': graph.meta.get('timestamp'),
        'snap_limit_m': SNAP_LIMIT_M,
        'thresholds_min': list(THRESHOLDS_MIN),
        'base_case': dict(zip(('destinations', 'origins', 'speed'), BASE, strict=True)),
        'destination_sets': destination_meta,
        'results': results,
        'farthest_villages_base': [
            {
                k: r[k]
                for k in (
                    'district',
                    'village',
                    'registered_population',
                    'mean_minutes',
                    'max_minutes',
                    'share_within_15',
                    'nearest_destinations',
                )
            }
            for r in farthest
        ],
        'limits': [
            '戶籍人口平均分到居住起點；不是日間人口，也不是實際避難人數。',
            '目的地座標多半是場所或公園中心，不是入口；步行終點是附近路網節點。',
            '不考慮震後道路受損、擁擠與排隊；慢速 0.7 m/s 只是敏感度。',
            '學校操場情境假設操場可當空曠處，沒有查證。',
        ],
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1) + '\n', 'utf-8')

    columns = ['boundary_code', 'district', 'village', 'registered_population']
    table = {r['boundary_code']: {k: r[k] for k in columns} for r in base_rows}
    for (set_key, origin_key, speed_key), rows in village_tables.items():
        prefix = f'{set_key}_{origin_key}_{speed_key}'
        for r in rows:
            target = table[r['boundary_code']]
            target[f'{prefix}_mean_min'] = r['mean_minutes']
            for m in THRESHOLDS_MIN:
                target[f'{prefix}_within_{m}'] = r[f'share_within_{m}']
    fields = list(next(iter(table.values())).keys())
    with args.villages_csv.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(table.values())

    print(json.dumps(destination_meta, ensure_ascii=False))
    for r in results:
        print(
            r['destinations'], r['origins'], r['speed'], json.dumps(r['city'], ensure_ascii=False)
        )


if __name__ == '__main__':
    main()
