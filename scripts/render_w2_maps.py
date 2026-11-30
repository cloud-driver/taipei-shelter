"""Render the W2 report maps as standalone SVG files.

Compared with the W1 sanity-check maps these add district outlines and names, rounded class
breaks, a scale bar, a north arrow and the data dates, plus a map of the residential start
points (``data/public/population/origins-2026-10.json``) that shows the allocation assumption.
Hovering a village or point in a browser shows its value.

Usage::

    python scripts/render_w2_maps.py --output-dir docs/figures
"""

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.origins import METHOD_RESIDENTIAL
from app.population import POPULATION_DIR, STAT_MONTH, polygons, read_boundaries, twd97_tm2
from app.scenarios import destinations

# Sequential blue ramp (dataviz reference palette steps 100–700) and categorical slots 1–2,
# validated with the dataviz palette script on the light surface.
RAMP = ('#cde2fb', '#9ec5f4', '#6da7ec', '#3987e5', '#256abf', '#184f95', '#0d366b')
SERIES_1 = '#2a78d6'
SERIES_2 = '#eb6834'
SURFACE = '#fcfcfb'
INK = '#1f1f1e'
MUTED = '#6b6b67'
BORDER = '#d9d9d6'
WIDTH, HEIGHT = 900, 860
MAP_LEFT, MAP_TOP, MAP_WIDTH, MAP_HEIGHT = 20, 96, 600, 700
LEGEND_X = 650
FONT = "system-ui, -apple-system, 'PingFang TC', 'Noto Sans TC', sans-serif"
POPULATION_SOURCE = '人口與里界：臺北市政府民政局（2026-10 各里人口數按年齡分、臺北市里界圖），政府資料開放授權條款第 1 版'


def nice(value: float, share: bool) -> float:
    """Round a class break to two significant figures (shares to 0.5 percentage points)."""
    if share:
        return round(value * 200) / 200
    if value <= 0:
        return 0
    digits = 2 - int(math.floor(math.log10(value))) - 1
    return round(value, digits)


class Frame:
    """Projects lon/lat to SVG pixels through TWD97 TM2 so distances are true to scale."""

    def __init__(self, features):
        xs, ys = [], []
        for feature in features:
            for rings in polygons(feature['geometry']):
                for lon, lat, *_ in rings[0]:
                    x, y = twd97_tm2(lon, lat)
                    xs.append(x)
                    ys.append(y)
        self.x0, self.y1 = min(xs), max(ys)
        self.scale = min(MAP_WIDTH / (max(xs) - self.x0), MAP_HEIGHT / (self.y1 - min(ys)))

    def point(self, lon, lat):
        x, y = twd97_tm2(lon, lat)
        return MAP_LEFT + (x - self.x0) * self.scale, MAP_TOP + (self.y1 - y) * self.scale

    def path(self, ring):
        kept = []
        for x, y in (self.point(lon, lat) for lon, lat, *_ in ring):
            if not kept or abs(x - kept[-1][0]) + abs(y - kept[-1][1]) >= 0.5:
                kept.append((x, y))
        return 'M' + 'L'.join(f'{x:.1f},{y:.1f}' for x, y in kept) + 'Z'


