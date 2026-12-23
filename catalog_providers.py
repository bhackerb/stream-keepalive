"""Multi-provider live-sports catalog.

Every adapter turns one site's public schedule JSON into normalized events. Events from all
reachable providers merge into planner-shaped matches, so no site is primary: one provider
failing only drops its sources. Per-provider health accumulates the consistency evidence
(reachability, live coverage) that ranks playback choices and shows which sites hold up.
"""
import asyncio
import base64
import html
import json
import math
import os
import re
import ssl
import time
import unicodedata
from urllib.parse import urlparse
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import aiohttp
from playback_reliability import PlaybackReliability

ET = ZoneInfo('America/New_York')
USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0'


def default_ssl_context():
    """Prefer certifi's Mozilla CA bundle when installed (fixes Windows OpenSSL with Let's Encrypt ECDSA chains)."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return None
RECENT_FAILURE_S = 3 * 3600  # a source that failed is tried last for this long
PROVIDER_TIMEOUT_S = 6  # one hung provider must not hold the whole merged catalog hostage (was the 12s session timeout)
KNOWN_URL_TTL_S = 12 * 3600  # catalog URLs stay recognised for a whole game day, not just the last two polls
HEALTH_WINDOW = 288  # polls kept per provider (~24h of 5-minute background polls)
ALIAS_TTL_MS = 48 * 3600_000  # game ids must outlive a session so restarts never duplicate a window
STALE_EVENT_MS = 8 * 3600_000  # 24/7 channels carry months-old start times; skip them
MATCH_WINDOW_MS = 3 * 3600_000
LIVE_KICKOFF_SLACK_MS = 5 * 60_000  # a poll-anchored live flag may lead a kickoff by this much
FINISHED_STATUSES = {'FT', 'AET', 'PEN', 'FIN', 'FINAL', 'ENDED', 'CANC', 'CANCELLED', 'PST', 'POSTP', 'ABD', 'AWD', 'WO'}


class CatalogUnavailable(ValueError):
    """Upstream stream catalog could not be read; existing streams are left untouched."""


# Ordered: specific labels before the generic 'football'. Provider labels only, never titles of user text.
CATEGORY_LABELS = (
    ('other', r'australian football|\bafl\b|aussie rules'),
    ('american-football', r'american football|\bnfl\b|ncaaf|college football|redzone'),
    ('hockey', r'hockey|\bnhl\b|\bkhl\b|\bahl\b'),
    ('basketball', r'basketball|\bnba\b|\bwnba\b|ncaab|ncaaw|euroleague'),
    ('baseball', r'baseball|\bmlb\b|\bnpb\b|\bkbo\b'),
    ('motor-sports', r'motor|racing|formula|\bf1\b|nascar|indycar|motogp|dirtvision|rally'),
    ('wrestling', r'wrestling|\bwwe\b|\baew\b|\btna\b|\bnxt\b'),
    ('fight', r'\bmma\b|\bufc\b|boxing|bare knuckle|martial|combat|\bfight|\bbkfc\b|\bpfl\b'),
    ('rugby', r'rugby'),
    ('tennis', r'tennis'),
    ('cricket', r'cricket|\bipl\b'),
    ('football', r'soccer|football|futsal|premier league|la liga|serie a|bundesliga|ligue|\bmls\b|uefa'),
)


def category_of(*labels):
    text = ' '.join(str(label) for label in labels if label).lower().replace('-', ' ')  # slugs: american-football
    for category, pattern in CATEGORY_LABELS:
        if re.search(pattern, text):
            return category
    return 'other'


def words(text):
    text = unicodedata.normalize('NFKD', str(text or '')).encode('ascii', 'ignore').decode().lower()
    return re.findall(r'[a-z0-9]+', text)


SEPARATORS = re.compile(r'\s+(?:vs\.?|v\.?|@|at|-|–|—)\s+', re.I)
GENERIC = {'fc', 'cf', 'sc', 'afc', 'ac', 'cd', 'the', 'club', 'de', 'city', 'united', 'real', 'sporting',
           'athletic', 'st', 'saint', 'new', 'state', 'university', 'of', 'and'}


CLUB_PREFIXES = {'afc', 'fc', 'cf', 'sc', 'ac', 'as', 'ssc', 'rc', 'cd', 'sd', 'ud', 'vfl', 'vfb', 'tsg', 'rb', 'the'}


def split_teams(title):
    parts = [p.strip() for p in SEPARATORS.split(str(title or '')) if p.strip()]
    return parts if len(parts) == 2 else []


def team_tokens(name):
    return {w for w in words(name) if len(w) >= 3 and w not in GENERIC}


PREFERRED_HEIGHT = 540  # lower-bitrate variants first: HD feeds were buffering on home connections
HEIGHT = re.compile(r'(?<!\d)(\d{3,4})p(?!\w)')


def _height(*texts):
    for text in texts:
        match = HEIGHT.search(str(text or '').lower())
        if match:
            return int(match.group(1))
    return None


OVER_GRACE_MS = 4 * 3600_000  # a listed game is over this long after kickoff when no end time is published


def is_over(event, now_ms):
    if event.get('live') is True:
        return False
    end = event.get('end_ms')
    return bool((end and end < now_ms) or event['start_ms'] < now_ms - OVER_GRACE_MS)


def keep_unfinished(event, now_ms):
    # League membership is decided by Mithrandir's ESPN-backed league filters, never by guessing from titles.
    return not is_over(event, now_ms)


def stream_rank(item):
    # The preferred height first, then most-watched; English and then HD only break ties. Unknown counts rank as zero.
    viewers = item.get('viewers') if type(item.get('viewers')) in (int, float) and math.isfinite(item['viewers']) else 0
    language = str(item.get('language') or '').strip().lower()
    english = language == 'english' or language.startswith('english') and not language[7:8].isalpha()
    return (viewers, english, bool(item.get('hd')))


def _int(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if math.isfinite(number) and number >= 0 else None


def _https(url):
    return isinstance(url, str) and url.startswith('https://') and len(url) <= 2048 and not re.search(r'[\s\\]', url)


def _event(provider, pid, title, category, start_ms, streams, *, teams=None, end_ms=None, live=None, viewers=None, poll_time=False):
    streams = [s for s in streams if _https(s.get('url'))]
    if not isinstance(start_ms, int) or start_ms <= 0 or not title or not streams:
        return None
    return {'poll_time': poll_time, 'provider': provider, 'pid': str(pid), 'title': str(title).strip()[:200], 'category': category,
            'teams': teams if teams is not None else split_teams(title), 'start_ms': start_ms, 'end_ms': end_ms,
            'live': live, 'viewers': viewers, 'streams': streams}


def _stream(url, label, *, language=None, hd=False, viewers=None):
    return {'url': url, 'label': str(label or 'Stream')[:80], 'language': language, 'hd': bool(hd), 'viewers': viewers,
            'height': _height(url, label)}


REDZONE = re.compile(r'red\s?zone', re.I)


def redzone_window(now_ms):
    """(start_ms, end_ms) of today's RedZone broadcast (Sunday NFL season, 1pm-8pm ET), else None."""
    now = datetime.fromtimestamp(now_ms / 1000, ET)
    if now.weekday() != 6 or now.month not in (9, 10, 11, 12, 1):
        return None
    start, end = now.replace(hour=12, minute=45, second=0, microsecond=0), now.replace(hour=20, minute=0, second=0, microsecond=0)
    return (int(start.timestamp() * 1000), int(end.timestamp() * 1000)) if now < end else None


