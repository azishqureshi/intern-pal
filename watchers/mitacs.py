"""Mitacs Open Projects have preferred starts but no publication date."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from filtering import classify, extract_term
from models import Posting

PAGE = 'https://webform.mitacs.ca/en/open-projects'
CACHE = Path('.mitacs-cache.json')


def _projects(session):
    page, visited, seen = PAGE, set(), set()
    while page:
        if page in visited or len(visited) >= 100:
            raise ValueError('Mitacs pagination repeated or exceeded limit')
        visited.add(page)
        response = session.get(page, timeout=25)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'lxml')
        rows = soup.select('.views-row h2.title a[href]')
        if not rows:
            raise ValueError('Mitacs project list missing')
        before = len(seen)
        for link in rows:
            if not re.fullmatch(r'/(?:en/)?opportunity/\d+/view', link['href']):
                raise ValueError('Unexpected Mitacs project link')
            url = urljoin(page, link['href'].removeprefix('/en'))
            if url not in seen:
                seen.add(url)
                summary = link.find_parent(class_='views-row').get_text(' ', strip=True)
                yield url, hashlib.sha256(summary.encode()).hexdigest()
        if len(seen) == before:
            raise ValueError('Mitacs repeated listing contents')
        more = soup.select_one('.pager-next a[href]')
        page = urljoin(page, more['href']) if more else None
        if page and not page.startswith(PAGE + '?'):
            raise ValueError('Unexpected Mitacs next page')


def parse_detail(html, url):
    soup = BeautifulSoup(html, 'lxml')
    return _posting(soup, url)


def _posting(soup, url):
    heading = soup.select_one('#node-title')
    if not heading:
        raise ValueError('Mitacs project title missing')
    project = heading.parent
    if not project.select_one('.field-name-apply a[href]'):
        return None
    title = heading.get_text(' ', strip=True)
    code = re.search(r'\b[A-Z]{2}-\d+$', title)
    identifier = code[0] if code else url.split('/')[-2]
    if code:
        title = re.sub(r'\s*[-–—]\s*' + identifier + r'\b', '', title).strip()

    # Fields are inline labels followed by text or several spans up to <br>.
    fields = {}
    for label in project.select('strong.label-inline'):
        values = []
        for node in label.next_siblings:
            if node.name in ('br', 'strong'):
                break
            values.append(node.get_text(' ', strip=True) if node.name else node.strip())
        fields[label.get_text(strip=True).rstrip(':')] = ' '.join(filter(None, values))
    start = fields.get('Preferred start date', '')
    # Keep length, education, preferred start and research duties together.
    return Posting('mitacs', fields.get('Company') or 'Unknown', title,
                   fields.get('Location(s)') or 'Unknown', None, url, identifier, None,
                   description=project.get_text(' ', strip=True), employment_type='Internship',
                   category=fields.get('Desired discipline(s)', ''), term=extract_term(start))


def _load(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    logging.warning('mitacs: unreadable cache, rebuilding')
    return {}


def _save(path, entries):
    # Never overwrite a valid cache with a partially written file.
    stream = tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False)
    try:
        with stream:
            json.dump(entries, stream, ensure_ascii=False, sort_keys=True)
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def _cached(entry, fingerprint, url, now):
    if not isinstance(entry, dict) or entry.get('summary') != fingerprint:
        return None
    saved = entry.get('saved')
    # Spread refreshes over days 3–7, independently of the scan schedule.
    lifetime = 3 * 86400 + int(hashlib.sha256(url.encode()).hexdigest()[:8], 16) % (4 * 86400)
    if not isinstance(saved, int) or not 0 <= now - saved < lifetime:
        return None
    html = entry.get('html')
    if not isinstance(html, str) or hashlib.sha256(html.encode()).hexdigest() != entry.get('digest'):
        return None
    return parse_detail(html, url)


def fetch_postings(session=None, cache_path=CACHE):
    session = session or requests.Session()
    # Finish pagination before pruning absent projects. The URL contains the
    # stable numeric Mitacs identifier, even if a project's title changes.
    listings = dict(_projects(session))
    cache = _load(cache_path)
    current, projects, missing = {}, {}, []
    now = int(time.time())
    for url, fingerprint in listings.items():
        posting = _cached(cache.get(url), fingerprint, url, now)
        if posting:
            current[url] = cache[url]
            projects[url] = posting
        else:
            missing.append(url)

    logging.info('mitacs: projects=%d cache_hits=%d misses=%d', len(listings), len(current), len(missing))

    def detail(url):
        # Skip Drupal's language redirect without changing the posting URL.
        response = session.get(url.replace('/opportunity/', '/en/opportunity/'), timeout=25)
        if response.status_code in (404, 410):
            return None
        response.raise_for_status()
        soup = BeautifulSoup(response.text, 'lxml')
        heading = soup.select_one('#node-title')
        if not heading or not heading.get_text(strip=True):
            raise ValueError('Mitacs project title missing')
        posting = _posting(soup, url)
        # The application form follows the research description. Do not cache
        # a partial response or a summary containing only the inline labels.
        if not posting:
            return None
        if not posting.title or not any(
                p.get_text(strip=True) and not p.find('strong') for p in heading.parent.select('p')):
            raise ValueError('Incomplete Mitacs project')
        html = str(heading.parent)
        return posting, dict(summary=listings[url], saved=now, html=html,
                             digest=hashlib.sha256(html.encode()).hexdigest())

    try:
        # Submit only one batch at a time so a rate limit stops new requests.
        with ThreadPoolExecutor(max_workers=3) as pool:
            for start in range(0, len(missing), 3):
                batch = missing[start:start + 3]
                for url, result in zip(batch, pool.map(detail, batch)):
                    if result:
                        projects[url], current[url] = result
    except Exception:
        # Preserve unvisited cached entries if a refreshed detail fails.
        current = {**cache, **current}
        raise
    finally:
        if current != cache:
            try:
                _save(cache_path, current)
            except OSError as error:
                logging.warning('mitacs: cache write failed: %s', error)
    accepted = [projects[url] for url in listings if url in projects and classify(projects[url]).accepted]
    logging.info('mitacs: inactive=%d rejected=%d', len(listings)-len(projects), len(projects)-len(accepted))
    return accepted
