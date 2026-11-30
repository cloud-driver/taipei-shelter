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
    CUTOFF_HOUR,
    WEEKDAY_FLOOR,
    aggregate_od,
    apply_to_villages,
    mean_net,
    regular_weekdays,
    station_key,
)
from app.population import STAT_MONTH, VillageIndex, read_boundaries, read_villages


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
    args = parser.parse_args()

    day_totals, net = aggregate_od(args.od)
    days, dropped, median = regular_weekdays(day_totals)
    station_net = mean_net(net, days)

    located = osm_stations(args.stations)
    missing = sorted(s for s in station_net if station_key(s) not in located)
    if missing:
        raise SystemExit('OD stations without an OSM location: ' + '、'.join(missing))
    index = VillageIndex(read_boundaries())
    stations, station_village = [], {}
    for name, value in station_net.items():
        lat, lon = located[station_key(name)]
        place = index.locate(lon, lat)
        station_village[name] = place['boundary_code'] if place else None
        stations.append(
            {
                'station': name,
                'lat': round(lat, 6),
                'lon': round(lon, 6),
                'in_taipei': place is not None,
                'district': place['district'] if place else None,
                'village': place['village'] if place else None,
                'mean_net_presence': round(value, 1),
            }
        )

    villages = read_villages()
    rows, floored = apply_to_villages(villages, station_net, station_village)
    registered = sum(r['registered_population'] for r in rows)
    daytime = sum(r['daytime_sensitivity_population'] for r in rows)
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
        },
        'rule': {
            'cutoff_hour': CUTOFF_HOUR,
            'weekday_floor_of_median': WEEKDAY_FLOOR,
            'weekday_median_ridership': median,
        },
        'weekdays_used': days,
        'weekdays_dropped': dropped,
        'stations_total': len(stations),
        'stations_in_taipei': sum(s['in_taipei'] for s in stations),
        'taipei_metro_net_presence': round(taipei_net),
        'registered_population': registered,
        'daytime_sensitivity_population': daytime,
        'villages_floored_at_zero': floored,
        'stations': sorted(stations, key=lambda s: -s['mean_net_presence']),
        'villages': rows,
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=1) + '\n', 'utf-8')
    summary = {k: v for k, v in report.items() if k not in ('stations', 'villages')}
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
