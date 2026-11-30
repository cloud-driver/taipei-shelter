"""List OpenStreetMap candidates for earthquake refuge sites that have no coordinates.

This only proposes candidates for a person to review; it never writes coordinates into the
catalog. Confirmed choices go to ``data/public/reviewed-coordinates.json`` and are applied when
the catalog is rebuilt, so a rerun after review lists only the sites still without coordinates. Each candidate carries the evidence a reviewer needs: the OSM object and tags, how the
name matched, its area, a representative point inside the polygon, and whether that point falls
in the district and village(s) the registry lists.

Input is a raw Overpass response (``out tags geom``) of named parks and green spaces, kept in
``.local/`` because it is a download, not part of the snapshot.

Usage::

    python scripts/match_osm_parks.py --osm .local/w2/osm-parks.json \\
        --output docs/w2-park-candidates.json
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.osm_areas import outer_rings
from app.osm_graph import haversine
from app.population import VillageIndex, contains, read_boundaries, twd97_tm2
from app.public_data import canonical_name
from app.scenarios import destinations

NAME_KEYS = ('name', 'name:zh', 'name:zh-Hant', 'alt_name', 'old_name', 'official_name')
_NUMERALS = dict(zip('一二三四五六七八九', '123456789', strict=True))
MATCH_ORDER = {'exact': 0, 'core': 1, 'partial': 2, 'subsequence': 3}


def core_name(name: str) -> str:
    """Name without bracketed notes, whitespace and a trailing 公園/綠地 (美崙公園 → 美崙)."""
    value = canonical_name(name.replace('\n', ''))
    # 景勤一號公園 and 景勤1號公園 are the same name.
    value = re.sub('([一二三四五六七八九])號', lambda m: _NUMERALS[m.group(1)] + '號', value)
    return re.sub(r'(公園|綠地)$', '', value)


def _is_subsequence(short: str, long: str) -> bool:
    chars = iter(long)
    return all(c in chars for c in short)


def name_match(site_name: str, osm_names: list[str]) -> tuple[str, str] | None:
    """Best match as (kind, osm_name): ``exact`` (same canonical name), ``core`` (same after
    dropping 公園/綠地 and normalising 一號→1號), ``partial`` (one core contains the other) or
    ``subsequence`` (青年公園棒球場 inside 青年公園運動園區棒球場); None otherwise."""
    site_full, site_core = canonical_name(site_name.replace('\n', '')), core_name(site_name)
    best = None
    for osm in osm_names:
        if canonical_name(osm) == site_full:
            return 'exact', osm
        if core_name(osm) == site_core and best is None:
            best = ('core', osm)
    if best:
        return best
    for osm in osm_names:
        osm_core = core_name(osm)
        if (
            len(site_core) >= 2
            and len(osm_core) >= 2
            and (site_core in osm_core or osm_core in site_core)
        ):
            return 'partial', osm
    for osm in osm_names:
        if len(site_core) >= 4 and _is_subsequence(site_core, core_name(osm)):
            return 'subsequence', osm
    return None


def ring_area_and_centroid(ring):
    """Area in m² (EPSG:3826) and the planar centroid in lon/lat; parks are small enough that
    the lon/lat centroid is indistinguishable from the projected one."""
    points = [twd97_tm2(lon, lat) for lon, lat in ring]
    area_m2 = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False))
    area = cx = cy = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:], strict=False):
        cross = x1 * y2 - x2 * y1
        area += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if area == 0:
        return 0.0, None
    return abs(area_m2) / 2, (cx / (3 * area), cy / (3 * area))


def representative_point(rings):
    """Area (m²) and a point inside the largest ring: its centroid, else the nearest inside grid
    point to the centroid."""
    best = max(rings, key=lambda r: ring_area_and_centroid(r)[0])
    area = sum(ring_area_and_centroid(r)[0] for r in rings)
    _, centroid = ring_area_and_centroid(best)
    geometry = {'type': 'Polygon', 'coordinates': [best]}
    if centroid and contains(geometry, *centroid):
        return area, centroid, 'polygon_centroid'
    lons = [p[0] for p in best]
    lats = [p[1] for p in best]
    steps = 24
    inside = [
        (
            min(lons) + (max(lons) - min(lons)) * i / steps,
            min(lats) + (max(lats) - min(lats)) * j / steps,
        )
        for i in range(1, steps)
        for j in range(1, steps)
    ]
    inside = [p for p in inside if contains(geometry, *p)]
    if not inside:
        return area, None, 'none'
    target = centroid or (sum(lons) / len(lons), sum(lats) / len(lats))
    point = min(inside, key=lambda p: haversine(p[1], p[0], target[1], target[0]))
    return area, point, 'inside_grid_point'


def listed_villages(village_field: str | None) -> set[str]:
    """'中心、林泉、長安、溫泉里' → {'中心里', '林泉里', '長安里', '溫泉里'}."""
    if not village_field:
        return set()
    parts = [p.strip() for p in re.split('[、,，]', village_field) if p.strip()]
    return {p if p.endswith('里') else p + '里' for p in parts}


def candidates_for(site, features, index):
    found = []
    for element in features:
        tags = element.get('tags', {})
        names = [tags[k] for k in NAME_KEYS if tags.get(k)]
        match = name_match(site['name'], names)
        if not match:
            continue
        rings = outer_rings(element)
        if rings:
            area, point, method = representative_point(rings)
        elif element['type'] == 'node':
            area, point, method = 0.0, (element['lon'], element['lat']), 'node'
        else:
            continue
        if point is None:
            continue
        place = index.locate(point[0], point[1])
        if place is None:
            continue  # outside Taipei City
        district, village = place['district'], place['village']
        # A loose name match in another district is noise; an exact one is shown, flagged, because
        # parks on a district border (華山公園 on 市民大道) can be listed under the other district.
        if district != site['district'] and match[0] not in ('exact', 'core'):
            continue
        found.append(
            {
                'osm': f'{element["type"]}/{element["id"]}',
                'osm_url': f'https://www.openstreetmap.org/{element["type"]}/{element["id"]}',
                'osm_name': match[1],
                'name_match': match[0],
                'tags': {
                    k: v
                    for k, v in tags.items()
                    if k in ('leisure', 'landuse', 'sport', 'access', 'operator', *NAME_KEYS)
                },
                'area_m2': round(area),
                'lat': round(point[1], 7),
                'lon': round(point[0], 7),
                'point_method': method,
                'point_in': f'{district}{village}',
                'in_listed_district': district == site['district'],
                'in_listed_village': village in listed_villages(site.get('village')),
            }
        )
    found.sort(
        key=lambda c: (
            not c['in_listed_district'],
            MATCH_ORDER[c['name_match']],
            not c['in_listed_village'],
            -c['area_m2'],
        )
    )
    return found


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--osm', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()

    osm = json.loads(args.osm.read_text(encoding='utf-8'))
    if osm.get('remark'):
        raise SystemExit('Incomplete Overpass response: ' + osm['remark'])
    catalog = json.loads((root / 'data/public/catalog.json').read_text(encoding='utf-8'))
    by_id = {s['id']: s for s in catalog}
    unlocated = [
        by_id[e['id']]
        for e in destinations(catalog, 'refuge')['excluded']
        if e['reason'] == 'unlocated'
    ]
    index = VillageIndex(read_boundaries())
    sites = []
    for site in unlocated:
        sites.append(
            {
                'id': site['id'],
                'name': site['name'].replace('\n', ''),
                'district': site['district'],
                'village': site.get('village'),
                'address': site.get('address'),
                'capacity': site.get('capacity'),
                'review': 'pending',
                'candidates': candidates_for(site, osm['elements'], index),
            }
        )
    report = {
        'osm_timestamp': osm['osm3s']['timestamp_osm_base'],
        'osm_license': 'ODbL 1.0, © OpenStreetMap contributors',
        'note': '候選只供人工逐筆確認；確認前不得寫入名冊或當成可用目的地。',
        'sites': sites,
        'summary': {
            'sites': len(sites),
            'with_candidate': sum(bool(s['candidates']) for s in sites),
            'with_exact_or_core_in_listed_village': sum(
                any(
                    c['name_match'] in ('exact', 'core') and c['in_listed_village']
                    for c in s['candidates']
                )
                for s in sites
            ),
        },
    }
    text = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    if args.output:
        args.output.write_text(text, encoding='utf-8')
    print(json.dumps(report['summary'], ensure_ascii=False))


if __name__ == '__main__':
    main()
