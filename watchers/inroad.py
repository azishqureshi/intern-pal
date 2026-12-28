"""Canadian technology summer roles, including those folded under 'more'."""
from datetime import datetime, timezone
import re
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from filtering import canadian_location, extract_term
from models import Posting

PAGE = 'https://www.the-inroad.com/summer-internships/technology/canada'
FEED = 'https://www.the-inroad.com/api/opportunities?slim=1&country=CA'


def fetch_postings(session=None):
    session = session or requests.Session()
    response = session.get(PAGE, timeout=20)
    response.raise_for_status()
    page = BeautifulSoup(response.text, 'lxml')
    # The overview caps each company at four rows, all linking to a search.
    # The feed's Tech division alone also includes companies outside this page.
    companies = {name.get_text(strip=True).casefold()
                 for name in page.select('main .group .gname')}
    if not companies:
        if re.search(r'\b0 roles open\b', page.get_text(' ', strip=True)):
            return []
        raise ValueError('Inroad open company groups missing')

    response = session.get(FEED, timeout=25)
    response.raise_for_status()
    data = response.json()
    jobs = data['jobs']
    if len(jobs) != data['counts_by_country']['CA']:
        raise ValueError('Incomplete Inroad Canada feed')
    today = datetime.now(timezone.utc).date().isoformat()
    postings = []
    for job in jobs:
        if (job['country'] != 'CA' or job['division'] != 'Tech'
                or job['programme_type'] != 'Summer Internship'
                or job['company'].casefold() not in companies or job['retired_on']
                or (job['closing_date'] and job['closing_date'][:10] <= today)):
            continue
        link = job['apply_url']
        if not link or not link.startswith(('/apply/', 'https://', 'http://')):
            continue
        location = job['location'] or 'Canada'
        if not canadian_location(location):
            location += ', Canada'
        title = job['programme']
        year = job.get('intake_year')
        postings.append(Posting(
            'inroad', job['company'], title, location, None, urljoin(PAGE, link),
            None, job['opening_date'] or None, category=job.get('desk') or '',
            term=extract_term(title) or (f'{year}-summer' if year else ''),
        ))
    return postings