def redzone_event(provider, pid, streams, now_ms):
    """24/7 RedZone channels become one dated game, so every provider's feed merges as an alternate."""
    window = redzone_window(now_ms)
    if not window:
        return None
    return _event(provider, pid, 'NFL RedZone', 'american-football', window[0], streams, teams=[], end_ms=window[1], live=now_ms >= window[0])


def normalize_redzone(events, now_ms):
    """Scheduled RedZone listings share one title/start; Sunday morning listings remain pending."""
    out = []
    for e in events:
        if e and REDZONE.search(e['title']):
            e = redzone_event(e['provider'], e['pid'], e['streams'], now_ms)
        if e:
            out.append(e)
    return out


# --------------------------------------------------------------------------- adapters

def parse_ppv(payload, now_ms):
    events = []
    for group in payload.get('streams') or []:
        for item in (group.get('streams') or []) if isinstance(group, dict) else []:
            if not isinstance(item, dict):
                continue
            if item.get('always_live'):
                if REDZONE.search(str(item.get('name') or '')):
                    events.append(redzone_event('ppv', item.get('id'), [_stream(item.get('iframe'), item.get('source_tag') or 'PPV')] +
                                                [_stream(sub.get('iframe'), sub.get('source_tag') or 'PPV alt') for sub in item.get('substreams') or [] if isinstance(sub, dict)], now_ms))
                continue
            start, end = _int(item.get('starts_at')), _int(item.get('ends_at'))
            if not start:
                continue
            viewers = _int(item.get('viewers'))
            language = 'English' if item.get('locale') in (None, 'en') else item.get('locale')
            streams = [_stream(item.get('iframe'), item.get('source_tag') or 'PPV', language=language, viewers=viewers)]
            for sub in item.get('substreams') or []:
                if isinstance(sub, dict):
                    sub_language = 'English' if sub.get('locale') in (None, 'en') else sub.get('locale')
                    streams.append(_stream(sub.get('iframe'), sub.get('source_tag') or 'PPV alt', language=sub_language))
            start_ms, end_ms = start * 1000, (end * 1000 if end else None)
            events.append(_event('ppv', item.get('id'), item.get('name'), category_of(group.get('category'), item.get('category_name'), item.get('tag')),
                                 start_ms, streams, end_ms=end_ms, viewers=viewers,
                                 live=start_ms <= now_ms < end_ms if end_ms else None))
    return events


def parse_streamfree(payload, now_ms):
    events = []
    for item in payload.get('streams') or []:
        if not isinstance(item, dict):
            continue
        # Current schedules publish iframe alone. Prefer legacy source lists when usable.
        sources = item.get('sources')
        urls = [u for u in sources if _https(u)] if isinstance(sources, list) else []
        if not urls and _https(item.get('iframe')):
            urls = [item['iframe']]
        if REDZONE.search(str(item.get('name') or '')):
            events.append(redzone_event('streamfree', item.get('id'), [_stream(u, f'StreamFree RedZone {i + 1}', hd='1080' in str(u)) for i, u in enumerate(urls)], now_ms))
            continue
        start = _int(item.get('match_timestamp'))
        if not start or now_ms - start * 1000 > STALE_EVENT_MS:
            continue
        # StreamFree files the NFL as 'football' and soccer as 'soccer'.
        label = 'american football' if item.get('category') == 'football' else item.get('category')
        teams = [t.get('name') for t in (item.get('team1'), item.get('team2')) if isinstance(t, dict) and t.get('name')]
        viewers = _int(item.get('viewers'))
        streams = [_stream(url, f'StreamFree {i + 1}', viewers=viewers, hd='1080' in url) for i, url in enumerate(urls)]
        events.append(_event('streamfree', item.get('id'), item.get('name'), category_of(label, item.get('league')), start * 1000, streams,
                             teams=teams if len(teams) == 2 else None, viewers=viewers, live=True if start * 1000 <= now_ms else None))
    return events


def parse_timstreams(payload, now_ms):
    genres = {g.get('id'): g.get('name') for g in payload.get('genres') or [] if isinstance(g, dict)}
    events = []
    for item in payload.get('events') or []:
        if not isinstance(item, dict) or item.get('vip'):
            continue
        try:  # TimStreams publishes Eastern wall-clock times without an offset.
            start_ms = int(datetime.fromisoformat(item['time']).replace(tzinfo=ET).timestamp() * 1000)
        except (KeyError, TypeError, ValueError):
            continue
        viewers = _int(item.get('viewers'))
        streams = [_stream(s.get('url'), s.get('name'), language='English') for s in item.get('streams') or [] if isinstance(s, dict) and not s.get('vip')]
        events.append(_event('timstreams', item.get('url'), item.get('name'), category_of(genres.get(item.get('genre'))), start_ms, streams,
                             viewers=viewers or None))
    return events


def parse_rockylive(payload, now_ms):
    events = []
    # The current public API advertises event pages rather than individual embeds.
    for item in payload.get('events') or []:
        if not isinstance(item, dict):
            continue
        start = _int(item.get('start_timestamp'))
        if (not start or now_ms - start * 1000 > STALE_EVENT_MS or item.get('finished') is True or
                item.get('dead') is True or str(item.get('status') or '').upper() in FINISHED_STATUSES or
                not _https(item.get('event_url'))):
            continue
        events.append(_event('rockylive', item.get('id'), item.get('title'),
                             category_of(item.get('league'), item.get('league_slug')), start * 1000,
                             [_stream(item.get('event_url'), 'Rockylive player')]))
    for item in payload.get('matches') or []:
        if not isinstance(item, dict):
            continue
        start = _int(item.get('ts_et'))  # despite the name, a true UTC epoch
        status = str(item.get('status') or '').upper()
        if not start or status in FINISHED_STATUSES:
            continue
        streams = [_stream(s.get('link'), f"Rocky HD {s.get('hd')}", hd=True) for s in item.get('streams') or [] if isinstance(s, dict)]
        events.append(_event('rockylive', item.get('id'), item.get('title'), category_of(item.get('category'), item.get('league')), start * 1000, streams,
                             live=status == 'LIVE' or None))
    return events


