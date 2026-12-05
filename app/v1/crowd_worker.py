"""Refresh time-dependent state and deliver committed FCM notifications on Linux."""

import asyncio
import json
import logging
import os
import time

from .. import fcm
from .common import format_utc, utc_now
from .crowd import maintain


def process_pending(db, project, sender=fcm.send_message, *, roads=None):
    with db.transaction() as conn:
        maintain(conn)
        if roads is not None:
            roads.maintain(conn)
        conn.execute(
            'DELETE FROM v1_crowd_push WHERE expires<=? OR NOT EXISTS '
            '(SELECT 1 FROM push_devices p JOIN app_users u ON u.id=p.user_id '
            "WHERE p.device_id=v1_crowd_push.device_id AND p.user_id=v1_crowd_push.user_id AND u.status='active')",
            (format_utc(utc_now()),),
        )
    if not project:
        return
    for _ in range(32):
        with db.transaction() as conn:
            now = time.time()
            job = conn.execute(
                """
                SELECT q.*,p.push_token FROM v1_crowd_push q JOIN push_devices p
                ON p.device_id=q.device_id AND p.user_id=q.user_id
                JOIN app_users u ON u.id=q.user_id AND u.status='active'
                WHERE q.next_attempt<=? AND q.expires>? ORDER BY q.next_attempt,q.rowid LIMIT 1
            """,
                (now, format_utc(now)),
            ).fetchone()
            if not job:
                return
            key = (job['notification_id'], job['device_id'])
            data = json.loads(job['payload'])
            if data['type'] == 'route_changed':
                current = conn.execute(
                    'SELECT 1 FROM v1_routes r JOIN v1_events e ON e.event_id=r.event_id '
                    "WHERE r.route_id=? AND r.event_id=? AND r.user_id=? AND r.status='reroute_required' "
                    'AND r.reroute_reason=? '
                    'AND r.superseded_by_route_id IS NULL AND r.check_in_id IS NULL '
                    'AND r.valid_until>? AND e.is_active=1 AND e.ends_at>? '
                    'AND NOT EXISTS (SELECT 1 FROM v1_check_ins c WHERE c.event_id=r.event_id '
                    'AND c.user_id=r.user_id AND c.departed_at IS NULL)',
                    (
                        data['route_id'],
                        data['event_id'],
                        job['user_id'],
                        data['reason'],
                        format_utc(now),
                        format_utc(now),
                    ),
                ).fetchone()
                if not current:
                    conn.execute('DELETE FROM v1_crowd_push WHERE notification_id=?', (key[0],))
                    continue
            conn.execute(
                'UPDATE v1_crowd_push SET attempts=attempts+1,next_attempt=? '
                'WHERE notification_id=? AND device_id=?',
                (now + 120, *key),
            )
        if data['type'] == 'crowd_rating_requested':
            body = '請回報現場擁擠程度。'
        else:
            body = {
                'road_closed': '原路線有道路封閉，請開啟路線重新規劃。',
                'road_congested': '原路線道路擁擠，請開啟路線重新規劃。',
            }.get(data['reason'], '原目的地已暫停推薦，請開啟路線重新規劃。')
        try:
            sender(project, job['push_token'], '安行避難演練', body, data)
        except Exception:
            logging.getLogger(__name__).warning('FCM delivery failed for notification %s', key[0])
            delay = min(300, 5 * 2 ** min(job['attempts'], 6))
            with db.transaction() as conn:
                conn.execute(
                    'UPDATE v1_crowd_push SET next_attempt=? WHERE notification_id=? AND device_id=? AND attempts=?',
                    (time.time() + delay, *key, job['attempts'] + 1),
                )
        else:
            with db.transaction() as conn:
                conn.execute(
                    'DELETE FROM v1_crowd_push WHERE notification_id=? AND device_id=?', key
                )


async def crowd_loop(db, roads):
    while True:
        try:
            await asyncio.to_thread(
                process_pending, db, os.environ.get('ANXING_FCM_PROJECT_ID'), roads=roads
            )
        except Exception:
            logging.getLogger(__name__).exception('Crowd maintenance failed')
        await asyncio.sleep(5)
