"""Project WGS84 fixes onto nearby OSM polylines."""

import itertools
import math
from collections import defaultdict

CELL = 0.001
METERS_PER_DEGREE = math.pi * 6_371_000 / 180
MATCH_RADIUS_M = 60


def cell(value):
    return math.floor(value / CELL)


def edge_geometry(graph, edge_id):
    edge = graph.edges[edge_id]
    return edge.get('geometry') or [
        [graph.nodes[node_id]['lon'], graph.nodes[node_id]['lat']]
        for node_id in (edge['a'], edge['b'])
    ]


class SegmentIndex:
    def __init__(self, graph, edge_filter=None):
        self.graph = graph
        self.edge_filter = edge_filter
        self.cells = defaultdict(set)
        for edge_id in graph.edges:
            for a, b in itertools.pairwise(self.geometry(edge_id)):
                for x in range(cell(min(a[0], b[0])), cell(max(a[0], b[0])) + 1):
                    for y in range(cell(min(a[1], b[1])), cell(max(a[1], b[1])) + 1):
                        self.cells[x, y].add(edge_id)

    def geometry(self, edge_id):
        return edge_geometry(self.graph, edge_id)

    def supports(self, edge_id):
        return edge_id in self.graph.edges and (
            self.edge_filter is None or self.edge_filter(edge_id)
        )

    def project(self, edge_id, lat, lon):
        # A local tangent plane keeps the projection in meters at Taipei latitudes.
        x_scale = METERS_PER_DEGREE * math.cos(math.radians(lat))
        best = (math.inf, lon, lat)
        for a, b in itertools.pairwise(self.geometry(edge_id)):
            ax, ay = (a[0] - lon) * x_scale, (a[1] - lat) * METERS_PER_DEGREE
            dx, dy = (b[0] - a[0]) * x_scale, (b[1] - a[1]) * METERS_PER_DEGREE
            squared_length = dx * dx + dy * dy
            fraction = (
                max(0, min(1, -(ax * dx + ay * dy) / squared_length)) if squared_length else 0
            )
            distance = math.hypot(ax + fraction * dx, ay + fraction * dy)
            if distance < best[0]:
                best = (distance, a[0] + fraction * (b[0] - a[0]), a[1] + fraction * (b[1] - a[1]))
        return best

    def nearby(self, lat, lon, limit):
        dy = MATCH_RADIUS_M / METERS_PER_DEGREE
        dx = dy / math.cos(math.radians(lat))
        candidates = set()
        for x in range(cell(lon - dx), cell(lon + dx) + 1):
            for y in range(cell(lat - dy), cell(lat + dy) + 1):
                candidates.update(self.cells.get((x, y), ()))
        matches = [
            (*self.project(edge_id, lat, lon), edge_id)
            for edge_id in candidates
            if self.supports(edge_id)
        ]
        matches = sorted(matches, key=lambda match: (match[0], match[3]))
        return [
            {
                'edge_id': edge_id,
                'name': self.graph.edges[edge_id]['name'][:200],
                'distance_m': distance,
                'matched_location': {'lat': matched_lat, 'lon': matched_lon},
                'geometry': {'type': 'LineString', 'coordinates': self.geometry(edge_id)},
            }
            for distance, matched_lon, matched_lat, edge_id in matches[:limit]
            if distance <= MATCH_RADIUS_M
        ]
