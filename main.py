import os
import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional

import requests

from filtering import canadian_location, classify, unrelated_summary
from freshness import linked_publication, publication, recent
from models import Posting
from tracking import Ledger, state_lock
from utils import (
    is_age_within_days,
    location_is_canada_amd,
    send_discord_webhook,
)
from watchers import amd, amazon, banks, canadianlist, cibc, google, internlist, scotiabank, shopify, simplifyjobs
from watchers import canadiantech, inroad, mitacs
from watchers.availability import temporary

STATE_FILE = "state.json"

WATCHERS = {
    "simplifyjobs": simplifyjobs.fetch_postings,
    "amd": amd.fetch_postings,
    "cibc": cibc.fetch_postings,
    "rbc": banks.fetch_rbc,
    "bmo": banks.fetch_bmo,
    "td": banks.fetch_td,
    "scotiabank": scotiabank.fetch_postings,
    "shopify": shopify.fetch_postings,
    "google": google.fetch_postings,
    "amazon": amazon.fetch_postings,
    "canadianlist": canadianlist.fetch_postings,
    "internlist": internlist.fetch_postings,
    "inroad": inroad.fetch_postings,
    "mitacs": mitacs.fetch_postings,
    "canadiantech": canadiantech.fetch_postings,
}

# Curated lists provide summary rows; full-description checks apply to employer
# adapters. AMD retains its original source-specific checks.
CURATED_SOURCES = {"simplifyjobs", "canadianlist", "internlist", "inroad", "canadiantech"}

CHANNELS = [
    {
        "name": "general",
        "webhook_env": "DISCORD_WEBHOOK_GENERAL",
        "sources": None,
        "company_filters": None,
        "max_age_days_env": "MAX_AGE_DAYS_GENERAL",
        "max_age_days_default": 0,
    },
]


def _company_matches(company: str, filters: List[str]) -> bool:
    company_lower = (company or "").lower()
    return any(f.lower() in company_lower for f in filters)


def _get_max_age_days(channel: Dict) -> Optional[int]:
    env_name = channel.get("max_age_days_env")
    if not env_name:
        return channel.get("max_age_days")
    raw = os.getenv(env_name, "")
    if raw == "":
        return channel.get("max_age_days_default")
    try:
        return int(raw)
    except ValueError:
        return channel.get("max_age_days_default")


def _posting_matches_channel(posting: Posting, channel: Dict, check_dates=True) -> bool:
    if check_dates and posting.source == 'internlist' and not internlist.is_recent(posting):
        return False
    sources = channel.get("sources")
    if sources and posting.source not in sources:
        return False

    if posting.source == "amd":
        if not location_is_canada_amd(posting.location):
            return False
    elif not canadian_location(posting.location, posting.description):
        return False

    company_filters = channel.get("company_filters")
    if company_filters and not _company_matches(posting.company, company_filters):
        return False

    if not check_dates:
        return True
    max_age_days = _get_max_age_days(channel)
    if posting.source not in CURATED_SOURCES and posting.posted_at:
        return recent(posting.posted_at, max_age_days)
    if posting.source in ('canadianlist', 'inroad', 'canadiantech') and not canadianlist.is_recent(posting, max_age_days):
        return False
    if max_age_days is not None and posting.age is not None:
        if not is_age_within_days(posting.age, max_age_days):
            return False

    return True


def _build_fields(posting: Posting) -> List[Dict[str, str]]:
    fields = [
        {"name": "Company", "value": posting.company or "—", "inline": True},
        {"name": "Role", "value": posting.title or "—", "inline": True},
        {"name": "Location", "value": posting.location or "—", "inline": True},
        {"name": "Source", "value": posting.source or "—", "inline": True},
    ]

    if posting.term:
        fields.append({"name": "Term", "value": posting.term, "inline": True})
    if posting.age:
        fields.append({"name": "Age", "value": posting.age or "—", "inline": True})
    if posting.source == 'internlist' and posting.posted_at:
        fields.append({"name": "Posted (UTC)", "value": posting.posted_at, "inline": True})
    if posting.source == 'canadianlist' and posting.posted_at:
        fields.append({"name": "Posted (source date)", "value": posting.posted_at, "inline": True})
    if posting.job_id:
        fields.append({"name": "Job ID", "value": posting.job_id or "—", "inline": True})

    return fields


def _send_posting(posting: Posting, webhook_url: str) -> None:
    title = f"New Internship: {posting.company or 'Unknown'}"
    description = f"[View posting]({posting.url})" if posting.url else "Posting link not found."
    fields = _build_fields(posting)
    send_discord_webhook(webhook_url, title=title, description=description, url=posting.url, fields=fields)


