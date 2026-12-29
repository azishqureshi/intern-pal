"""Canadian Tech Internships 2027, in original posting-date order."""
from datetime import datetime
import logging
import re

from filtering import canadian_location, extract_term
from models import Posting
from utils import normalize_url
from watchers.canadianlist import _cells, _plain
from watchers.simplifyjobs import extract_link_from_cell, fetch_readme_raw

README = 'https://raw.githubusercontent.com/negarprh/Canadian-Tech-Internships-2027/main/README.md'


def parse_readme(markdown):
    lines = iter(markdown.splitlines())
    for line in lines:
        if line.startswith('|') and _cells(line) == ['Company', 'Role', 'Location', 'Apply', 'Date Posted']:
            break
    else:
        raise ValueError('Canadian Tech internship table missing')
    separator = _cells(next(lines, ''))
    if len(separator) != 5 or not all(re.fullmatch(':?-{3,}:?', cell) for cell in separator):
        raise ValueError('Canadian Tech table separator changed')

    postings, company = [], None
    rows = 0
    for line in lines:
        if '<!-- END:INTERNSHIPS_TABLE -->' in line:
            break
        if not line.strip():
            continue
        rows += 1
        employer, role, place, button, date = _cells(line)
        name, title, location = map(_plain, (employer, role, place))
        if name != '↳':
            company = name
        if not company or not title or not location:
            raise ValueError('Incomplete Canadian Tech row')
        if '🔒' in button or 'closed' in _plain(button).lower() or not canadian_location(location):
            continue
        # The inner image points to shields.io. Preserve parentheses in the
        # outer employer URL (notably Scotiabank's job slugs).
        match = re.fullmatch(r'\[!\[.*?\]\(.*?\)\]\((https?://\S+)\)', button)
        url = normalize_url(match[1]) if match else extract_link_from_cell(button)
        if not url or 'img.shields.io/' in url:
            continue
        try:
            posted = datetime.strptime(_plain(date), '%b %d, %Y').date().isoformat()
        except ValueError:
            logging.warning('canadiantech: unrecognized posting date %r', date)
            posted = None
        postings.append(Posting('canadiantech', company, title, location, None,
                                url, None, posted, term=extract_term(title)))
    if not rows:
        raise ValueError("Canadian Tech table unexpectedly empty")
    return postings


def fetch_postings():
    return parse_readme(fetch_readme_raw(README))
