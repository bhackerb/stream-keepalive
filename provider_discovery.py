"""Weekly discovery reports from FMHY's Live Sports section. Never installs adapters.

Directory links are untrusted input. Probe only public HTTPS origins, resolve only
public IPs, do not follow redirects, and bound response sizes, time and concurrency.
Run on one controller; playback evidence remains device-local.
"""
import argparse
import asyncio
import ipaddress
import json
import os
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from aiohttp.resolver import DefaultResolver
from catalog_providers import PROVIDERS

DIRECTORY = 'https://fmhy.net/video'


class SportsLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.links = {}
        self.href = None
        self.label = []
        self.last_site_label = ''

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('h2', 'h3'):
            self.active = attrs.get('id') == 'live-sports'
        if self.active and tag == 'a':
            self.href = attrs.get('href')
            self.label = []

    def handle_data(self, data):
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            origin = public_origin(self.href)
            label = ''.join(self.label).strip()[:100]
            if origin and label.lower() not in ('status', 'mirrors', 'discord', 'telegram', 'guide', 'rss'):
                if label.isdigit() and self.last_site_label:
                    label = self.last_site_label + ' mirror ' + label
                elif label:
                    self.last_site_label = label
                self.links.setdefault(origin, label or origin)
            self.href = None


def public_origin(url):
    try:
        p = urlsplit(url)
        if (p.scheme != 'https' or not p.hostname or p.username is not None or p.password is not None or
                p.port not in (None, 443) or '.' not in p.hostname or
                any(c.isspace() or ord(c) < 32 for c in url)):
            return None
        host = p.hostname.lower()
        if host.endswith(('.local', '.internal', '.localhost', '.lan', '.home.arpa')):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        return urlunsplit(('https', host, '/', '', ''))
    except (ValueError, TypeError):
        return None


class PublicResolver(DefaultResolver):
    async def resolve(self, host, port=0, family=0):
        rows = await super().resolve(host, port, family)
        if not rows or any(not ipaddress.ip_address(row['host']).is_global for row in rows):
            raise OSError('Discovery refuses non-public network addresses')
        return rows


def configured_origins():
    origins = set()
    for provider in PROVIDERS:
        for url in provider.urls:
            origin = public_origin(url)
            origins.add(origin)
            if origin:
                host = urlsplit(origin).hostname
                if host.startswith(('www.', 'api.')):
                    origins.add('https://' + host.split('.', 1)[1] + '/')
    return origins


async def read_bounded(response, limit):
    data = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError('Response exceeded discovery size limit')
    return data.decode('utf-8', errors='replace')


SPORTS = {
    'soccer': re.compile(r'\b(soccer|premier league|epl|uefa|la liga|bundesliga|serie a|mls|champions league)\b'),
    'nfl': re.compile(r'\b(nfl|national football league)\b'),
    'college_football': re.compile(r'\b(ncaaf|cfb|ncaa football|college football)\b'),
}
SCHEDULE = re.compile(r'\b(schedules?|fixtures?|matchups?|games? today|today[’\x27]s games?)\b')
EVENT = re.compile(r'\b(vs?|versus|matches|match|events?|games?)\b')
BLOCK = re.compile(r'\b(access denied|verify (?:that )?you are human|checking your browser|just a moment|attention required|captcha required|security check)\b')
ORDER = ('event_link', 'schedule', 'sport_only', 'generic', 'no_evidence', 'blocked', 'unavailable', 'unknown')


class Coverage(HTMLParser):
    """Examine local text and anchor paths only. Persist matched terms, never raw links."""
    def __init__(self):
        super().__init__()
        self.parts = []
        self.path = ''
        self.skip = None
        self.blocked = self.generic = False
        self.best = {}

    def handle_starttag(self, tag, attrs):
        if self.skip:
            return
        if tag in ('script', 'style', 'template', 'noscript'):
            self.skip = tag
        elif tag == 'a':
            self.flush()
            href = dict(attrs).get('href') or ''
            try:
                link = urlsplit(href)
                if link.scheme in ('', 'https', 'http') and link.path:
                    self.path = link.path[:256]
            except ValueError:
                pass
        elif tag in ('p', 'li', 'div', 'tr', 'br', 'h1', 'h2', 'h3', 'title', 'section'):
            self.flush()

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip:
                self.skip = None
        elif tag in ('a', 'p', 'li', 'div', 'tr', 'h1', 'h2', 'h3', 'title', 'section'):
            self.flush()
            if tag == 'a':
                self.path = ''

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def flush(self):
        text = ' '.join(self.parts).lower()
        self.parts.clear()
        self.blocked |= bool(BLOCK.search(text))
        context = re.sub(r'[-_/\s]+', ' ', self.path.lower() + ' ' + text).strip()
        self.generic |= bool(re.search(r'\b(sports?|football|american football|basketball|baseball|hockey)\b', context))
        for sport, pattern in SPORTS.items():
            match = pattern.search(context)
            if not match:
                continue
            cue = SCHEDULE.search(context) if len(context) <= 320 else None
            kind = 'schedule' if cue else 'sport_only'
            if self.path and not cue and len(context) <= 320:
                cue = EVENT.search(context) if self.path != '/' else None
                if cue:
                    kind = 'event_link'
            if sport not in self.best or ORDER.index(kind) < ORDER.index(self.best[sport]['kind']):
                self.best[sport] = dict(kind=kind, term=match.group(), cue=cue.group() if cue else None)

    def result(self, status):
        self.flush()
        if self.blocked or status in (401, 403, 429, 451):
            return 'blocked', {}
        if status != 200:
            return 'unavailable', {}
        if not self.best:
            return ('generic' if self.generic else 'no_evidence'), {}
        return min((item['kind'] for item in self.best.values()), key=ORDER.index), self.best


