"""Village (里) population and boundary helpers for the supply–demand analysis.

The 2026-10 village table is produced outside the app by ``data/public/population/pipeline``
(Taipei civil-affairs open data + GDAL). This module only reads and checks it, with no GIS
dependencies:

* ``boundary_code`` converts an 11-digit population code to the 10-digit CPTVID boundary code.
* ``twd97_tm2`` projects WGS84 lon/lat to TWD97 TM2 (EPSG:3826) so areas can be recomputed in
  metres. TWD97 uses GRS80, which matches WGS84 to well below a millimetre for this purpose.
* ``polygons`` / ``area_km2`` / ``locate`` work on the GeoJSON geometry.

Registered (戶籍) population is not daytime population and not evacuation demand.
"""

import csv
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POPULATION_DIR = ROOT / 'data/public/population'
STAT_MONTH = '2026-10'

# GRS80 ellipsoid and TWD97 TM2 zone 121 (EPSG:3826).
GRS80_A = 6378137.0
GRS80_F = 1 / 298.257222101
TM2_LON0 = 121.0
TM2_K0 = 0.9999
TM2_FALSE_EASTING = 250000.0

_N = GRS80_F / (2 - GRS80_F)
_RECTIFYING_RADIUS = GRS80_A / (1 + _N) * (1 + _N**2 / 4 + _N**4 / 64)
_ALPHA = (
    _N / 2 - 2 * _N**2 / 3 + 5 * _N**3 / 16,
    13 * _N**2 / 48 - 3 * _N**3 / 5,
    61 * _N**3 / 240,
)
_E2N = 2 * math.sqrt(_N) / (1 + _N)

INTEGER_FIELDS = ('registered_population', 'population_65_plus')
FLOAT_FIELDS = ('share_65_plus', 'area_km2', 'people_per_km2')


def boundary_code(population_code: str) -> str:
    """Map a population code (e.g. 63000070015) to its boundary CPTVID (6300700015).

    Verified one-to-one for the 2026-10 Taipei release only; re-check before reusing it.
    """
    if len(population_code) != 11 or not population_code.isdigit():
        raise ValueError(f'Expected an 11-digit village population code: {population_code!r}')
    code = population_code
    return code[:3] + code[5:7] + '00' + code[8:]


def twd97_tm2(lon: float, lat: float) -> tuple[float, float]:
    """Project WGS84 degrees to TWD97 TM2 metres (Krüger series, sub-millimetre in Taiwan)."""
    phi = math.radians(lat)
    dlon = math.radians(lon - TM2_LON0)
    t = math.sinh(math.atanh(math.sin(phi)) - _E2N * math.atanh(_E2N * math.sin(phi)))
    xi_prime = math.atan2(t, math.cos(dlon))
    eta_prime = math.atanh(math.sin(dlon) / math.sqrt(1 + t * t))
    xi, eta = xi_prime, eta_prime
    for j, alpha in enumerate(_ALPHA, start=1):
        xi += alpha * math.sin(2 * j * xi_prime) * math.cosh(2 * j * eta_prime)
        eta += alpha * math.cos(2 * j * xi_prime) * math.sinh(2 * j * eta_prime)
    k = TM2_K0 * _RECTIFYING_RADIUS
    return TM2_FALSE_EASTING + k * eta, k * xi


def polygons(geometry: dict) -> list[list[list[list[float]]]]:
    """Return a list of polygons (each a list of rings) from Polygon, MultiPolygon or a collection.

    Non-areal members of a GeometryCollection (two source villages carry a stray 2-point line)
    are ignored because they have no area and contain no points.
    """
    kind = geometry['type']
    if kind == 'Polygon':
        return [geometry['coordinates']]
    if kind == 'MultiPolygon':
        return list(geometry['coordinates'])
    if kind == 'GeometryCollection':
        return [part for member in geometry['geometries'] for part in polygons(member)]
    return []


def _ring_area(ring: list[list[float]]) -> float:
    """Planar shoelace area in m² of a lon/lat ring projected to TM2 (sign removed)."""
    points = [twd97_tm2(lon, lat) for lon, lat, *_ in ring]
    total = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1], strict=True):
        total += x1 * y2 - x2 * y1
    return abs(total) / 2


def area_km2(geometry: dict) -> float:
    """Area of the geometry in km², exterior rings minus holes, computed in EPSG:3826."""
    square_metres = 0.0
    for rings in polygons(geometry):
        square_metres += _ring_area(rings[0]) - sum(_ring_area(hole) for hole in rings[1:])
    return square_metres / 1e6


def _inside_ring(lon: float, lat: float, ring: list[list[float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def contains(geometry: dict, lon: float, lat: float) -> bool:
    """Even–odd point-in-polygon test; holes are respected."""
    for rings in polygons(geometry):
        if _inside_ring(lon, lat, rings[0]) and not any(
            _inside_ring(lon, lat, hole) for hole in rings[1:]
        ):
            return True
    return False


def bounding_box(geometry: dict) -> tuple[float, float, float, float]:
    coords = [point for rings in polygons(geometry) for ring in rings for point in ring]
    lons = [p[0] for p in coords]
    lats = [p[1] for p in coords]
    return min(lons), min(lats), max(lons), max(lats)


class VillageIndex:
    """Find the village feature that contains a point, with a bounding-box prefilter."""

    def __init__(self, features: list[dict]):
        self.entries = [(bounding_box(f['geometry']), f) for f in features]

    def locate(self, lon: float, lat: float) -> dict | None:
        for (west, south, east, north), feature in self.entries:
            if west <= lon <= east and south <= lat <= north:
                if contains(feature['geometry'], lon, lat):
                    return feature['properties']
        return None


def read_villages(path: Path | None = None) -> list[dict]:
    """Read the village table with codes kept as text and numbers converted."""
    path = path or POPULATION_DIR / f'villages-{STAT_MONTH}.csv'
    with path.open(encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        for field in INTEGER_FIELDS:
            row[field] = int(row[field])
        for field in FLOAT_FIELDS:
            row[field] = float(row[field]) if row[field] != '' else None
    return rows


def read_boundaries(path: Path | None = None) -> list[dict]:
    path = path or POPULATION_DIR / f'villages-{STAT_MONTH}.geojson'
    return json.loads(path.read_text(encoding='utf-8'))['features']


def read_qa(path: Path | None = None) -> dict:
    path = path or POPULATION_DIR / f'qa-{STAT_MONTH}.json'
    return json.loads(path.read_text(encoding='utf-8'))
