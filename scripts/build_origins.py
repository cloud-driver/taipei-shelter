"""Build several residential start points per village from the walking graph and OSM land use.

See ``app/origins.py`` for the rules. The residential land use is a raw Overpass download
(``out geom``) kept in ``.local/``; the output keeps only graph node ids, coordinates and
population shares, so it is small and can live in the repository.

Usage::

    python scripts/build_origins.py --residential .local/w2/osm-residential.json \\
        --output data/public/population/origins-2026-10.json
    python scripts/build_origins.py --residential .local/w2/osm-residential.json \\
        --ignore-residential --output data/public/population/origins-all-nodes-2026-10.json

``--ignore-residential`` is the comparison case: OSM maps residential land use far less in the
city centre (中正、中山、大同、萬華), so W3 reports results with and without it.
"""

import argparse
import gzip
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.origins import MAX_ORIGINS, build_origins
from app.osm_areas import outer_rings
from app.population import STAT_MONTH, read_boundaries, read_villages


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--residential', type=Path, required=True)
    parser.add_argument('--graph', type=Path, default=root / 'data/public/walking-graph.json.gz')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--ignore-residential', action='store_true')
    args = parser.parse_args()

    raw = args.residential.read_bytes()
    osm = json.loads(raw)
    if osm.get('remark'):
        raise SystemExit('Incomplete Overpass response: ' + osm['remark'])
    rings = [ring for element in osm['elements'] for ring in outer_rings(element)]
    with gzip.open(args.graph, 'rt', encoding='utf-8') as f:
        graph = json.load(f)
    villages = read_villages()
    used = [] if args.ignore_residential else rings
    entries = build_origins(villages, read_boundaries(), graph['nodes'], graph['edges'], used)

    total = sum(e['registered_population'] for e in entries)
    allocated = sum(o['population'] for e in entries for o in e['origins'])
    if allocated != total or total != sum(v['registered_population'] for v in villages):
        raise SystemExit(f'population not preserved: {allocated} vs {total}')
    report = {
        'stat_month': STAT_MONTH,
        'max_origins_per_village': MAX_ORIGINS,
        'walking_graph_timestamp': graph['timestamp'],
        'residential_osm_timestamp': osm['osm3s']['timestamp_osm_base'],
        'residential_source_sha256': hashlib.sha256(raw).hexdigest(),
        'residential_polygons': len(rings),
        'residential_used': not args.ignore_residential,
        'license': 'ODbL 1.0, © OpenStreetMap contributors（節點座標）；人口：臺北市民政局',
        'assumption': '每個起點平均分到該里戶籍人口；OSM 沒有每個節點的居住人數。',
        'methods': dict(Counter(e['method'] for e in entries)),
        'villages': len(entries),
        'origins': sum(len(e['origins']) for e in entries),
        'registered_population': total,
        'entries': entries,
    }
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8'
    )
    print(json.dumps({k: v for k, v in report.items() if k != 'entries'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
