"""Local storage for incident history events."""

import datetime
import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional

from core.timeutil import utc_now


HISTORY_OVERLAP_SECONDS = 300


def history_event_hash(incident_number: str, event: Dict[str, Any]) -> str:
    payload = json.dumps({
        'incident_number': incident_number,
        'update_time': event.get('update_time'),
        'user_name': event.get('user_name'),
        'field': event.get('field'),
        'old': event.get('old'),
        'new': event.get('new'),
    }, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def load_history(db, incident_number: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    sql = """
        SELECT update_time, user_name, field, old_value AS old_value,
               new_value AS new_value
          FROM ticket_history
         WHERE incident_number = %s
         ORDER BY update_time ASC, id ASC
    """
    params: List[Any] = [incident_number]
    if limit:
        sql += ' LIMIT %s'
        params.append(int(limit))
    rows = db.query(sql, params)
    return [{
        'update_time': row.get('update_time'),
        'user_name': row.get('user_name'),
        'field': row.get('field'),
        'old': row.get('old_value'),
        'new': row.get('new_value'),
    } for row in rows]


def latest_history_time(db, incident_number: str) -> Optional[datetime.datetime]:
    row = db.query_one(
        'SELECT MAX(update_time) AS latest FROM ticket_history WHERE incident_number = %s',
        (incident_number,),
    )
    return row.get('latest') if row else None


def upsert_history(db, incident_number: str,
                   events: Iterable[Dict[str, Any]]) -> int:
    written = 0
    for event in events:
        event_hash = history_event_hash(incident_number, event)
        db.upsert('ticket_history', {
            'incident_number': incident_number,
            'event_hash': event_hash,
            'update_time': event.get('update_time'),
            'user_name': event.get('user_name') or 'system',
            'field': event.get('field') or '',
            'old_value': event.get('old') or '',
            'new_value': event.get('new') or '',
            'synced_at': utc_now(),
        }, update_columns=[
            'update_time', 'user_name', 'field', 'old_value', 'new_value', 'synced_at'
        ])
        written += 1
    return written


def delete_history(db, incident_number: str) -> int:
    return db.delete(
        'ticket_history',
        [{'col': 'incident_number', 'op': 'eq', 'val': incident_number}],
    )
