"""Taipei City boundary validation and route step maneuver calculation."""

import json
import math
from collections import defaultdict
from itertools import pairwise
from pathlib import Path
from typing import Literal

from ..road_conditions.matching import CELL, cell

Maneuver = Literal['depart', 'continue', 'turn_left', 'turn_right', 'u_turn']

DEFAULT_BOUNDARY_PATH = Path(__file__).resolve().parents[2] / 'data/public/taipei-boundary.json'
EPSILON = 1e-10


def coordinate_cells(a, b):
    for x in range(cell(min(a[0], b[0])), cell(max(a[0], b[0])) + 1):
        for y in range(cell(min(a[1], b[1])), cell(max(a[1], b[1])) + 1):
            yield x, y


def _cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def _boundary_cuts(origin, end, first, last):
    ray = (end[0] - origin[0], end[1] - origin[1])
    side = (last[0] - first[0], last[1] - first[1])
    offset = (first[0] - origin[0], first[1] - origin[1])
    determinant = _cross(ray, side)
    ray_length = math.hypot(*ray)
    if abs(determinant) > EPSILON * ray_length * math.hypot(*side):
        t = _cross(offset, side) / determinant
        u = _cross(offset, ray) / determinant
        if 0 < t < 1 and -EPSILON <= u <= 1 + EPSILON:
            yield t
    elif abs(_cross(offset, ray)) <= EPSILON * ray_length:
        squared_length = ray_length**2
        for x, y in (first, last):
            t = ((x - origin[0]) * ray[0] + (y - origin[1]) * ray[1]) / squared_length
            if 0 < t < 1:
                yield t


class TaipeiBoundary:
    """Point-in-polygon validator against the Taipei City administrative boundary."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path or DEFAULT_BOUNDARY_PATH)
        self._polygons: list[list[list[tuple[float, float]]]] | None = None
        self._bbox: tuple[float, float, float, float] | None = None
        self._segments = {}
        self._interior_cells = {}

    def _load(self):
        if self._polygons is not None:
            return
        data = json.loads(self.path.read_text(encoding='utf-8'))
        geom = data['geometry'] if data.get('type') == 'Feature' else data
        gtype = geom['type']
        raw_polys = [geom['coordinates']] if gtype == 'Polygon' else geom['coordinates']
        polygons: list[list[list[tuple[float, float]]]] = []
        min_lon, min_lat, max_lon, max_lat = 180.0, 90.0, -180.0, -90.0
        for poly in raw_polys:
            rings = []
            for ring in poly:
                pts = [(float(p[0]), float(p[1])) for p in ring]
                for lon, lat in pts:
                    min_lon = min(min_lon, lon)
                    max_lon = max(max_lon, lon)
                    min_lat = min(min_lat, lat)
                    max_lat = max(max_lat, lat)
                rings.append(pts)
            polygons.append(rings)
        segments = defaultdict(set)
        for rings in polygons:
            for points in rings:
                for a, b in pairwise(points + points[:1]):
                    if a != b:
                        for key in coordinate_cells(a, b):
                            segments[key].add((a, b))
        self._segments = segments
        self._bbox = (min_lon, min_lat, max_lon, max_lat)
        self._polygons = polygons

    @staticmethod
    def _point_in_ring(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
        inside = False
        n = len(ring)
        if n < 3:
            return False
        for i in range(n):
            x1, y1 = ring[i]
            x2, y2 = ring[(i + 1) % n]
            if (y1 > lat) != (y2 > lat):
                x_intersect = (x2 - x1) * (lat - y1) / (y2 - y1) + x1
                if lon <= x_intersect:
                    inside = not inside
        return inside

    def contains(self, lat: float, lon: float) -> bool:
        self._load()
        assert self._bbox is not None and self._polygons is not None
        min_lon, min_lat, max_lon, max_lat = self._bbox
        if not (min_lon <= lon <= max_lon and min_lat <= lat <= max_lat):
            return False
        key = (cell(lon), cell(lat))
        if key not in self._segments:
            if key not in self._interior_cells:
                x, y = key
                self._interior_cells[key] = self._contains_polygon(
                    (y + 0.5) * CELL, (x + 0.5) * CELL
                )
            return self._interior_cells[key]
        for (x1, y1), (x2, y2) in self._segments[key]:
            if (
                min(x1, x2) <= lon <= max(x1, x2)
                and min(y1, y2) <= lat <= max(y1, y2)
                and abs(_cross((lon - x1, lat - y1), (x2 - x1, y2 - y1)))
                <= EPSILON * math.hypot(x2 - x1, y2 - y1)
            ):
                return True
        return self._contains_polygon(lat, lon)

    def _contains_polygon(self, lat, lon):
        for rings in self._polygons:
            if not rings or not self._point_in_ring(lon, lat, rings[0]):
                continue
            if any(self._point_in_ring(lon, lat, hole) for hole in rings[1:]):
                continue
            return True
        return False

    def covers_segment(self, a, b):
        """Check the entire segment, including cuts through concavities or holes."""
        if not self.contains(a[1], a[0]) or not self.contains(b[1], b[0]):
            return False
        if a == b:
            return True
        nearby = set()
        for key in coordinate_cells(a, b):
            nearby.update(self._segments.get(key, ()))
        cuts = {0, 1}
        for first, last in nearby:
            cuts.update(_boundary_cuts(a, b, first, last))
        for start, end in pairwise(sorted(cuts)):
            t = (start + end) / 2
            if not self.contains(a[1] + t * (b[1] - a[1]), a[0] + t * (b[0] - a[0])):
                return False
        return True


_default_boundary = TaipeiBoundary()


def is_in_taipei(lat: float, lon: float, boundary: TaipeiBoundary | None = None) -> bool:
    """Return True if WGS84 ``(lat, lon)`` lies inside Taipei City."""
    return (boundary or _default_boundary).contains(lat, lon)


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial compass bearing in degrees ``[0, 360)`` from point 1 to point 2."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    y = math.sin(dlon) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def classify_maneuver(prev_bearing: float | None, next_bearing: float | None) -> Maneuver:
    """Classify turn maneuver between consecutive bearings in degrees."""
    if prev_bearing is None or next_bearing is None:
        return 'depart'
    delta = (next_bearing - prev_bearing + 540.0) % 360.0 - 180.0
    if abs(delta) <= 30.0:
        return 'continue'
    if 30.0 < delta <= 150.0:
        return 'turn_right'
    if -150.0 <= delta < -30.0:
        return 'turn_left'
    return 'u_turn'
