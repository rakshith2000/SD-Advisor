import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.advisor import compute_input_hash
from pipeline.history_enrichment import HistoryEnrichmentWorker


class FakeSettings:
    def __init__(self, **values):
        self.values = values
        self.assignment_groups = values.get('servicenow.assignment_groups', ['Service Desk'])
        self.aged_after_days = int(values.get('thresholds.aged_after_days', 5))

    def get(self, key, default=None):
        return self.values.get(key, default)

    def require(self, key):
        value = self.get(key)
        if not value:
            raise RuntimeError(f'missing {key}')
        return value


class FakeDb:
    def __init__(self, job=None, events=None, ticket=None, claim_result=1):
        self.job = job
        self.events = events or []
        self.ticket = ticket
        self.claim_result = claim_result
        self.queries = []
        self.writes = []

    def query_one(self, sql, params=()):
        self.queries.append((sql, params))
        if 'history_enrichment_job' in sql:
            return self.job
        if 'FROM watched_ticket' in sql:
            return self.ticket
        return None

    def query(self, sql, params=()):
        self.queries.append((sql, params))
        return self.events

    def execute(self, sql, params=()):
        self.writes.append((sql, params))
        return self.claim_result

    def insert(self, table, data, ignore=False):
        self.writes.append((table, data, ignore))
        return 1

    def update(self, table, values, conditions):
        self.writes.append((table, values, conditions))
        return 1

    def execute_many(self, sql, rows):
        self.writes.append((sql, rows))
        return len(rows)


class FakeIncidents:
    def __init__(self, history=None):
        self.history = history or []
        self.calls = []
        self.assignment_groups = ['Service Desk']

    def get_history(self, sys_id):
        self.calls.append(sys_id)
        return self.history


def worker(settings, db=None, incidents=None):
    return HistoryEnrichmentWorker(
        db or FakeDb(), incidents or FakeIncidents(), object(), settings)


def test_off_mode_preserves_the_existing_live_history_read():
    incidents = FakeIncidents([{'field': 'work_notes'}])
    enricher = worker(FakeSettings(), incidents=incidents)

    history, status = enricher.history_for({'sys_id': 'abc'})

    assert history == [{'field': 'work_notes'}]
    assert status == {'enabled': False, 'status': 'disabled'}
    assert incidents.calls == ['abc']


def test_enabled_mode_uses_saved_snapshot_not_live_rest():
    stamp = datetime.datetime(2026, 12, 1, 10, 30)
    db = FakeDb(
        job={'status': 'SUCCEEDED', 'last_success_at': stamp, 'last_error': None},
        events=[{'user_name': 'agent', 'update_time': stamp,
                 'field': 'work_notes', 'new': 'Called', 'old': ''}],
    )
    incidents = FakeIncidents([{'field': 'must not fetch'}])
    enricher = worker(FakeSettings(**{'history_rpa.enabled': True}), db, incidents)

    history, status = enricher.history_for({
        'incident_number': 'INC123', 'sys_id': 'abc',
    })

    assert history[0]['update_time'] == '2026-12-01 10:30:00'
    assert history[0]['new'] == 'Called'
    assert status['status'] == 'succeeded'
    assert status['last_success_at'] == stamp
    assert incidents.calls == []


def test_enabled_mode_marks_missing_snapshot_pending():
    enricher = worker(
        FakeSettings(**{'history_rpa.enabled': True}), db=FakeDb())

    history, status = enricher.history_for({
        'incident_number': 'INC123', 'sys_id': 'abc',
    })

    assert history == []
    assert status['status'] == 'pending'


def test_disabled_worker_does_not_query_or_start_a_browser():
    db = FakeDb()
    result = worker(FakeSettings(), db=db).run_batch()

    assert result == {'enabled': False, 'claimed': 0, 'succeeded': 0, 'failed': 0}
    assert db.queries == []


