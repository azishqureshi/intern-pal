"""Public Workday CXS search and detail endpoints; shared by the bank boards."""
import logging
import re
from dataclasses import dataclass, field
from collections import Counter
from typing import Dict, Tuple
from urllib.parse import unquote, urlparse

import requests

from filtering import classify, extract_term, text
from freshness import expired
from models import Posting
from watchers import bank_sites
from watchers.availability import Client, ScanResults, temporary
from watchers.bank_cache import BankCache, DIRECTORY

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Board:
    source: str
    company: str
    tenant: str
    site: str
    facets: Dict = field(default_factory=dict)
    searches: Tuple[str, ...] = ("",)

    @property
    def base(self):
        return f"https://{self.tenant}.wd3.myworkdayjobs.com"

    @property
    def api(self):
        return f"{self.base}/wday/cxs/{self.tenant}/{self.site}"


def from_detail(board, data):
    info = data.get("jobPostingInfo")
    if not isinstance(info, dict) or not info.get("jobReqId"):
        raise ValueError("Workday detail missing jobPostingInfo/jobReqId")
    if info.get("canApply") is False or info.get("posted") is False:
        return None
    if info.get("endDate") != "9999" and expired(info.get("endDate")):
        return None
    url = info.get("externalUrl", "")
    if urlparse(url).netloc != urlparse(board.base).netloc or not re.search(r"/(?:job|details)/", url):
        raise ValueError("Workday detail missing official application URL")
    if not re.search(r"_" + re.escape(str(info["jobReqId"])) + r"(?:-\d+)?(?:/apply)?$", unquote(urlparse(url).path).rstrip("/"), re.I):
        raise ValueError("Workday application URL does not match requisition ID")
    locations = [info.get("location", "")]
    for loc in info.get("additionalLocations", []):
        locations.append(loc if isinstance(loc, str) else loc.get("descriptor", ""))
    country = info.get("country", {}).get("descriptor", "")
    if country and not any(country.lower() in loc.lower() or re.search(r"\bCAN\b", loc) for loc in locations):
        locations.append(country)
    desc = info.get("jobDescription", "")
    # Full time describes weekly hours, not whether a job is permanent.
    kind = info.get("workerSubType", "")
    if isinstance(kind, dict):
        kind = kind.get("descriptor", "")
    if not kind:
        kind_match = re.search(r"(?:job type|employment type)\s*:?\s*(student/coop(?: \(fixed term\))?|regular|permanent|temporary(?: \(fixed term\))?)", text(desc))
        if kind_match:
            kind = kind_match[1]
    category = info.get("jobFamily", "") or info.get("jobFamilyGroup", "")
    if isinstance(category, dict):
        category = category.get("descriptor", "")
    title = info.get("title", "")
    return Posting(board.source, board.company, title, "; ".join(filter(None, locations)),
                   None, url, info["jobReqId"], info.get("startDate"), desc,
                   kind or info.get("timeType", ""), category,
                   extract_term(title) or extract_term(desc))


def _listings(board, read):
    seen = set()
    for query in board.searches:
        offset = 0
        query_seen = set()
        for _ in range(100):
            response = read(board.api + "/jobs", json={
                "appliedFacets": board.facets, "limit": 20, "offset": offset, "searchText": query})
            data = response.json()
            if (not isinstance(data, dict) or not isinstance(data.get("jobPostings"), list)
                    or type(data.get("total")) is not int or data["total"] < 0):
                raise ValueError(f"{board.source}: unexpected Workday search schema")
            items = data["jobPostings"]
            if not items and offset < data["total"]:
                raise ValueError(f"{board.source}: incomplete Workday pagination")
            page_paths = set()
            for item in items:
                path = item.get("externalPath", "")
                if not path.startswith("/job/"):
                    raise ValueError(f"{board.source}: missing detail path")
                page_paths.add(path)
                if path in seen:
                    continue
                seen.add(path)
                location = text(item.get("locationsText", ""))
                if re.search(r"\b(?:united states|usa)\b", location) and "canada" not in location:
                    continue
                yield board.api + path, item
            if items and page_paths <= query_seen:
                raise ValueError(f"{board.source}: repeated Workday page")
            query_seen.update(page_paths)
            offset += len(items)
            if offset >= data["total"]:
                break
        else:
            raise ValueError(f"{board.source}: Workday pagination limit exceeded")


def _scan(board, session, client, cache, accepted, alternate):
    def read(url, **kwargs):
        return client.read(session.get if alternate else session.post, url, **kwargs)

    listings = bank_sites.listings if alternate else _listings
    hits = reviewed = 0
    rejected = Counter()
    try:
        for url, item in listings(board, read):
            if item.get('canApply') is False or item.get('posted') is False:
                cache.entries.pop(url, None)
                continue
            data = cache.get(url, item)
            cached = data is not None
            if not cached:
                try:
                    response = client.read(session.get, url)
                except requests.HTTPError as error:
                    if error.response is not None and error.response.status_code in (404, 410):
                        cache.entries.pop(url, None)
                        continue
                    raise
                data = bank_sites.detail(response.text, item) if alternate else response.json()
            else:
                hits += 1
            posting = from_detail(board, data)
            reviewed += 1
            if posting:
                if not posting.title or not posting.description:
                    raise ValueError(f'{board.source}: incomplete job detail')
                if not alternate and not re.search(
                        r'_' + re.escape(posting.job_id) + r'(?:-\d+)?$', unquote(url), re.I):
                    raise ValueError(f'{board.source}: detail does not match listing')
                if not cached:
                    cache.put(url, item, data)
                decision = classify(posting)
                if decision.accepted:
                    accepted.setdefault(posting.job_id, posting)
                else:
                    rejected[decision.reason] += 1
    finally:
        LOG.info('%s: requests=%d reviewed=%d cached=%d accepted=%d rejections=%s',
                 client.name, client.count, reviewed, hits, len(accepted), dict(rejected))


def fetch_board(board, session=None, cache_dir=None):
    if session is None:
        session = requests.Session()
        cache_dir = cache_dir or DIRECTORY
    cache = BankCache(cache_dir, board.source)
    accepted = {}
    results = ScanResults()
    try:
        for alternate in ([False, True] if board.source in ('rbc', 'bmo') else [False]):
            name = board.source + (' careers' if alternate else ' Workday')
            client = Client(name, cooldowns=cache.cooldowns)
            try:
                _scan(board, session, client, cache, accepted, alternate)
                results.fallback = alternate
                break
            except requests.RequestException as error:
                if not temporary(error):
                    raise
                results.partial = True
                status = error.response.status_code if error.response is not None else type(error).__name__
                LOG.warning('%s unavailable (%s). Scan incomplete.', name, status)
    finally:
        cache.save()
    results.unavailable = results.partial and not results.fallback and not accepted
    results.extend(accepted.values())
    return results