def parse_matchora(payload, now_ms):
    """Keep match-specific channel choices; never claim listing health is playback proof."""
    events = []
    for item in payload.get('events') or []:
        if not isinstance(item, dict):
            continue
        start = _int(item.get('kickoff'))
        if (not start or now_ms - start * 1000 > STALE_EVENT_MS or
                item.get('finished') is True or str(item.get('status') or '').upper() in FINISHED_STATUSES):
            continue
        home, away = item.get('home'), item.get('away')
        if not isinstance(home, str) or not home.strip() or not isinstance(away, str) or not away.strip():
            continue
        streams = []
        seen = set()
        for channel in item.get('channels') or []:
            if not isinstance(channel, dict) or channel.get('dead') is True:
                continue
            url = channel.get('embed_url')
            if not _https(url) or url in seen:
                continue
            seen.add(url)
            quality = str(channel.get('quality') or '').upper()
            streams.append(_stream(url, channel.get('name') or 'Matchora channel',
                                   language=channel.get('lang'), hd=quality in ('HD', 'FHD', 'UHD', '4K', '1080P', '720P'),
                                   viewers=_int(channel.get('watching'))))
        # Some events expose only the aggregate player, without channel details.
        if (not streams and not item.get('channels') and _int(item.get('channel_count')) and
                _https(item.get('embed_url'))):
            streams.append(_stream(item.get('embed_url'), 'Matchora player'))
        events.append(_event('matchora', item.get('id'), f'{away} @ {home}',
                             category_of(item.get('sport'), item.get('league')), start * 1000, streams,
                             teams=[home, away], live=item.get('live') if type(item.get('live')) is bool else None,
                             viewers=_int(item.get('watching'))))
    return events


def parse_cdnlivetv(payload, now_ms):
    events = []
    sports = payload.get('cdn-live-tv') or {}
    for sport, items in sports.items() if isinstance(sports, dict) else []:
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            status = str(item.get('status') or '').upper()
            if status in FINISHED_STATUSES:
                continue
            try:
                start_ms = int(datetime.strptime(item['start'], '%Y-%m-%d %H:%M').replace(tzinfo=timezone.utc).timestamp() * 1000)
                end_ms = int(datetime.strptime(item['end'], '%Y-%m-%d %H:%M').replace(tzinfo=timezone.utc).timestamp() * 1000) if item.get('end') else None
            except (KeyError, TypeError, ValueError):
                continue
            streams = [_stream(c.get('url'), c.get('channel_name'), viewers=_int(c.get('viewers'))) for c in item.get('channels') or [] if isinstance(c, dict)]
            teams = [item.get('homeTeam'), item.get('awayTeam')]
            viewers = max([s['viewers'] for s in streams if s['viewers']] or [0]) or None
            events.append(_event('cdnlivetv', item.get('gameID'), item.get('event'), category_of(sport, item.get('tournament')), start_ms, streams,
                                 teams=teams if all(teams) else None, end_ms=end_ms, viewers=viewers,
                                 live=False if status == 'NS' else True if status else None))
    return events


ONHOCKEY_LEAGUE = re.compile(r"<tbody class='[^']*'>.*?<b>([^<]+)</b>(.*?)(?=<tbody class=|$)", re.S)
ONHOCKEY_GAME = re.compile(r"<tr class='game'[^>]*><td><text class='game_hour'[^>]*>(\d{1,2})</text>:(\d{2})</td><td>([^<]*)<div class='gamelinks'[^>]*>(.*?)</div>", re.S)
ONHOCKEY_LINK = re.compile(r"<a href='(np_stream400\.php\?channel=//[^'\s]+)'[^>]*?title='([^']*)'[^>]*>([^<]*)</a>")


def parse_onhockey(page, now_ms):
    """OnHockey's board is a rolling ~24h window of UTC hours with no dates."""
    now = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
    events = []
    for league, body in ONHOCKEY_LEAGUE.findall(page):
        for hour, minute, title, links in ONHOCKEY_GAME.findall(body):
            start = now.replace(hour=int(hour) % 24, minute=int(minute) % 60, second=0, microsecond=0)
            if start < now - timedelta(hours=6):
                start += timedelta(days=1)
            elif start > now + timedelta(hours=20):
                start -= timedelta(days=1)
            streams = []
            for segment in re.split(r'<br>', links):
                language = re.match(r'\s*([a-z]+):', segment)
                for href, channel, name in ONHOCKEY_LINK.findall(segment):
                    label = ' · '.join(x for x in (html.unescape(channel).strip(), html.unescape(name).strip()) if x)
                    streams.append(_stream('https://www.onhockey.tv/' + html.unescape(href), label or 'OnHockey',
                                           language=language.group(1).capitalize() if language else None))
            name = html.unescape(title).strip()
            start_ms = int(start.timestamp() * 1000)
            events.append(_event('onhockey', f'{league}|{name}|{hour}:{minute}', name, 'hockey', start_ms, streams, end_ms=start_ms + 12600_000))
    return events


def parse_ninetyminutes(payload, now_ms):
    """90minutes' public DamiTV-backed API: category groups of events with embed sources."""
    events = []
    for group in payload.get('streams') or []:
        for item in (group.get('streams') or []) if isinstance(group, dict) else []:
            if not isinstance(item, dict):
                continue
            if item.get('always_live'):
                # The 24/7 NFL Network channel carries RedZone as one of its sources.
                red = [_stream(s.get('embed'), s.get('name')) for s in item.get('sources') or []
                       if isinstance(s, dict) and REDZONE.search(str(s.get('name') or ''))]
                if REDZONE.search(str(item.get('name') or '')):
                    red += [_stream(item.get('embed'), item.get('name'))]
                if red:
                    events.append(redzone_event('ninetyminutes', f"{item.get('id')}-redzone", red, now_ms))
                continue
            start, end = _int(item.get('starts_at')), _int(item.get('ends_at'))
            if not start or now_ms - start * 1000 > STALE_EVENT_MS:
                continue
            teams = item.get('teams') or {}
            names = [(teams.get(side) or {}).get('name') for side in ('home', 'away')]
            streams = [_stream(s.get('embed'), s.get('name') or '90minutes', viewers=None)
                       for s in item.get('sources') or [] if isinstance(s, dict)]
            events.append(_event('ninetyminutes', item.get('id'), item.get('name'),
                                 category_of(group.get('category_name'), item.get('category_name'), item.get('league')),
                                 start * 1000, streams, teams=names if all(names) else None,
                                 end_ms=end * 1000 if end else None, viewers=_int(item.get('viewers')) or None,
                                 live=True if item.get('status') == 'live' else None))
    return events


SPORTSBITE_LIVE_STATUS = {'offline'}


def parse_sportsbite(payload, now_ms):
    """SportsBite's match listing: each event carries its own iframe embed options."""
    events = []
    for day in payload.get('days') or []:
        for item in (day.get('events') or []) if isinstance(day, dict) else []:
            if not isinstance(item, dict):
                continue
            start = _int(item.get('kickoffMs'))
            if not start or now_ms - start > STALE_EVENT_MS:
                continue
            streams = []
            for s in item.get('streams') or []:
                if not isinstance(s, dict) or str(s.get('status') or '').lower() in SPORTSBITE_LIVE_STATUS:
                    continue
                streams.append(_stream(s.get('manifest_url'), s.get('label') or s.get('name') or 'SportsBite',
                                       language=s.get('language'), hd=s.get('quality') == 'HD',
                                       viewers=_int(s.get('viewers'))))
            teams = item.get('teams') or {}
            names = [(teams.get(side) or {}).get('name') for side in ('home', 'away')]
            events.append(_event('sportsbite', item.get('streamed_event_id') or item.get('slug'), item.get('title'),
                                 category_of(item.get('sport'), item.get('category'), item.get('tournament_slug')),
                                 start, streams, teams=names if all(names) else None,
                                 live=item.get('live') if type(item.get('live')) is bool else None,
                                 viewers=_int(item.get('viewers_total')) or None))
    return events


