import json
import math
from pathlib import Path

import pytest

from app.daytime import (
    aggregate_od,
    allocate,
    apply_to_villages,
    catchment,
    circle_points,
    mean_net,
    regular_weekdays,
    station_key,
)

ROOT = Path(__file__).resolve().parent.parent
DAYTIME = ROOT / 'data/public/population/daytime-mrt-2026-10.json'


def test_station_key_normalises_names():
    assert station_key('台北車站') == station_key('臺北車站') == '臺北車'
    assert station_key('台北101/世貿') == '臺北101/世貿'
    assert station_key('松山機場站') == '松山機場'
    assert station_key('BL板橋') == station_key('Y板橋') == '板橋'
    assert station_key('O景安') == '景安'


def test_aggregate_counts_net_before_cutoff(tmp_path):
    path = tmp_path / 'od.csv'
    path.write_text(
        '\ufeff日期,時段,進站,出站,人次\n'
        '2026-10-05,08,A,B,100\n'
        '2026-10-05,13,B,A,30\n'
        '2026-10-05,17,B,A,70\n'  # after the cut-off: counts in totals only
        '2026-10-05,09,A,A,0\n',
        encoding='utf-8',
    )
    totals, net = aggregate_od(path, cutoff_hour=14)
    assert totals == {'2026-10-05': 200}
    assert net['2026-10-05'] == {'A': -70, 'B': 70}


def test_aggregate_rejects_unknown_header(tmp_path):
    path = tmp_path / 'od.csv'
    path.write_text('date,hour,from,to,n\n', encoding='utf-8')
    with pytest.raises(ValueError):
        aggregate_od(path)


def test_regular_weekdays_drop_weekends_and_low_days():
    totals = {
        '2026-10-05': 1000,  # Mon
        '2026-10-06': 1000,
        '2026-10-07': 1000,
        '2026-10-08': 1000,
        '2026-10-09': 500,  # Fri, holiday-like
        '2026-10-10': 900,  # Sat
    }
    kept, dropped, median = regular_weekdays(totals)
    assert kept == ['2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08']
    assert dropped == ['2026-10-09']
    assert median == 1000


def test_mean_net_averages_days():
    net = {'d1': {'A': 10, 'B': -10}, 'd2': {'A': 20, 'B': -20}}
    assert mean_net(net, ['d1', 'd2']) == {'A': 15, 'B': -15}


def test_circle_points_cover_the_circle_area():
    points = circle_points(25.0, 121.5, 500, step_m=25)
    # Each point stands for 25 m × 25 m; the total should be close to π r².
    assert abs(len(points) * 625 / (math.pi * 500**2) - 1) < 0.02


def _east_west_locate(lon0):
    """Village 'W' west of lon0, 'E' east of it; nothing north of 25.002 (outside the city)."""

    def locate(lon, lat):
        if lat > 25.002:
            return None
        return 'W' if lon < lon0 else 'E'

    return locate


def test_catchment_area_and_population_shares():
    lat, lon = 25.0, 121.5
    locate = _east_west_locate(lon)
    origins = [(25.0, 121.499, 'W', 300), (25.0, 121.501, 'E', 100), (25.0, 121.6, 'E', 999)]
    taipei, area, people, fallback = catchment(lat, lon, 500, locate, origins)
    assert 0.6 < taipei < 0.8  # the northern part of the circle is outside the city
    assert abs(area['W'] - 0.5) < 0.05 and abs(area['E'] - 0.5) < 0.05
    assert people == {'W': 0.75, 'E': 0.25}  # the far origin is outside the circle
    assert fallback is False
    _, area2, people2, fallback2 = catchment(lat, lon, 500, locate, [])
    assert fallback2 is True and people2 == area2


def test_allocate_splits_inflow_by_area_and_outflow_by_people():
    shares = {
        'In': (0.5, {'W': 0.5, 'E': 0.5}, {'W': 1.0}, False),
        'Out': (1.0, {'W': 0.5, 'E': 0.5}, {'W': 0.75, 'E': 0.25}, False),
    }
    delta = allocate({'In': 1000, 'Out': -400}, shares)
    # Inflow: half the circle is in the city, split by area. Outflow: split by residents.
    assert delta == {'W': 250 - 300, 'E': 250 - 100}


def test_apply_to_villages_floors_at_zero():
    villages = [
        {'boundary_code': '1', 'registered_population': 100},
        {'boundary_code': '2', 'registered_population': 5},
    ]
    rows, floored = apply_to_villages(villages, {'1': 15.4, '2': -15})
    assert [r['daytime_sensitivity_population'] for r in rows] == [115, 0]
    assert [r['metro_net_presence'] for r in rows] == [15, -15]
    assert floored == ['2']


@pytest.mark.skipif(not DAYTIME.exists(), reason='daytime table not built')
def test_daytime_table_is_consistent():
    data = json.loads(DAYTIME.read_text(encoding='utf-8'))
    assert len(data['villages']) == 456
    assert data['registered_population'] == 2_418_066
    assert '不是日間人口' in data['label']
    assert len(data['weekdays_used']) >= 15
    assert sum(r['registered_population'] for r in data['villages']) == 2_418_066
    for radius, variant in data['variants'].items():
        floored = set(variant['villages_floored_at_zero'])
        # What reaches Taipei villages equals each station's value times its in-city share.
        expected = sum(
            s['mean_net_presence'] * s['taipei_area_fraction'][radius] for s in data['stations']
        )
        allocated = sum(r[f'metro_net_presence_{radius}'] for r in data['villages'])
        assert abs(allocated - expected) <= 0.5 * len(data['villages'])
        for row in data['villages']:
            raw = row['registered_population'] + row[f'metro_net_presence_{radius}']
            if row['boundary_code'] not in floored:
                assert row[f'daytime_sensitivity_population_{radius}'] == raw
