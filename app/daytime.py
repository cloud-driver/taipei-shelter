"""Daytime sensitivity from Taipei Metro hourly origin–destination counts.

This is a **sensitivity case, not daytime population.** It only moves people who travel by
metro, and assumes each net arrival at a station by early afternoon is still near that station.
Bus, scooter, car and walking trips, and people who do not return by metro, are not counted.

Rule, kept simple so it can be checked by hand:

1. Use regular weekdays only: Monday–Friday whose total ridership is at least
   ``WEEKDAY_FLOOR`` of the median Monday–Friday total (drops holidays without a calendar).
2. For each station, net metro presence at ``CUTOFF_HOUR`` is
   Σ over hours before the cut-off of (exits − entries), averaged over those weekdays.
3. Only stations inside Taipei City count; each adds its net presence to the village (里) its
   location falls in. Flows to and from New Taipei stations are what make the city total move.
4. Daytime-sensitivity population = registered population + metro net presence, floored at 0
   (floored villages are reported).
"""

import csv
import re
import statistics
from collections import defaultdict
from datetime import date

CUTOFF_HOUR = 14
WEEKDAY_FLOOR = 0.85


def station_key(name: str) -> str:
    """Normalise a station name across sources: 台→臺, drop a line-code prefix the OD file uses
    at interchanges (BL板橋, Y板橋, G大坪林, O景安), a trailing 站 and spaces."""
    value = re.sub(r'\s+', '', name).replace('台', '臺')
    value = re.sub(r'^[A-Z]{1,2}(?=[\u4e00-\u9fff])', '', value)
    value = re.sub(r'(捷運)?(站)$', '', value)
    return re.sub(r'^捷運', '', value)


def aggregate_od(path, cutoff_hour: int = CUTOFF_HOUR):
    """Stream the OD CSV once; return per-day totals and per-day per-station net before cutoff.

    Returns ``(day_totals, net)`` where ``net[day][station] = exits − entries`` summed over hours
    ``< cutoff_hour``.
    """
    day_totals = defaultdict(int)
    net = defaultdict(lambda: defaultdict(int))
    with open(path, encoding='utf-8-sig', newline='') as f:
        reader = csv.reader(f)
        header = next(reader)
        if header[:5] != ['日期', '時段', '進站', '出站', '人次']:
            raise ValueError(f'Unexpected OD header: {header}')
        for day, hour, origin, destination, count in reader:
            n = int(count)
            if not n:
                continue
            day_totals[day] += n
            if int(hour) < cutoff_hour:
                by_station = net[day]
                by_station[origin] -= n
                by_station[destination] += n
    return dict(day_totals), {d: dict(s) for d, s in net.items()}


def regular_weekdays(day_totals: dict[str, int], floor: float = WEEKDAY_FLOOR):
    """Monday–Friday dates whose ridership is at least ``floor`` × the weekday median."""
    weekdays = {d: t for d, t in day_totals.items() if date.fromisoformat(d).weekday() < 5}
    median = statistics.median(weekdays.values())
    kept = sorted(d for d, t in weekdays.items() if t >= floor * median)
    dropped = sorted(d for d in weekdays if d not in kept)
    return kept, dropped, median


def mean_net(net: dict, days: list[str]) -> dict[str, float]:
    stations = {s for d in days for s in net.get(d, {})}
    return {s: sum(net.get(d, {}).get(s, 0) for d in days) / len(days) for s in sorted(stations)}


def apply_to_villages(villages: list[dict], station_net: dict[str, float], station_village):
    """Add each Taipei station's net presence to its village; floor results at zero.

    ``station_village`` maps a station name to a village boundary code, or None when the
    station is outside Taipei City (its flow is ignored).
    """
    delta = defaultdict(float)
    for station, value in station_net.items():
        code = station_village.get(station)
        if code is not None:
            delta[code] += value
    rows, floored = [], []
    for v in villages:
        change = delta.get(v['boundary_code'], 0.0)
        raw = v['registered_population'] + change
        if raw < 0:
            floored.append(v['boundary_code'])
        rows.append(
            {
                'boundary_code': v['boundary_code'],
                'district': v['district'],
                'village': v['village'],
                'registered_population': v['registered_population'],
                'metro_net_presence': round(change),
                'daytime_sensitivity_population': max(0, round(raw)),
            }
        )
    return rows, floored
