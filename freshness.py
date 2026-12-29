"""Source publication times. Never infer publication from the scan clock."""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

ONTARIO = ZoneInfo('America/Toronto')


def publication(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass
    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp if timestamp.tzinfo else timestamp.date()
    except ValueError:
        pass
    for fmt in ('%B %d, %Y', '%b %d, %Y', '%a %b %d %H:%M:%S UTC %Y'):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed.replace(tzinfo=timezone.utc) if 'UTC' in fmt else parsed.date()
        except ValueError:
            continue
    return None


def recent(value, days, now=None):
    posted = publication(value)
    if posted is None or days is None or days < 0:
        return False
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if isinstance(posted, datetime) and days == 0:
        return posted <= now and posted.astimezone(timezone.utc).date() == now.date()
    if isinstance(posted, datetime):
        return timedelta() <= now - posted <= timedelta(days=days)
    # A date could be Ontario-local or UTC. Keep either plausible calendar day.
    return now.astimezone(ONTARIO).date() - timedelta(days=days) <= posted <= now.date()


def expired(value, now=None):
    if not value:
        return False
    end = publication(value)
    if end is None:
        raise ValueError('Unrecognized closing date')
    now = now or datetime.now(timezone.utc)
    return end <= now if isinstance(end, datetime) else end < now.astimezone(ONTARIO).date()


def linked_publication(url):
    """Check public SuccessFactors microdata on recognized application pages only."""
    u = urlsplit(url)
    if u.scheme != 'https' or u.netloc not in {
            'careers.arcresources.com', 'jobs.scotiabank.com',
            'jobs.precisiondrilling.com', 'careers.cn.ca', 'careers.transmountain.com',
            'jobs.lactalisexperience.fr'} or '/job/' not in u.path:
        return None
    response = requests.get(url, timeout=(3, 6), allow_redirects=False)
    if response.status_code in (404, 410) or 'errortype=404' in response.headers.get('Location', ''):
        return 'closed'
    response.raise_for_status()
    if response.status_code != 200:
        return None
    page = BeautifulSoup(response.text, 'lxml')
    def field(key):
        tag = page.select_one(f'[itemprop="{key}"]')
        return tag.get('content', tag.get_text(strip=True)) if tag else None
    if expired(field('validThrough')):
        return 'closed'
    return field('datePosted')