WATCHSPORTS_ROW = re.compile(r'<a href="(/[a-z0-9-]+/\d+)"([^>]*\bgame-row\b[^>]*)>')
WATCHSPORTS_LABEL = re.compile(r'aria-label="([^"]*)"')
WATCHSPORTS_SPORTS = {'cfb': 'college football', 'wnba': 'wnba', 'nba': 'nba', 'nhl': 'nhl', 'mma': 'mma', 'f1': 'f1'}


WATCHSPORTS_STREAM = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.S)


def parse_watchsports_streams(page):
    """A game page lists each source as an outbound link; each one is a playable option on its own."""
    streams = []
    for attrs, label in WATCHSPORTS_STREAM.findall(page):
        href = re.search(r'href="(https://[^"]+)"', attrs)
        if 'class="stream-link"' not in attrs or not href:
            continue
        name = re.sub(r'\s+', ' ', re.sub(r'\(opens in new tab\)', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', label)))).strip()
        name = re.split(r'\s+(?:\d{3,4}p\b|iOS\b|Android\b|PlayStation\b|\d+\s+votes\b)', name)[0].strip()
        streams.append(_stream(href.group(1), name or 'WatchSports source'))
    return streams


def parse_watchsports(page, now_ms):
    """Live rows on WatchSports' homepage. Each row links a player page that holds its own embeds."""
    events = []
    for href, attrs in WATCHSPORTS_ROW.findall(page):
        label = WATCHSPORTS_LABEL.search(attrs)
        if 'is-live' not in attrs or not label:
            continue
        text = html.unescape(label.group(1))
        title = text.split(' - ')[0].strip()
        count = re.search(r'(\d+) streams', text)
        sport = href.split('/')[1]
        streams = [_stream('https://watchsports.su' + href,
                           f'WatchSports ({count.group(1)} streams)' if count else 'WatchSports page')]
        # Listing rows carry no kickoff time, only a live state, so the poll time anchors them.
        events.append(_event('watchsports', href, title, category_of(WATCHSPORTS_SPORTS.get(sport, sport), title),
                             now_ms, streams, live=True, poll_time=True))
    return events


def parse_ntvst(payload, now_ms):
    """NTV's match list (times in epoch milliseconds); each match lists its own embed sources."""
    events = []
    for item in payload.get('all') or []:
        if not isinstance(item, dict):
            continue
        start = _int(item.get('date'))
        if not start or now_ms - start > STALE_EVENT_MS:
            continue
        streams = [_stream(s.get('url'), s.get('source') or 'NTV', language=None)
                   for s in item.get('sources') or [] if isinstance(s, dict)]
        events.append(_event('ntvst', item.get('id'), item.get('title'),
                             category_of(item.get('category'), item.get('tournament')), start, streams,
                             live=True if item.get('live') is True else None))
    return events


def parse_reedstreams(payload, now_ms):
    """ReedStreams' match feed: a bare list, times in epoch milliseconds, embeds per source."""
    events = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        start = _int(item.get('date'))
        if not start or now_ms - start > STALE_EVENT_MS:
            continue
        teams = item.get('teams') or {}
        names = [(teams.get(side) or {}).get('name') for side in ('home', 'away')]
        streams = [_stream(s.get('embedUrl'), s.get('name') or 'ReedStreams')
                   for s in item.get('sources') or [] if isinstance(s, dict)]
        events.append(_event('reedstreams', item.get('id'), item.get('title'),
                             category_of(item.get('category'), item.get('league_name')), start, streams,
                             teams=names if all(names) else None, end_ms=_int(item.get('ends_at'))))
    return events


def parse_bintv(payload, now_ms):
    """BINTV's live group: no kickoff times, so listed live games anchor to the poll time."""
    events = []
    for item in payload.get('Live Events') or []:
        if not isinstance(item, dict):
            continue
        streams = [_stream(s.get('url'), s.get('name') or 'BINTV') for s in item.get('streams') or [] if isinstance(s, dict)]
        event = _event('bintv', item.get('id'), item.get('name'), category_of(item.get('category')),
                       now_ms, streams, live=True)
        if event:
            event['anchored'] = True  # the start is the poll time, not a kickoff; _merge prefers scheduled kickoffs
            events.append(event)
    return events


THETVAPP_ROW = re.compile(r'<a class="game"([^>]*)>')
THETVAPP_SPORTS = {'cfb': 'college football', 'nba': 'nba', 'wnba': 'wnba', 'nhl': 'nhl', 'mls': 'mls',
                   'ufc': 'ufc', 'boxing': 'boxing'}


def parse_thetvapp(page, now_ms):
    """TheTVApp's live rows; each row links a game page that embeds its own player."""
    events = []
    for attrs in THETVAPP_ROW.findall(page):
        fields = dict(re.findall(r'(data-[a-z-]+|href)="([^"]*)"', attrs))
        if not fields.get('href', '').startswith('https://'):
            continue
        if REDZONE.search(fields.get('data-search', '')) and fields.get('data-status') in ('live', 'hot'):
            events.append(redzone_event('thetvapp', 'nfl-redzone', [_stream(fields['href'], 'TheTVApp RedZone')], now_ms))
            continue
        if fields.get('data-status') != 'live':
            continue
        sport = html.unescape(fields.get('data-sport', ''))
        title = html.unescape(fields.get('data-search', '')).strip()
        if sport and title.endswith(' ' + sport):
            title = title[:-len(sport) - 1].strip()
        events.append(_event('thetvapp', fields['href'].rsplit('/', 1)[-1], title,
                             category_of(THETVAPP_SPORTS.get(sport.lower(), sport), title), now_ms,
                             [_stream(fields['href'], 'TheTVApp player')], live=True, poll_time=True))
    return events


VIPROW_SPORTS = ('ice-hockey', 'american-football', 'basketball', 'football', 'baseball', 'mma-events', 'boxing', 'motorsports')


def parse_viprow(page, now_ms):
    """Any VipRow event page embeds the whole sport's schedule; games near kickoff carry direct embed links."""
    match = re.search(r'schedule:\s*', page)
    sport = re.search(r'sports:\s*(\{[^}]*\})', page)
    if not match:
        raise ValueError('no schedule')
    schedule, _ = json.JSONDecoder().raw_decode(page[match.end():])
    category = category_of(json.loads(sport.group(1)).get('name') if sport else None)
    rows = schedule.values() if isinstance(schedule, dict) else schedule
    events = []
    for item in rows:
        if not isinstance(item, dict) or not item.get('links'):
            continue
        try:
            links = json.loads(item['links']) if isinstance(item['links'], str) else item['links']
            start, end = int(item['start']) * 1000, int(item.get('end') or 0) * 1000 or None
        except (TypeError, ValueError):
            continue
        streams = [_stream(link.get('url'), (link.get('name') or '').strip() or 'VipRow', hd=str(link.get('quality')).upper() == 'HD')
                   for link in links if isinstance(link, dict)]
        events.append(_event('viprow', item.get('id'), item.get('name'), category, start, streams, end_ms=end))
    return events


STREAMIC_CATEGORIES = {'hokej': 'hockey', 'pilkanozna': 'soccer', 'pilkanozna_wazne': 'soccer', 'koszykowka': 'basketball',
                       'americanfootball': 'american football', 'mma': 'mma', 'boks': 'boxing', 'baseball': 'baseball',
                       'tenis': 'tennis', 'dart': 'darts'}


def parse_streamic(payload, now_ms):
    """Streami's feed is base64 JSON. Keep only English-language embeds from http(s) hosts that are not search pages."""
    events = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        start = _int(item.get('startTime'))
        streams = []
        for group in item.get('_embeds') or []:
            language = str(group.get('language') or '') if isinstance(group, dict) else ''
            if not language.lower().startswith('english'):
                continue
            embeds = group.get('embeds') or {}
            for embed in (embeds.values() if isinstance(embeds, dict) else embeds):
                url = embed.get('embed') if isinstance(embed, dict) else None
                if _https(url) and 'google.com' not in url:
                    streams.append(_stream(url, language.split('|', 1)[-1].strip() or 'Streami', language='English', hd=str(embed.get('label')).upper() in ('HD', 'FHD')))
        if start:
            events.append(_event('streamic', item.get('id'), item.get('title'), category_of(STREAMIC_CATEGORIES.get(item.get('category'), item.get('category'))), start * 1000, streams))
    return events


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    urls: tuple  # mirrors, tried in order
    parse: Callable
    kind: str = 'json'
    headers: tuple = ()  # extra request headers the site's own page sends
    sports: tuple = ()  # specialists are scored only against live games in their sports
    detail: Callable | None = None  # optional per-event page parser; its streams replace the listed ones
    merge: bool = False  # every URL is a different slice of the catalog: fetch and combine them all


PROVIDERS = (
    Provider('ppv', 'PPV.ST', ('https://api.ppv.st/api/streams', 'https://api.ppv.cx/api/streams'), parse_ppv),
    Provider('streamfree', 'StreamFree', ('https://strmfree.st/api/v1/streams', 'https://strmfree.pk/api/v1/streams', 'https://streamfree.top/api/v1/streams'), parse_streamfree),
    Provider('timstreams', 'TimStreams', ('https://timst.top/api/live-upcoming', 'https://tim-streams.com/api/live-upcoming'), parse_timstreams),
    Provider('rockylive', 'Rockylive', ('https://rockylive.st/api/events.php?limit=1000', 'https://rockylive.st/api-event.php'), parse_rockylive),
    Provider('cdnlivetv', 'CDN Live TV', ('https://api.cdnlivetv.is/api/v1/events/sports/',), parse_cdnlivetv),
    Provider('onhockey', 'OnHockey', ('https://www.onhockey.tv/schedule_table.php',), parse_onhockey, kind='html',
             headers=(('Referer', 'https://www.onhockey.tv/'),), sports=('hockey',)),
    Provider('viprow', 'VipRow', tuple(f'https://viprow.im/sports/{slug}/x/1/' for slug in VIPROW_SPORTS), parse_viprow, kind='html', merge=True),
    Provider('streamic', 'Streami', ('https://streamic.st/api/getEvents.php',), parse_streamic, kind='json64',
             headers=(('Referer', 'https://streamic.st/'),)),
    Provider('matchora', 'Matchora', ('https://matchora.st/api/v1/schedule?watchable=1', 'https://matchora.to/api/v1/schedule?watchable=1'), parse_matchora),
    Provider('ninetyminutes', '90minutes', ('https://www.90minutes.pro/api/streams',), parse_ninetyminutes,
             headers=(('Referer', 'https://www.90minutes.pro/'),)),
    Provider('sportsbite', 'SportsBite', ('https://sportsbite.org/api/forestgump/matches',), parse_sportsbite,
             headers=(('Referer', 'https://sportsbite.org/'),)),
    Provider('watchsports', 'WatchSports', ('https://watchsports.su/',), parse_watchsports, kind='html',
             detail=parse_watchsports_streams),
    Provider('ntvst', 'NTV', ('https://ntv.st/api/get-matches?server=raptor&type=both',), parse_ntvst,
             headers=(('Referer', 'https://ntv.st/'),)),
    Provider('reedstreams', 'ReedStreams', ('https://api.reedstreams.link/api/matches/all',), parse_reedstreams,
             headers=(('Referer', 'https://reedstreams.to/'),)),
    Provider('bintv', 'BINTV', ('https://bintvjson.lovable.app/api/public/bintvjson',), parse_bintv,
             headers=(('Referer', 'https://www.bintv.cc/'),)),
    Provider('thetvapp', 'TheTVApp', ('https://thetvapp.plus/v13',), parse_thetvapp, kind='html'),
)


# --------------------------------------------------------------------------- merge

NHL_TEAMS = (
    ('anaheim', 'ducks'), ('boston', 'bruins'), ('buffalo', 'sabres'), ('calgary', 'flames'), ('carolina', 'hurricanes'),
    ('chicago', 'blackhawks'), ('colorado', 'avalanche'), ('columbus', 'blue jackets'), ('dallas', 'stars'),
    ('detroit', 'red wings'), ('edmonton', 'oilers'), ('florida', 'panthers'), ('los angeles', 'kings'),
    ('minnesota', 'wild'), ('montreal', 'canadiens'), ('nashville', 'predators'), ('new jersey', 'devils'),
    ('new york', 'islanders'), ('new york', 'rangers'), ('ottawa', 'senators'), ('philadelphia', 'flyers'),
    ('pittsburgh', 'penguins'), ('san jose', 'sharks'), ('seattle', 'kraken'), ('saint louis', 'blues'),
    ('tampa bay', 'lightning'), ('toronto', 'maple leafs'), ('utah', 'mammoth'), ('vancouver', 'canucks'),
    ('vegas', 'golden knights'), ('washington', 'capitals'), ('winnipeg', 'jets'))
_NHL_NAMES = {}
for _city, _nick in NHL_TEAMS:
    _full = f'{_city} {_nick}'
    for _name in (_full, _nick) + ((_city,) if _city != 'new york' else ()):
        _NHL_NAMES.setdefault(_name, set()).add(_full)
for _alias, _full in (('ny rangers', 'new york rangers'), ('ny islanders', 'new york islanders'), ('nyr', 'new york rangers'),
                      ('nyi', 'new york islanders'), ('la kings', 'los angeles kings'), ('tb lightning', 'tampa bay lightning'),
                      ('saint louis', 'saint louis blues'), ('utah hockey club', 'utah mammoth'), ('vegas golden knights', 'vegas golden knights')):
    _NHL_NAMES.setdefault(_alias, set()).add(_full)


def nhl_team(name):
    """Canonical NHL club for a full name, city, or nickname; None when it is not unambiguously one."""
    found = _NHL_NAMES.get(' '.join('saint' if t == 'st' else t for t in words(name)))
    return next(iter(found)) if found and len(found) == 1 else None


NFL_TEAMS = (
    ('arizona', 'cardinals'), ('atlanta', 'falcons'), ('baltimore', 'ravens'), ('buffalo', 'bills'), ('carolina', 'panthers'),
    ('chicago', 'bears'), ('cincinnati', 'bengals'), ('cleveland', 'browns'), ('dallas', 'cowboys'), ('denver', 'broncos'),
    ('detroit', 'lions'), ('green bay', 'packers'), ('houston', 'texans'), ('indianapolis', 'colts'), ('jacksonville', 'jaguars'),
    ('kansas city', 'chiefs'), ('las vegas', 'raiders'), ('los angeles', 'chargers'), ('los angeles', 'rams'), ('miami', 'dolphins'),
    ('minnesota', 'vikings'), ('new england', 'patriots'), ('new orleans', 'saints'), ('new york', 'giants'), ('new york', 'jets'),
    ('philadelphia', 'eagles'), ('pittsburgh', 'steelers'), ('san francisco', '49ers'), ('seattle', 'seahawks'),
    ('tampa bay', 'buccaneers'), ('tennessee', 'titans'), ('washington', 'commanders'))
_NFL_FULL, _NFL_NICK = {}, {}
for _city, _nick in NFL_TEAMS:
    _NFL_FULL[f'{_city} {_nick}'] = _NFL_NICK[_nick] = f'{_city} {_nick}'
for _alias, _full in (('la chargers', 'los angeles chargers'), ('la rams', 'los angeles rams'), ('ny giants', 'new york giants'),
                      ('ny jets', 'new york jets'), ('sf 49ers', 'san francisco 49ers'), ('niners', 'san francisco 49ers'),
                      ('bucs', 'tampa bay buccaneers'), ('saint louis', None)):
    if _full:
        _NFL_NICK[_alias] = _full


def nfl_team(name):
    """(canonical NFL club, is_full_name) for a full name or nickname; None otherwise."""
    key = ' '.join(words(name))
    if key in _NFL_FULL:
        return _NFL_FULL[key], True
    return (_NFL_NICK[key], False) if key in _NFL_NICK else None


def same_team(left, right, sport='hockey'):
    """Accept full names and leading short names, never a shared mascot/region."""
    nl, nr = (nhl_team(left), nhl_team(right)) if sport in ('hockey', 'other') else (None, None)
    if nl and nr:
        return nl == nr
    if sport == 'american-football':
        # A bare NFL nickname ("Vikings") matches only its full NFL name, so college mascots stay distinct.
        fl, fr = nfl_team(left), nfl_team(right)
        if fl and fr and (fl[1] or fr[1]) and fl[0] == fr[0]:
            return True
    a, b = words(left), words(right)
    a = ['saint' if t == 'st' else t for t in a]
    b = ['saint' if t == 'st' else t for t in b]
    if sport in ('football', 'other'):
        # "AFC Bournemouth" == "Bournemouth": a leading club abbreviation is ignored, but only when the rest of
        # the names are then identical (so "FC Tokyo" never matches "Tokyo Verdy", nor "FC United" a United).
        sa = a[1:] if len(a) > 1 and a[0] in CLUB_PREFIXES else a
        sb = b[1:] if len(b) > 1 and b[0] in CLUB_PREFIXES else b
        if (sa != a or sb != b) and sa == sb and any(t not in GENERIC for t in sa):
            return True
    if len(a) > len(b):
        a, b = b, a
    if not a or a != b[:len(a)]:
        return False
    # These extend the institution/club identity rather than naming its mascot.
    qualifiers = {'state', 'tech', 'a', 'and', 'united', 'city', 'fc', 'cf'}
    return len(a) == len(b) or b[len(a)] not in qualifiers


def same_game(a, b):
    if a['category'] != b['category'] and 'other' not in (a['category'], b['category']):
        return False
    if abs(a['start_ms'] - b['start_ms']) > MATCH_WINDOW_MS:
        return False
    if len(a['teams']) == 2 and len(b['teams']) == 2:
        (a1, a2), (b1, b2) = a['teams'], b['teams']
        sport = a['category'] if a['category'] != 'other' else b['category']
        return ((same_team(a1, b1, sport) and same_team(a2, b2, sport)) or
                (same_team(a1, b2, sport) and same_team(a2, b1, sport)))
    left, right = set(words(a['title'])), set(words(b['title']))
    return abs(a['start_ms'] - b['start_ms']) <= 5400_000 and bool(left | right) and len(left & right) / len(left | right) >= .5


def naming_rank(event):
    # Fullest team names name the game, so a short-form listing ("Detroit") never renames it.
    return sum(len(team_tokens(t)) for t in event['teams']) if len(event['teams']) == 2 else 0


def event_key(event):
    date = datetime.fromtimestamp(event['start_ms'] / 1000, ET).strftime('%Y-%m-%d')
    names = [words(t)[-1] for t in event['teams'] if words(t)] if len(event['teams']) == 2 else []
    slug = '-'.join(sorted(names)) if len(names) == 2 else '-'.join(words(event['title'])[:5])
    return f'{date}-{slug or event["provider"]}'[:96]


# --------------------------------------------------------------------------- health

class ProviderHealth:
    """Rolling per-provider poll evidence persisted beside the session state."""

    def __init__(self, path):
        self.path = Path(path)
        self.polls = {}
        self.aliases = {}  # 'provider|pid' -> [match id, last seen ms]
        try:
            saved = json.loads(self.path.read_text())
            self.polls = {k: v[-HEALTH_WINDOW:] for k, v in saved.get('polls', {}).items() if isinstance(v, list)}
            self.aliases = {k: v for k, v in saved.get('aliases', {}).items()
                            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], int)}
        except (OSError, ValueError, AttributeError):
            pass

    def record(self, name, row):
        self.polls.setdefault(name, []).append(row)
        del self.polls[name][:-HEALTH_WINDOW]

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix('.tmp')
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(json.dumps({'polls': self.polls, 'aliases': self.aliases}))
            temp.replace(self.path)
        except OSError:
            pass  # evidence is advisory; never block playback on it

    def score(self, name):
        rows = self.polls.get(name, [])
        if len(rows) < 3:
            return .5  # no evidence yet: rank on viewers alone
        ok = [r for r in rows if r.get('ok')]
        coverage = [r['coverage'] for r in ok if isinstance(r.get('coverage'), (int, float))]
        return round(len(ok) / len(rows) * (.4 + .6 * (sum(coverage) / len(coverage) if coverage else 0)), 3)

    def summary(self, providers):
        out = {}
        for p in providers:
            rows = self.polls.get(p.name, [])
            ok = [r for r in rows if r.get('ok')]
            last = rows[-1] if rows else {}
            out[p.name] = {
                'empty_polls': sum(r.get('events') == 0 for r in ok),
                'label': p.label, 'polls': len(rows), 'ok_rate': round(len(ok) / len(rows), 3) if rows else None,
                'score': self.score(p.name), 'last_at': last.get('at'), 'last_ok': last.get('ok'), 'last_error': last.get('error'),
                'mirror': last.get('mirror'), 'latency_ms': last.get('latency_ms'), 'events': last.get('events'),
                'live': last.get('live'), 'coverage': last.get('coverage'),
                'avg_coverage': round(sum(r.get('coverage') or 0 for r in ok) / len(ok), 3) if ok else None,
            }
        return out