def select_probes(candidates, retained, seen, now, limit):
    """Choose from the current filtered directory, sorted oldest first."""
    budget = max(0, min(limit, 20))
    queues = {sport: [] for sport in SPORTS}
    recent = set()
    for url, label in candidates:
        row = retained.get(url, {})
        if not seen[url] or row.get('coverage') not in ('schedule', 'event_link'):
            continue
        age = now - seen[url]
        for sport, queue in queues.items():
            if row.get('evidence', {}).get(sport, {}).get('kind') not in ('schedule', 'event_link'):
                continue
            if 0 <= age < 86400:
                recent.add(url)
            elif age >= 6 * 86400:  # Allow for timer jitter and daylight saving changes.
                queue.append((url, label))

    selected = {}
    reserve = budget * 2 // 5
    while len(selected) < reserve:
        added = False
        for queue in queues.values():
            if len(selected) == reserve:
                break
            for url, label in queue:
                if url not in selected:
                    selected[url] = label
                    added = True
                    break
        if not added:
            break

    # Keep older observations moving even during sustained directory growth.
    remaining = [(url, label) for url, label in candidates if url not in selected and url not in recent]
    slots = budget - len(selected)
    rotation = remaining[:slots]
    if slots >= 3 and rotation and not seen[rotation[-1][0]]:
        oldest = next((item for item in remaining if seen[item[0]] and now - seen[item[0]] >= 8 * 86400), None)
        if oldest:
            rotation[-1] = oldest
    return list(selected.items()) + rotation


async def scan(client, previous=None, limit=20):
    previous = previous or {}
    async with client.get(DIRECTORY, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError(f'FMHY returned HTTP {response.status}; previous report preserved')
        parser = SportsLinks()
        parser.feed(await read_bounded(response, 2_000_000))
    if not parser.links:
        raise ValueError('FMHY Live Sports section missing or empty; previous report preserved')
    known = configured_origins()
    # Do not probe social/support links as streaming candidates.
    excluded = {'https://discord.gg/', 'https://discord.com/', 'https://t.me/',
                'https://github.com/', 'https://www.reddit.com/', 'https://fmhy.net/'}
    candidates = [(url, label) for url, label in parser.links.items()
                  if url not in known | excluded and url.replace('https://www.', 'https://', 1) not in known | excluded]
    old = previous.get('seen', {})
    # Rotate oldest probes so the fixed budget cannot starve later entries.
    candidates.sort(key=lambda item: old.get(item[0], 0))
    semaphore = asyncio.Semaphore(3)

    async def probe(url, label):
        async with semaphore:
            try:
                async with client.get(url, allow_redirects=False) as response:
                    body = await read_bounded(response, 512_000)
                    parser = Coverage()
                    if response.status == 200:
                        parser.feed(body)
                        parser.close()
                    coverage, evidence = parser.result(response.status)
                    return dict(url=url, label=label, http_status=response.status,
                                state='needs_review' if response.status == 200 else 'unavailable_or_redirected',
                                coverage=coverage, evidence=evidence)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, AssertionError) as exc:
                return dict(url=url, label=label, state='probe_failed', error=type(exc).__name__,
                            coverage='unavailable', evidence={})

    now = int(time.time())
    seen = {url: old.get(url, 0) for url, _ in candidates}
    retained = {row['url']: row for row in previous.get('candidates', [])[:200]
                if row.get('url') in seen}
    targets = select_probes(candidates, retained, seen, now, limit)
    rows = await asyncio.gather(*(probe(url, label) for url, label in targets))
    seen.update({row['url']: now for row in rows})
    # One latest observation per listed origin. Prefer fresh observations at the cap.
    retained.update({row['url']: row for row in rows})
    results = []
    for url, label in candidates:
        if url in retained:
            row = dict(retained[url], label=label, probed_at=seen[url],
                       new=url not in old, playback_verified=False)
            row.setdefault('coverage', 'unknown')
            row.setdefault('evidence', {})
            results.append(row)
    results.sort(key=lambda row: -row['probed_at'])
    results = results[:200]
    results.sort(key=lambda row: (ORDER.index(row['coverage']), -len(row['evidence'])))
    return dict(version=2, source=DIRECTORY+'#live-sports', scanned_at=now,
                listed_candidates=len(candidates), probed=len(rows), candidates=results, seen=seen,
                authority='Report only. Adding providers requires reviewed code; no playback changes.')


def save_report(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'w') as handle:
        if hasattr(os, 'fchmod'):
            os.fchmod(handle.fileno(), 0o600)
        json.dump(report, handle, indent=2)
    temp.replace(path)


async def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--report', default='discovery-report.json')
    opts = args.parse_args()
    if os.environ.get('STREAMKEEPER_DISCOVERY_DISABLED') == '1':
        print('Provider discovery disabled')
        return
    path = Path(opts.report)
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = {}
    connector = aiohttp.TCPConnector(resolver=PublicResolver())
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=10),
                                     headers={'User-Agent': 'StreamKeeper provider discovery (weekly)'}) as client:
        report = await asyncio.wait_for(scan(client, previous), 150)
    save_report(path, report)
    print(f"Probed {report['probed']} of {report['listed_candidates']} candidate sites; report: {path}")


if __name__ == '__main__':
    asyncio.run(main())