def district_layer(features, frame):
    """District outlines = village edges not shared by two villages of the same district."""
    counts = defaultdict(Counter)
    for feature in features:
        district = feature['properties']['district']
        for rings in polygons(feature['geometry']):
            for ring in rings:
                pts = [(round(p[0], 6), round(p[1], 6)) for p in ring]
                for a, b in zip(pts, pts[1:], strict=False):
                    counts[district][tuple(sorted((a, b)))] += 1
    segments = []
    for edges in counts.values():
        for (a, b), n in edges.items():
            if n == 1:
                (x1, y1), (x2, y2) = frame.point(*a), frame.point(*b)
                segments.append(f'M{x1:.1f},{y1:.1f}L{x2:.1f},{y2:.1f}')
    outline = (
        f'<path d="{"".join(segments)}" fill="none" stroke="{INK}" stroke-width="1.2" '
        'stroke-linecap="round" opacity="0.85"/>'
    )
    centres = defaultdict(lambda: [0.0, 0.0, 0.0])
    for feature in features:
        props = feature['properties']
        ring = max((r[0] for r in polygons(feature['geometry'])), key=len)
        x, y = frame.point(sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring))
        c = centres[props['district']]
        c[0] += x * props['area_km2']
        c[1] += y * props['area_km2']
        c[2] += props['area_km2']
    labels = ''.join(
        f'<text x="{x / w:.1f}" y="{y / w:.1f}" text-anchor="middle" font-size="13" '
        f'font-weight="600" fill="{INK}" stroke="{SURFACE}" stroke-width="3" '
        f'paint-order="stroke">{escape(d)}</text>'
        for d, (x, y, w) in centres.items()
    )
    return outline, labels


def scale_and_north(frame):
    metres = 2000
    px = metres * frame.scale
    x, y = MAP_LEFT + 10, MAP_TOP + MAP_HEIGHT - 10
    return (
        f'<g fill="{MUTED}" font-size="11">'
        f'<rect x="{x}" y="{y - 6}" width="{px:.1f}" height="4" fill="{INK}"/>'
        f'<text x="{x}" y="{y - 12}">0</text>'
        f'<text x="{x + px:.1f}" y="{y - 12}" text-anchor="middle">2 km</text>'
        f'<path d="M{MAP_LEFT + MAP_WIDTH - 20},{MAP_TOP + 30}l8,22h-16z" fill="{INK}"/>'
        f'<text x="{MAP_LEFT + MAP_WIDTH - 20}" y="{MAP_TOP + 22}" text-anchor="middle">北</text>'
        '</g>'
    )


def frame_svg(title, subtitle, body, legend, notes, sources):
    note_svg = ''.join(
        f'<text x="{LEGEND_X}" y="{y}" fill="{MUTED}" font-size="12">{escape(n)}</text>'
        for n, y in notes
    )
    source_svg = ''.join(
        f'<text x="20" y="{HEIGHT - 40 + i * 16}" fill="{MUTED}" font-size="11">{escape(s)}</text>'
        for i, s in enumerate(sources)
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" '
        f'font-family="{FONT}" font-size="13" fill="{INK}">'
        f'<rect width="100%" height="100%" fill="{SURFACE}"/>'
        f'<text x="20" y="40" font-size="21" font-weight="600">{escape(title)}</text>'
        f'<text x="20" y="66" fill="{MUTED}">{escape(subtitle)}</text>'
        f'{body}{legend}{note_svg}{source_svg}</svg>\n'
    )