# --------------------------------------------------------------------------- catalog

class Catalog:
    def __init__(self, health_path, providers=PROVIDERS, disabled=()):
        self.providers = tuple(p for p in providers if p.name not in set(disabled))
        self.health = ProviderHealth(health_path)
        self.stall_until = {}
        self.reliability = PlaybackReliability(Path(health_path).with_name('playback-reliability.json'))
        self.last = None
        self.last_at = 0
        self.urls = set()
        self._previous_urls = set()
        self._seen_urls = {}  # url -> last time any poll listed it

    async def _expand_details(self, client, provider, events, limit=40):
        """Replace a listing's link with the game's own source options. A failed page keeps the listing link."""
        sem = asyncio.Semaphore(6)

        async def expand(event):
            url = event['streams'][0]['url'] if event['streams'] else None
            if not url:
                return event
            async with sem:
                try:
                    async with client.get(url, headers={'User-Agent': USER_AGENT, 'Accept': 'text/html'}, timeout=aiohttp.ClientTimeout(total=PROVIDER_TIMEOUT_S)) as res:
                        res.raise_for_status()
                        if 'html' not in (res.content_type or ''):
                            return event
                        page = await res.text()
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    return event
            streams = provider.detail(page)
            return dict(event, streams=streams) if streams else event

        return list(await asyncio.gather(*(expand(e) for e in events[:limit]))) + events[limit:]

    async def _fetch_provider(self, client, provider, now_ms):
        if provider.merge:
            parts = await asyncio.gather(*(self._fetch_provider(client, replace(provider, urls=(u,), merge=False), now_ms) for u in provider.urls))
            good = [(poll, evs) for poll, evs in parts if poll['ok']]
            if not good:
                return parts[0][0], []
            return dict(good[0][0], mirror=provider.urls[0], latency_ms=max(p['latency_ms'] for p, _ in good)), [e for _, evs in good for e in evs]
        error = None
        first_empty = None
        for url in provider.urls:
            started = time.monotonic()
            try:
                kind = 'json' if provider.kind == 'json64' else provider.kind
                headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json' if kind == 'json' else 'text/html', **dict(provider.headers)}
                async with client.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=PROVIDER_TIMEOUT_S)) as res:
                    res.raise_for_status()
                    if kind not in (res.content_type or ''):
                        raise ValueError('returned ' + (res.content_type or 'no content type'))
                    if provider.kind == 'json64':
                        payload = json.loads(base64.b64decode((await res.text()).strip()))
                    else:
                        payload = await res.json() if kind == 'json' else await res.text()
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError) as e:
                error = f'{url}: {type(e).__name__} {str(e)[:120]}'.strip()
                continue
            latency = int((time.monotonic() - started) * 1000)
            try:  # a changed schema is a provider failure, not a catalog crash
                events = normalize_redzone(provider.parse(payload, now_ms), now_ms) if isinstance(payload, (dict, list) if kind == 'json' else str) else None
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                events, error = None, f'{url}: schema changed ({type(e).__name__})'
            if events is None:
                error = error or f'{url}: unexpected payload'
                continue
            poll = {'ok': True, 'mirror': url, 'latency_ms': latency}
            events = [e for e in events if (not e['end_ms'] or e['end_ms'] > now_ms - 900_000) and keep_unfinished(e, now_ms)]
            if not events:
                # A reachable idle schedule is still a success if no mirror has games.
                first_empty = first_empty or poll
                continue
            if provider.detail:
                events = await self._expand_details(client, provider, events)
            return poll, events
        if first_empty:
            return first_empty, []
        return {'ok': False, 'error': error}, []

    async def fetch(self, client, now_ms=None):
        if client is None:
            raise CatalogUnavailable('Stream catalog client is not started')
        now_ms = now_ms or int(time.time() * 1000)
        results = await asyncio.gather(*(self._fetch_provider(client, p, now_ms) for p in self.providers))
        events, polls = [], {}
        for provider, (poll, provider_events) in zip(self.providers, results):
            polls[provider.name] = dict(poll, at=int(now_ms / 1000), events=len(provider_events))
            events.extend(provider_events)
        if not any(p['ok'] for p in polls.values()):
            for name, poll in polls.items():
                self.health.record(name, poll)
            self.health.save()
            raise CatalogUnavailable('No stream catalog reachable: ' + '; '.join(f'{k} {v["error"]}' for k, v in polls.items())[:400])
        matches = self._merge(events, now_ms)
        for provider in self.providers:
            poll = polls[provider.name]
            if poll['ok']:
                live = [m for m in matches if m['live'] and (not provider.sports or m['category'] in provider.sports)]
                poll['live'] = sum(1 for m in live if provider.name in m['providers'])
                poll['coverage'] = round(poll['live'] / len(live), 3) if live else None
            self.health.record(provider.name, poll)
        self.health.save()
        for match in matches:
            match['sources'] = self.rank(match['sources'], match['category'])
        self._previous_urls, self.urls = self.urls, {s['url'] for m in matches for s in m['sources']}
        seen_at = time.time()
        self._seen_urls = {u: at for u, at in self._seen_urls.items() if seen_at - at <= KNOWN_URL_TTL_S}
        self._seen_urls.update((u, seen_at) for u in self.urls)
        self.last, self.last_at = {'matches': matches, 'providers': self.health.summary(self.providers), 'fetched_at': now_ms}, time.time()
        return self.last

    def known_url(self, url):
        # Gwaihir plan requests refresh the catalog often; a URL a provider listed earlier today is still a
        # catalog source (eligible for automatic recovery), even if the last two polls rotated it out.
        if url in self.urls or url in self._previous_urls:
            return True
        at = getattr(self, '_seen_urls', {}).get(url)
        return at is not None and time.time() - at <= KNOWN_URL_TTL_S

    def note_failure(self, url):
        """Remember a source that just failed so the next pick (any game) tries it last for a while."""
        if not hasattr(self, '_failed'):
            self._failed = {}
        self._failed[url] = time.time()

    def recently_failed(self):
        failed = getattr(self, '_failed', {})
        cutoff = time.time() - RECENT_FAILURE_S
        for url in [u for u, at in failed.items() if at < cutoff]:
            del failed[url]
        return failed

    def failing_hosts(self):
        """Embed hosts whose recent autoplay almost never produced playback (>=10 steps, <10% advanced)."""
        if time.time() - getattr(self, '_failing_at', 0) < 120:
            return self._failing
        counts, cutoff = {}, time.time() - 7 * 86400
        try:
            for line in (Path(self.health.path).with_name('autoplay-outcomes.jsonl')).read_text().splitlines()[-4000:]:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get('at', 0) >= cutoff and isinstance(row.get('site'), str):
                    total, good = counts.get(row['site'].removeprefix('www.'), (0, 0))
                    counts[row['site'].removeprefix('www.')] = (total + 1, good + (row.get('outcome') == 'advanced'))
        except OSError:
            pass
        self._failing = {h for h, (t, g) in counts.items() if t >= 10 and g / t < .1}
        self._failing_at = time.time()
        return self._failing

    def rank(self, sources, sport=''):
        # Hosts that routinely fail to start sink below everything; hockey defaults to OnHockey (best measured
        # buffering, 1100+ min tracked); then consistent providers (coarse buckets so noise
        # cannot reshuffle), then the preferred height, viewers, English, HD.
        failing, failed = self.failing_hosts(), self.recently_failed()
        now = time.time()
        return sorted(sources, key=lambda s: (s['url'] not in failed, (urlparse(s['url']).hostname or '').removeprefix('www.') not in failing, self.stall_until.get((s['provider'], sport), 0) <= now, sport == 'hockey' and s['provider'] == 'onhockey', round(self.reliability.rating(s['provider'], sport, s['url'])['score'], 1),
                      round(self.health.score(s['provider']), 1), s.get('height') == PREFERRED_HEIGHT, *stream_rank(s)),
                      reverse=True)

    def source_context(self, url):
        for match in (self.last or {}).get('matches', []):
            for source in match['sources']:
                if source['url'] == url:
                    return source['provider'], match['category']
        return None

    def provider_summary(self):
        summary = self.health.summary(self.providers)
        for name, row in summary.items():
            sports = sorted({r['sport'] for r in self.reliability.rows.values() if r['provider'] == name})
            row['playback'] = {sport: self.reliability.evidence(name, sport) for sport in sports}
        return summary

    def _merge(self, events, now_ms):
        order = {p.name: i for i, p in enumerate(self.providers)}
        clusters = []
        for event in sorted(events, key=lambda e: (order.get(e['provider'], 99), e['start_ms'])):
            for cluster in clusters:
                if all(same_game(event, other) for other in cluster):
                    cluster.append(event)
                    break
            else:
                clusters.append([event])
        matches, used = [], set()
        aliases = self.health.aliases
        # A formerly merged alias must not steal another distinct game's natural ID.
        natural_ids = {event_key(max([e for e in c if not e.get('anchored')] or c,
                                    key=naming_rank)) for c in clusters}
        for cluster in clusters:
            primary = cluster[0]
            # Poll-anchored listings have no kickoff. Their start is the poll time, so they must not name or date the game.
            dated = [e for e in cluster if not e.get('anchored')] or cluster
            best = max(dated, key=lambda e: (naming_rank(e), -order.get(e['provider'], 99)))
            known = Counter(aliases[f"{e['provider']}|{e['pid']}"][0] for e in cluster if f"{e['provider']}|{e['pid']}" in aliases)
            mid = next((m for m, _ in known.most_common() if m not in used and (m not in natural_ids or m == event_key(best))), None)
            if not mid:
                base = event_key(best)
                mid, suffix = base, 2
                while mid in used:
                    mid, suffix = f'{base}-{suffix}', suffix + 1
            used.add(mid)
            for e in cluster:
                aliases[f"{e['provider']}|{e['pid']}"] = [mid, now_ms]
            start = min(e['start_ms'] for e in dated)
            # A poll-anchored "live" flag only means live once the scheduled kickoff has arrived.
            anchored_live = not any(not e.get('anchored') for e in cluster) or start <= now_ms + LIVE_KICKOFF_SLACK_MS
            ends = [e['end_ms'] for e in cluster if e['end_ms']]
            declared = [e['live'] for e in cluster if e['live'] is not None and (anchored_live or not e.get('anchored'))]
            # A provider that has not yet flipped its own flag must not hide a game whose kickoff has passed.
            live = any(declared) or (start <= now_ms and (not ends or now_ms < max(ends)))
            teams = best['teams'] if len(best['teams']) == 2 else []
            viewers = [e['viewers'] for e in cluster if e['viewers'] is not None]
            sources, seen = [], set()
            for e in cluster:
                for s in e['streams']:
                    if s['url'] not in seen:
                        seen.add(s['url'])
                        sources.append(dict(s, provider=e['provider']))
            matches.append({
                # Keep ordinary playback ranking intact. Gym needs a dated listing
                # for both the displayed title and the actual kickoff.
                'stable_start': not best.get('anchored') and not best.get('poll_time') and any(
                    e['start_ms'] == start and not e.get('anchored') and not e.get('poll_time') for e in dated),
                'id': mid, 'title': best['title'], 'category': primary['category'], 'date': start, 'live': live,
                'teams': {'home': {'name': teams[0]}, 'away': {'name': teams[1]}} if teams else {},
                'viewers': max(viewers) if viewers else None, 'providers': sorted({e['provider'] for e in cluster}),
                'sources': sources,
            })
        for key in [k for k, (_, seen_ms) in aliases.items() if now_ms - seen_ms > ALIAS_TTL_MS]:
            del aliases[key]
        return matches


