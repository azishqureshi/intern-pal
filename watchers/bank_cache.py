"""Per-board public detail cache. A fresh listing is required on every scan."""
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import time

DIRECTORY = Path('.bank-cache')


def fingerprint(summary):
    # Workday changes "Posted N Days Ago" daily. Use stable listing fields.
    fields = {k: summary.get(k) for k in (
        'title', 'locationsText', 'bulletFields', 'timeType', 'remoteType',
        'jobId', 'location', 'postedDate', 'applyUrl', 'type', 'multi_location')}
    for key in ('postingEndDate', 'endDate', 'canApply', 'posted'):
        if key in summary:
            fields[key] = summary[key]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


class BankCache:
    def __init__(self, directory, source):
        self.path = Path(directory) / (source + '.json') if directory else None
        self.entries, self.cooldowns = {}, {}
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                if isinstance(data['details'], dict) and isinstance(data['cooldowns'], dict):
                    self.entries = data['details']
                    self.cooldowns = {k: v for k, v in data['cooldowns'].items()
                                      if isinstance(v, (float, int)) and v > time.time()}
            except (ValueError, OSError, KeyError, TypeError):
                logging.warning('%s: rebuilding unreadable bank cache', source)

    def get(self, url, summary):
        row = self.entries.get(url)
        if not isinstance(row, dict) or row.get('fingerprint') != fingerprint(summary):
            return None
        info = row.get('detail')
        if (not isinstance(row.get('expires'), int) or row['expires'] <= time.time()
                or not isinstance(info, dict) or not info.get('jobPostingInfo')):
            return None
        return info

    def put(self, url, summary, detail):
        # Spread refreshes across 24–48 hours. Recheck end dates on every use.
        ttl = 86400 + int(hashlib.sha256(url.encode()).hexdigest()[:8], 16) % 86400
        self.entries[url] = dict(fingerprint=fingerprint(summary), detail=detail,
                                 expires=int(time.time()) + ttl)

    def save(self):
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            current = {k: v for k, v in self.entries.items() if isinstance(v, dict)
                       and isinstance(v.get('expires'), int) and v['expires'] > time.time()}
            stream = tempfile.NamedTemporaryFile('w', dir=self.path.parent, delete=False)
            try:
                with stream:
                    json.dump(dict(details=current, cooldowns=self.cooldowns), stream, sort_keys=True)
                os.replace(stream.name, self.path)
            finally:
                Path(stream.name).unlink(missing_ok=True)
        except OSError as error:
            logging.warning('Could not persist bank cache: %s', error)