def choropleth(features, frame, field, title, unit, share):
    values = sorted(f['properties'][field] for f in features)
    breaks = [nice(values[round(len(values) * i / len(RAMP))], share) for i in range(1, len(RAMP))]
    fmt = (lambda v: f'{v:.1%}') if share else (lambda v: f'{v:,.0f}')

    def colour(v):
        return RAMP[sum(v >= b for b in breaks)]

    paths = []
    for feature in features:
        props = feature['properties']
        d = ' '.join(frame.path(r) for poly in polygons(feature['geometry']) for r in poly)
        label = f'{props["district"]}{props["village"]}：{fmt(props[field])}{unit}'
        paths.append(
            f'<path d="{d}" fill="{colour(props[field])}" fill-rule="evenodd">'
            f'<title>{escape(label)}</title></path>'
        )
    outline, labels = district_layer(features, frame)
    bounds = [values[0], *breaks, values[-1]]
    counts = Counter(colour(v) for v in values)
    legend = [
        f'<text x="{LEGEND_X}" y="{MAP_TOP + 10}" font-weight="600">{escape(unit.strip() or "比例")}</text>'
    ]
    for i, swatch in enumerate(RAMP):
        y = MAP_TOP + 28 + i * 30
        lo, hi = bounds[i], bounds[i + 1]
        text = f'{fmt(lo)} – {fmt(hi)}（{counts[swatch]} 里）'
        legend.append(
            f'<rect x="{LEGEND_X}" y="{y}" width="18" height="18" rx="4" fill="{swatch}"/>'
            f'<text x="{LEGEND_X + 28}" y="{y + 14}">{escape(text)}</text>'
        )
    by_value = sorted(features, key=lambda f: f['properties'][field])
    top, low = by_value[-1]['properties'], by_value[0]['properties']
    notes = [
        (f'最高：{top["district"]}{top["village"]} {fmt(top[field])}', MAP_TOP + 260),
        (f'最低：{low["district"]}{low["village"]} {fmt(low[field])}', MAP_TOP + 282),
        ('分級：七分位，界線四捨五入', MAP_TOP + 312),
        ('粗線為行政區界', MAP_TOP + 334),
    ]
    body = (
        f'<g stroke="{SURFACE}" stroke-width="0.5" stroke-linejoin="round">{"".join(paths)}</g>'
        f'{outline}{labels}{scale_and_north(frame)}'
    )
    return frame_svg(
        title,
        f'{STAT_MONTH} 戶籍人口，456 里。戶籍人口不是日間在場人口，也不是避難需求。',
        body,
        ''.join(legend),
        notes,
        [POPULATION_SOURCE, '投影：TWD97 TM2（EPSG:3826）'],
    )


def origins_map(features, frame, origins, refuge_sites, unlocated):
    villages = ''.join(
        f'<path d="{" ".join(frame.path(r) for poly in polygons(f["geometry"]) for r in poly)}" '
        f'fill="#f0f0ee" fill-rule="evenodd"/>'
        for f in features
    )
    outline, labels = district_layer(features, frame)
    dots = []
    for entry in origins['entries']:
        residential = entry['method'] == METHOD_RESIDENTIAL
        for o in entry['origins']:
            x, y = frame.point(o['lon'], o['lat'])
            tip = escape(f'{entry["district"]}{entry["village"]}：{o["population"]:,} 人')
            if residential:
                dots.append(
                    f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.2" fill="{SERIES_1}">'
                    f'<title>{tip}</title></circle>'
                )
            else:
                dots.append(
                    f'<rect x="{x - 2:.1f}" y="{y - 2:.1f}" width="4" height="4" '
                    f'fill="{SERIES_2}"><title>{tip}（里內無 OSM 住宅區）</title></rect>'
                )
    marks = []
    for site in refuge_sites:
        x, y = frame.point(site['lon'], site['lat'])
        cap = f'{site["capacity"]:,} 人' if site.get('capacity') is not None else '容量未知'
        marks.append(
            f'<path d="M{x:.1f},{y - 6:.1f}l6,10h-12z" fill="{INK}" stroke="{SURFACE}" '
            f'stroke-width="1.5"><title>{escape(site["name"])}（{cap}）</title></path>'
        )
    methods = Counter(e['method'] for e in origins['entries'])
    reviewed = sum(s.get('coordinate_source') == 'osm_reviewed' for s in refuge_sites)
    residential_count = sum(
        len(e['origins']) for e in origins['entries'] if e['method'] == METHOD_RESIDENTIAL
    )
    fallback_count = origins['origins'] - residential_count
    fallback_villages = len(origins['entries']) - methods[METHOD_RESIDENTIAL]
    legend = (
        f'<text x="{LEGEND_X}" y="{MAP_TOP + 10}" font-weight="600">圖例</text>'
        f'<circle cx="{LEGEND_X + 9}" cy="{MAP_TOP + 37}" r="4" fill="{SERIES_1}"/>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 42}">住宅區內的路網節點</text>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 60}" fill="{MUTED}" font-size="12">'
        f'{methods[METHOD_RESIDENTIAL]} 里，{residential_count:,} 點</text>'
        f'<rect x="{LEGEND_X + 5}" y="{MAP_TOP + 79}" width="8" height="8" fill="{SERIES_2}"/>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 88}">里內沒有住宅區，改用路網節點</text>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 106}" fill="{MUTED}" font-size="12">'
        f'{fallback_villages} 里，{fallback_count:,} 點</text>'
        f'<path d="M{LEGEND_X + 9},{MAP_TOP + 122}l6,10h-12z" fill="{INK}"/>'
        f'<text x="{LEGEND_X + 28}" y="{MAP_TOP + 134}">立即避險目的地（{len(refuge_sites)} 處）</text>'
    )
    notes = [
        (f'每里最多 {origins["max_origins_per_village"]} 個起點，', MAP_TOP + 184),
        ('取自 OSM 步行路網節點，以最遠點', MAP_TOP + 204),
        ('抽樣分散在里內。每點平均分到該里', MAP_TOP + 224),
        ('戶籍人口（整數，總數不變）。', MAP_TOP + 244),
        ('橘色集中在市中心：OSM 在這些里', MAP_TOP + 274),
        ('很少標住宅區，是圖資缺口，', MAP_TOP + 294),
        ('不代表沒人住。', MAP_TOP + 314),
        ('W3 會和「全用路網節點」的版本並列。', MAP_TOP + 344),
    ]
    body = (
        f'{villages}<g>{"".join(dots)}</g>{outline}{"".join(marks)}{labels}{scale_and_north(frame)}'
    )
    return frame_svg(
        '臺北市各里居住起點與立即避險目的地',
        f'{origins["villages"]} 里、{origins["origins"]:,} 個起點，分配 {origins["registered_population"]:,} 人（{STAT_MONTH} 戶籍）',
        body,
        legend,
        notes,
        [
            POPULATION_SOURCE,
            f'起點：OpenStreetMap 步行路網（{origins["walking_graph_timestamp"][:10]}）與住宅區 landuse=residential'
            f'（{origins["residential_osm_timestamp"][:10]}），© OpenStreetMap contributors，ODbL',
            '目的地：教育局避難收容處所一覽表、公園處防災公園（2026-10-21 快照），'
            f'其中 {reviewed} 處為人工審核的 OSM 座標；{unlocated} 處沒有座標，未畫出',
        ],
    )


