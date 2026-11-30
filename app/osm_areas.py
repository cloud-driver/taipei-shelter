"""Polygons from raw Overpass ``out geom`` elements (parks, residential land use).

Multipolygon relations often split an outer ring over several ways, so ``stitch`` joins the
segments end to end. Inner rings (holes) are ignored: they are rare in these layers and only
matter for point tests near a courtyard, which the analysis does not depend on.
"""


def _closed(ring) -> bool:
    return len(ring) >= 4 and ring[0] == ring[-1]


def stitch(segments: list[list[list[float]]]) -> list[list[list[float]]]:
    """Join open segments that share end points into closed rings; drop any that never close."""
    rings, pending = [], [s[:] for s in segments if len(s) >= 2]
    while pending:
        ring = pending.pop()
        changed = True
        while not _closed(ring) and changed:
            changed = False
            for i, seg in enumerate(pending):
                if seg[0] == ring[-1]:
                    ring += seg[1:]
                elif seg[-1] == ring[-1]:
                    ring += seg[-2::-1]
                elif seg[-1] == ring[0]:
                    ring = seg[:-1] + ring
                elif seg[0] == ring[0]:
                    ring = seg[:0:-1] + ring
                else:
                    continue
                pending.pop(i)
                changed = True
                break
        if _closed(ring):
            rings.append(ring)
    return rings


def outer_rings(element: dict) -> list[list[list[float]]]:
    """Closed outer rings as [lon, lat] lists, from a way or a multipolygon relation."""
    if element['type'] == 'way':
        ring = [[p['lon'], p['lat']] for p in element.get('geometry', [])]
        return [ring] if _closed(ring) else []
    if element['type'] == 'relation':
        segments = [
            [[p['lon'], p['lat']] for p in member['geometry']]
            for member in element.get('members', [])
            if member.get('role') in ('outer', '') and member.get('geometry')
        ]
        return stitch(segments)
    return []
