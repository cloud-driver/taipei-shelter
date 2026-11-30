"""Capacity allocation: how much demand registry capacity can take within a walking limit.

Rule (decided 2026-11-30): **nearest first.** Every (start point, site) pair within the walking
limit is sorted by walking distance, shortest first, and filled in that order until the start
point's demand or the site's capacity runs out. This approximates "everyone goes to the nearest
site that still has room" and counts each site's capacity once however many villages share it.
Demand that finds no room within the limit is *unplaced*.

Distances come from one bounded Dijkstra per site on the reversed walking graph (see
``app.access``). Unknown capacity counts as zero: unknown data is never treated as usable.
"""

import heapq
import random
from collections import defaultdict

from .access import SNAP_LIMIT_M


def site_reach(graph, reverse: dict, site: dict, max_m: float) -> dict:
    """Node → walking metres to this site (including the snap gap), up to ``max_m``."""
    found = graph.nearest(site['lat'], site['lon'], max_distance=SNAP_LIMIT_M, limit=1)
    if not found:
        return {}
    gap, start = found[0]
    best = {start: gap}
    queue = [(gap, start)]
    while queue:
        d, u = heapq.heappop(queue)
        if d > best[u]:
            continue
        for v, length in reverse.get(u, ()):
            nd = d + length
            if nd <= max_m and nd < best.get(v, float('inf')):
                best[v] = nd
                heapq.heappush(queue, (nd, v))
    return best


def candidate_pairs(origins: list[dict], reaches: dict[str, dict]) -> list[tuple]:
    """Sorted (metres, origin index, site id) for every origin a site can reach."""
    index = defaultdict(list)
    for i, origin in enumerate(origins):
        index[origin['node']].append(i)
    pairs = []
    for site_id, reach in reaches.items():
        for node, metres in reach.items():
            for i in index.get(node, ()):
                pairs.append((metres, i, site_id))
    pairs.sort()
    return pairs


def allocate_nearest_first(pairs, demand: list[float], capacity: dict[str, float], limit_m):
    """Fill capacity in order of walking distance. Returns (placed, per-site use, metres·people).

    ``placed[i]`` is the demand of origin ``i`` that found room; sites missing from
    ``capacity`` (closed, or unknown capacity) take nobody.
    """
    left_demand = list(demand)
    left_capacity = dict(capacity)
    placed = [0.0] * len(demand)
    used = defaultdict(float)
    distance_people = 0.0
    for metres, i, site_id in pairs:
        if metres > limit_m:
            break
        room = left_capacity.get(site_id, 0.0)
        want = left_demand[i]
        if room <= 0 or want <= 0:
            continue
        take = min(room, want)
        left_capacity[site_id] = room - take
        left_demand[i] = want - take
        placed[i] += take
        used[site_id] += take
        distance_people += take * metres
    return placed, dict(used), distance_people


def opened_sites(site_ids: list[str], rate: float, seed: int) -> list[str]:
    """A reproducible random subset of ``rate`` × the sites (all of them when rate is 1)."""
    if rate >= 1:
        return list(site_ids)
    count = round(rate * len(site_ids))
    return sorted(random.Random(seed).sample(sorted(site_ids), count))
