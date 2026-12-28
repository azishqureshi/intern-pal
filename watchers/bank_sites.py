"""Independent public RBC and BMO career pages, used during Workday outages."""
import json
import re
from urllib.parse import urlsplit

from filtering import canadian_location


def _data(html, key):
    # Each job site embeds its search results or full detail in phApp.ddo.
    marker = f'"{key}":'
    if marker not in html:
        raise ValueError(f'Missing career page {key}')
    payload, _ = json.JSONDecoder().raw_decode(html.split(marker, 1)[1].lstrip())
    if payload.get('status') != 200:
        raise ValueError(f'Unexpected career page {key} status')
    return payload


def listings(board, read):
    base = f'https://jobs.{board.source}.com/ca/en'
    offset = 0
    seen = set()
    for _ in range(100):
        response = read(base + '/search-results', params={'size': 100, 'from': offset})
        data = _data(response.text, 'eagerLoadRefineSearch')
        rows = data['data']['jobs']
        total = data['totalHits']
        if not isinstance(rows, list) or not isinstance(total, int) or total < 0:
            raise ValueError('Unexpected career site results')
        if not rows and offset < total:
            raise ValueError('Incomplete career site pagination')
        previous = len(seen)
        for job in rows:
            req = job['jobId']
            if not re.fullmatch(r'R-?\d+', req):
                raise ValueError('Invalid bank requisition')
            if req in seen:
                continue
            seen.add(req)
            if board.source == 'rbc':
                if not urlsplit(job['applyUrl']).path.startswith(f'/{board.site}/'):
                    continue
            elif not re.search(r'\b(intern|student|co.?op|internship)\b', job['type'], re.I):
                continue
            if not canadian_location(' '.join([job['country'], *job.get('multi_location', [])])):
                continue
            yield base + '/job/' + req, job
        if rows and len(seen) == previous:
            raise ValueError('Repeated career site page')
        offset += len(rows)
        if offset >= total:
            return
    raise ValueError('Career site pagination limit exceeded')


def detail(html, summary):
    job = _data(html, 'jobDetail')['data']['job']
    if job['jobId'] != summary['jobId'] or not job['description']:
        raise ValueError('Mismatched or incomplete career page')
    return {'jobPostingInfo': {
        'jobReqId': job['jobId'], 'title': job['title'],
        'externalUrl': job['applyUrl'].removesuffix('/apply'),
        'location': job['location'], 'country': {'descriptor': job['country']},
        'additionalLocations': [loc for loc in summary['multi_location'] if loc != job['location']],
        'jobDescription': job['description'], 'workerSubType': job.get('jobType') or job['type'],
        'startDate': job['postedDate'][:10],
        'endDate': job.get('postingEndDate') or job.get('endDate') or '9999',
    }}