def run_all_watchers(failures=None, unavailable=None, health=None) -> List[Posting]:
    postings: List[Posting] = []
    if health is None:
        health = {}
    for name, fetcher in WATCHERS.items():
        try:
            watcher_postings = fetcher()
            postings.extend(watcher_postings)
            if getattr(watcher_postings, 'partial', False) and unavailable is not None:
                unavailable.append(name)
            health[name] = ('fallback' if getattr(watcher_postings, 'fallback', False) else
                            'unavailable' if getattr(watcher_postings, 'unavailable', False) else
                            'partial' if getattr(watcher_postings, 'partial', False) else 'primary')
            print(f"{name}: {health[name]} retrieved={len(watcher_postings)}")
        except Exception as e:
            health[name] = 'unavailable' if temporary(e) else 'failed'
            print(f"{name}: {health[name]} ({type(e).__name__})")
            rate_limited = (isinstance(e, requests.HTTPError) and e.response is not None
                            and e.response.status_code == 429)
            if unavailable is not None and (rate_limited or (
                    name in {'amd', 'cibc', 'rbc', 'bmo', 'td'} and temporary(e))):
                unavailable.append(name)
            elif failures is not None:
                failures.append(name)
    return postings


def process_postings(all_postings, ledger, dry_run=False, verify_links=False):
    """Group first so a verified official listing can supply the application URL."""
    existing = {id(j) for j in ledger.jobs}
    observed_at = datetime.now(timezone.utc).isoformat()
    counts = defaultdict(Counter)
    for p in all_postings:
        counts[p.source]['retrieved'] += 1
    internlist_initialized = ledger.state.get('_source_baselines', {}).get('internlist', False)
    for source in ('canadianlist', 'internlist', 'inroad', 'mitacs', 'canadiantech'):
        remembered = ledger.baseline_source(source, all_postings)
        if remembered is not None:
            prefix = 'DRY RUN ' if dry_run else ''
            print(f"{prefix}{source}: marked {remembered} existing entries as seen; notifying future additions only")
    groups = {}
    # Employer records first let curated-list copies share their verified URL.
    for posting in sorted(all_postings, key=lambda p: p.source in CURATED_SOURCES):
        if posting.source not in CURATED_SOURCES | {"amd"} and not classify(posting).accepted:
            counts[posting.source]['classification'] += 1
            continue
        if not posting.url or not posting.url.startswith(('https://', 'http://')):
            counts[posting.source]['missing_url'] += 1
            continue
        record = ledger.observe(posting)
        groups.setdefault(id(record), (record, []))[1].append(posting)
    if internlist_initialized:
        for record, members in groups.values():
            if record['status'] == 'seen' and any(
                    p.source == 'internlist' and _posting_matches_channel(p, channel)
                    for p in members for channel in CHANNELS):
                # Baseline is not delivery. Allow a recent, never-sent job once;
                # sent and pending records retain their duplicate protection.
                record['status'] = 'discovered'
    deliveries = []
    new = 0
    for record, members in groups.values():
        by_source = defaultdict(list)
        for p in members:
            by_source[p.source].append(p)
        fresh_identity = id(record) not in existing
        new += int(fresh_identity)
        if fresh_identity:
            record['first_observed_at'] = observed_at
        # Reopening evidence is an advance in the original opening date on
        # a known, never-sent Inroad ID. Absence or listed_date is insufficient.
        for p in by_source.get('inroad', []):
            if record['status'] != 'seen' or not publication(p.posted_at):
                continue
            before = record.get('inroad_opening')
            if before and p.posted_at > before and _posting_matches_channel(p, CHANNELS[0]):
                record['status'] = 'discovered'
            if not before or record['status'] == 'discovered':
                record['inroad_opening'] = p.posted_at
        for source, rows in by_source.items():
            counts[source]['unique'] += 1
            counts[source]['duplicates'] += len(rows) - 1
            if fresh_identity:
                counts[source]['new'] += 1

        # Prefer the employer's publication even on later scans when only
        # the mirror is reachable. Never replace it with an observation time.
        official = next((p.posted_at for p in members if p.source not in CURATED_SOURCES
                         and publication(p.posted_at)), None)
        if official and record['status'] == 'discovered':
            record['employer_date'] = official
        date = official or record.get('employer_date')
        channel = CHANNELS[0]
        days = _get_max_age_days(channel)
        chosen = None
        for source, rows in by_source.items():
            stats = counts[source]
            status = record['status']
            if status != 'discovered':
                reason = {'sent': 'previously_sent', 'pending': 'pending', 'seen': 'baseline_seen'}[status]
                stats[reason] += 1
                continue
            relevant = [p for p in rows if source not in CURATED_SOURCES or not unrelated_summary(p.title)]
            if not relevant:
                stats['unrelated'] += 1
                continue
            candidates = [p for p in relevant if _posting_matches_channel(p, channel, check_dates=False)]
            if not candidates:
                stats['eligibility'] += 1
                continue
            if date:
                eligible = candidates if recent(date, days) else []
            else:
                eligible = [p for p in candidates if _posting_matches_channel(p, channel)]
            if not eligible:
                stats['freshness'] += 1
                continue
            if chosen:
                stats['mirror'] += 1
                continue
            candidate = eligible[0]
            if verify_links and not date and source in CURATED_SOURCES:
                try:
                    value = linked_publication(candidate.url)
                except (requests.RequestException, ValueError):
                    stats['verification_failed'] += 1
                    continue
                if value == 'closed':
                    stats['closed'] += 1
                    continue
                if publication(value):
                    date = record['employer_date'] = value
                    if not recent(value, days):
                        stats['freshness'] += 1
                        continue
            chosen = candidate
            stats['eligible'] += 1
        if chosen:
            deliveries.append((record, chosen))

    if not dry_run:
        ledger.save()
    channel = CHANNELS[0]
    webhook = os.getenv(channel['webhook_env'])
    for record, posting in deliveries:
        stats = counts[posting.source]
        if dry_run:
            print(f"DRY RUN {channel['name']}: {posting.company} - {posting.title} | {posting.url}")
            continue
        if not webhook:
            stats['missing_webhook'] += 1
            continue
        # Discord webhooks have no idempotency key. Reserve durably BEFORE the
        # request: a timeout/crash may mean Discord already accepted the message.
        # Never automatically retry ambiguous delivery and risk a duplicate.
        record.update(status="pending", channel=channel["name"])
        ledger.save()
        try:
            _send_posting(posting, webhook)
        except requests.HTTPError as error:
            status = error.response.status_code if error.response is not None else None
            if status is not None and 400 <= status < 500 and status != 408:
                record["status"] = "discovered"  # Explicit rejection, safe next-scan retry.
            stats['rejected' if record['status'] == 'discovered' else 'uncertain'] += 1
            print(f"{channel['name']}: notification rejected/uncertain (HTTP {status}); status={record['status']}")
            ledger.save()
        except Exception as error:
            stats["uncertain"] += 1
            print(f"{channel['name']}: delivery uncertain ({type(error).__name__}); pending record retained")
        else:
            record["status"] = "sent"
            record["sent_at"] = datetime.now(timezone.utc).isoformat()
            record["sent_source"] = posting.source
            stats["delivered"] += 1
            ledger.save()
            print(f"{channel['name']}: sent {posting.company} - {posting.title}")

    totals = Counter()
    for source, stats in sorted(counts.items()):
        totals.update(stats)
        print(f"{source}: " + " ".join(f"{k}={v}" for k, v in stats.items()))
    totals['new'] = new
    return totals