def test_due_query_is_scoped_and_batch_bounded():
    db = FakeDb()
    settings = FakeSettings(
        **{'history_rpa.enabled': True,
           'servicenow.assignment_groups': ['Service Desk', 'Network Ops']})
    incidents = FakeIncidents()
    incidents.assignment_groups = ['Service Desk', 'Network Ops']
    enricher = worker(settings, db=db, incidents=incidents)
    now = datetime.datetime(2026, 12, 19, 12, 0)
    cutoff = now - datetime.timedelta(days=1)

    enricher._due_tickets(now, cutoff, 5)

    sql, params = db.queries[0]
    assert 'w.assignment_group IN (%s, %s)' in sql
    assert 'LIMIT %s' in sql
    assert params == [
        now - datetime.timedelta(days=5), now, cutoff, now,
        'Service Desk', 'Network Ops', 5,
    ]


def test_history_content_invalidates_recommendation_cache_even_at_same_length():
    signals = {'risk_flags': []}
    first = [{'field': 'work_notes', 'text': 'First note'}]
    second = [{'field': 'work_notes', 'text': 'Updated note'}]

    assert compute_input_hash({}, signals, first, []) != compute_input_hash(
        {}, signals, second, [])


def test_history_events_are_persisted_as_a_single_bulk_write():
    db = FakeDb()
    enricher = worker(FakeSettings(), db=db)
    now = datetime.datetime(2026, 12, 19, 12, 0)
    events = [
        {'user_name': 'agent', 'update_time': '2026-12-01 10:30:00',
         'field': 'work_notes', 'new': 'Called', 'old': ''},
        {'user_name': 'agent', 'update_time': '2026-12-01 10:30:00',
         'field': 'work_notes', 'new': 'Called', 'old': ''},
    ]

    enricher._store_history('INC123', events, now)

    assert len(db.writes) == 1
    assert len(db.writes[0][1]) == 2
    assert db.writes[0][1][0][1] == db.writes[0][1][1][1]


def test_sso_credentials_are_only_sent_to_an_allowlisted_host():
    assert HistoryEnrichmentWorker._sso_host_allowed(
        'login.microsoftonline.com', ['login.microsoftonline.com'])
    assert HistoryEnrichmentWorker._sso_host_allowed(
        'tenant.login.microsoftonline.com', ['login.microsoftonline.com'])
    assert not HistoryEnrichmentWorker._sso_host_allowed(
        'login.microsoftonline.com.attacker.example', ['login.microsoftonline.com'])
    assert not HistoryEnrichmentWorker._sso_host_allowed(
        'login.microsoftonline.com', None)


def test_root_browser_requires_explicit_no_sandbox_opt_in(monkeypatch):
    import pipeline.history_enrichment as module

    class Options:
        def __init__(self):
            self.arguments = []

        def add_argument(self, argument):
            self.arguments.append(argument)

    monkeypatch.setattr(module, '_is_root_process', lambda: True)
    options = Options()
    enricher = worker(FakeSettings())

    try:
        enricher._configure_root_sandbox(options)
    except Exception as exc:
        assert 'allow_root_no_sandbox=true' in str(exc)
    else:
        raise AssertionError('root must not run Chrome without explicit opt-in')
    assert '--no-sandbox' not in options.arguments


def test_root_browser_adds_no_sandbox_only_when_explicitly_enabled(monkeypatch):
    import pipeline.history_enrichment as module

    class Options:
        def __init__(self):
            self.arguments = []

        def add_argument(self, argument):
            self.arguments.append(argument)

    monkeypatch.setattr(module, '_is_root_process', lambda: True)
    options = Options()
    enricher = worker(FakeSettings(**{
        'history_rpa.allow_root_no_sandbox': True,
    }))

    enricher._configure_root_sandbox(options)

    assert options.arguments == ['--no-sandbox']


def test_root_no_sandbox_setting_does_not_disable_sandbox_for_nonroot(monkeypatch):
    import pipeline.history_enrichment as module

    class Options:
        def __init__(self):
            self.arguments = []

        def add_argument(self, argument):
            self.arguments.append(argument)

    monkeypatch.setattr(module, '_is_root_process', lambda: False)
    options = Options()
    enricher = worker(FakeSettings(**{
        'history_rpa.allow_root_no_sandbox': True,
    }))

    enricher._configure_root_sandbox(options)

    assert '--no-sandbox' not in options.arguments


