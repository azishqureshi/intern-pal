import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from filtering import classify
from test_new_sources import PROJECT
from watchers import mitacs


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.job = mitacs.parse_detail(PROJECT, 'https://webform.mitacs.ca/opportunity/1/view')

    def test_technical_research_and_adoption(self):
        for description in [
            'Support deployment and creation of AI tools and workflows. User acceptance testing.',
            'Integrate AI tools for invoicing. Process mapping and prompt design.',
            'ML inference architecture. Required expertise: GPU programming, C++, Python, PyTorch.',
            'Implement automated testing and CI/CD. Building with LLM APIs in Python.',
            'Sensor measurements. Required expertise: embedded systems and IoT.',
            'Required expertise: vision par ordinateur et apprentissage automatique.',
            'Design a database schema for financial records.',
            'Signal processing in MATLAB for clinical research.',
            'Build and deploy cloud infrastructure.',
        ]:
            with self.subTest(description=description):
                self.assertTrue(classify(replace(self.job, description=description)).accepted)

    def test_business_science_and_eligibility(self):
        for changes in [
            dict(description='AI product strategy, pitch decks and market research.', category='Marketing'),
            dict(description='Company builds AI models. Describe the project: interview customers.'),
            dict(description='Market analysis for a software vendor. AI, innovation and computer science.'),
            dict(description='Review clinical records, prepare a report and attend meetings.'),
            dict(description='Use ChatGPT to write training guides.'),
            dict(description='Create a database of sales prospects in Excel.'),
            dict(description='Must be enrolled in a doctoral program. Computer vision in Python.'),
            dict(description='Computer vision in Python.', location='United States'),
        ]:
            with self.subTest(changes=changes):
                self.assertFalse(classify(replace(self.job, **changes)).accepted)

    def test_source_isolation(self):
        job = replace(self.job, description='Computer vision in Python.')
        self.assertTrue(classify(job).accepted)
        from main import WATCHERS
        for source in WATCHERS.keys() - {'mitacs'}:
            self.assertFalse(classify(replace(job, source=source)).accepted, source)


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'cache.json'
        self.rows = {1: 'Lab', 2: 'Lab'}
        self.details = []
        self.content = PROJECT
        self.status = 200

    def get(self, url, timeout):
        if url == mitacs.PAGE:
            return Mock(text=''.join(
                f'<div class="views-row"><h2 class="title"><a href="/opportunity/{key}/view">'
                f'Signal processing</a></h2><span>{value}</span></div>'
                for key, value in self.rows.items()))
        key = int(url.split('/')[-2])
        self.details.append(key)
        response = requests.Response()
        response.status_code = self.status
        response._content = self.content.replace('ON-123', f'ON-{key}').encode()
        return response

    def scan(self):
        self.details.clear()
        return mitacs.fetch_postings(self, self.path)

    def test_updates_pruning_and_reclassification(self):
        with patch('watchers.mitacs.classify', return_value=Mock(accepted=False)):
            self.assertEqual(self.scan(), [])
        self.assertCountEqual(self.details, [1, 2])
        self.assertEqual(len(self.scan()), 2)
        self.assertEqual(self.details, [])
        self.rows = {1: 'Lab', 2: 'New start', 3: 'Added'}
        self.scan()
        self.assertCountEqual(self.details, [2, 3])
        del self.rows[2]
        self.scan()
        self.assertEqual(self.details, [])
        self.assertEqual(len(json.loads(self.path.read_text())), 2)

    def test_expiry_and_corruption(self):
        self.path.write_text('broken')
        self.scan()
        self.assertCountEqual(self.details, [1, 2])
        data = json.loads(self.path.read_text())
        a, b = data.values()
        a['saved'] -= 8 * 86400
        b['html'] = 'damaged'
        self.path.write_text(json.dumps(data))
        self.assertEqual(len(self.scan()), 2)
        self.assertCountEqual(self.details, [1, 2])

    def test_missing_and_invalid_details_are_retried(self):
        self.status = 404
        self.assertEqual(self.scan(), [])
        self.status = 200
        self.content = PROJECT.replace('<p>Design algorithms in Python. Write unit tests.</p>', '')
        with self.assertRaises(ValueError):
            self.scan()
        self.content = PROJECT
        self.assertEqual(len(self.scan()), 2)
        self.assertCountEqual(self.details, [1, 2])

    def test_rate_limit_stops_batches(self):
        self.rows = dict.fromkeys(range(10), 'Lab')
        self.status = 429
        with self.assertRaises(requests.HTTPError):
            self.scan()
        self.assertLessEqual(len(self.details), 3)
        self.status = 200
        self.assertEqual(len(self.scan()), 10)

    def test_failed_listing_does_not_prune_cache(self):
        self.scan()
        before = self.path.read_bytes()
        self.rows.clear()
        with self.assertRaises(ValueError):
            self.scan()
        self.assertEqual(before, self.path.read_bytes())

    def test_refreshes_are_staggered(self):
        self.rows = dict.fromkeys(range(24), 'Lab')
        with patch('watchers.mitacs.time.time', return_value=1000000):
            self.scan()
        with patch('watchers.mitacs.time.time', return_value=1000000 + 5 * 86400):
            self.scan()
            self.assertGreater(len(self.details), 0)
            self.assertLess(len(self.details), len(self.rows))
            self.scan()
            self.assertEqual(self.details, [])

    def test_missing_application_is_not_cached(self):
        self.content = PROJECT.replace('field-name-apply', 'removed')
        self.assertEqual(self.scan(), [])
        self.content = PROJECT
        self.assertEqual(len(self.scan()), 2)
        self.assertCountEqual(self.details, [1, 2])
