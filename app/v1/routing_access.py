"""Taipei road coverage and connectivity used when selecting route access points."""

from functools import lru_cache
from itertools import pairwise

from ..road_conditions.matching import edge_geometry
from .geo import _default_boundary


class TaipeiRoadNetwork:
    def __init__(self, graph, boundary):
        self.graph = graph
        self.boundary = boundary
        self._edge_coverage = {}
        self._directed = any(
            edge.get('foot_direction') in ('-1', 'yes', '1', 'true')
            for edge in graph.edges.values()
        )

    def allows_edge(self, edge_id):
        if edge_id not in self._edge_coverage:
            self._edge_coverage[edge_id] = all(
                self.boundary.covers_segment(a, b)
                for a, b in pairwise(edge_geometry(self.graph, edge_id))
            )
        return self._edge_coverage[edge_id]

    def allows_connector(self, location, node_id):
        node = self.graph.nodes[node_id]
        return self.boundary.covers_segment((location[1], location[0]), (node['lon'], node['lat']))

    def can_change_anchor(self, anchor, alternative, blocked_edges, *, arriving):
        if anchor == alternative:
            return True
        original_component = self.graph.components[anchor]
        alternative_component = self.graph.components[alternative]
        same_component = original_component == alternative_component
        if not same_component and not blocked_edges:
            return True
        components, split_components = _usable_components(self, blocked_edges)
        if same_component:
            if components[anchor] != components[alternative]:
                return False
            if not self._directed:
                return True
            start, end = (alternative, anchor) if arriving else (anchor, alternative)
            return _can_walk_between(self, blocked_edges, start, end)
        # A mapped road component cut by an active closure cannot be escaped
        # by joining an originally unrelated component with a straight line.
        return (
            original_component not in split_components
            and alternative_component not in split_components
        )


@lru_cache(maxsize=2)
def taipei_road_network(graph, boundary=None):
    return TaipeiRoadNetwork(graph, boundary or _default_boundary)


@lru_cache(maxsize=512)
def _can_walk_between(network, blocked_edges, start, end):
    visited = {start}
    pending = [start]
    while pending:
        current = pending.pop()
        for neighbor, edge in network.graph.adjacency.get(current, ()):
            eid = edge['id']
            if neighbor in visited or eid in blocked_edges or not network.allows_edge(eid):
                continue
            if neighbor == end:
                return True
            visited.add(neighbor)
            pending.append(neighbor)
    return False


@lru_cache(maxsize=4)
def _usable_components(network, blocked_edges):
    graph = network.graph
    roots = {node: node for node in graph.nodes}
    sizes = dict.fromkeys(graph.nodes, 1)

    def root(node):
        while roots[node] != node:
            roots[node] = roots[roots[node]]
            node = roots[node]
        return node

    # Weak connectivity prevents geometric shortcuts over a cut. Dijkstra still
    # verifies the travel direction and costs of paths between accepted anchors.
    for eid, edge in graph.edges.items():
        if eid in blocked_edges or not network.allows_edge(eid):
            continue
        a, b = root(edge['a']), root(edge['b'])
        if a != b:
            if sizes[a] < sizes[b]:
                a, b = b, a
            roots[b] = a
            sizes[a] += sizes[b]
    components = {node: root(node) for node in graph.nodes}
    split_components = set()
    for eid in blocked_edges & graph.edges.keys():
        edge = graph.edges[eid]
        a, b = edge['a'], edge['b']
        if components[a] != components[b] and network.allows_edge(eid):
            split_components.add(graph.components[a])
    return components, split_components
