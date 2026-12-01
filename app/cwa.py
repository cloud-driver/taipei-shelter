"""Fetch and normalize CWA earthquake datasets E-A0015-001 and E-A0016-001."""

import hashlib
import json
import os
from datetime import UTC, datetime

import httpx

CWA_URL = 'https://opendata.cwa.gov.tw/api/v1/rest/datastore'
DATASETS = ('E-A0015-001', 'E-A0016-001')


def _first(obj, *keys, default=None):
    for key in keys:
        value = obj.get(key)
        if value not in (None, ''):
            return value
    return default


def _number(value, field):
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'invalid {field}') from exc


def _iso(value):
    text = str(value).strip().replace('/', '-')
    dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _records(payload):
    records = payload.get('records', {})
    items = (
        records.get('Earthquake') or records.get('earthquake') or records.get('earthquakes') or []
    )
    if isinstance(items, dict):
        items = [items]
    return items


def normalize(dataset, item):
    info = item.get('EarthquakeInfo') or item.get('earthquakeInfo') or item
    epicenter = info.get('Epicenter') or info.get('epicenter') or info
    magnitude = (
        info.get(' EarthquakeMagnitude')
        or info.get('EarthquakeMagnitude')
        or info.get('magnitude')
        or {}
    )
    if isinstance(magnitude, dict):
        mag = _first(
            magnitude,
            'MagnitudeValue',
            'magnitudeValue',
            'value',
            default=_first(info, 'MagnitudeValue'),
        )
        mag_type = _first(
            magnitude,
            'MagnitudeType',
            'magnitudeType',
            'type',
            default=_first(info, 'MagnitudeType'),
        )
    else:
        mag, mag_type = magnitude, None
    report_no = str(
        _first(
            info,
            '餘震編號',
            'EarthquakeNo',
            'ReportNo',
            'reportNo',
            'identifier',
            default=_first(
                item, '餘震編號', 'EarthquakeNo', 'ReportNo', 'reportNo', 'identifier', default=''
            ),
        )
    ).strip()
    occurred = _iso(_first(info, 'OriginTime', 'originTime', 'EarthquakeTime', 'time'))
    issued = _iso(
        _first(
            info,
            'ReportTime',
            'reportTime',
            'IssueTime',
            'issuedAt',
            default=_first(
                item, 'ReportTime', 'reportTime', 'IssueTime', 'issuedAt', default=occurred
            ),
        )
    )
    latitude = _number(
        _first(epicenter, '震央緯度', 'EpicenterLatitude', 'Latitude', 'latitude'), 'latitude'
    )
    longitude = _number(
        _first(epicenter, '震央經度', 'EpicenterLongitude', 'Longitude', 'longitude'), 'longitude'
    )
    depth = _number(_first(info, 'FocalDepth', 'depth', 'Depth'), 'depth')
    location = str(_first(epicenter, 'Location', 'location', 'EpicenterLocation', default='未提供'))
    intensity = item.get('Intensity') or item.get('intensity') or {}
    areas = (
        intensity.get('ShakingArea')
        or intensity.get('shakingArea')
        or item.get('intensities')
        or []
    )
    if not areas and _first(item, 'AreaDesc', 'areaDesc'):
        areas = [item]
    if isinstance(areas, dict):
        areas = [areas]
    normalized_areas = []
    for area in areas:
        intensity_value = _first(area, '震度', 'AreaIntensity', 'Intensity', 'intensity')
        if intensity_value is None:
            normalized_intensity = None
        else:
            normalized_intensity = str(intensity_value).strip()
            if normalized_intensity.endswith('級'):
                without_suffix = normalized_intensity[:-1].strip()
                if without_suffix in {'0', '1', '2', '3', '4', '5弱', '5強', '6弱', '6強', '7'}:
                    normalized_intensity = without_suffix
        normalized_areas.append(
            {
                'area': str(_first(area, 'AreaDesc', 'areaDesc', 'area', default='')),
                'county': _first(area, 'CountyName', 'countyName', 'county'),
                'intensity': normalized_intensity,
            }
        )
    if not report_no:
        report_no = hashlib.sha256(
            f'{dataset}|{occurred}|{latitude}|{longitude}'.encode()
        ).hexdigest()[:32]
    result = {
        'source': 'CWA',
        'dataset': dataset,
        'report_no': report_no,
        'occurred_at': occurred,
        'issued_at': issued,
        'latitude': latitude,
        'longitude': longitude,
        'location': location,
        'magnitude': _number(mag, 'magnitude'),
        'magnitude_type': str(mag_type) if mag_type else None,
        'depth_km': depth,
        'intensities': normalized_areas,
        'report_url': _first(
            info,
            'Web',
            'web',
            'ReportURL',
            'reportUrl',
            default=_first(item, 'Web', 'web', 'ReportURL', 'reportUrl'),
        ),
    }
    canonical = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    result['content_hash'] = hashlib.sha256(canonical.encode()).hexdigest()
    return result


def fetch_dataset(dataset: str, *, client=None):
    key = os.environ.get('CWA_API_KEY') or os.environ.get('ANXING_CWA_API_KEY')
    if not key:
        raise RuntimeError('ANXING_CWA_API_KEY is not configured')
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        response = client.get(
            f'{CWA_URL}/{dataset}', params={'Authorization': key, 'format': 'JSON', 'limit': 100}
        )
        response.raise_for_status()
        payload = response.json()
    finally:
        if own:
            client.close()
    if payload.get('success') == 'false' or 'records' not in payload:
        raise ValueError('invalid CWA response')
    return [normalize(dataset, row) for row in _records(payload)]
