"""Prevent inferred GPS/entrance connectors from passing through known closures."""

from collections import defaultdict
from itertools import pairwise
from math import hypot

from ..road_conditions.matching import cell, edge_geometry

# Floating-point tolerance for comparisons in local longitude/latitude coordinates.
EPSILON = 1e-8


def _cells(a, b):
    for x in range(cell(min(a[0], b[0])), cell(max(a[0], b[0])) + 1):
        for y in range(cell(min(a[1], b[1])), cell(max(a[1], b[1])) + 1):
            yield x, y


def _intersects(origin, end, first, last, allow_end_touch):
    """Return whether a connector crosses, touches or overlaps a closed polyline segment."""
    dx, dy = end[0] - origin[0], end[1] - origin[1]
    length = hypot(dx, dy)
    if length <= EPSILON:
        return False
    ux, uy = dx / length, dy / length
    ax, ay = first[0] - origin[0], first[1] - origin[1]
    bx, by = last[0] - origin[0], last[1] - origin[1]
    a_side, b_side = ux * ay - uy * ax, ux * by - uy * bx
    if min(a_side, b_side) > EPSILON or max(a_side, b_side) < -EPSILON:
        return False

    a_progress, b_progress = ux * ax + uy * ay, ux * bx + uy * by
    if abs(a_side) <= EPSILON and abs(b_side) <= EPSILON:
        lo = max(0, min(a_progress, b_progress))
        hi = min(length, max(a_progress, b_progress))
        if hi < lo - EPSILON:
            return False
        if hi - lo > EPSILON:
            return True
        hit = lo
    elif abs(a_side) <= EPSILON:
        hit = a_progress
    elif abs(b_side) <= EPSILON:
        hit = b_progress
    else:
        hit = a_progress + (b_progress - a_progress) * a_side / (a_side - b_side)
    return -EPSILON <= hit <= length + EPSILON and not (
        allow_end_touch and abs(hit - length) <= EPSILON
    )


class ClosedRoadConnectors:
    def __init__(self, graph, blocked_edges):
        self.graph = graph
        self.closed_nodes = set()
        self.cells = defaultdict(set)
        for edge_id in blocked_edges & graph.edges.keys():
            edge = graph.edges[edge_id]
            self.closed_nodes.update((edge['a'], edge['b']))
            for a, b in pairwise(edge_geometry(graph, edge_id)):
                segment = (edge_id, tuple(a), tuple(b))
                for cell_id in _cells(a, b):
                    self.cells[cell_id].add(segment)

    def allows(self, location, node_id):
        node = self.graph.nodes[node_id]
        origin = (location[1], location[0])
        end = (node['lon'], node['lat'])
        return self._allows_segment(origin, end, node_id)

    def _allows_segment(self, origin, end, node_id=None):
        if not self.cells:
            return True
        nearby = set()
        for cell_id in _cells(origin, end):
            nearby.update(self.cells.get(cell_id, ()))
        for edge_id, a, b in nearby:
            edge = self.graph.edges[edge_id]
            # Reaching a shared junction is allowed. Dijkstra still excludes the closed edge.
            allow_end_touch = node_id in (edge['a'], edge['b'])
            if _intersects(origin, end, a, b, allow_end_touch):
                return False
        return True

    def affects_route(self, coordinates, steps):
        """Check only inferred connectors in a previously saved route."""
        if not coordinates:
            return False
        if not steps:
            return any(not self._allows_segment(a, b) for a, b in pairwise(coordinates))

        edge_ids = [edge_id for step in steps for edge_id in step['edge_ids']]
        first_edge = self.graph.edges.get(edge_ids[0]) if edge_ids else None
        if first_edge is None:
            # A route from another snapshot cannot safely yield connector endpoints.
            return False
        start = steps[0]['start']
        start_node = next(
            (
                nid
                for nid in (first_edge['a'], first_edge['b'])
                if self.graph.nodes[nid]['lat'] == start['lat']
                and self.graph.nodes[nid]['lon'] == start['lon']
            ),
            None,
        )
        if start_node is None:
            return False
        first = coordinates[0]
        if not self.allows((first[1], first[0]), start_node):
            return True
        end_node = start_node
        for edge_id in edge_ids:
            edge = self.graph.edges.get(edge_id)
            if edge is None or end_node not in (edge['a'], edge['b']):
                return False
            end_node = edge['b'] if end_node == edge['a'] else edge['a']
        last = coordinates[-1]
        return not self.allows((last[1], last[0]), end_node)