async def _probe(rounds, interval):
    """Manual consistency check: python3 catalog_providers.py [rounds] [interval_seconds]."""
    catalog = Catalog(Path(os.environ.get('STREAMKEEPER_HEALTH', 'provider-health.json')))
    ssl_ctx = default_ssl_context()
    connector = aiohttp.TCPConnector(ssl=ssl_ctx) if ssl_ctx else None
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=12)) as client:
        for n in range(rounds):
            try:
                result = await catalog.fetch(client)
                live = [m for m in result['matches'] if m['live']]
                print(f'round {n + 1}: {len(result["matches"])} games, {len(live)} live')
            except CatalogUnavailable as e:
                print(f'round {n + 1}: {e}')
            if n + 1 < rounds:
                await asyncio.sleep(interval)
    for name, row in catalog.health.summary(catalog.providers).items():
        print(f"{row['label']:12} score={row['score']:<5} ok={row['ok_rate']} live={row['live']} coverage={row['coverage']} "
              f"avg_coverage={row['avg_coverage']} latency={row['latency_ms']}ms {row['last_error'] or ''}")


if __name__ == '__main__':
    import sys
    asyncio.run(_probe(int(sys.argv[1]) if len(sys.argv) > 1 else 1, float(sys.argv[2]) if len(sys.argv) > 2 else 60))
