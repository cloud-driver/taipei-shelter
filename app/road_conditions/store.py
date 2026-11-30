"""SQLite storage owned by the road module."""

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass

from .models import utc_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS road_reports (
    report_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    graph_version TEXT NOT NULL,
    edge_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('closure', 'congestion')),
    congestion_level INTEGER,
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'rejected', 'resolved', 'expired')),
    observed_at REAL NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL,
    version INTEGER NOT NULL CHECK (version >= 1),
    note TEXT,
    review_reason TEXT,
    CHECK (
        (kind = 'closure' AND congestion_level IS NULL) OR
        (kind = 'congestion' AND congestion_level IS NOT NULL AND congestion_level BETWEEN 1 AND 5)
    )
);
CREATE INDEX IF NOT EXISTS road_reports_traffic
    ON road_reports(event_id, graph_version, status, edge_id, created_at);
CREATE INDEX IF NOT EXISTS road_reports_duplicate
    ON road_reports(event_id, graph_version, owner_id, edge_id, kind, created_at);
CREATE INDEX IF NOT EXISTS road_reports_admin
    ON road_reports(event_id, status, created_at, report_id);
CREATE INDEX IF NOT EXISTS road_reports_expiry
    ON road_reports(event_id, graph_version, expires_at)
    WHERE status='confirmed' AND kind='congestion';
CREATE TABLE IF NOT EXISTS road_report_audit (
    report_id TEXT NOT NULL REFERENCES road_reports(report_id),
    version INTEGER NOT NULL,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    reviewer_id TEXT,
    reason TEXT NOT NULL,
    changed_at REAL NOT NULL,
    PRIMARY KEY (report_id, version)
);
CREATE TABLE IF NOT EXISTS road_report_replays (
    owner_id TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (owner_id, key)
);
CREATE INDEX IF NOT EXISTS road_report_replays_expiry ON road_report_replays(expires_at);
"""


def install_schema(db):
    with closing(db.connect()) as conn:
        try:
            conn.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nCOMMIT;')
        except sqlite3.Error:
            conn.rollback()
            raise


REPORT_FIELDS = (
    'report_id',
    'event_id',
    'graph_version',
    'edge_id',
    'kind',
    'congestion_level',
    'status',
    'observed_at',
    'created_at',
    'version',
    'expires_at',
)


def report_json(row, *, admin=False):
    fields = (*REPORT_FIELDS, 'note', 'review_reason') if admin else REPORT_FIELDS
    report = {field: row[field] for field in fields}
    for field in ('observed_at', 'created_at', 'expires_at'):
        if report[field] is not None:
            report[field] = utc_iso(report[field])
    return report


def apply_review(conn, row, status, reviewer_id, reason, now, expires_at):
    version = row['version'] + 1
    # Keep the most recent human reason in the admin view after automatic expiry.
    review_reason = reason if reviewer_id is not None else row['review_reason']
    conn.execute(
        'UPDATE road_reports SET status=?, version=?, review_reason=?, expires_at=? WHERE report_id=?',
        (status, version, review_reason, expires_at, row['report_id']),
    )
    conn.execute(
        'INSERT INTO road_report_audit VALUES (?, ?, ?, ?, ?, ?, ?)',
        (row['report_id'], version, row['status'], status, reviewer_id, reason, now),
    )
    return conn.execute(
        'SELECT * FROM road_reports WHERE report_id=?', (row['report_id'],)
    ).fetchone()


@dataclass(frozen=True)
class Traffic:
    count_closed: int
    counts: dict[str, int]
    effective_level: int | None
    multiplier: float | None

    @property
    def status(self):
        if self.count_closed:
            return 'closed'
        return 'congested' if self.effective_level is not None else 'clear'


def collect_traffic(conn, event, edge_id=None):
    params = [str(event.event_id), event.graph_version]
    query = """SELECT edge_id, owner_id, kind, congestion_level FROM road_reports
               WHERE event_id=? AND graph_version=? AND status='confirmed'"""
    if edge_id is not None:
        query += ' AND edge_id=?'
        params.append(edge_id)
    closures = Counter()
    votes = {}
    for row in conn.execute(query + ' ORDER BY created_at DESC, rowid DESC', params):
        edge = row['edge_id']
        if row['kind'] == 'closure':
            closures[edge] += 1
        else:
            votes.setdefault(edge, {}).setdefault(row['owner_id'], row['congestion_level'])
    return {
        edge: summarize(event, closures[edge], votes.get(edge, {}).values())
        for edge in closures.keys() | votes.keys()
    }


def summarize(event, closure_count=0, votes=()):
    counts = Counter(votes)
    level = None
    multiplier = 1.0
    if counts[4] + counts[5] >= event.road_congestion_reporter_threshold:
        level = 5 if counts[5] else 4
        multiplier = (
            event.road_congestion_high_multiplier if level == 5 else event.congestion_multiplier
        )
    return Traffic(
        closure_count,
        {f'level_{level}': counts[level] for level in range(1, 6)},
        level,
        None if closure_count else multiplier,
    )
