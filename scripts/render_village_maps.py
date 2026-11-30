"""Render quick sanity-check choropleths of the 2026-10 village table as standalone SVG files.

These are W1 checks (does every village draw, are the extremes plausible), not final figures.
Classes are septiles so each colour step holds about the same number of villages; hovering a
village in a browser shows its name and value.

Usage::

    python scripts/render_village_maps.py --output-dir docs/figures
"""

import argparse
import sys
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.population import polygons, read_boundaries, twd97_tm2

# Sequential blue ramp, light → dark (dataviz reference palette steps 100–700).
RAMP = ('#cde2fb', '#9ec5f4', '#6da7ec', '#3987e5', '#256abf', '#184f95', '#0d366b')
SURFACE = '#fcfcfb'
INK = '#1f1f1e'
MUTED = '#6b6b67'
WIDTH = 760
MAP_HEIGHT = 820
LEGEND_WIDTH = 230

MAPS = {
    'density': {
        'field': 'people_per_km2',
        'title': '臺北市各里戶籍人口密度',
        'unit': '人／km²',
        'format': lambda v: f'{v:,.0f}',
    },
    'senior-share': {
        'field': 'share_65_plus',
        'title': '臺北市各里 65 歲以上人口比例',
        'unit': '',
        'format': lambda v: f'{v:.1%}',
    },
}


def septile_breaks(values):
    ordered = sorted(values)
    return [ordered[round(len(ordered) * i / len(RAMP))] for i in range(1, len(RAMP))]


def colour(value, breaks):
    return RAMP[sum(value >= b for b in breaks)]


def render(features, spec):
    projected = []
    for feature in features:
        rings = [
            [twd97_tm2(lon, lat) for lon, lat, *_ in ring]
            for poly in polygons(feature['geometry'])
            for ring in poly
        ]
        projected.append((feature['properties'], rings))
    xs = [x for _, rings in projected for ring in rings for x, _ in ring]
    ys = [y for _, rings in projected for ring in rings for _, y in ring]
    scale = min(
        (WIDTH - LEGEND_WIDTH - 40) / (max(xs) - min(xs)), (MAP_HEIGHT - 120) / (max(ys) - min(ys))
    )

    def point(x, y):
        return 20 + (x - min(xs)) * scale, 90 + (max(ys) - y) * scale

    def path(ring):
        # Drop vertices within 0.5px of the last kept one; invisible at this size, ~3× smaller.
        kept = []
        for x, y in (point(*p) for p in ring):
            if not kept or abs(x - kept[-1][0]) + abs(y - kept[-1][1]) >= 0.5:
                kept.append((x, y))
        return 'M' + 'L'.join(f'{x:.1f},{y:.1f}' for x, y in kept) + 'Z'

    values = [p[spec['field']] for p, _ in projected]
    breaks = septile_breaks(values)
    paths = []
    for props, rings in projected:
        d = ' '.join(path(ring) for ring in rings)
        value = props[spec['field']]
        label = f'{props["district"]}{props["village"]}：{spec["format"](value)} {spec["unit"]}'
        paths.append(
            f'<path d="{d}" fill="{colour(value, breaks)}" fill-rule="evenodd">'
            f'<title>{escape(label)}</title></path>'
        )
    bounds = [min(values), *breaks, max(values)]
    legend = []
    for i, swatch in enumerate(RAMP):
        y = 120 + i * 30
        text = f'{spec["format"](bounds[i])} – {spec["format"](bounds[i + 1])}'
        legend.append(
            f'<rect x="{WIDTH - LEGEND_WIDTH}" y="{y}" width="18" height="18" rx="4" fill="{swatch}"/>'
            f'<text x="{WIDTH - LEGEND_WIDTH + 28}" y="{y + 14}">{escape(text)}</text>'
        )
    top = max(projected, key=lambda item: item[0][spec['field']])[0]
    low = min(projected, key=lambda item: item[0][spec['field']])[0]
    notes = [
        f'最高：{top["district"]}{top["village"]} {spec["format"](top[spec["field"]])}',
        f'最低：{low["district"]}{low["village"]} {spec["format"](low[spec["field"]])}',
        '每一色階約 65 里（七分位）',
    ]
    note_svg = ''.join(
        f'<text x="{WIDTH - LEGEND_WIDTH}" y="{360 + i * 22}" fill="{MUTED}">{escape(n)}</text>'
        for i, n in enumerate(notes)
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {MAP_HEIGHT}" '
        f"font-family=\"system-ui, -apple-system, 'PingFang TC', 'Noto Sans TC', sans-serif\" "
        f'font-size="13" fill="{INK}">'
        f'<rect width="100%" height="100%" fill="{SURFACE}"/>'
        f'<text x="20" y="40" font-size="20" font-weight="600">{escape(spec["title"])}</text>'
        f'<text x="20" y="64" fill="{MUTED}">2026-10 戶籍人口，456 里；不是日間人口或避難需求</text>'
        f'<g stroke="{SURFACE}" stroke-width="0.6" stroke-linejoin="round">{"".join(paths)}</g>'
        f'<text x="{WIDTH - LEGEND_WIDTH}" y="104" font-weight="600">{escape(spec["unit"] or "比例")}</text>'
        f'{"".join(legend)}{note_svg}'
        f'<text x="20" y="{MAP_HEIGHT - 16}" fill="{MUTED}" font-size="11">'
        '資料：臺北市政府民政局 各里人口數按年齡分、臺北市里界圖（政府資料開放授權條款第 1 版）</text>'
        '</svg>\n'
    )


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output-dir', type=Path, default=root / 'docs/figures')
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    features = read_boundaries()
    for name, spec in MAPS.items():
        path = args.output_dir / f'w1-{name}.svg'
        path.write_text(render(features, spec), encoding='utf-8')
        print(path)


if __name__ == '__main__':
    main()
