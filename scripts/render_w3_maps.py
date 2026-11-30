"""Render the W3 walking-access maps (mean minutes to the nearest refuge destination).

Fixed class breaks (5, 10, 15, 20, 30, 45 minutes) so maps of different cases compare directly.
Uses the frame, district outlines and styling of ``render_w2_maps.py``.

Usage::

    python scripts/render_w3_maps.py --output-dir docs/figures
"""

import argparse
import csv
import json
import sys
from collections import Counter
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from render_w2_maps import (
    INK,
    LEGEND_X,
    MAP_TOP,
    POPULATION_SOURCE,
    RAMP,
    SURFACE,
    Frame,
    district_layer,
    frame_svg,
    scale_and_north,
)

from app.population import polygons, read_boundaries
from app.scenarios import destinations

BREAKS = (5, 10, 15, 20, 30, 45)
CASES = {
    'w3-refuge-minutes.svg': (
        'refuge_residential_walking',
        'refuge',
        False,
        '各里到最近立即避險目的地的平均步行時間',
    ),
    'w3-refuge-school-minutes.svg': (
        'refuge_with_school_grounds_residential_walking',
        'refuge_with_school_grounds',
        True,
        '敏感度：學校操場也算空曠處時的平均步行時間',
    ),
}


def colour(minutes):
    return RAMP[sum(minutes >= b for b in BREAKS)]


def render(features, frame, table, prefix, result, sites, title, schools):
    paths = []
    for feature in features:
        props = feature['properties']
        row = table[props['boundary_code']]
        minutes = float(row[f'{prefix}_mean_min'])
        within = float(row[f'{prefix}_within_15'])
        d = ' '.join(frame.path(r) for poly in polygons(feature['geometry']) for r in poly)
        tip = f'{props["district"]}{props["village"]}：平均 {minutes:.1f} 分鐘，15 分鐘內 {within:.0%}'
        paths.append(
            f'<path d="{d}" fill="{colour(minutes)}" fill-rule="evenodd">'
            f'<title>{escape(tip)}</title></path>'
        )
    outline, labels = district_layer(features, frame)
    marks = []
    for site in sites:
        if schools and site.get('facility_type') in ('學校', '大專校院'):
            continue  # 238 school dots would hide the map; they are in the legend count
        x, y = frame.point(site['lon'], site['lat'])
        marks.append(
            f'<path d="M{x:.1f},{y - 5:.1f}l5,8.5h-10z" fill="{INK}" stroke="{SURFACE}" '
            f'stroke-width="1.2"><title>{escape(site["name"])}</title></path>'
        )
    counts = Counter(
        colour(float(table[f['properties']['boundary_code']][f'{prefix}_mean_min']))
        for f in features
    )
    bounds = [0, *BREAKS, None]
    legend = [
        f'<text x="{LEGEND_X}" y="{MAP_TOP + 10}" font-weight="600">平均步行分鐘（1.2 m/s）</text>'
    ]
    for i, swatch in enumerate(RAMP):
        y = MAP_TOP + 28 + i * 30
        text = f'{bounds[i]}–{bounds[i + 1]} 分鐘' if bounds[i + 1] else f'{bounds[i]} 分鐘以上'
        legend.append(
            f'<rect x="{LEGEND_X}" y="{y}" width="18" height="18" rx="4" fill="{swatch}"/>'
            f'<text x="{LEGEND_X + 28}" y="{y + 14}">{escape(text)}（{counts[swatch]} 里）</text>'
        )
    city = result['city']
    shown = len(marks)
    legend.append(
        f'<path d="M{LEGEND_X + 9},{MAP_TOP + 246}l5,8.5h-10z" fill="{INK}"/>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 256}">目的地（圖上 {shown} 處）</text>'
    )
    notes = [
        (f'目的地共 {len(sites)} 處' + ('，學校未畫出' if schools else ''), MAP_TOP + 290),
        (f'5 分鐘內：{city["share_within_5"]:.1%} 人口', MAP_TOP + 320),
        (f'10 分鐘內：{city["share_within_10"]:.1%}', MAP_TOP + 342),
        (f'15 分鐘內：{city["share_within_15"]:.1%}', MAP_TOP + 364),
        (
            f'平均 {city["mean_minutes"]:.1f} 分鐘，P95 {city["p95_minutes"]:.1f} 分鐘',
            MAP_TOP + 386,
        ),
        ('起點：每里最多 10 個居住起點，', MAP_TOP + 416),
        ('依戶籍人口加權', MAP_TOP + 436),
        ('不含震後道路受損、擁擠與排隊', MAP_TOP + 466),
    ]
    body = (
        f'<g stroke="{SURFACE}" stroke-width="0.5" stroke-linejoin="round">{"".join(paths)}</g>'
        f'{outline}{"".join(marks)}{labels}{scale_and_north(frame)}'
    )
    return frame_svg(
        title,
        '從居住起點沿 OSM 步行路網走到最近的目的地；目的地是場所中心，不是入口。',
        body,
        ''.join(legend),
        notes,
        [
            POPULATION_SOURCE,
            '路網：OpenStreetMap（2026-07-15），© OpenStreetMap contributors，ODbL；'
            '目的地：教育局避難收容處所一覽表、公園處防災公園，21 處為人工審核 OSM 座標',
        ],
    )


SHARE_BREAKS = (0.05, 0.2, 0.4, 0.6, 0.8, 0.95)
SUPPLY_CASES = {
    'w3-shelter-unplaced.svg': ('shelter', '收容：避難比例 10% 時各里未安置的比例'),
    'w3-refuge-unplaced.svg': ('refuge', '立即避險：避難比例 10% 時各里未安置的比例'),
}


