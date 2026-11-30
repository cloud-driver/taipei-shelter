"""Build the metro daytime sensitivity table (see ``app/daytime.py`` for the rule).

Inputs are downloads kept in ``.local/``: one month of Taipei Metro hourly OD counts
(data.gov.tw 128506) and OSM subway stations (Overpass). The output is a small JSON with the
selected weekdays, each station's net presence and location, and one row per village.

Every station name in the OD file must match an OSM station; otherwise the script stops and
lists them, so no Taipei station is dropped silently.

Usage::

    python scripts/build_daytime.py --od .local/w2/mrt/od-202610.csv \\
        --stations .local/w2/osm-subway.json \\
        --output data/public/population/daytime-mrt-2026-10.json
"""

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.daytime import (
    BASE_RADIUS_M,
    CUTOFF_HOUR,
    GRID_STEP_M,
    RADII_M,
    WEEKDAY_FLOOR,
    aggregate_od,
    allocate,
    apply_to_villages,
    catchment,
    mean_net,
    regular_weekdays,
    station_key,
)
from app.origins import PolygonGrid
from app.population import POPULATION_DIR, STAT_MONTH, VillageIndex, read_boundaries, read_villages


def osm_stations(path: Path) -> dict[str, tuple[float, float]]:
    """Station key → mean (lat, lon) of the OSM metro station objects with that name."""
    data = json.loads(path.read_text(encoding='utf-8'))
    points = defaultdict(list)
    for element in data['elements']:
        tags = element.get('tags', {})
        centre = element.get('center', element)
        if 'lat' not in centre:
            continue
        # The OD file is Taipei Metro only; the airport MRT shares names such as 台北車站.
        network = tags.get('network', '') + tags.get('operator', '')
        if '桃園' in network or tags.get('station') == 'light_rail':
            continue
        for key in ('name', 'name:zh', 'alt_name', 'official_name'):
            for name in (tags.get(key) or '').split(';'):
                if name:
                    points[station_key(name)].append((centre['lat'], centre['lon']))
    return {
        k: (sum(p[0] for p in v) / len(v), sum(p[1] for p in v) / len(v)) for k, v in points.items()
    }


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--od', type=Path, required=True)
    parser.add_argument('--stations', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument(
        '--origins', type=Path, default=POPULATION_DIR / f'origins-{STAT_MONTH}.json'
    )
    args = parser.parse_args()

    day_totals, net = aggregate_od(args.od)
    days, dropped, median = regular_weekdays(day_totals)
    station_net = mean_net(net, days)

    located = osm_stations(args.stations)
    missing = sorted(s for s in station_net if station_key(s) not in located)
    if missing:
        raise SystemExit('OD stations without an OSM location: ' + '、'.join(missing))
    features = read_boundaries()
    index = VillageIndex(features)
    grid = PolygonGrid([(f['properties']['boundary_code'], f['geometry']) for f in features])
    origin_data = json.loads(args.origins.read_text(encoding='utf-8'))
    origins = [
        (o['lat'], o['lon'], e['boundary_code'], o['population'])
        for e in origin_data['entries']
        for o in e['origins']
    ]
    stations, shares = [], {r: {} for r in RADII_M}
    for name, value in station_net.items():
        lat, lon = located[station_key(name)]
        place = index.locate(lon, lat)
        entry = {
            'station': name,
            'lat': round(lat, 6),
            'lon': round(lon, 6),
            'in_taipei': place is not None,
            'district': place['district'] if place else None,
            'village': place['village'] if place else None,
            'mean_net_presence': round(value, 1),
            'taipei_area_fraction': {},
            'outflow_split_by_area': {},
        }
        for radius in RADII_M:
            share = catchment(lat, lon, radius, grid.find, origins)
            shares[radius][name] = share
            entry['taipei_area_fraction'][str(radius)] = round(share[0], 4)
            entry['outflow_split_by_area'][str(radius)] = value < 0 and share[0] > 0 and share[3]
        stations.append(entry)

    villages = read_villages()
    rows = [
        {
            'boundary_code': v['boundary_code'],
            'district': v['district'],
            'village': v['village'],
            'registered_population': v['registered_population'],
        }
        for v in villages
    ]
    variants = {}
    for radius in RADII_M:
        delta = allocate(station_net, shares[radius])
        result, floored = apply_to_villages(villages, delta)
        for row, extra in zip(rows, result, strict=True):
            row[f'metro_net_presence_{radius}'] = extra['metro_net_presence']
            row[f'daytime_sensitivity_population_{radius}'] = extra[
                'daytime_sensitivity_population'
            ]
        variants[str(radius)] = {
            'radius_m': radius,
            'allocated_to_taipei': round(sum(delta.values())),
            'daytime_sensitivity_population': sum(
                r[f'daytime_sensitivity_population_{radius}'] for r in rows
            ),
            'villages_floored_at_zero': floored,
            'villages_changed': sum(1 for c in delta if abs(delta[c]) >= 0.5),
        }
    registered = sum(r['registered_population'] for r in rows)
    taipei_net = sum(s['mean_net_presence'] for s in stations if s['in_taipei'])
    report = {
        'stat_month': STAT_MONTH,
        'label': '捷運淨流入敏感度（不是日間人口）',
        'source': {
            'dataset': '臺北捷運各站分時進出量統計（data.gov.tw 128506，臺北大眾捷運股份有限公司）',
            'license': '政府資料開放授權條款第 1 版',
            'file': args.od.name,
            'sha256': sha256(args.od),
            'stations': 'OpenStreetMap railway=station + station=subway，© OpenStreetMap contributors，ODbL',
            'origins': args.origins.name,
        },
        'rule': {
            'cutoff_hour': CUTOFF_HOUR,
            'weekday_floor_of_median': WEEKDAY_FLOOR,
            'weekday_median_ridership': median,
            'radii_m': list(RADII_M),
            'base_radius_m': BASE_RADIUS_M,
            'grid_step_m': GRID_STEP_M,
            'inflow_split': 'area',
            'outflow_split': 'residential population (origins), area if none in the circle',
            'taipei_share': 'share of catchment area inside a Taipei village',
        },
        'weekdays_used': days,
        'weekdays_dropped': dropped,
        'stations_total': len(stations),
        'stations_in_taipei': sum(s['in_taipei'] for s in stations),
        'taipei_stations_net_presence': round(taipei_net),
        'registered_population': registered,
        'variants': variants,
        'stations': sorted(stations, key=lambda s: -s['mean_net_presence']),
        'villages': rows,
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1) + '\n', 'utf-8')
    summary = {
        k: v for k, v in report.items() if k not in ('stations', 'villages', 'weekdays_used')
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