def daytime_map(features, frame, daytime):
    """Proportional symbols at Taipei stations: net metro presence at the cut-off hour."""
    villages = ''.join(
        f'<path d="{" ".join(frame.path(r) for poly in polygons(f["geometry"]) for r in poly)}" '
        f'fill="#f0f0ee" fill-rule="evenodd"/>'
        for f in features
    )
    outline, labels = district_layer(features, frame)
    stations = [s for s in daytime['stations'] if s['in_taipei']]
    largest = max(abs(s['mean_net_presence']) for s in stations)
    max_radius = 26

    def radius(value):
        return max_radius * math.sqrt(abs(value) / largest)

    marks = []
    for s in sorted(stations, key=lambda s: -abs(s['mean_net_presence'])):
        x, y = frame.point(s['lon'], s['lat'])
        value = s['mean_net_presence']
        tip = escape(f'{s["station"]}（{s["district"]}{s["village"]}）：{value:+,.0f} 人')
        if value >= 0:
            style = f'fill="{SERIES_1}" fill-opacity="0.75" stroke="{SURFACE}" stroke-width="1"'
        else:
            style = f'fill="none" stroke="{SERIES_2}" stroke-width="2"'
        marks.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius(value):.1f}" {style}>'
            f'<title>{tip}</title></circle>'
        )
    top_in = max(stations, key=lambda s: s['mean_net_presence'])
    top_out = min(stations, key=lambda s: s['mean_net_presence'])
    sample = [20_000, 5_000]
    legend = [
        f'<text x="{LEGEND_X}" y="{MAP_TOP + 10}" font-weight="600">'
        f'{daytime["rule"]["cutoff_hour"]}:00 前淨流入（平日平均）</text>',
        f'<circle cx="{LEGEND_X + 12}" cy="{MAP_TOP + 38}" r="8" fill="{SERIES_1}" '
        'fill-opacity="0.75"/>',
        f'<text x="{LEGEND_X + 30}" y="{MAP_TOP + 43}">出站多於進站（流入）</text>',
        f'<circle cx="{LEGEND_X + 12}" cy="{MAP_TOP + 66}" r="8" fill="none" '
        f'stroke="{SERIES_2}" stroke-width="2"/>',
        f'<text x="{LEGEND_X + 30}" y="{MAP_TOP + 71}">進站多於出站（流出）</text>',
    ]
    y = MAP_TOP + 100
    for value in sample:
        r = radius(value)
        legend.append(
            f'<circle cx="{LEGEND_X + max_radius}" cy="{y + r:.1f}" r="{r:.1f}" fill="none" '
            f'stroke="{MUTED}"/><text x="{LEGEND_X + 2 * max_radius + 12}" y="{y + r + 4:.1f}" '
            f'fill="{MUTED}">{value:,.0f} 人</text>'
        )
        y += 2 * r + 10
    notes = [
        (f'臺北市內 {len(stations)} 站', y + 20),
        (f'市內各站合計 {daytime["taipei_stations_net_presence"]:+,} 人', y + 42),
        (f'最多流入：{top_in["station"]} {top_in["mean_net_presence"]:+,.0f}', y + 72),
        (f'最多流出：{top_out["station"]} {top_out["mean_net_presence"]:+,.0f}', y + 94),
        (
            f'平日 {len(daytime["weekdays_used"])} 天（剔除低運量平日 {len(daytime["weekdays_dropped"])} 天）',
            y + 124,
        ),
        ('分給各里：半徑 500 m 內，流入依面積、', y + 154),
        ('流出依居住人口（另算 800 m）', y + 176),
        ('只算搭捷運的人，不是日間人口', y + 206),
    ]
    body = f'{villages}{outline}<g>{"".join(marks)}</g>{labels}{scale_and_north(frame)}'
    return frame_svg(
        '捷運淨流入敏感度（2026-10 平日）',
        '每站 14:00 前「出站－進站」的平日平均。只反映捷運，不是日間在場人口。',
        body,
        ''.join(legend),
        notes,
        [
            '捷運：臺北捷運各站分時進出量統計（臺北大眾捷運股份有限公司，data.gov.tw 128506），'
            '政府資料開放授權條款第 1 版',
            '車站位置：OpenStreetMap（2026-11-30），© OpenStreetMap contributors，ODbL；'
            + POPULATION_SOURCE.split('，政府')[0],
        ],
    )


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output-dir', type=Path, default=root / 'docs/figures')
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    features = read_boundaries()
    frame = Frame(features)
    outputs = {
        'w2-density.svg': choropleth(
            features, frame, 'people_per_km2', '臺北市各里戶籍人口密度', ' 人／km²', share=False
        ),
        'w2-senior-share.svg': choropleth(
            features, frame, 'share_65_plus', '臺北市各里 65 歲以上人口比例', '', share=True
        ),
    }
    origins = json.loads((POPULATION_DIR / f'origins-{STAT_MONTH}.json').read_text('utf-8'))
    catalog = json.loads((root / 'data/public/catalog.json').read_text(encoding='utf-8'))
    refuge = destinations(catalog, 'refuge')
    unlocated = sum(e['reason'] == 'unlocated' for e in refuge['excluded'])
    outputs['w2-origins.svg'] = origins_map(features, frame, origins, refuge['usable'], unlocated)
    daytime_path = POPULATION_DIR / f'daytime-mrt-{STAT_MONTH}.json'
    if daytime_path.exists():
        daytime = json.loads(daytime_path.read_text('utf-8'))
        outputs['w2-daytime-mrt.svg'] = daytime_map(features, frame, daytime)
    for name, svg in outputs.items():
        (args.output_dir / name).write_text(svg, encoding='utf-8')
        print(args.output_dir / name)


if __name__ == '__main__':
    main()