def main() -> None:
    started = time.monotonic()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    dry_run = os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")
    with state_lock(STATE_FILE):
        ledger = Ledger(STATE_FILE)
        if not dry_run:
            for channel in CHANNELS:
                if not os.getenv(channel["webhook_env"]):
                    print(f"{channel['name']}: missing {channel['webhook_env']}, channel unavailable")
        failures = []
        unavailable = []
        health = {}
        all_postings = run_all_watchers(failures, unavailable, health)
        totals = process_postings(all_postings, ledger, dry_run=dry_run, verify_links=True)
        print(f"Sources={len(health)} {dict(Counter(health.values()))} "
              f"new={totals['new']} delivered={totals['delivered']} elapsed={time.monotonic()-started:.1f}s")
        missing = failures + unavailable
        if missing:
            message = (f'Partial scan: {len(missing)}/{len(WATCHERS)} sources unavailable or '
                       f'incomplete: {", ".join(missing)}')
            if os.getenv('GITHUB_ACTIONS') == 'true' and not os.getenv('INTERN_PAL_OFFLINE_TESTS'):
                print('::warning::' + message)
            else:
                logging.warning(message)
        else:
            print(f'All {len(WATCHERS)} watchers returned without reported source failures')
        if failures or len(missing) > len(WATCHERS) / 2:
            raise RuntimeError('Incomplete scan; failed sources: ' + ', '.join(missing))
        if not dry_run and (not os.getenv('DISCORD_WEBHOOK_GENERAL') or any(
                totals[k] for k in ('rejected', 'uncertain', 'verification_failed'))):
            raise RuntimeError('Incomplete notification processing. Review delivery and verification counts.')


if __name__ == "__main__":
    main()
