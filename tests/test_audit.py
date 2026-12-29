import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import main
from filtering import classify
from test_filtering import posting
from tracking import Ledger
from watchers import canadianlist, canadiantech, internlist, simplifyjobs
from test_new_sources import TABLE, PROJECT, inroad_jobs, mitacs


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.json'
        env = patch.dict(os.environ, {'DISCORD_WEBHOOK_GENERAL': 'https://example.test',
                                      'MAX_AGE_DAYS_GENERAL': '2'}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_technical_evidence(self):
        for title, description in [
            ('Technology & Analysis Intern', 'Leverage SQL and Python to develop analytical models.'),
            ('Student Researcher, BS/MS', 'Currently enrolled in computer science. Programming languages such as Python preferred. Participate in research to develop solutions.'),
            ('IT Support Co-op', 'Troubleshoot Linux servers and network connectivity.'),
            ('Business Systems Analyst Intern', 'Implement automated workflows using Python.'),
        ]:
            with self.subTest(title=title):
                self.assertTrue(classify(posting(title=title, description=description)).accepted)
                self.assertFalse(classify(posting(title=title, description='Prepare research reports on AI technology.')).accepted)
        self.assertTrue(internlist.software_role('Data Analytics Engineering Intern', 'SQL preferred'))
        self.assertTrue(internlist.software_role('QA Engineering Intern', 'Software QA and identifying bugs'))

    def test_separate_employer_posting_ids_even_with_same_signature(self):
        ledger = Ledger(self.path, None)
        for host in ['jobs.smartrecruiters.com/acme', 'acme.eightfold.ai/careers/job', 'www.the-inroad.com/apply']:
            p = posting(company=host.split('/')[0], job_id=None, url='https://' + host + '/123456789')
            first = ledger.observe(p)
            self.assertIs(first, ledger.observe(replace(p, url=p.url+'?utm_source=x')))
            self.assertIsNot(first, ledger.observe(replace(p, url=p.url+'0')))

    def test_employer_publication_overrides_mirror(self):
        now = datetime.now(timezone.utc)
        old = posting(posted_at=(now-timedelta(hours=49)).isoformat())
        mirror = replace(old, source='canadianlist', posted_at=now.date().isoformat())
        ledger = Ledger(self.path, None)
        ledger.state['_source_baselines'] = {'canadianlist': True}
        with patch('main._send_posting') as send:
            main.process_postings([mirror, old], ledger)
            send.assert_not_called()
            main.process_postings([mirror, replace(old, posted_at=(now-timedelta(hours=47)).isoformat())], ledger)
            send.assert_called_once()

    def test_new_sources_constant_count_and_restarts(self):
        today = datetime.now(timezone.utc).date().isoformat()
        originals = [inroad_jobs()[0], canadiantech.parse_readme(TABLE)[0],
                     mitacs.parse_detail(PROJECT, 'https://webform.mitacs.ca/opportunity/1/view')]
        with patch('main._send_posting') as send:
            for n in [1, 1, 2, 2, 3, 3]:
                jobs = [replace(p, url=p.url.rsplit('/', 1)[0]+'/'+str(n),
                                job_id=f'ON-{n}' if p.job_id else None,
                                posted_at=today if p.posted_at else None) for p in originals]
                main.process_postings(jobs, Ledger(self.path, None))
                self.assertEqual(send.call_count, (n-1)*3)

    def test_missing_table_is_failure(self):
        with patch.object(simplifyjobs, 'fetch_readme_raw', return_value='maintenance'):
            with self.assertRaises(ValueError):
                simplifyjobs.fetch_postings()

    def test_midnight_exact_times_relative_labels_and_deadlines(self):
        from freshness import expired, recent
        from utils import is_age_within_days
        now = datetime(2026, 12, 29, 1, tzinfo=timezone.utc)
        self.assertTrue(recent('2026-12-26', 2, now))  # Still the 28th in Ontario
        self.assertFalse(recent('2026-12-30', 2, now))
        self.assertTrue(recent('2026-12-26T20:00:00-05:00', 2, now))
        self.assertFalse(recent('2026-12-26T19:59:59-05:00', 2, now))
        self.assertFalse(recent('September 18, 2026', 2, now))
        self.assertTrue(expired('Mon Dec 14 00:00:00 UTC 2026', now))
        self.assertFalse(expired('2026-12-28', now))
        for label in ('yesterday', '48 hours ago', '25 minutes ago', '2d'):
            self.assertTrue(is_age_within_days(label, 2))
        for label in ('1mo', '49h', '3d', '1 week 1 day'):
            self.assertFalse(is_age_within_days(label, 2))

    def test_reopened_inroad_requires_new_opening_and_unsent_status(self):
        p = inroad_jobs()[0]
        today = datetime.now(timezone.utc).date()
        with patch('main._send_posting') as send:
            for age in (30, 30, 1, 0):
                main.process_postings([replace(p, posted_at=(today-timedelta(days=age)).isoformat())],
                                      Ledger(self.path, None))
            send.assert_called_once()

    def test_markdown_nested_parentheses_and_full_application_url(self):
        from tracking import canonical_url
        from test_canadianlist import HEADER, row
        url = 'https://jobs.scotiabank.com/job/Toronto-(Summer)/608957617/'
        md = HEADER + row('Bank', 'First', '[Apply](https://example.test/one)') + '\n'
        md += row('↳', 'Second', f'[Apply]({url})')
        p = canadianlist.parse_readme(md)[1]
        self.assertEqual(p.url, url)
        self.assertEqual(canonical_url(p.url), 'https://jobs.scotiabank.com/job/608957617')
        with self.assertRaises(ValueError):
            canadiantech.parse_readme(TABLE.split('| Tech')[0])

    def test_successfactors_date_and_bad_link(self):
        from freshness import linked_publication
        url = 'https://careers.arcresources.com/job/test/123'
        with patch('freshness.requests.get') as get:
            get.return_value = Mock(status_code=302, headers={'Location': '/errorpage/?errortype=404'})
            self.assertEqual(linked_publication(url), 'closed')
            get.return_value = Mock(status_code=200, headers={}, text='<meta itemprop="datePosted" content="Mon Dec 14 02:00:00 UTC 2026">')
            self.assertEqual(linked_publication(url), 'Mon Dec 14 02:00:00 UTC 2026')
            self.assertIsNone(linked_publication('https://other.test/job/test/123'))
            self.assertEqual(get.call_count, 2)

    def test_split_simplify_tables_and_non_technical_noise(self):
        from test_simplifyjobs import README
        table = '<table><tr><th>Company</th><th>Role</th><th>Location</th><th>Application</th><th>Age</th></tr><tr><td>Lab</td><td>{}</td><td>Ottawa, ON</td><td><a href="https://example.test/ml">Apply</a></td><td>1d</td></tr></table>'
        md = README + '\n## Data Science, AI & Machine Learning Internship Roles\n'
        md += table.format('Content Intern') + '<h2>See Full List</h2>' + table.format('Machine Learning Intern')
        with patch.object(simplifyjobs, 'fetch_readme_raw', return_value=md):
            titles = [p.title for p in simplifyjobs.fetch_postings()]
        self.assertIn('Machine Learning Intern', titles)
        self.assertNotIn('Content Intern', titles)

    def test_accounting_and_redirect_not_acknowledgement(self):
        p = posting()
        with patch('utils.requests.post', return_value=Mock(status_code=302)) as post:
            stats = main.process_postings([p, p, replace(p, source='simplifyjobs', age='1d')],
                                          Ledger(self.path, None))
            self.assertEqual(stats['retrieved'], 3)
            self.assertEqual(stats['unique'] + stats['duplicates'], 3)
            self.assertEqual(stats['mirror'], 1)
            self.assertEqual(stats['uncertain'], 1)
            self.assertFalse(post.call_args.kwargs['allow_redirects'])
            main.process_postings([p], Ledger(self.path, None))
            post.assert_called_once()
            self.assertEqual(Ledger(self.path, None).jobs[0]['status'], 'pending')

    def test_workflow_and_partial_diagnostics(self):
        from watchers.availability import ScanResults
        workflow = (Path(__file__).parents[1]/'.github/workflows/main.yml').read_text()
        self.assertIn('group: internship-notifications\n  cancel-in-progress: false', workflow)
        self.assertIn('ref: ${{ github.event.repository.default_branch }}', workflow)
        self.assertIn('INTERN_PAL_OFFLINE_TESTS:', workflow)
        self.assertIn('cron: "17 * * * *"', workflow)
        results = ScanResults()
        results.partial = True
        with patch('main.WATCHERS', {'google': lambda: results, 'shopify': lambda: []}), \
                patch('main.STATE_FILE', str(self.path)), patch.dict(os.environ, {
                    'GITHUB_ACTIONS': 'true', 'INTERN_PAL_OFFLINE_TESTS': '1'}), \
                redirect_stdout(io.StringIO()) as out:
            main.main()
            self.assertIn("'partial': 1", out.getvalue())
            self.assertNotIn('::warning::', out.getvalue())

    def test_unhinted_429_defers_and_amd_timeout_survives_restart(self):
        from watchers import amd
        from watchers.availability import Client
        response = requests.Response()
        response.status_code = 429
        request = Mock(return_value=response)
        cooldowns = {}
        with self.assertRaises(requests.HTTPError):
            Client('bank', cooldowns=cooldowns).read(request, 'https://example.test')
        with self.assertRaises(requests.Timeout):
            Client('bank', cooldowns=cooldowns).read(request, 'https://example.test')
        request.assert_called_once()
        session = Mock()
        session.get.side_effect = requests.ConnectTimeout()
        with patch('watchers.availability.time.sleep'):
            for _ in range(2):
                with self.assertRaises(requests.Timeout):
                    amd.fetch_postings(session, self.path.parent)
        self.assertEqual(session.get.call_count, 2)

    def test_unrelated_curated_titles_and_technical_exceptions(self):
        from filtering import unrelated_summary
        for title in ('2027 - Sales Intern, Toronto', 'Student Intern - Indigenous Relations', 'Content Intern'):
            self.assertTrue(unrelated_summary(title))
        self.assertFalse(unrelated_summary('Sales Intern - Software Developer'))
        self.assertFalse(unrelated_summary('IT Support Co-op'))

    def test_google_detail_failure_and_incomplete_page(self):
        from watchers import google
        from test_integrations import response
        session = Mock()
        row = 'Showing 1 to 1 of 1 rows <a href="jobs/results/123-role">Job</a>'
        session.get.side_effect = [response(html=row), requests.Timeout()]
        with patch('watchers.google.time.sleep'):
            self.assertTrue(google.fetch_postings(session).partial)
        session.get.side_effect = [response(html=row.replace('1 to 1 of 1', '1 to 2 of 2'))]
        with self.assertRaises(ValueError):
            google.fetch_postings(session)

    def test_amazon_overlapping_page_must_not_hide_gap(self):
        from watchers import amazon
        from test_integrations import response, amazon_job
        session = Mock()
        session.get.side_effect = [response({'hits': 4, 'jobs': [amazon_job('1'), amazon_job('2')]}),
                                   response({'hits': 4, 'jobs': [amazon_job('2'), amazon_job('3')]})]
        with self.assertRaisesRegex(ValueError, 'overlapping'):
            amazon.fetch_postings(session)

    def test_detail_cache_cannot_override_closed_summary(self):
        from watchers import banks, workday
        from test_integrations import response, wd_item, wd_detail
        session = Mock()
        item = wd_item()
        session.post.return_value = response({'total': 1, 'jobPostings': [item]})
        session.get.return_value = response(wd_detail(banks.TD))
        with patch('watchers.availability.time.sleep'):
            self.assertEqual(len(workday.fetch_board(banks.TD, session, self.path.parent)), 1)
            item['canApply'] = False
            self.assertEqual(workday.fetch_board(banks.TD, session, self.path.parent), [])
            session.get.assert_called_once()
