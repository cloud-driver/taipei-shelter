"""Daytime sensitivity from Taipei Metro hourly origin–destination counts.

This is a **sensitivity case, not daytime population.** It only moves people who travel by
metro, and assumes each net arrival at a station by early afternoon is still near that station.
Bus, scooter, car and walking trips, and people who do not return by metro, are not counted.

Rule, kept simple so it can be checked by hand:

1. Use regular weekdays only: Monday–Friday whose total ridership is at least
   ``WEEKDAY_FLOOR`` of the median Monday–Friday total (drops holidays without a calendar).
2. For each station, net metro presence at ``CUTOFF_HOUR`` is
   Σ over hours before the cut-off of (exits − entries), averaged over those weekdays.
3. Each station's net presence is spread over a catchment circle (``RADII_M``; 500 m is the base
   case, 800 m the sensitivity), straight-line, with no distance decay:

   * the share that stays in Taipei City is the share of the circle's **area** inside a Taipei
     village (the rest, across the city line, is dropped); this applies to New Taipei stations
     too, so a border station's catchment inside Taipei counts;
   * a net **inflow** (people arriving for work or school) is split by **area** over the Taipei
     villages in the circle, because there is no workplace data;
   * a net **outflow** (residents leaving) is split by **residential population**, using the
     village start points (``origins-*.json``) inside the circle; with no start point inside,
     it falls back to area.
4. Daytime-sensitivity population = registered population + metro net presence, floored at 0
   (floored villages are reported).
"""

import csv
import math
import re
import statistics
from collections import defaultdict
from datetime import date

from .osm_graph import haversine

CUTOFF_HOUR = 14
WEEKDAY_FLOOR = 0.85
RADII_M = (500, 800)
BASE_RADIUS_M = 500
GRID_STEP_M = 25
METRES_PER_DEGREE_LAT = 111_320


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


def circle_points(lat: float, lon: float, radius_m: float, step_m: float = GRID_STEP_M):
    """Regular grid of (lat, lon) points inside a circle; each stands for step² of area."""
    points = []
    n = int(radius_m // step_m)
    cos_lat = math.cos(math.radians(lat))
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            dx, dy = i * step_m, j * step_m
            if dx * dx + dy * dy <= radius_m * radius_m:
                points.append(
                    (
                        lat + dy / METRES_PER_DEGREE_LAT,
                        lon + dx / (METRES_PER_DEGREE_LAT * cos_lat),
                    )
                )
    return points


def catchment(lat, lon, radius_m, locate, origins):
    """Shares of a station's catchment.

    ``locate(lon, lat)`` returns a village code or None (outside Taipei). ``origins`` is a list
    of ``(lat, lon, code, population)``. Returns ``(taipei_fraction, area_share, pop_share,
    pop_fallback)`` where the shares are dicts code → fraction summing to 1 over Taipei.
    """
    points = circle_points(lat, lon, radius_m)
    counts = defaultdict(int)
    for plat, plon in points:
        code = locate(plon, plat)
        if code is not None:
            counts[code] += 1
    inside = sum(counts.values())
    taipei_fraction = inside / len(points)
    area_share = {code: n / inside for code, n in counts.items()} if inside else {}
    people = defaultdict(float)
    for olat, olon, code, population in origins:
        if (
            abs(olat - lat) * METRES_PER_DEGREE_LAT <= radius_m
            and haversine(lat, lon, olat, olon) <= radius_m
        ):
            people[code] += population
    total = sum(people.values())
    if total > 0:
        return taipei_fraction, area_share, {c: v / total for c, v in people.items()}, False
    return taipei_fraction, area_share, dict(area_share), True


def allocate(station_net: dict[str, float], shares: dict[str, tuple]) -> dict[str, float]:
    """Village code → net metro presence, from each station's value and catchment shares."""
    delta = defaultdict(float)
    for station, value in station_net.items():
        taipei_fraction, area_share, pop_share, _ = shares[station]
        split = area_share if value >= 0 else pop_share
        for code, share in split.items():
            delta[code] += value * taipei_fraction * share
    return dict(delta)


def apply_to_villages(villages: list[dict], delta: dict[str, float]):
    """Registered population plus metro net presence per village, floored at zero."""
    rows, floored = [], []
    for v in villages:
        change = delta.get(v['boundary_code'], 0.0)
        raw = v['registered_population'] + change
        if raw < 0:
            floored.append(v['boundary_code'])
        rows.append(
            {
                'metro_net_presence': round(change),
                'daytime_sensitivity_population': max(0, round(raw)),
            }
        )
    return rows, floored
