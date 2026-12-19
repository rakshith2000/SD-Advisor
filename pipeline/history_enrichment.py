"""Rate-limited ServiceNow UI visits followed by durable history snapshots."""

import datetime
import hashlib
import json
import os
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import quote, urlparse

from core.logging_setup import get_logger
from core.timeutil import TS_FORMAT, utc_now

log = get_logger('pipeline.history_enrichment')


def _is_root_process() -> bool:
    get_effective_uid = getattr(os, 'geteuid', None)
    return get_effective_uid is not None and get_effective_uid() == 0


class HistoryEnrichmentError(RuntimeError):
    """A browser visit or history refresh did not complete."""


class HistoryEnrichmentWorker:
    def __init__(self, db, incidents, vault, settings):
        self.db = db
        self.incidents = incidents
        self.vault = vault
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return bool(self.settings.get('history_rpa.enabled', False))

    def history_for(self, ticket: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Return the durable snapshot while enabled, otherwise use REST live."""
        if not self.enabled:
            return self.incidents.get_history(ticket.get('sys_id', '')), {
                'enabled': False, 'status': 'disabled',
            }

        number = ticket.get('incident_number')
        if not number:
            return [], {'enabled': True, 'status': 'pending'}

        job = self.db.query_one(
            'SELECT status, last_success_at, last_error FROM history_enrichment_job '
            'WHERE incident_number = %s', (number,))
        history = self.db.query(
            'SELECT user_name, update_time, field_name AS field, new_value AS new, '
            'old_value AS old FROM incident_history_event '
            'WHERE incident_number = %s ORDER BY update_time, id', (number,))
        for event in history:
            stamp = event.get('update_time')
            if isinstance(stamp, datetime.datetime):
                event['update_time'] = stamp.strftime(TS_FORMAT)

        status = job['status'].lower() if job else 'pending'
        return history, {
            'enabled': True,
            'status': status,
            'last_success_at': job.get('last_success_at') if job else None,
            'last_error': job.get('last_error') if job else None,
        }

    def run_batch(self) -> Dict[str, Any]:
        """Refresh one bounded batch; never called from a request or sync path."""
        if not self.enabled:
            return {'enabled': False, 'claimed': 0, 'succeeded': 0, 'failed': 0}

        now = utc_now()
        refresh_days = max(1, int(self.settings.get('history_rpa.refresh_interval_days', 1)))
        refresh_before = now - datetime.timedelta(days=refresh_days)
        batch_size = max(1, int(self.settings.get('history_rpa.max_tickets_per_run', 5)))
        candidates = self._due_tickets(now, refresh_before, batch_size)
        page_timeout = int(self.settings.get('history_rpa.page_load_timeout_seconds', 60))
        interval = int(self.settings.get('history_rpa.min_interval_seconds', 10))
        settle = int(self.settings.get('history_rpa.history_settle_seconds', 5))
        lease_minutes = max(
            20, (batch_size * (page_timeout + interval + settle) + 299) // 60)
        claimed = [ticket for ticket in candidates
                   if self._claim(ticket, now, refresh_before, lease_minutes)]
        if not claimed:
            return {'enabled': True, 'claimed': 0, 'succeeded': 0, 'failed': 0}

        return self._process_claimed(claimed, now)

    def run_ticket(self, incident_number: str) -> Dict[str, Any]:
        """Immediately enrich one active ticket already synced in this scope."""
        if not self.enabled:
            raise HistoryEnrichmentError(
                'History RPA is disabled. Enable history_rpa.enabled before running it.')

        number = incident_number.strip()
        ticket = self.db.query_one(
            'SELECT incident_number, sys_id, assignment_group FROM watched_ticket '
            'WHERE incident_number = %s AND active = 1', (number,))
        if not ticket:
            raise HistoryEnrichmentError(
                f'{number} is not in the active synced ticket scope. Run a sync first '
                'and verify its status and assignment group.')

        groups = getattr(self.incidents, 'assignment_groups',
                         self.settings.assignment_groups)
        if groups and ticket.get('assignment_group') not in groups:
            raise HistoryEnrichmentError(
                f'{number} is outside the configured assignment-group scope.')

        if not ticket.get('sys_id'):
            raise HistoryEnrichmentError(f'{number} has no ServiceNow sys_id in the local snapshot.')

        now = utc_now()
        page_timeout = int(self.settings.get('history_rpa.page_load_timeout_seconds', 60))
        interval = int(self.settings.get('history_rpa.min_interval_seconds', 10))
        settle = int(self.settings.get('history_rpa.history_settle_seconds', 5))
        lease_minutes = max(20, (page_timeout + interval + settle + 59) // 60)
        refresh_before = now + datetime.timedelta(seconds=1)
        if not self._claim(ticket, now, refresh_before, lease_minutes, force=True):
            raise HistoryEnrichmentError(
                f'{number} is already being processed by another history worker.')

        result = self._process_claimed([ticket], now)
        result['incident_number'] = number
        result['history_events'] = result.pop('event_counts', {}).get(number, 0)
        result['error'] = result.pop('errors', {}).get(number)
        return result

    def _process_claimed(self, claimed: List[Dict[str, Any]],
                         now: datetime.datetime) -> Dict[str, Any]:
        driver = None
        succeeded = failed = 0
        event_counts: Dict[str, int] = {}
        errors: Dict[str, str] = {}
        try:
            driver = self._new_driver()
            self._sso_login(driver)
            minimum_interval = max(
                0, int(self.settings.get('history_rpa.min_interval_seconds', 10)))

            for index, ticket in enumerate(claimed):
                if index and minimum_interval:
                    time.sleep(minimum_interval)
                try:
                    self._open_ticket(driver, ticket)
                    history = self.incidents.get_history(ticket['sys_id'])
                    self._store_history(ticket['incident_number'], history, now)
                    self._mark_succeeded(ticket['incident_number'], now)
                    event_counts[ticket['incident_number']] = len(history)
                    succeeded += 1
                except Exception as exc:
                    self._mark_retry(ticket['incident_number'], exc, now)
                    errors[ticket['incident_number']] = (
                        f'{type(exc).__name__}: {exc}')
                    failed += 1
                    log.exception('History enrichment failed for %s',
                                  ticket['incident_number'])
        except Exception as exc:
            for ticket in claimed:
                self._mark_retry(ticket['incident_number'], exc, now)
                errors[ticket['incident_number']] = (
                    f'{type(exc).__name__}: {exc}')
            failed = len(claimed)
            log.exception('History enrichment browser session failed')
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    log.exception('Could not close the history-enrichment browser')

        result = {
            'enabled': True, 'claimed': len(claimed),
            'succeeded': succeeded, 'failed': failed,
            'event_counts': event_counts,
            'errors': errors,
        }
        log.info('History enrichment batch: %d claimed, %d succeeded, %d failed',
                 len(claimed), succeeded, failed)
        return result

    def _due_tickets(self, now: datetime.datetime,
                     refresh_before: datetime.datetime,
                     limit: int) -> List[Dict[str, Any]]:
        group_clause = ''
        groups = getattr(self.incidents, 'assignment_groups',
                         self.settings.assignment_groups)
        aged_cutoff = now - datetime.timedelta(days=self.settings.aged_after_days)
        if groups:
            group_clause = ' AND w.assignment_group IN (' + ', '.join(['%s'] * len(groups)) + ')'

        return self.db.query(
            'SELECT w.incident_number, w.sys_id '
            'FROM watched_ticket w '
            'LEFT JOIN history_enrichment_job j '
            'ON j.incident_number = w.incident_number '
            'WHERE w.active = 1 '
            'AND w.opened_at <= %s '
            'AND (j.incident_number IS NULL '
            "OR j.status = 'PENDING' "
            "OR (j.status = 'RETRY' AND "
            '(j.next_attempt_at IS NULL OR j.next_attempt_at <= %s)) '
            "OR (j.status = 'SUCCEEDED' AND j.last_success_at <= %s) "
            "OR (j.status = 'RUNNING' AND j.lease_until <= %s))"
            + group_clause +
            ' ORDER BY COALESCE(j.last_success_at, w.opened_at), w.opened_at '
            'LIMIT %s',
            [aged_cutoff, now, refresh_before, now] +
            groups + [limit])

    def _claim(self, ticket: Dict[str, Any], now: datetime.datetime,
               refresh_before: datetime.datetime,
               lease_minutes: int, force: bool = False) -> bool:
        number = ticket['incident_number']
        self.db.insert('history_enrichment_job', {
            'incident_number': number,
            'sys_id': ticket['sys_id'],
            'status': 'PENDING',
            'attempt_count': 0,
            'next_attempt_at': None,
            'last_attempt_at': None,
            'last_success_at': None,
            'lease_until': None,
            'last_error': None,
            'updated_at': now,
        }, ignore=True)
        eligible = (
            "status = 'PENDING' OR status = 'RETRY' OR status = 'SUCCEEDED' "
            "OR (status = 'RUNNING' AND lease_until <= %s)"
            if force else
            "status = 'PENDING' OR (status = 'RETRY' AND "
            "(next_attempt_at IS NULL OR next_attempt_at <= %s)) "
            "OR (status = 'SUCCEEDED' AND last_success_at <= %s) "
            "OR (status = 'RUNNING' AND lease_until <= %s)"
        )
        claim_params = [ticket['sys_id'], now, now + datetime.timedelta(minutes=lease_minutes),
                        now, number]
        if force:
            claim_params.append(now)
        else:
            claim_params.extend([now, refresh_before, now])
        changed = self.db.execute(
            "UPDATE history_enrichment_job SET status = 'RUNNING', sys_id = %s, "
            'attempt_count = attempt_count + 1, last_attempt_at = %s, '
            'next_attempt_at = NULL, lease_until = %s, updated_at = %s '
            f'WHERE incident_number = %s AND ({eligible})',
            claim_params)
        return changed > 0

    def _store_history(self, number: str,
                       history: List[Dict[str, Any]],
                       now: datetime.datetime) -> None:
        rows = []
        for event in history:
            values = {
                'user_name': str(event.get('user_name') or ''),
                'update_time': event.get('update_time'),
                'field': str(event.get('field') or ''),
                'new': str(event.get('new') or ''),
                'old': str(event.get('old') or ''),
            }
            if isinstance(values['update_time'], str) and not values['update_time'].strip():
                values['update_time'] = None
            fingerprint = hashlib.sha256(
                json.dumps(values, sort_keys=True, default=str).encode('utf-8')
            ).hexdigest()
            rows.append((
                number, fingerprint, values['user_name'], values['update_time'],
                values['field'], values['new'], values['old'], now, now,
            ))
        self.db.execute_many(
            'INSERT INTO incident_history_event '
            '(incident_number, fingerprint, user_name, update_time, field_name, '
            'new_value, old_value, first_seen_at, last_seen_at) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) '
            'ON DUPLICATE KEY UPDATE last_seen_at = VALUES(last_seen_at)',
            rows)

    def _mark_succeeded(self, number: str, now: datetime.datetime) -> None:
        self.db.update('history_enrichment_job', {
            'status': 'SUCCEEDED',
            'last_success_at': now,
            'next_attempt_at': None,
            'lease_until': None,
            'last_error': None,
            'updated_at': now,
        }, [{'col': 'incident_number', 'op': 'eq', 'val': number}])

    def _mark_retry(self, number: str, error: Exception,
                    now: datetime.datetime) -> None:
        row = self.db.query_one(
            'SELECT attempt_count FROM history_enrichment_job '
            'WHERE incident_number = %s', (number,)) or {}
        delay_minutes = min(360, 2 ** min(int(row.get('attempt_count') or 1), 8))
        message = f'{type(error).__name__}: {error}'[:1000]
        self.db.update('history_enrichment_job', {
            'status': 'RETRY',
            'next_attempt_at': now + datetime.timedelta(minutes=delay_minutes),
            'lease_until': None,
            'last_error': message,
            'updated_at': now,
        }, [{'col': 'incident_number', 'op': 'eq', 'val': number}])

    def _new_driver(self):
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service
        except ImportError as exc:
            raise HistoryEnrichmentError(
                'Selenium is not installed; install the project requirements.') from exc

        options = Options()
        if bool(self.settings.get('history_rpa.headless', True)):
            options.add_argument('--headless=new')
        options.add_argument('--incognito')
        options.add_argument('--window-size=1280,1000')
        options.add_argument('--disable-gpu')
        self._configure_root_sandbox(options)

        binary = str(self.settings.get('history_rpa.chrome_binary', '') or '').strip()
        if binary:
            options.binary_location = binary

        driver_path = str(self.settings.get('history_rpa.chrome_driver_path', '') or '').strip()
        if driver_path:
            return webdriver.Chrome(service=Service(driver_path), options=options)
        return webdriver.Chrome(options=options)

    def _configure_root_sandbox(self, options) -> None:
        """Only disable Chrome's sandbox for root when explicitly configured."""
        is_root = _is_root_process()
        allow_root_no_sandbox = bool(
            self.settings.get('history_rpa.allow_root_no_sandbox', False))

        if is_root and not allow_root_no_sandbox:
            raise HistoryEnrichmentError(
                'Chrome cannot run as root with its sandbox enabled. Prefer running '
                'the worker as an unprivileged account. If that is not possible, '
                'explicitly set history_rpa.allow_root_no_sandbox=true and accept '
                'the reduced browser isolation risk.')
        if is_root:
            log.warning(
                'Starting Chrome as root with --no-sandbox. Browser isolation is '
                'disabled; restrict this host and the browser to the trusted '
                'ServiceNow instance.')
            options.add_argument('--no-sandbox')
        elif allow_root_no_sandbox:
            log.warning(
                'history_rpa.allow_root_no_sandbox is set, but the process is '
                'not root; Chrome sandbox remains enabled.')

    def _sso_login(self, driver) -> None:
        try:
            from selenium.common.exceptions import TimeoutException
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.support.ui import WebDriverWait
        except ImportError as exc:
            raise HistoryEnrichmentError('Selenium is not installed.') from exc

        base_url = str(self.settings.require('servicenow.url')).rstrip('/')
        base_host = (urlparse(base_url).hostname or '').lower()
        driver.set_page_load_timeout(
            int(self.settings.get('history_rpa.page_load_timeout_seconds', 60)))
        driver.get(base_url)

        wait = WebDriverWait(driver, 30)
        email_locators = [
            (By.NAME, 'loginfmt'), (By.CSS_SELECTOR, 'input[type="email"]'),
        ]
        on_instance = self._host_matches(driver.current_url, base_host)
        visible_email = any(
            element.is_displayed()
            for locator in email_locators
            for element in driver.find_elements(*locator))
        if on_instance and not visible_email:
            return

        email = self._first_visible(driver, wait, email_locators)
        if email is None:
            if self._host_matches(driver.current_url, base_host):
                return
            raise HistoryEnrichmentError(
                'SSO email field was not found; refusing to send credentials.')

        sso_host = (urlparse(driver.current_url).hostname or '').lower()
        allowed_hosts = self.settings.get(
            'history_rpa.sso_allowed_hosts', ['login.microsoftonline.com'])
        if not self._sso_host_allowed(sso_host, allowed_hosts):
            raise HistoryEnrichmentError(
                f'Refusing to send SSO credentials to unapproved host {sso_host!r}.')

        vault_path = self.settings.get('vault.paths.servicenow_rpa', '')
        if not vault_path:
            raise HistoryEnrichmentError(
                'Set vault.paths.servicenow_rpa to the Vault path containing the SSO credentials.')
        username, password = self.vault.credential_pair(str(vault_path))
        email.send_keys(username)
        self._click_submit(driver, wait, By, EC)

        password_input = self._first_visible(driver, wait, [
            (By.NAME, 'passwd'), (By.CSS_SELECTOR, 'input[type="password"]'),
        ])
        if password_input is None:
            raise HistoryEnrichmentError('SSO password field was not found.')
        sso_host = (urlparse(driver.current_url).hostname or '').lower()
        if not self._sso_host_allowed(sso_host, allowed_hosts):
            raise HistoryEnrichmentError(
                f'Refusing to send SSO credentials to unapproved host {sso_host!r}.')
        password_input.send_keys(password)
        self._click_submit(driver, wait, By, EC)

        try:
            WebDriverWait(driver, 120).until(
                lambda browser: self._host_matches(browser.current_url, base_host))
        except TimeoutException as exc:
            raise HistoryEnrichmentError(
                'SSO did not return to ServiceNow; MFA or conditional access may require '
                'a supported service-account sign-in flow.') from exc

    @staticmethod
    def _first_visible(driver, wait, locators):
        from selenium.common.exceptions import TimeoutException

        for locator in locators:
            try:
                return wait.until(lambda browser: next(
                    (element for element in browser.find_elements(*locator)
                     if element.is_displayed()), None))
            except TimeoutException:
                continue
        return None

    @staticmethod
    def _click_submit(driver, wait, by, expected_conditions) -> None:
        submit = wait.until(expected_conditions.element_to_be_clickable(
            (by.CSS_SELECTOR, 'input[type="submit"], button[type="submit"]')))
        submit.click()

    @staticmethod
    def _host_matches(url: str, expected: str) -> bool:
        host = (urlparse(url).hostname or '').lower()
        return bool(expected and (host == expected or host.endswith('.' + expected)))

    @staticmethod
    def _sso_host_allowed(host: str, allowed_hosts: Any) -> bool:
        if isinstance(allowed_hosts, str):
            allowed_hosts = [allowed_hosts]
        if not isinstance(allowed_hosts, (list, tuple)):
            return False
        return any(
            host == allowed.lower() or host.endswith('.' + allowed.lower())
            for allowed in allowed_hosts
            if isinstance(allowed, str) and allowed.strip()
        )

    def _open_ticket(self, driver, ticket: Dict[str, Any]) -> None:
        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait

        base_url = str(self.settings.require('servicenow.url')).rstrip('/')
        sys_id = quote(str(ticket['sys_id']), safe='')
        url = f'{base_url}/nav_to.do?uri=incident.do?sys_id={sys_id}'
        driver.get(url)
        timeout = int(self.settings.get('history_rpa.page_load_timeout_seconds', 60))
        wait = WebDriverWait(driver, timeout)
        wait.until(lambda browser: browser.execute_script(
            'return document.readyState') == 'complete')
        expected_host = (urlparse(base_url).hostname or '').lower()
        if not self._host_matches(driver.current_url, expected_host):
            raise HistoryEnrichmentError('Incident navigation left the ServiceNow host.')
        number = str(ticket['incident_number'])

        def incident_is_loaded(browser) -> bool:
            browser.switch_to.default_content()
            return self._incident_identifier_present(browser, number, sys_id, By)

        try:
            wait.until(incident_is_loaded)
        except TimeoutException as exc:
            location = driver.current_url
            raise HistoryEnrichmentError(
                f'Incident {number} did not appear in the ServiceNow page or its '
                f'frames within {timeout}s. Current page: {location}. '
                'Check whether nav_to.do reaches the incident form and whether the '
                'configured account can view it.') from exc

        settle_seconds = max(
            0, int(self.settings.get('history_rpa.history_settle_seconds', 5)))
        if settle_seconds:
            time.sleep(settle_seconds)

    @staticmethod
    def _incident_identifier_present(driver, number: str,
                                    sys_id: str, by) -> bool:
        from selenium.common.exceptions import (
            NoSuchElementException, StaleElementReferenceException,
            WebDriverException,
        )

        def document_matches() -> bool:
            try:
                body_text = driver.find_element(by.TAG_NAME, 'body').text or ''
                if number in body_text:
                    return True
                values = [
                    (element.get_attribute('value') or '')
                    for element in driver.find_elements(by.CSS_SELECTOR, 'input')
                ]
                return number in values or sys_id.lower() in {
                    value.lower() for value in values}
            except (NoSuchElementException, StaleElementReferenceException):
                return False

        def search_frames(depth: int) -> bool:
            if document_matches():
                return True
            if depth >= 3:
                return False
            frames = driver.find_elements(by.TAG_NAME, 'iframe')
            for index in range(len(frames)):
                switched = False
                try:
                    frames = driver.find_elements(by.TAG_NAME, 'iframe')
                    driver.switch_to.frame(frames[index])
                    switched = True
                    if search_frames(depth + 1):
                        return True
                except (NoSuchElementException, StaleElementReferenceException,
                        WebDriverException):
                    continue
                finally:
                    if switched:
                        try:
                            driver.switch_to.parent_frame()
                        except WebDriverException:
                            driver.switch_to.default_content()
            return False

        try:
            return search_frames(0)
        finally:
            try:
                driver.switch_to.default_content()
            except WebDriverException:
                pass
