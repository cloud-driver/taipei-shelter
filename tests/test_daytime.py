import json
from pathlib import Path

import pytest

from app.daytime import aggregate_od, apply_to_villages, mean_net, regular_weekdays, station_key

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


def test_mean_net_and_village_application():
    net = {'d1': {'A': 10, 'B': -10}, 'd2': {'A': 20, 'B': -20}}
    station_net = mean_net(net, ['d1', 'd2'])
    assert station_net == {'A': 15, 'B': -15}
    villages = [
        {'boundary_code': '1', 'district': 'D', 'village': '甲', 'registered_population': 100},
        {'boundary_code': '2', 'district': 'D', 'village': '乙', 'registered_population': 5},
    ]
    rows, floored = apply_to_villages(
        villages, {'A': 15, 'B': -15, 'Outside': 999}, {'A': '1', 'B': '2', 'Outside': None}
    )
    assert [r['daytime_sensitivity_population'] for r in rows] == [115, 0]
    assert floored == ['2']


@pytest.mark.skipif(not DAYTIME.exists(), reason='daytime table not built')
def test_daytime_table_is_consistent():
    data = json.loads(DAYTIME.read_text(encoding='utf-8'))
    assert len(data['villages']) == 456
    assert data['registered_population'] == 2_418_066
    assert '不是日間人口' in data['label']
    assert len(data['weekdays_used']) >= 15
    assert sum(r['registered_population'] for r in data['villages']) == 2_418_066
    floored = set(data['villages_floored_at_zero'])
    for row in data['villages']:
        raw = row['registered_population'] + row['metro_net_presence']
        if row['boundary_code'] not in floored:
            assert abs(row['daytime_sensitivity_population'] - raw) <= 1
