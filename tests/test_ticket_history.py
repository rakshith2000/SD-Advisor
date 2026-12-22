import datetime

from pipeline.history import (delete_history, history_event_hash,
                              latest_history_time, load_history, upsert_history)


class FakeHistoryDb:
    def __init__(self):
        self.rows = {}
        self.deleted = []

    def upsert(self, table, record, update_columns=None):
        key = (record['incident_number'], record['event_hash'])
        self.rows[key] = dict(record)

    def query_one(self, sql, params=None):
        number = params[0]
        times = [r['update_time'] for (n, _), r in self.rows.items()
                 if n == number and r['update_time']]
        return {'latest': max(times)} if times else None

    def query(self, sql, params=None):
        number = params[0]
        rows = [dict(r) for (n, _), r in self.rows.items() if n == number]
        return sorted(rows, key=lambda r: r['update_time'] or datetime.datetime.min)

    def delete(self, table, conditions):
        number = conditions[0]['val']
        keys = [key for key in self.rows if key[0] == number]
        for key in keys:
            del self.rows[key]
            self.deleted.append(number)
        return len(keys)


def test_history_upsert_is_idempotent():
    db = FakeHistoryDb()
    events = [{
        'update_time': datetime.datetime(2026, 10, 1, 12, 0),
        'user_name': 'Agent One',
        'field': 'work_notes',
        'old': '',
        'new': 'Investigating',
    }]

    assert upsert_history(db, 'INC100', events) == 1
    assert upsert_history(db, 'INC100', events) == 1

    number, event_hash = next(iter(db.rows))
    assert number == 'INC100'
    assert event_hash == history_event_hash('INC100', events[0])


def test_history_load_and_latest_time():
    db = FakeHistoryDb()
    events = [{
        'update_time': datetime.datetime(2026, 10, 1, 12, 0),
        'user_name': 'Agent One',
        'field': 'work_notes',
        'old': '',
        'new': 'Investigating',
    }]
    upsert_history(db, 'INC100', events)

    loaded = load_history(db, 'INC100')
    assert loaded[0]['field'] == 'work_notes'
    assert loaded[0]['new'] == 'Investigating'
    assert latest_history_time(db, 'INC100') == events[0]['update_time']


def test_retired_ticket_history_is_deleted():
    db = FakeHistoryDb()
    upsert_history(db, 'INC100', [{
        'update_time': datetime.datetime(2026, 10, 1, 12, 0),
        'user_name': 'system',
        'field': 'state',
        'old': 'New',
        'new': 'In Progress',
    }])

    assert delete_history(db, 'INC100') == 1
    assert load_history(db, 'INC100') == []