def render_unplaced(features, frame, table, scenario, result, sites, title):
    prefix = f'{scenario}_10pct_15min'

    def share(code):
        demand = float(table[code][f'{prefix}_demand'])
        return float(table[code][f'{prefix}_unplaced']) / demand if demand else 0.0

    def shade(value):
        return RAMP[sum(value >= b for b in SHARE_BREAKS)]

    paths = []
    for feature in features:
        props = feature['properties']
        code = props['boundary_code']
        value = share(code)
        row = table[code]
        tip = (
            f'{props["district"]}{props["village"]}：需求 {float(row[f"{prefix}_demand"]):,.0f} 人，'
            f'未安置 {float(row[f"{prefix}_unplaced"]):,.0f} 人（{value:.0%}）'
        )
        d = ' '.join(frame.path(r) for poly in polygons(feature['geometry']) for r in poly)
        paths.append(
            f'<path d="{d}" fill="{shade(value)}" fill-rule="evenodd">'
            f'<title>{escape(tip)}</title></path>'
        )
    outline, labels = district_layer(features, frame)
    marks = []
    for site in sites:
        x, y = frame.point(site['lon'], site['lat'])
        cap = f'{site["capacity"]:,} 人' if site.get('capacity') is not None else '容量未知'
        marks.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="{SURFACE}" stroke="{INK}" '
            f'stroke-width="1.2"><title>{escape(site["name"])}（{cap}）</title></circle>'
        )
    counts = Counter(shade(share(f['properties']['boundary_code'])) for f in features)
    bounds = [0, *SHARE_BREAKS, 1]
    legend = [f'<text x="{LEGEND_X}" y="{MAP_TOP + 10}" font-weight="600">未安置比例</text>']
    for i, swatch in enumerate(RAMP):
        y = MAP_TOP + 28 + i * 30
        text = f'{bounds[i]:.0%}–{bounds[i + 1]:.0%}（{counts[swatch]} 里）'
        legend.append(
            f'<rect x="{LEGEND_X}" y="{y}" width="18" height="18" rx="4" fill="{swatch}"/>'
            f'<text x="{LEGEND_X + 28}" y="{y + 14}">{escape(text)}</text>'
        )
    legend.append(
        f'<circle cx="{LEGEND_X + 9}" cy="{MAP_TOP + 251}" r="4" fill="{SURFACE}" '
        f'stroke="{INK}" stroke-width="1.5"/>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 256}">場所（{len(sites)} 處）</text>'
    )
    notes = [
        (f'需求 {result["demand"]:,} 人（戶籍人口 10%）', MAP_TOP + 290),
        (f'名冊容量 {result["capacity_open"]:,} 人', MAP_TOP + 312),
        (f'未安置 {result["unplaced"]:,} 人（{result["unplaced_share"]:.1%}）', MAP_TOP + 334),
        (f'滿額場所 {result["sites_full"]} 處', MAP_TOP + 356),
        ('分配：就近優先，步行 15 分鐘內，', MAP_TOP + 386),
        ('1.2 m/s；場所全部開設', MAP_TOP + 406),
        ('避難比例 30%、50% 時更高', MAP_TOP + 436),
        ('名冊容量不是即時空位', MAP_TOP + 458),
    ]
    body = (
        f'<g stroke="{SURFACE}" stroke-width="0.5" stroke-linejoin="round">{"".join(paths)}</g>'
        f'{outline}{"".join(marks)}{labels}{scale_and_north(frame)}'
    )
    return frame_svg(
        title,
        '依步行時間由近到遠把需求分到還有名冊容量的場所；15 分鐘內找不到位置的算未安置。',
        body,
        ''.join(legend),
        notes,
        [
            POPULATION_SOURCE,
            '路網：OpenStreetMap（2026-07-15），© OpenStreetMap contributors，ODbL；'
            '場所與容量：教育局避難收容處所一覽表、公園處防災公園',
        ],
    )


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output-dir', type=Path, default=root / 'docs/figures')
    args = parser.parse_args()
    features = read_boundaries()
    frame = Frame(features)
    with (root / 'docs/w3-access-villages.csv').open(encoding='utf-8-sig', newline='') as f:
        table = {r['boundary_code']: r for r in csv.DictReader(f)}
    report = json.loads((root / 'docs/w3-access.json').read_text(encoding='utf-8'))
    catalog = json.loads((root / 'data/public/catalog.json').read_text(encoding='utf-8'))
    for name, (prefix, set_key, schools, title) in CASES.items():
        result = next(
            r
            for r in report['results']
            if (r['destinations'], r['origins'], r['speed']) == (set_key, 'residential', 'walking')
        )
        sites = destinations(catalog, 'refuge', include_school_grounds=schools)['usable']
        svg = render(features, frame, table, prefix, result, sites, title, schools)
        (args.output_dir / name).write_text(svg, encoding='utf-8')
        print(args.output_dir / name)

    with (root / 'docs/w3-supply-villages.csv').open(encoding='utf-8-sig', newline='') as f:
        supply_table = {r['boundary_code']: r for r in csv.DictReader(f)}
    supply = json.loads((root / 'docs/w3-supply.json').read_text(encoding='utf-8'))
    for name, (scenario, title) in SUPPLY_CASES.items():
        result = next(
            r
            for r in supply['results']
            if (r['scenario'], r['evacuation_rate'], r['opening_rate'], r['speed'], r['limit_min'])
            == (scenario, 0.1, 1.0, 'walking', 15)
        )
        sites = destinations(catalog, scenario)['usable']
        svg = render_unplaced(features, frame, supply_table, scenario, result, sites, title)
        (args.output_dir / name).write_text(svg, encoding='utf-8')
        print(args.output_dir / name)


if __name__ == '__main__':
    main()