def test_ticket_ready_check_finds_incident_inside_service_now_iframe():
    from selenium.webdriver.common.by import By

    class Element:
        def __init__(self, text='', value=''):
            self.text = text
            self.value = value

        def get_attribute(self, name):
            return self.value if name == 'value' else None

    class Switch:
        def __init__(self, driver):
            self.driver = driver

        def default_content(self):
            self.driver.context = ()

        def frame(self, frame):
            self.driver.context += (frame,)

        def parent_frame(self):
            self.driver.context = self.driver.context[:-1]

    class Driver:
        def __init__(self):
            self.context = ()
            self.switch_to = Switch(self)

        def find_element(self, by, selector):
            if by == By.TAG_NAME and selector == 'body':
                text = 'ServiceNow shell' if not self.context else 'INC2863150 Incident'
                return Element(text)
            raise AssertionError((by, selector))

        def find_elements(self, by, selector):
            if by == By.TAG_NAME and selector == 'iframe':
                return ['gsft_main'] if not self.context else []
            if by == By.CSS_SELECTOR and selector == 'input':
                return []
            return []

    driver = Driver()

    assert HistoryEnrichmentWorker._incident_identifier_present(
        driver, 'INC2863150', 'a' * 32, By)
    assert driver.context == ()


def test_ticket_ready_check_rejects_shell_without_incident_record():
    from selenium.webdriver.common.by import By

    class Element:
        text = 'ServiceNow login or shell'

        @staticmethod
        def get_attribute(_name):
            return ''

    class Switch:
        @staticmethod
        def default_content():
            return None

        @staticmethod
        def parent_frame():
            return None

        @staticmethod
        def frame(_frame):
            return None

    class Driver:
        switch_to = Switch()

        @staticmethod
        def find_element(_by, _selector):
            return Element()

        @staticmethod
        def find_elements(_by, _selector):
            return []

    assert not HistoryEnrichmentWorker._incident_identifier_present(
        Driver(), 'INC2863150', 'a' * 32, By)


def test_manual_refresh_requires_the_feature_to_be_enabled():
    db = FakeDb()
    enricher = worker(FakeSettings(), db=db)

    try:
        enricher.run_ticket('INC123')
    except Exception as exc:
        assert 'disabled' in str(exc)
    else:
        raise AssertionError('manual RPA should respect the off switch')
    assert db.queries == []


def test_manual_refresh_requires_a_ticket_in_active_local_scope():
    db = FakeDb(ticket=None)
    enricher = worker(FakeSettings(**{'history_rpa.enabled': True}), db=db)

    try:
        enricher.run_ticket('INC123')
    except Exception as exc:
        assert 'active synced ticket scope' in str(exc)
    else:
        raise AssertionError('untracked ticket should not be opened')


def test_manual_refresh_runs_ticket_and_reports_history_count(monkeypatch):
    db = FakeDb(ticket={
        'incident_number': 'INC123',
        'sys_id': 'a' * 32,
        'assignment_group': 'Service Desk',
    })
    incidents = FakeIncidents([{'field': 'work_notes', 'new': 'Called'}])
    enricher = worker(
        FakeSettings(**{'history_rpa.enabled': True}), db=db, incidents=incidents)

    class Driver:
        def quit(self):
            pass

    monkeypatch.setattr(enricher, '_new_driver', lambda: Driver())
    monkeypatch.setattr(enricher, '_sso_login', lambda _driver: None)
    monkeypatch.setattr(enricher, '_open_ticket', lambda _driver, _ticket: None)

    result = enricher.run_ticket('INC123')

    assert result['incident_number'] == 'INC123'
    assert result['claimed'] == 1
    assert result['succeeded'] == 1
    assert result['failed'] == 0
    assert result['history_events'] == 1
    assert incidents.calls == ['a' * 32]


def test_manual_refresh_does_not_duplicate_a_ticket_already_leased():
    db = FakeDb(ticket={
        'incident_number': 'INC123',
        'sys_id': 'a' * 32,
        'assignment_group': 'Service Desk',
    }, claim_result=0)
    enricher = worker(
        FakeSettings(**{'history_rpa.enabled': True}), db=db)

    try:
        enricher.run_ticket('INC123')
    except Exception as exc:
        assert 'already being processed' in str(exc)
    else:
        raise AssertionError('an active worker lease must prevent duplicate RPA')
