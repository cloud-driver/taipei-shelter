"""The two analysis scenarios, as code, so every week's analysis selects the same destinations.

See ``docs/SCENARIOS.md`` for the reasoning. In short:

* ``refuge`` (立即避險): after shaking stops and leaving is necessary, walk to open ground.
  Destinations are earthquake-listed outdoor sites and the disaster parks.
* ``shelter`` (收容): after a district office opens a site, stay there. Destinations are
  earthquake-listed indoor sites (``primary`` and ``backup``).

Nothing here says a site is open, safe or has space; it only fixes what the analysis counts.
"""

import re
from dataclasses import dataclass, field

from .osm_graph import haversine
from .public_data import canonical_name

EVACUATION_RATES = (0.10, 0.30, 0.50)
WALK_MINUTES = (5, 10, 15)
# Same defaults as app.models.Needs: general walking and the slow-walking sensitivity case.
WALKING_SPEED_MPS = 1.2
SLOW_WALKING_SPEED_MPS = 0.7
MAX_EXTRA_MINUTES = 5
# Shelter opening is decided by the district office; analyse several shares of sites opened.
SHELTER_OPENING_RATES = (1.0, 0.7, 0.5)
# The registry marks schools as indoor shelters, not open ground. Treating their playgrounds as
# refuge space is an assumption, so it is only a sensitivity case and never the base case.
SCHOOL_GROUND_TYPES = ('學校', '大專校院')
# The education bureau and the parks office list some parks under slightly different names
# (民權公園 vs 民權公園A, about 170 m apart). A record is the same place as a disaster park when
# the names match exactly, or when both are in the same district, within this distance, and
# their names match after dropping a trailing Latin letter/digit suffix.
DUPLICATE_RADIUS_M = 300
_TRAILING_SUFFIX = re.compile(r'[A-Za-z0-9]+$')


@dataclass(frozen=True)
class Scenario:
    key: str
    name: str
    question: str
    main_metrics: tuple[str, ...]
    sensitivities: dict = field(default_factory=dict)


SCENARIOS = {
    'refuge': Scenario(
        key='refuge',
        name='立即避險',
        question='搖晃停止、需要離開建物時，多久能走到空曠處？',
        main_metrics=('步行到達時間', '5／10／15 分鐘可達人口比例'),
        sensitivities={
            'evacuation_rate': EVACUATION_RATES,
            'walking_speed_mps': (WALKING_SPEED_MPS, SLOW_WALKING_SPEED_MPS),
            'include_school_grounds': (False, True),
        },
    ),
    'shelter': Scenario(
        key='shelter',
        name='收容',
        question='收容處所開設後，名冊容量能安置多少需要收容的人？',
        main_metrics=('未安置人數', '超容量場所數', '步行到達時間'),
        sensitivities={
            'evacuation_rate': EVACUATION_RATES,
            'opening_rate': SHELTER_OPENING_RATES,
            'walking_speed_mps': (WALKING_SPEED_MPS, SLOW_WALKING_SPEED_MPS),
        },
    ),
}


def _wanted(site: dict, scenario: str, include_school_grounds: bool) -> bool:
    if not site.get('earthquake'):
        return False
    if scenario == 'refuge':
        if include_school_grounds and site.get('facility_type') in SCHOOL_GROUND_TYPES:
            return True
        return site['kind'] == 'park' or site.get('outdoor') is True
    if scenario == 'shelter':
        return site['kind'] == 'shelter' and site.get('indoor') is True
    raise ValueError(f'Unknown scenario: {scenario!r}')


def destinations(catalog: list[dict], scenario: str, include_school_grounds: bool = False) -> dict:
    """Split earthquake-listed sites into usable destinations and excluded records with reasons.

    An education-bureau outdoor record that is the same place as a disaster park (see
    ``same_place``) is excluded and the park record kept, so its capacity is counted once. Unknown capacity stays a
    destination (it matters for travel time) but is reported so capacity totals skip it.
    ``include_school_grounds`` (refuge only) adds earthquake-listed schools as open ground;
    their registry capacity is for indoor sheltering, so their capacity is not added.
    """
    if include_school_grounds and scenario != 'refuge':
        raise ValueError('include_school_grounds only applies to the refuge scenario')
    selected = [s for s in catalog if _wanted(s, scenario, include_school_grounds)]
    parks = [s for s in selected if s['kind'] == 'park']
    usable, excluded = [], []
    for site in selected:
        park = None if site['kind'] == 'park' else _matching_park(site, parks)
        if park is not None:
            reason = 'duplicate_of:' + park['id']
        elif site.get('status') == 'closed':
            reason = 'closed'
        elif site.get('lat') is None:
            reason = 'unlocated'
        else:
            usable.append(site)
            continue
        excluded.append({'id': site['id'], 'name': site['name'], 'reason': reason})
    counted = [s for s in usable if not _school_ground(s, scenario)]
    return {
        'scenario': scenario,
        'include_school_grounds': include_school_grounds,
        'usable': usable,
        'excluded': excluded,
        'capacity_unknown': [s['id'] for s in counted if s.get('capacity') is None],
        'capacity_total': sum(s['capacity'] for s in counted if s.get('capacity') is not None),
    }


def base_name(name: str) -> str:
    """Canonical name without a trailing Latin letter/digit suffix (民權公園A → 民權公園)."""
    value = canonical_name(name)  # already NFKC, so full-width Ａ is a plain A here
    return _TRAILING_SUFFIX.sub('', value) or value


def same_place(site: dict, park: dict) -> bool:
    """True when a registry record and a disaster-park record describe the same place."""
    if canonical_name(site['name']) == canonical_name(park['name']):
        return True
    if site.get('district') != park.get('district'):
        return False
    if site.get('lat') is None or park.get('lat') is None:
        return False
    if base_name(site['name']) != base_name(park['name']):
        return False
    distance = haversine(site['lat'], site['lon'], park['lat'], park['lon'])
    return distance <= DUPLICATE_RADIUS_M


def _matching_park(site: dict, parks: list[dict]) -> dict | None:
    return next((park for park in parks if same_place(site, park)), None)


def capacity_counted(site: dict, scenario: str) -> int | None:
    """Registry capacity that counts for this scenario; None when unknown or not applicable."""
    return None if _school_ground(site, scenario) else site.get('capacity')


def _school_ground(site: dict, scenario: str) -> bool:
    return (
        scenario == 'refuge'
        and site['kind'] == 'shelter'
        and site.get('outdoor') is not True
        and site.get('facility_type') in SCHOOL_GROUND_TYPES
    )
