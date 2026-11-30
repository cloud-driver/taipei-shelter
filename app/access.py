"""Walking access from residential start points to the nearest destination.

One multi-source Dijkstra per destination set on the **reversed** walking graph (edges can be
one-way for pedestrians) gives, for every node, the walking distance to its nearest destination
and which destination that is. A destination joins the graph at its nearest routable node
(``WalkingGraph.nearest``, ≤ ``SNAP_LIMIT_M``); the straight-line gap is added to the walk.
Destinations with no node that close are reported and left out.

Times are distance ÷ speed, with no waiting, crowding, stairs penalty or damage. Population
weights come from the village start points, so city and village figures are shares of
registered (戶籍) population.
"""

import heapq
import math
from collections import defaultdict

SNAP_LIMIT_M = 250
THRESHOLDS_MIN = (5, 10, 15)


def reverse_adjacency(graph) -> dict:
    """node → [(predecessor, length)] so a search from destinations follows edges backwards."""
    reverse = defaultdict(list)
    for u, neighbours in graph.adjacency.items():
        for v, edge in neighbours:
            reverse[v].append((u, edge['length']))
    return reverse


def snap_destinations(graph, sites: list[dict]):
    """Return ``(sources, unsnapped)``: node → (extra metres, site id) and sites left out."""
    sources, unsnapped = {}, []
    for site in sites:
        found = graph.nearest(site['lat'], site['lon'], max_distance=SNAP_LIMIT_M, limit=1)
        if not found:
            unsnapped.append(site['id'])
            continue
        gap, node = found[0]
        if node not in sources or gap < sources[node][0]:
            sources[node] = (gap, site['id'])
    return sources, unsnapped


def nearest_destination(reverse: dict, sources: dict):
    """Multi-source Dijkstra; returns node → (metres, destination id)."""
    best = {}
    queue = []
    for node, (gap, site_id) in sources.items():
        best[node] = (gap, site_id)
        heapq.heappush(queue, (gap, node, site_id))
    while queue:
        d, u, site_id = heapq.heappop(queue)
        if best[u][0] < d:
            continue
        for v, length in reverse.get(u, ()):
            nd = d + length
            if v not in best or nd < best[v][0]:
                best[v] = (nd, site_id)
                heapq.heappush(queue, (nd, v, site_id))
    return best


def weighted_percentile(pairs: list[tuple[float, float]], q: float) -> float:
    """Value below which a share ``q`` of the total weight lies (pairs are value, weight)."""
    ordered = sorted(p for p in pairs if p[1] > 0)
    total = sum(w for _, w in ordered)
    if not total:
        return math.nan
    running = 0.0
    for value, weight in ordered:
        running += weight
        if running >= q * total:
            return value
    return ordered[-1][0]


def summarise(entries: list[dict], best: dict, speed_mps: float):
    """Village rows and a city summary for one destination set and one walking speed."""
    rows = []
    city_pairs = []
    unreachable = 0
    for entry in entries:
        pairs = []
        lost = 0
        for origin in entry['origins']:
            found = best.get(origin['node'])
            if found is None:
                lost += origin['population']
                continue
            pairs.append((found[0] / speed_mps / 60, origin['population'], found[1]))
        unreachable += lost
        weight = sum(w for _, w, _ in pairs)
        row = {
            'boundary_code': entry['boundary_code'],
            'district': entry['district'],
            'village': entry['village'],
            'registered_population': entry['registered_population'],
            'unreachable_population': lost,
            'mean_minutes': round(sum(m * w for m, w, _ in pairs) / weight, 2) if weight else None,
            'max_minutes': round(max(m for m, _, _ in pairs), 2) if pairs else None,
            'nearest_destinations': sorted({s for _, _, s in pairs}),
        }
        for t in THRESHOLDS_MIN:
            reached = sum(w for m, w, _ in pairs if m <= t)
            total = entry['registered_population']
            row[f'share_within_{t}'] = round(reached / total, 4) if total else None
        rows.append(row)
        city_pairs.extend((m, w) for m, w, _ in pairs)
    population = sum(e['registered_population'] for e in entries)
    city = {
        'population': population,
        'unreachable_population': unreachable,
        'mean_minutes': round(sum(m * w for m, w in city_pairs) / (population - unreachable), 2),
        'median_minutes': round(weighted_percentile(city_pairs, 0.5), 2),
        'p95_minutes': round(weighted_percentile(city_pairs, 0.95), 2),
    }
    for t in THRESHOLDS_MIN:
        city[f'share_within_{t}'] = round(sum(w for m, w in city_pairs if m <= t) / population, 4)
    return rows, city
