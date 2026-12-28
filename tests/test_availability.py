import contextlib
from email.utils import formatdate
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import main
from tracking import Ledger
from watchers import amd, banks, cibc, workday
from watchers.availability import Client, retry_after
from test_integrations import DESCRIPTION, response, wd_detail, wd_item


def unavailable(status, after=None):
    result = response(status=status)
    if after:
        result.raise_for_status.side_effect.response.headers['Retry-After'] = str(after)
    return result


def page(req='123'):
    return response({'total': 1, 'jobPostings': [wd_item(req)]})


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name)
        sleeper = patch('watchers.availability.time.sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_amd_timeout_recovery_and_bound(self):
        session = Mock()
        job = dict(req_id='45', title='Software Engineering Intern', categories=[],
                   country='Canada', full_location='Markham, Canada')
        session.get.side_effect = [requests.ConnectTimeout(), response(
            {'totalCount': 1, 'jobs': [{'data': job}]})]
        self.assertEqual(amd.fetch_postings(session)[0].job_id, '45')
        self.assertEqual(session.get.call_count, 2)
        session.get.reset_mock()
        session.get.side_effect = requests.Timeout()
        with self.assertRaises(requests.Timeout):
            amd.fetch_postings(session)
        self.assertEqual(session.get.call_count, 2)

    def test_backoff_and_non_retryable_failures(self):
        request = Mock(side_effect=[unavailable(503), unavailable(502), response({})])
        Client('test').read(request, 'url')
        self.assertEqual(request.call_count, 3)
        waits = [c.args[0] for c in self.sleep.call_args_list if c.args[0] >= 1]
        self.assertEqual(waits, [2, 4])
        request = Mock(return_value=unavailable(403))
        with self.assertRaises(requests.HTTPError):
            Client('test').read(request, 'url')
        request.assert_called_once()

    def test_retry_after_seconds_and_http_date(self):
        request = Mock(side_effect=[unavailable(429, 15), page()])
        Client('board').read(request, 'url')
        self.sleep.assert_any_call(15)
        with patch('watchers.availability.time.time', return_value=1000):
            self.assertEqual(retry_after(Mock(headers={'Retry-After': formatdate(1120, usegmt=True)})), 120)

    def test_persistent_cooldown_and_recovery(self):
        session = Mock()
        session.post.side_effect = [unavailable(429, 3600), page()]
        session.get.return_value = response(wd_detail(cibc.BOARD))
        with patch('watchers.availability.time.time', return_value=1000):
            self.assertTrue(workday.fetch_board(cibc.BOARD, session, self.cache).partial)
            self.assertTrue(workday.fetch_board(cibc.BOARD, session, self.cache).partial)
            session.post.assert_called_once()
        with patch('watchers.availability.time.time', return_value=4601):
            recovered = workday.fetch_board(cibc.BOARD, session, self.cache)
        self.assertFalse(recovered.partial)
        self.assertEqual(recovered[0].job_id, '123')

    def test_fresh_search_required_for_cache_and_summary_changes(self):
        session = Mock()
        session.post.return_value = page()
        session.get.return_value = response(wd_detail(banks.TD))
        def scan():
            return workday.fetch_board(banks.TD, session, self.cache)
        self.assertEqual(scan(), scan())
        self.assertEqual(session.post.call_count, 2)
        session.get.assert_called_once()
        session.post.return_value.json.return_value['jobPostings'][0]['title'] = 'Updated title'
        scan()
        self.assertEqual(session.get.call_count, 2)
        session.post.return_value = response({'total': 0, 'jobPostings': []})
        self.assertEqual(scan(), [])
        session.post.return_value = unavailable(429, 3600)
        self.assertEqual(scan(), [])

    def test_malformed_detail_fails_and_is_not_cached(self):
        session = Mock()
        session.post.return_value = page()
        session.get.side_effect = [response({}), response(wd_detail(banks.RBC))]
        with self.assertRaises(ValueError):
            workday.fetch_board(banks.RBC, session, self.cache)
        self.assertEqual(len(workday.fetch_board(banks.RBC, session, self.cache)), 1)
        self.assertEqual(session.get.call_count, 2)

    def test_rbc_and_bmo_recover_with_validated_public_detail(self):
        for board in (banks.RBC, banks.BMO):
            session = Mock()
            session.post.return_value = unavailable(429, 3600)
            job = dict(jobId='R123', title='Software Developer Intern', type='Intern (Fixed Term)',
                       location='Toronto, ON', country='Canada', multi_location=['Toronto, Canada'],
                       postedDate='2026-12-10', description=DESCRIPTION,
                       applyUrl=board.base + '/' + board.site + '/job/Toronto/Intern_R123/apply')
            index = {'status': 200, 'totalHits': 1, 'data': {'jobs': [job]}}
            detail = {'status': 200, 'data': {'job': job}}
            session.get.side_effect = [response(html='"eagerLoadRefineSearch":' + json.dumps(index)),
                                       response(html='"jobDetail":' + json.dumps(detail))]
            results = workday.fetch_board(board, session, self.cache)
            self.assertTrue(results.partial)
            self.assertEqual(results[0].job_id, 'R123')
            self.assertEqual(results[0].url, job['applyUrl'].removesuffix('/apply'))

    def test_recovery_after_partial_scan_preserves_delivery_history(self):
        state = self.cache / 'state.json'
        Ledger(state, None).save()
        session = Mock()
        session.post.side_effect = [page(), unavailable(429, 60), page(), page()]
        session.get.return_value = response(wd_detail(cibc.BOARD))
        watchers = {'cibc': lambda: workday.fetch_board(cibc.BOARD, session),
                    'healthy': lambda: []}
        out = io.StringIO()
        with patch('main.STATE_FILE', str(state)), patch('main.WATCHERS', watchers), \
                patch.dict('os.environ', {'DISCORD_WEBHOOK_GENERAL': 'https://example.test',
                                          'GITHUB_ACTIONS': 'true'}, clear=True), \
                patch('main._send_posting') as send, contextlib.redirect_stdout(out):
            for _ in range(4):
                main.main()
            send.assert_called_once()
        self.assertIn('::warning::Partial scan', out.getvalue())
        self.assertEqual([j['status'] for j in Ledger(state, None).jobs], ['sent'])

    def test_widespread_failure_is_fatal_after_processing(self):
        watchers = {'amd': Mock(side_effect=requests.Timeout()),
                    'td': Mock(side_effect=requests.ConnectionError()), 'good': lambda: []}
        with patch('main.WATCHERS', watchers), patch('main.Ledger'), patch('main.state_lock'), \
                patch('main.process_postings') as process:
            with self.assertRaisesRegex(RuntimeError, 'failed sources: amd, td'):
                main.main()
            process.assert_called_once()

    def test_cache_expiry_and_corrupted_file(self):
        session = Mock()
        session.post.return_value = page()
        session.get.return_value = response(wd_detail(cibc.BOARD))
        with patch('watchers.bank_cache.time.time', return_value=1000):
            workday.fetch_board(cibc.BOARD, session, self.cache)
        with patch('watchers.bank_cache.time.time', return_value=1000 + 49 * 3600):
            workday.fetch_board(cibc.BOARD, session, self.cache)
        self.assertEqual(session.get.call_count, 2)
        (self.cache / 'cibc.json').write_text('broken cache')
        self.assertEqual(len(workday.fetch_board(cibc.BOARD, session, self.cache)), 1)
        self.assertEqual(session.get.call_count, 3)

    def test_invalid_fallback_remains_a_schema_failure(self):
        session = Mock()
        session.post.return_value = unavailable(429, 300)
        session.get.return_value = response(html='<html>No results payload</html>')
        with self.assertRaises(ValueError):
            workday.fetch_board(banks.RBC, session, self.cache)

    def test_repeated_listing_does_not_request_duplicate_details(self):
        session = Mock()
        session.post.return_value = response({'total': 2, 'jobPostings': [wd_item(), wd_item()]})
        session.get.return_value = response(wd_detail(cibc.BOARD))
        results = workday.fetch_board(cibc.BOARD, session)
        self.assertEqual(len(results), 1)
        session.get.assert_called_once()
