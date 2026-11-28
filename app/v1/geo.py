"""Taipei City boundary validation and route step maneuver calculation."""

import json
import math
from pathlib import Path
from typing import Literal

Maneuver = Literal['depart', 'continue', 'turn_left', 'turn_right', 'u_turn']

DEFAULT_BOUNDARY_PATH = Path(__file__).resolve().parents[2] / 'data/public/taipei-boundary.json'


class TaipeiBoundary:
    """Point-in-polygon validator against the Taipei City administrative boundary."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path or DEFAULT_BOUNDARY_PATH)
        self._polygons: list[list[list[tuple[float, float]]]] | None = None
        self._bbox: tuple[float, float, float, float] | None = None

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
        self._polygons = polygons
        self._bbox = (min_lon, min_lat, max_lon, max_lat)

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
        for rings in self._polygons:
            if not rings or not self._point_in_ring(lon, lat, rings[0]):
                continue
            if any(self._point_in_ring(lon, lat, hole) for hole in rings[1:]):
                continue
            return True
        return False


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
