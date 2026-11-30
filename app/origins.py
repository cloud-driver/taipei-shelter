"""Several residential start points per village (里) for the supply–demand analysis.

Using one centroid per village puts everyone at a point that may be a park or a river bank and
hides the walk inside large villages. Instead each village gets up to ``MAX_ORIGINS`` walking
graph nodes, chosen as follows:

1. Candidates are nodes of the largest connected component of the OSM walking graph (so a route
   can start there) that lie inside the village polygon **and** inside OSM ``landuse=residential``.
2. If a village has no such node (no residential area mapped), all component nodes inside the
   village are candidates; if it has none at all, the component node nearest the village's
   representative point is used. Each village records which rule applied.
3. Up to ``MAX_ORIGINS`` candidates are picked by farthest-point sampling (deterministic: start at
   the candidate nearest the candidates' mean, then repeatedly take the one farthest from those
   already picked), so origins spread over the residential area instead of bunching on a dense
   street grid.
4. The village's registered population is split equally over its origins, in whole persons by
   largest remainder, so village and city totals stay exact.

Equal shares are an assumption: OSM does not say how many people live behind each node.
"""

import math
from collections import defaultdict

from .population import bounding_box, contains, twd97_tm2

MAX_ORIGINS = 10
GRID_DEGREES = 0.01

METHOD_RESIDENTIAL = 'residential_nodes'
METHOD_ALL_NODES = 'all_village_nodes'
METHOD_NEAREST = 'nearest_node'


def largest_component(nodes: list[dict], edges: list[dict]) -> set[str]:
    parent = {n['id']: n['id'] for n in nodes}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for edge in edges:
        if edge['a'] in parent and edge['b'] in parent:
            ra, rb = find(edge['a']), find(edge['b'])
            if ra != rb:
                parent[ra] = rb
    sizes = defaultdict(int)
    for node_id in parent:
        sizes[find(node_id)] += 1
    root = max(sizes, key=sizes.get)
    return {node_id for node_id in parent if find(node_id) == root}


class PolygonGrid:
    """Bounding-box grid over polygons for fast point lookups."""

    def __init__(self, items: list[tuple[object, dict]]):
        self.cells = defaultdict(list)
        for key, geometry in items:
            west, south, east, north = bounding_box(geometry)
            for i in range(_cell(west), _cell(east) + 1):
                for j in range(_cell(south), _cell(north) + 1):
                    self.cells[i, j].append((key, geometry, (west, south, east, north)))

    def find(self, lon: float, lat: float):
        for key, geometry, (west, south, east, north) in self.cells.get(
            (_cell(lon), _cell(lat)), ()
        ):
            if west <= lon <= east and south <= lat <= north and contains(geometry, lon, lat):
                return key
        return None


def _cell(value: float) -> int:
    return math.floor(value / GRID_DEGREES)


def farthest_point_sample(points: list[dict], k: int) -> list[dict]:
    """Pick up to k points spread out; deterministic for the same input order."""
    if len(points) <= k:
        return list(points)
    xy = [twd97_tm2(p['lon'], p['lat']) for p in points]
    mx = sum(x for x, _ in xy) / len(xy)
    my = sum(y for _, y in xy) / len(xy)
    first = min(range(len(points)), key=lambda i: (xy[i][0] - mx) ** 2 + (xy[i][1] - my) ** 2)
    chosen = [first]
    nearest = [(x - xy[first][0]) ** 2 + (y - xy[first][1]) ** 2 for x, y in xy]
    while len(chosen) < k:
        nxt = max(range(len(points)), key=lambda i: nearest[i])
        chosen.append(nxt)
        nx, ny = xy[nxt]
        nearest = [
            min(d, (x - nx) ** 2 + (y - ny) ** 2) for d, (x, y) in zip(nearest, xy, strict=True)
        ]
    return [points[i] for i in chosen]


def split_whole(total: int, parts: int) -> list[int]:
    """Split total into parts whole numbers that differ by at most one (largest remainder)."""
    base, extra = divmod(total, parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]


def representative_point(geometry: dict) -> tuple[float, float]:
    """Mean of the largest polygon's exterior vertices (only used for the nearest-node fallback)."""
    from .population import polygons

    ring = max((rings[0] for rings in polygons(geometry)), key=len)
    return sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)


def build_origins(villages, features, nodes, edges, residential_rings, max_origins=MAX_ORIGINS):
    """Return one entry per village with its origins and the rule that produced them."""
    component = largest_component(nodes, edges)
    by_code = {f['properties']['boundary_code']: f for f in features}
    village_grid = PolygonGrid([(code, f['geometry']) for code, f in by_code.items()])
    residential_grid = PolygonGrid(
        [
            (i, {'type': 'Polygon', 'coordinates': [ring]})
            for i, ring in enumerate(residential_rings)
        ]
    )
    inside = defaultdict(list)
    residential = defaultdict(list)
    for node in nodes:
        if node['id'] not in component:
            continue
        code = village_grid.find(node['lon'], node['lat'])
        if code is None:
            continue
        inside[code].append(node)
        if residential_grid.find(node['lon'], node['lat']) is not None:
            residential[code].append(node)

    component_nodes = [n for n in nodes if n['id'] in component]
    result = []
    for row in villages:
        code = row['boundary_code']
        if residential[code]:
            method, candidates = METHOD_RESIDENTIAL, residential[code]
        elif inside[code]:
            method, candidates = METHOD_ALL_NODES, inside[code]
        else:
            lon, lat = representative_point(by_code[code]['geometry'])
            x0, y0 = twd97_tm2(lon, lat)

            def dist2(n, x0=x0, y0=y0):
                x, y = twd97_tm2(n['lon'], n['lat'])
                return (x - x0) ** 2 + (y - y0) ** 2

            method, candidates = METHOD_NEAREST, [min(component_nodes, key=dist2)]
        picked = farthest_point_sample(candidates, max_origins)
        shares = split_whole(row['registered_population'], len(picked))
        result.append(
            {
                'boundary_code': code,
                'district': row['district'],
                'village': row['village'],
                'registered_population': row['registered_population'],
                'method': method,
                'candidate_nodes': len(candidates),
                'origins': [
                    {'node': n['id'], 'lat': n['lat'], 'lon': n['lon'], 'population': share}
                    for n, share in zip(picked, shares, strict=True)
                ],
            }
        )
    return result
