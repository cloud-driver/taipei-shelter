"""Use a road-state snapshot in the existing OSM walking algorithm."""

from dataclasses import dataclass

from .models import RoadError


@dataclass(frozen=True)
class RoadPath:
    node_ids: list[str]
    edge_ids: list[str]
    distance_m: float
    duration_seconds: float


def route_between(graph, snapshot, origin, destination, needs, *, max_walk_seconds=None):
    """Return the lowest weighted walking-time path for one snapped destination."""
    if origin not in graph.nodes or destination not in graph.nodes:
        raise RoadError(409, 'NO_ROUTE', '起點或目的地無法連到步行路網')
    limit = float('inf') if max_walk_seconds is None else max_walk_seconds * needs.speed
    distances, previous = graph.dijkstra(
        origin,
        needs,
        snapshot.blocked_edges,
        targets={destination},
        max_distance=limit,
        edge_weights=snapshot.edge_weights,
    )
    if destination not in distances:
        raise RoadError(409, 'NO_ROUTE', '目前沒有可通行的替代路線')
    nodes, edges = graph.path(origin, destination, previous)
    return RoadPath(
        nodes,
        edges,
        sum(graph.edges[edge]['length'] for edge in edges),
        distances[destination] / needs.speed,
    )
