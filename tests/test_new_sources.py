import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from main import process_postings
from tracking import Ledger
from watchers import canadiantech, inroad, mitacs


def inroad_jobs():
    page = Mock(text='<main><div class="group"><a class="gname">Acme</a></div></main>')
    feed = Mock()
    job = dict(company='ACME', country='CA', division='Tech', programme_type='Summer Internship',
               programme='Developer Intern', location='Toronto', intake_year=2027,
               apply_url='/apply/17', opening_date='2026-11-04', listed_date='2026-12-11',
               closing_date='', retired_on='')
    jobs = [job, dict(job, apply_url='/apply/18', programme='Data Intern'),
            dict(job, retired_on='2026-12-11'), dict(job, closing_date='2020-01-01'),
            dict(job, company='Elsewhere'), dict(job, programme_type='Graduate Scheme')]
    feed.json.return_value = {'jobs': jobs, 'counts_by_country': {'CA': len(jobs)}}
    session = Mock()
    session.get.side_effect = [page, feed]
    return inroad.fetch_postings(session)


TABLE = r"""
| Company | Role | Location | Apply | Date Posted |
|--------|------|----------|:-----:|--------------|
| Tech \| Lab | Old | Toronto, ON | Closed🔒 | Dec 18, 2026 |
| ↳ | **Developer Intern** | Ottawa, ON | [![Apply](https://img.shields.io/a)](https://jobs.test/a-(12-month)/1) | Dec 1, 2026 |

| Next | Intern | Remote, Canada | <a href="https://jobs.test/2"><img src="badge"></a> | Dec 19, 2026 |
<!-- END:INTERNSHIPS_TABLE -->
"""

PROJECT = """
<div><h1 id="node-title">Signal processing - ON-123</h1>
<strong class="label-inline">Company:&nbsp;</strong>Research Lab<br>
<strong class="label-inline">Project Length:</strong>4 months<br>
<strong class="label-inline">Preferred start date:</strong>05/01/2027<br>
<strong class="label-inline">Location(s):</strong><span>Toronto, ON, Canada</span><br>
<strong class="label-inline">Desired education level:</strong><span>Undergraduate</span><br>
<p>Design algorithms in Python. Write unit tests.</p>
<div class="field-name-apply"><a href="/apply">Express interest</a></div></div>
"""


class SourceTests(unittest.TestCase):
    def test_inroad_uses_role_urls_and_opening_date(self):
        jobs = inroad_jobs()
        self.assertEqual([p.url for p in jobs], ['https://www.the-inroad.com/apply/17',
                                                'https://www.the-inroad.com/apply/18'])
        self.assertEqual(jobs[0].posted_at, '2026-11-04')
        self.assertEqual(jobs[0].location, 'Toronto, Canada')

    def test_canadiantech_reads_beyond_closed_rows_and_badges(self):
        first, last = canadiantech.parse_readme(TABLE)
        self.assertEqual(first.company, 'Tech | Lab')
        self.assertEqual(first.title, 'Developer Intern')
        self.assertEqual(first.url, 'https://jobs.test/a-(12-month)/1')
        self.assertEqual(last.url, 'https://jobs.test/2')
        self.assertEqual(last.posted_at, '2026-12-19')

    def test_mitacs_second_page_and_classification(self):
        row = '<div class="views-row"><h2 class="title"><a href="/opportunity/{}/view">Title</a></h2></div>'
        pages = {
            mitacs.PAGE: row.format(1) + '<li class="pager-next"><a href="?page=1">next</a></li>',
            mitacs.PAGE + '?page=1': row.format(1) + row.format(2),
            'https://webform.mitacs.ca/en/opportunity/1/view': PROJECT.replace('Design algorithms in Python. Write unit tests.', 'Review survey results.'),
            'https://webform.mitacs.ca/en/opportunity/2/view': PROJECT,
        }
        session = Mock()
        session.get.side_effect = lambda url, timeout: Mock(text=pages[url])
        with tempfile.TemporaryDirectory() as directory:
            job, = mitacs.fetch_postings(session, Path(directory) / 'cache.json')
        self.assertEqual(session.get.call_count, 4)
        self.assertEqual((job.title, job.company, job.job_id), ('Signal processing', 'Research Lab', 'ON-123'))
        self.assertTrue(job.url.endswith('/2/view'))
        self.assertIsNone(job.posted_at)
        for value in ('4 months', '05/01/2027', 'Undergraduate'):
            self.assertIn(value, job.description)

    @patch.dict(os.environ, {'DISCORD_WEBHOOK_GENERAL': 'https://example.test/general'}, clear=True)
    @patch('utils.requests.post')
    def test_baseline_freshness_and_restart(self, send):
        today = datetime.now(timezone.utc).date().isoformat()
        project = mitacs.parse_detail(PROJECT, 'https://webform.mitacs.ca/opportunity/2/view')
        original = [inroad_jobs()[0], canadiantech.parse_readme(TABLE)[0], project]
        additions = [replace(p, url=p.url + '/new', company=p.company + ' New',
                             posted_at=today if p.posted_at else None) for p in original]
        stale = [replace(p, company=p.company + ' Old', posted_at='2020-01-01') for p in original[:2]]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            process_postings(original, Ledger(path, None))
            send.assert_not_called()
            for _ in range(2):
                process_postings(original + additions + stale, Ledger(path, None))
                self.assertEqual(send.call_count, 3)
            self.assertEqual({c.kwargs['json']['embeds'][0]['url'] for c in send.call_args_list},
                             {p.url for p in additions})
