import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

import catalog_providers as cp
from api_server import StreamKeeperAPI
import test_regular_browser as fixtures

NOW = 1793070000_000  # 2026-10-27 03:20 UTC; Nuggets-Warriors tipped off at 02:00 UTC

PPV = {'streams': [
    {'category': 'Basketball', 'streams': [
        {'id': 1, 'name': 'Golden State Warriors vs. Denver Nuggets', 'tag': 'NBA', 'source_tag': 'ESPN', 'category_name': 'Basketball',
         'starts_at': 1793066400, 'ends_at': 1793077200, 'always_live': 0, 'locale': 'en', 'viewers': '6117',
         'iframe': 'https://rotating.example/embed/nba/gs-den',
         'substreams': [{'id': 2, 'source_tag': 'ESPN Deportes', 'locale': 'es', 'iframe': 'https://rotating.example/embed/gs-den-es'}]},
    ]},
    {'category': '24/7 Streams', 'streams': [
        {'id': 3, 'name': 'NFL Network', 'always_live': 1, 'starts_at': 0, 'ends_at': 0, 'iframe': 'https://rotating.example/embed/nfln'},
    ]},
    {'category': 'Wrestling', 'streams': [
        {'id': 4, 'name': 'WWE NXT', 'tag': 'Wrestling', 'category_name': 'Wrestling', 'starts_at': 1793145600, 'ends_at': 1793156400,
         'always_live': 0, 'viewers': '0', 'iframe': 'https://rotating.example/embed/wwe'},
    ]},
]}
STREAMFREE = {'streams': [
    {'id': 'golden-state-warriors-vs-denver-nuggets', 'name': 'Golden State Warriors vs Denver Nuggets', 'category': 'basketball', 'league': 'NBA',
     'match_timestamp': 1793066400, 'viewers': 2764, 'sources': ['https://strmfree.example/embed/gsw-den1080p'],
     'team1': {'name': 'Golden State Warriors'}, 'team2': {'name': 'Denver Nuggets'}},
    {'id': 'redzone', 'name': 'RedZone', 'category': 'football', 'match_timestamp': 1789230600, 'viewers': 6, 'sources': ['https://strmfree.example/embed/rz']},
]}
TIMSTREAMS = {'genres': [{'id': 7, 'name': 'Basketball'}, {'id': 11, 'name': 'Hockey'}], 'events': [
    {'url': 'gsw-den', 'name': 'Golden State Warriors @ Denver Nuggets', 'genre': 7, 'time': '2026-10-26T22:00', 'vip': False, 'viewers': 0,
     'streams': [{'name': 'NBC Sports', 'url': 'https://tim.example/x1', 'vip': False}, {'name': 'VIP', 'url': 'https://tim.example/vip', 'vip': True}]},
    {'url': 'tor-cgy', 'name': 'Toronto Maple Leafs @ Calgary Flames', 'genre': 11, 'time': '2026-10-26T20:30', 'vip': False, 'viewers': 0,
     'streams': [{'name': 'Sportsnet', 'url': 'https://tim.example/x2', 'vip': False}]},
]}
ROCKYLIVE = {'matches': [
    {'id': 9, 'category': 'basketball', 'league': 'nba', 'title': 'Denver Nuggets - Golden State Warriors', 'ts_et': 1793066400, 'status': 'LIVE',
     'streams': [{'hd': 516, 'link': 'https://rockyembed.example/fetch.php?hd=516'}]},
    {'id': 10, 'category': 'hockey', 'league': 'nhl', 'title': 'Calgary Flames - Toronto Maple Leafs', 'ts_et': 1793061000, 'status': 'LIVE',
     'streams': [{'hd': 1, 'link': 'https://rockyembed.example/fetch.php?hd=1'}]},
]}
CDN = {'cdn-live-tv': {'NHL': [
    {'gameID': 'g1', 'event': 'Calgary Flames vs Toronto Maple Leafs', 'homeTeam': 'Calgary Flames', 'awayTeam': 'Toronto Maple Leafs',
     'start': '2026-10-27 00:30', 'end': '2026-10-27 03:30', 'status': 'P3', 'tournament': 'NHL',
     'channels': [{'channel_name': 'Sportsnet One', 'viewers': 12, 'url': 'https://cdn.example/player/?name=SN%201'}]},
    {'gameID': 'g2', 'event': 'Old Game', 'homeTeam': 'A', 'awayTeam': 'B', 'start': '2026-10-26 18:00', 'status': 'FT',
     'channels': [{'channel_name': 'X', 'url': 'https://cdn.example/old'}]},
], 'total_events_nhl': 2}}
ONHOCKEY = """<table id='gametable'>
<tbody class='NAp'><tr><td></td><td><b>NHL</b></td><td></td></tr>
<tr class='game' onclick='javascript:Menu(this)'><td><text class='game_hour' align='left'>00</text>:30</td><td>Toronto - Calgary Flames
<div class='gamelinks' onclick='event.stopPropagation()'>
english:
<a href='np_stream400.php?channel=//embed.example/nhl/tor-cgy/1' target='player_frame' title='SN+'>streamd</a>
<a href='np_stream400.php?channel=//other.example/ch?id=4' target='player_frame' title='ESPN+'>vertex</a>
<br>russian:
<a href='np_stream400.php?channel=//ru.example/x' target='player_frame' title=''>embedv</a>
<a href='np_vk.php?channel=-41593209%26id=456254371' target='player_frame' title=''>vklive</a>
</div></td></tr>
<tbody class='FI'><tr><td></td><td><b>Liiga</b></td><td></td></tr>
<tr class='game' onclick='javascript:Menu(this)'><td><text class='game_hour' align='left'>16</text>:30</td><td>KalPa - Vaasan Sport
<div class='gamelinks' onclick='event.stopPropagation()'>
<a href='np_stream400.php?channel=//fi.example/kalpa' target='player_frame' title='Ruutu'>ruutu</a>
</div></td></tr>
<tr class='game' onclick='javascript:Menu(this)'><td><text class='game_hour' align='left'>17</text>:00</td><td>No Links - Yet
<div class='gamelinks' onclick='event.stopPropagation()'>
</div></td></tr>
</table>"""
PAYLOADS = {'ppv': PPV, 'streamfree': STREAMFREE, 'timstreams': TIMSTREAMS, 'rockylive': ROCKYLIVE, 'cdnlivetv': CDN, 'onhockey': ('text/html', ONHOCKEY), 'matchora': {'events': []},
            'ninetyminutes': {'streams': []}, 'sportsbite': {'days': []}, 'watchsports': ('text/html', ''),
            'ntvst': {'all': []}, 'reedstreams': [], 'bintv': {'Live Events': []}, 'thetvapp': ('text/html', ''),
            'viprow': ('text/html', 'ftbPageData = { sports: {"name":"Ice Hockey"}, schedule: {} }'),
            'streamic': ('application/json', 'W10=')}
IU_MINNESOTA_START = 1793475000
IU_MINNESOTA_NOW = (IU_MINNESOTA_START + 600) * 1000
NINETYMINUTES_IU_MN = {'streams': [{'category': 'american-football', 'streams': [
    {'id': 'espn-401858501', 'name': 'Indiana Hoosiers vs Minnesota Golden Gophers', 'starts_at': IU_MINNESOTA_START,
     'ends_at': IU_MINNESOTA_START + 10800, 'status': 'live', 'viewers': 13, 'category_name': 'american-football',
     'league': 'NCAA - Football', 'teams': {'home': {'name': 'Indiana Hoosiers'}, 'away': {'name': 'Minnesota Golden Gophers'}},
     'sources': [{'name': 'Server 1', 'embed': 'https://damitv.st/embed/?id=espn-401858501'},
                 {'name': 'Plain http', 'embed': 'http://insecure.example/x'}]},
    {'id': 'stale', 'name': 'Old Game', 'starts_at': 1, 'ends_at': 2, 'sources': [{'embed': 'https://old.example/x'}]}]}]}
SPORTSBITE_IU_MN = {'days': [{'events': [
    {'title': 'Minnesota Golden Gophers at Indiana Hoosiers', 'streamed_event_id': 'ppv-minnesota-golden-gophers-at-indiana-hoosiers',
     'sport': 'american-football', 'kickoffMs': IU_MINNESOTA_START * 1000, 'live': True, 'viewers_total': 40,
     'teams': {'home': {'name': 'Minnesota Golden Gophers'}, 'away': {'name': 'Indiana Hoosiers'}},
     'streams': [{'label': 'CBS', 'manifest_url': 'https://sportsbite.org/tlive-embed/embed/x', 'quality': 'HD',
                  'language': 'English', 'status': 'online', 'viewers': 0},
                 {'label': 'Down', 'manifest_url': 'https://sportsbite.org/y', 'status': 'offline'}]}]}]}
WATCHSPORTS_IU_MN = ('text/html', '<a href="/cfb/401858501" class="game-row matchup is-live" aria-label="Minnesota vs Indiana - Live - 14 streams - Popular right now - Memorial Stadium (Bloomington, IN)"><span>x</span></a>'
                     '<a href="/nba/1" class="game-row matchup" aria-label="Old Game - Final - 2 streams"></a>')


def fake_client(routes):
    """routes: url -> payload | Exception | ('text/html', None)."""
    def get(url, **_):
        value = routes.get(url, aiohttp.ClientConnectionError('unreachable'))
        cm = MagicMock()
        if isinstance(value, Exception):
            cm.__aenter__ = AsyncMock(side_effect=value)
        else:
            content_type, payload = value if isinstance(value, tuple) else ('application/json', value)
            res = MagicMock(content_type=content_type, raise_for_status=MagicMock(), json=AsyncMock(return_value=payload), text=AsyncMock(return_value=payload))
            cm.__aenter__ = AsyncMock(return_value=res)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm
    return MagicMock(get=MagicMock(side_effect=get))


def all_routes(**overrides):
    routes = {p.urls[0]: PAYLOADS[p.name] for p in cp.PROVIDERS}
    routes.update(overrides)
    return routes


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_matchora_channels_merge_into_existing_game(self):
        item = {'id': 'new', 'home': 'Denver Nuggets', 'away': 'Golden State Warriors',
                'sport': 'Basketball', 'kickoff': 1793066400, 'live': True, 'watching': 23,
                'channels': [{'name': 'Home broadcast', 'embed_url': 'https://matchora.to/embed/channel/1',
                              'lang': 'English', 'quality': 'FHD', 'watching': 22},
                             {'name': 'Dead', 'embed_url': 'https://matchora.to/embed/channel/2', 'dead': True},
                             {'embed_url': 'http://insecure.example/player'}, None]}
        provider = next(p for p in cp.PROVIDERS if p.name == 'matchora')
        result = await self.fetch(all_routes(**{provider.urls[0]: {'events': [item]}}))
        game = self.game(result, 'nuggets', 'warriors')
        self.assertIn('matchora', game['providers'])
        self.assertIn('ppv', game['providers'])
        sources = [s for s in game['sources'] if s['provider'] == 'matchora']
        self.assertEqual(len(sources), 1)
        self.assertEqual((sources[0]['language'], sources[0]['hd'], sources[0]['viewers']), ('English', True, 22))
        for change in ({'finished': True}, {'status': 'FT'}, {'kickoff': 1}, {'home': None}):
            self.assertFalse(any(cp.parse_matchora({'events': [{**item, **change}]}, NOW)))

    def test_matchora_fallback_and_dead_channels(self):
        item = {'id': 'x', 'home': 'A', 'away': 'B', 'sport': 'Basketball', 'kickoff': NOW // 1000,
                'channel_count': 1, 'embed_url': 'https://matchora.to/embed/match/x'}
        self.assertEqual(cp.parse_matchora({'events': [item]}, NOW)[0]['streams'][0]['url'], item['embed_url'])
        self.assertFalse(any(cp.parse_matchora({'events': [{**item, 'channels': [{'dead': True}]}]}, NOW)))
        self.assertFalse(any(cp.parse_matchora({'events': [{**item, 'embed_url': 'http://bad.example/'}]}, NOW)))

    def test_ninetyminutes_keeps_https_embeds_of_current_games_only(self):
        [event] = cp.parse_ninetyminutes(NINETYMINUTES_IU_MN, IU_MINNESOTA_NOW)
        self.assertEqual(event['category'], 'american-football')
        self.assertEqual(event['teams'], ['Indiana Hoosiers', 'Minnesota Golden Gophers'])
        self.assertTrue(event['live'])
        self.assertEqual(event['viewers'], 13)
        self.assertEqual([s['url'] for s in event['streams']], ['https://damitv.st/embed/?id=espn-401858501'])

    def test_sportsbite_keeps_online_embeds_and_marks_hd(self):
        [event] = cp.parse_sportsbite(SPORTSBITE_IU_MN, IU_MINNESOTA_NOW)
        self.assertEqual(event['category'], 'american-football')
        self.assertEqual(event['teams'], ['Minnesota Golden Gophers', 'Indiana Hoosiers'])
        self.assertTrue(event['live'])
        self.assertEqual([(s['url'], s['hd']) for s in event['streams']], [('https://sportsbite.org/tlive-embed/embed/x', True)])
        self.assertFalse(any(cp.parse_sportsbite({'days': [{'events': [{**SPORTSBITE_IU_MN['days'][0]['events'][0], 'kickoffMs': 1000}]}]}, IU_MINNESOTA_NOW)))

    def test_ntvst_and_reedstreams_read_epoch_millisecond_feeds(self):
        ntv = {'all': [{'id': 'ppv-31100', 'title': 'Minnesota Golden Gophers at Indiana Hoosiers', 'category': 'American Football',
                        'tournament': 'College Football', 'date': IU_MINNESOTA_START * 1000, 'ends': IU_MINNESOTA_START * 1000 + 10800000,
                        'live': True, 'sources': [{'source': 'collegefootball', 'url': 'https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu'},
                                                  {'source': 'alt', 'url': 'http://insecure.example/x'}]}]}
        [event] = cp.parse_ntvst(ntv, IU_MINNESOTA_NOW)
        self.assertEqual((event['category'], event['live'], event['start_ms']), ('american-football', True, IU_MINNESOTA_START * 1000))
        self.assertEqual([s['url'] for s in event['streams']], ['https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu'])
        reed = [{'id': 'minnesota-golden-gophers-at-indiana-hoosiers', 'title': 'Minnesota Golden Gophers at Indiana Hoosiers',
                 'category': 'american-football', 'league_name': 'NCAA College Football', 'date': IU_MINNESOTA_START * 1000,
                 'ends_at': IU_MINNESOTA_START * 1000 + 10800000,
                 'teams': {'home': {'name': 'Indiana Hoosiers'}, 'away': {'name': 'Minnesota Golden Gophers'}},
                 'sources': [{'name': 'Server 1', 'embedUrl': 'https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu'}]}]
        [event] = cp.parse_reedstreams(reed, IU_MINNESOTA_NOW)
        self.assertEqual((event['category'], event['teams'], event['end_ms']), ('american-football', ['Indiana Hoosiers', 'Minnesota Golden Gophers'], (IU_MINNESOTA_START + 10800) * 1000))
        self.assertFalse(cp.parse_reedstreams({'not': 'a list'}, IU_MINNESOTA_NOW))

    async def test_540p_variant_ranks_first_without_overriding_provider_health(self):
        self.assertEqual(cp._height('https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu_540p'), 540)
        self.assertEqual(cp._height('https://streamfree.example/embed/gsw-den1080p', 'StreamFree'), 1080)
        self.assertIsNone(cp._height('https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu', 'CBS'))
        ntv = {'all': [{'id': 'ppv-31100', 'title': 'Minnesota Golden Gophers at Indiana Hoosiers', 'category': 'American Football',
                        'date': IU_MINNESOTA_START * 1000, 'sources': [
                            {'source': 'main', 'url': 'https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu'},
                            {'source': 'alt', 'url': 'https://taifood-blog.asia/embed/cfb/2026-10-31/minn-iu_540p'}]}]}
        routes = all_routes(**{'https://ntv.st/api/get-matches?server=raptor&type=both': ntv})
        result = await self.catalog.fetch(fake_client(routes), now_ms=IU_MINNESOTA_NOW)
        game = next(m for m in result['matches'] if 'ntvst' in m['providers'])
        self.assertTrue(game['sources'][0]['url'].endswith('_540p'))

    def test_bintv_live_group_and_thetvapp_live_rows(self):
        [event] = cp.parse_bintv({'Live Events': [{'id': 'minnesota-golden-gophers-v-indiana-hoosiers-401858501',
                                                   'name': 'Minnesota Golden Gophers @ Indiana Hoosiers', 'category': 'American Football',
                                                   'status': 'live', 'streams': [{'name': 'CBS', 'url': 'https://bintv-sources.pages.dev/?id=x'}]}]},
                                 IU_MINNESOTA_NOW)
        self.assertEqual((event['category'], event['teams'], event['streams'][0]['label']),
                         ('american-football', ['Minnesota Golden Gophers', 'Indiana Hoosiers'], 'CBS'))
        page = ('<a class="game" data-league-id="9825" data-game data-sport="CFB" data-status="live" '
                'data-search="Indiana Hoosiers vs Minnesota Golden Gophers CFB" href="https://thetvapp.plus/tv-live/cfb/minnesota-golden-gophers-indiana-hoosiers/8699335232">'
                '<span>x</span></a>'
                '<a class="game" data-sport="CFB" data-status="soon" data-search="Later CFB" href="https://thetvapp.plus/tv-live/cfb/later/1">')
        [event] = cp.parse_thetvapp(page, IU_MINNESOTA_NOW)
        self.assertEqual((event['title'], event['category'], event['pid']), ('Indiana Hoosiers vs Minnesota Golden Gophers', 'american-football', '8699335232'))
        self.assertEqual(event['streams'][0]['url'], 'https://thetvapp.plus/tv-live/cfb/minnesota-golden-gophers-indiana-hoosiers/8699335232')

    def test_poll_anchored_live_listing_keeps_the_scheduled_kickoff(self):
        # BINTV's live list has no kickoff, so its start is the poll time. It must not move a 20:00 game to now.
        kickoff = NOW + 2 * 3600_000
        scheduled = cp._event('matchora', 'm1', 'Calgary Flames @ Seattle Kraken', 'hockey', kickoff,
                              [cp._stream('https://a.example/watch', 'A')], live=False)
        anchored = cp.parse_bintv({'Live Events': [{'id': 'b1', 'name': 'Calgary Flames @ Seattle Kraken', 'category': 'Hockey',
                                                    'streams': [{'name': 'B', 'url': 'https://bintv-sources.pages.dev/?id=y'}]}]}, NOW)
        with tempfile.TemporaryDirectory() as tmp:
            catalog = cp.Catalog(Path(tmp) / 'health.json')
            [before] = catalog._merge([scheduled, *anchored], NOW)
            [after] = catalog._merge([scheduled, *anchored], kickoff)
        self.assertEqual((before['date'], before['live'], before['title']), (kickoff, False, 'Calgary Flames @ Seattle Kraken'))
        self.assertEqual((after['date'], after['live']), (kickoff, True))
        self.assertEqual(len(before['sources']), 2)

    async def test_watchsports_game_page_expands_to_each_source_option(self):
        game_page = ('<a href="https://app.my1click.top/sc.php?51" class="stream-link" target="_blank">StreamCenterNCAAF Stream HD ( NO Lags )\n(opens in new tab)</a>'
                     '<a class="other" href="https://example.com/x">skip</a>'
                     '<a class="stream-link" href="https://reddittrend.sbs/r/social.php?x">VIPSPORTSCFB Stream</a>')
        result = await self.fetch(all_routes(**{'https://watchsports.su/': WATCHSPORTS_IU_MN,
                                                'https://watchsports.su/cfb/401858501': ('text/html', game_page)}))
        game = next(m for m in result['matches'] if 'watchsports' in m['providers'])
        ws = [s for s in game['sources'] if s['provider'] == 'watchsports']
        self.assertEqual([(s['url'], s['label']) for s in ws],
                         [('https://app.my1click.top/sc.php?51', 'StreamCenterNCAAF Stream HD ( NO Lags )'),
                          ('https://reddittrend.sbs/r/social.php?x', 'VIPSPORTSCFB Stream')])

    def test_watchsports_lists_only_live_rows_as_player_pages(self):
        [event] = cp.parse_watchsports(WATCHSPORTS_IU_MN[1], IU_MINNESOTA_NOW)
        self.assertEqual(event['title'], 'Minnesota vs Indiana')
        self.assertEqual(event['category'], 'american-football')
        self.assertEqual(event['streams'][0]['url'], 'https://watchsports.su/cfb/401858501')
        self.assertEqual(event['streams'][0]['label'], 'WatchSports (14 streams)')

    async def test_iu_minnesota_merges_across_new_providers_with_flipped_home_away(self):
        routes = all_routes(**{'https://www.90minutes.pro/api/streams': NINETYMINUTES_IU_MN,
                               'https://sportsbite.org/api/forestgump/matches': SPORTSBITE_IU_MN,
                               'https://watchsports.su/': WATCHSPORTS_IU_MN})
        result = await self.catalog.fetch(fake_client(routes), now_ms=IU_MINNESOTA_NOW)
        game = next(m for m in result['matches'] if 'watchsports' in m['providers'])
        self.assertEqual(game['providers'], ['ninetyminutes', 'sportsbite', 'watchsports'])
        self.assertEqual(len(game['sources']), 3)
        self.assertTrue(game['live'])

    async def test_current_rockylive_api_merges_event_page(self):
        provider = next(p for p in cp.PROVIDERS if p.name == 'rockylive')
        item = {'id': 9, 'title': 'Denver Nuggets vs Golden State Warriors', 'league': 'NBA',
                'start_timestamp': 1793066400, 'event_url': 'https://rockylive.st/nba/game-9/'}
        result = await self.fetch(all_routes(**{provider.urls[0]: {'success': True, 'events': [item]}}))
        game = self.game(result, 'nuggets', 'warriors')
        self.assertIn(item['event_url'], [s['url'] for s in game['sources']])
        self.assertFalse(any(cp.parse_rockylive({'events': [{**item, 'start_timestamp': 1}]}, NOW)))
        for change in ({'finished': True}, {'status': 'FT'}, {'dead': True}, {'event_url': 'http://bad.example/'}):
            self.assertFalse(any(cp.parse_rockylive({'events': [{**item, **change}]}, NOW)))

    async def test_rockylive_legacy_endpoint_fallback(self):
        provider = next(p for p in cp.PROVIDERS if p.name == 'rockylive')
        for failure in (aiohttp.ClientConnectionError('down'), ('text/html', '<html>Error</html>')):
            routes = all_routes(**{provider.urls[0]: failure, provider.urls[1]: ROCKYLIVE})
            result = await self.fetch(routes)
            self.assertIn('rockylive', self.game(result, 'nuggets', 'warriors')['providers'])
            self.assertEqual(self.catalog.health.polls['rockylive'][-1]['mirror'], provider.urls[1])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.catalog = cp.Catalog(Path(self.tmp.name) / 'health.json')

    async def fetch(self, routes=None):
        return await self.catalog.fetch(fake_client(routes or all_routes()), now_ms=NOW)

    def game(self, result, *words):
        return next(m for m in result['matches'] if all(w in m['id'] for w in words))

    async def test_same_game_merges_across_providers_with_flipped_home_away(self):
        result = await self.fetch()
        nba = self.game(result, 'nuggets', 'warriors')
        self.assertEqual(nba['providers'], ['ppv', 'rockylive', 'streamfree', 'timstreams'])
        self.assertEqual(nba['id'], '2026-10-26-nuggets-warriors')
        self.assertTrue(nba['live'])
        self.assertEqual(nba['category'], 'basketball')
        self.assertEqual(nba['viewers'], 6117)
        self.assertNotIn('https://tim.example/vip', [s['url'] for s in nba['sources']])
        nhl = self.game(result, 'flames', 'leafs')
        self.assertEqual(nhl['providers'], ['cdnlivetv', 'onhockey', 'rockylive', 'timstreams'])
        self.assertEqual(nhl['title'], 'Toronto Maple Leafs @ Calgary Flames')  # fullest names win over "Toronto"

    async def test_channels_stale_and_finished_events_are_not_games(self):
        result = await self.fetch()
        titles = [m['title'] for m in result['matches']]
        for skipped in ('NFL Network', 'RedZone', 'Old Game'):
            self.assertNotIn(skipped, titles)
        wrestling = self.game(result, 'wwe')
        self.assertEqual(wrestling['category'], 'wrestling')
        self.assertFalse(wrestling['live'])

    async def test_sources_rank_by_viewers_then_english_without_history(self):
        nba = self.game(await self.fetch(), 'nuggets')
        self.assertEqual(nba['sources'][0]['url'], 'https://rotating.example/embed/nba/gs-den')
        self.assertEqual(nba['sources'][1]['url'], 'https://strmfree.example/embed/gsw-den1080p')
        spanish = next(s for s in nba['sources'] if s['language'] == 'es')
        self.assertEqual(spanish['provider'], 'ppv')

    async def test_consistent_provider_outranks_viewer_counts_once_evidence_exists(self):
        for _ in range(3):
            await self.fetch(all_routes(**{cp.PROVIDERS[0].urls[0]: aiohttp.ClientConnectionError('down'),
                                          cp.PROVIDERS[0].urls[1]: aiohttp.ClientConnectionError('down')}))
        nba = self.game(await self.fetch(), 'nuggets')
        self.assertNotEqual(nba['sources'][0]['provider'], 'ppv')
        self.assertLess(self.catalog.health.score('ppv'), self.catalog.health.score('rockylive'))

    async def test_one_provider_down_or_walled_only_drops_its_sources(self):
        routes = all_routes(**{cp.PROVIDERS[0].urls[0]: ('text/html', None), cp.PROVIDERS[0].urls[1]: ('text/html', None)})
        result = await self.fetch(routes)
        self.assertNotIn('ppv', self.game(result, 'nuggets')['providers'])
        health = result['providers']['ppv']
        self.assertFalse(health['last_ok'])
        self.assertIn('text/html', health['last_error'])

    async def test_streamfree_iframe_schedule_on_second_mirror(self):
        provider = next(p for p in cp.PROVIDERS if p.name == 'streamfree')
        rows = [
            dict(id='a', name='Augsburg vs Dortmund', category='soccer', match_timestamp=NOW // 1000,
                 iframe='https://example.org/soccer1080p', additional_sources=[]),
            dict(id='b', name='Broncos vs Chiefs', category='football', league='NFL', match_timestamp=NOW // 1000,
                 iframe='https://example.org/nfl', sources=[None, 'http://example.org/bad']),
        ]
        catalog = cp.Catalog(Path(self.tmp.name) / 'mirror.json', providers=(provider,))
        result = await catalog.fetch(fake_client({provider.urls[0]: {'streams': []},
                                                  provider.urls[1]: {'streams': rows}}), now_ms=NOW)
        self.assertEqual(result['providers']['streamfree']['mirror'], provider.urls[1])
        self.assertEqual(result['providers']['streamfree']['empty_polls'], 0)
        self.assertEqual({m['category']: m['sources'][0]['url'] for m in result['matches']},
                         {'football': rows[0]['iframe'], 'american-football': rows[1]['iframe']})

    async def test_idle_primary_remains_success_when_backup_unreachable(self):
        provider = next(p for p in cp.PROVIDERS if p.name == 'streamfree')
        catalog = cp.Catalog(Path(self.tmp.name) / 'idle.json', providers=(provider,))
        result = await catalog.fetch(fake_client({provider.urls[0]: {'streams': []}}), now_ms=NOW)
        health = result['providers']['streamfree']
        self.assertTrue(health['last_ok'])
        self.assertEqual(health['mirror'], provider.urls[0])
        self.assertEqual(health['empty_polls'], 1)
        self.assertIsNone(health['coverage'])

    async def test_mirror_is_used_when_primary_fails(self):
        ppv = cp.PROVIDERS[0]
        result = await self.fetch(all_routes(**{ppv.urls[0]: aiohttp.ClientConnectionError('down'), ppv.urls[1]: PPV}))
        self.assertEqual(result['providers']['ppv']['mirror'], ppv.urls[1])
        self.assertIn('ppv', self.game(result, 'nuggets')['providers'])

    async def test_schema_change_is_a_provider_failure_not_a_crash(self):
        result = await self.fetch(all_routes(**{cp.PROVIDERS[3].urls[0]: {'matches': 'nonsense'}, cp.PROVIDERS[4].urls[0]: ['not', 'a', 'dict']}))
        self.assertTrue(result['providers']['rockylive']['last_ok'])  # tolerated: no usable rows
        self.assertFalse(result['providers']['cdnlivetv']['last_ok'])

    async def test_every_provider_down_raises_catalog_unavailable_and_records_health(self):
        with self.assertRaises(cp.CatalogUnavailable):
            await self.catalog.fetch(fake_client({}), now_ms=NOW)
        self.assertEqual(len(self.catalog.health.polls['ppv']), 1)
        with self.assertRaises(cp.CatalogUnavailable):
            await self.catalog.fetch(None)

    async def test_ids_stay_stable_when_the_naming_provider_drops_out(self):
        first = self.game(await self.fetch(), 'nuggets')['id']
        routes = all_routes(**{p.urls[0]: aiohttp.ClientConnectionError('down') for p in cp.PROVIDERS if p.name in ('ppv', 'streamfree')})
        routes.update({cp.PROVIDERS[0].urls[1]: aiohttp.ClientConnectionError('down'), cp.PROVIDERS[1].urls[1]: aiohttp.ClientConnectionError('down')})
        again = self.game(await self.fetch(routes), 'nuggets')
        self.assertEqual(again['id'], first)

    async def test_onhockey_wrapper_links_languages_and_specialist_coverage(self):
        result = await self.fetch()
        nhl = self.game(result, 'flames', 'leafs')
        onhockey = [s for s in nhl['sources'] if s['provider'] == 'onhockey']
        self.assertEqual([s['url'] for s in onhockey], ['https://www.onhockey.tv/np_stream400.php?channel=//embed.example/nhl/tor-cgy/1',
                                                       'https://www.onhockey.tv/np_stream400.php?channel=//other.example/ch?id=4',
                                                       'https://www.onhockey.tv/np_stream400.php?channel=//ru.example/x'])
        self.assertEqual([s['language'] for s in onhockey], ['English', 'English', 'Russian'])
        self.assertEqual(onhockey[0]['label'], 'SN+ · streamd')
        liiga = self.game(result, 'kalpa')
        self.assertEqual((liiga['category'], liiga['live']), ('hockey', False))
        self.assertNotIn('No Links - Yet', [m['title'] for m in result['matches']])
        self.assertEqual(result['providers']['onhockey']['coverage'], 1.0)  # scored only against live hockey

    def test_onhockey_hours_resolve_to_the_nearest_day(self):
        page = ONHOCKEY.replace('>00</text>:30', '>23</text>:30')
        just_after_midnight = 1793059800_000  # 2026-10-27 00:10 UTC
        game = next(e for e in cp.parse_onhockey(page, just_after_midnight) if e and 'Toronto' in e['title'])
        self.assertEqual(game['start_ms'], just_after_midnight - 40 * 60000)
        kalpa = next(e for e in cp.parse_onhockey(ONHOCKEY, NOW) if e and 'KalPa' in e['title'])
        self.assertEqual(kalpa['start_ms'], 1793118600_000)  # 16:30 UTC later the same day

    async def test_ids_survive_restart_and_short_name_listings(self):
        first = self.game(await self.fetch(), 'flames', 'leafs')['id']
        restarted = cp.Catalog(Path(self.tmp.name) / 'health.json')
        only_short = {next(p for p in cp.PROVIDERS if p.name == 'onhockey').urls[0]: ('text/html', ONHOCKEY)}
        again = await restarted.fetch(fake_client(only_short), now_ms=NOW + 60000)
        self.assertEqual(next(m for m in again['matches'] if 'Toronto' in m['title'])['id'], first)

    async def test_health_persists_and_reports_coverage(self):
        await self.fetch()
        reloaded = cp.Catalog(Path(self.tmp.name) / 'health.json')
        summary = reloaded.health.summary(reloaded.providers)
        self.assertEqual(summary['rockylive']['live'], 2)
        self.assertEqual(summary['onhockey']['live'], 1)
        self.assertEqual(summary['rockylive']['coverage'], 1.0)
        self.assertEqual(summary['streamfree']['coverage'], .5)

    def test_finished_games_leave_the_selector_and_live_ones_stay(self):
        def event(**changes):
            return {'title': 'Minnesota Golden Gophers at Indiana Hoosiers', 'category': 'american-football', 'teams': None,
                    'start_ms': IU_MINNESOTA_START * 1000, 'live': None, 'end_ms': None, **changes}
        now = IU_MINNESOTA_NOW
        self.assertTrue(cp.keep_unfinished(event(), now))
        self.assertFalse(cp.keep_unfinished(event(live=False, start_ms=IU_MINNESOTA_START * 1000 - 5 * 3600_000), now))
        self.assertTrue(cp.keep_unfinished(event(live=True, start_ms=IU_MINNESOTA_START * 1000 - 5 * 3600_000), now))
        self.assertFalse(cp.keep_unfinished(event(end_ms=IU_MINNESOTA_START * 1000 - 1000), now))

    def test_category_labels(self):
        self.assertEqual(cp.category_of('Australian Football', 'AFL'), 'other')
        self.assertEqual(cp.category_of('American Football', 'NFL'), 'american-football')
        self.assertEqual(cp.category_of('Football', 'Serie A'), 'football')
        self.assertEqual(cp.category_of('Ice Hockey'), 'hockey')
        self.assertEqual(cp.category_of('Mixed Martial Arts'), 'fight')
        self.assertEqual(cp.category_of('Profesional Wrestling'), 'wrestling')
        self.assertEqual(cp.category_of('Motorsport'), 'motor-sports')

    def test_kentucky_tennessee_stay_separate_with_poisoned_aliases(self):
        base = dict(category='american-football', start_ms=NOW, end_ms=None,
                    live=False, viewers=None, streams=[])
        def event(pid, teams, offset=0):
            return dict(base, provider='ppv', pid=pid, teams=teams,
                        title=' @ '.join(teams), start_ms=NOW + offset)
        kentucky = event('k', ['Kentucky Wildcats', 'Tennessee Volunteers'])
        short = event('s', ['Tennessee', 'Kentucky'])
        western = event('w', ['Western Kentucky Hilltoppers', 'Middle Tennessee Blue Raiders'], -9900000)
        wrong = cp.event_key(kentucky)
        for row in (kentucky, short, western):
            self.catalog.health.aliases['ppv|' + row['pid']] = [wrong, NOW]
        merged = self.catalog._merge([western, kentucky, short], NOW)
        self.assertEqual(len(merged), 2)
        by_id = {m['id']: m for m in merged}
        self.assertEqual(by_id[wrong]['title'], kentucky['title'])
        self.assertEqual(by_id[cp.event_key(western)]['title'], western['title'])
        self.assertEqual(self.catalog.health.aliases['ppv|w'][0], cp.event_key(western))

    def test_team_identity_preserves_qualifiers_and_mascots(self):
        for a, b in [('Kentucky', 'Western Kentucky Hilltoppers'),
                     ('Tennessee Volunteers', 'Middle Tennessee Blue Raiders'),
                     ('Kansas', 'Kansas State Wildcats'),
                     ('Manchester United', 'Manchester City'),
                     ('Auburn Tigers', 'Missouri Tigers')]:
            self.assertFalse(cp.same_team(a, b), (a, b))
        for a, b in [('Kentucky', 'Kentucky Wildcats'), ('Toronto', 'Toronto Maple Leafs'),
                     ('Calgary Flames', 'Calgary Flames')]:
            self.assertTrue(cp.same_team(a, b), (a, b))

    def test_different_games_do_not_merge(self):
        base = dict(provider='x', pid='1', category='hockey', start_ms=NOW, end_ms=None, live=None, viewers=None, streams=[])
        a = dict(base, title='Calgary Flames - Toronto Maple Leafs', teams=['Calgary Flames', 'Toronto Maple Leafs'])
        b = dict(base, title='Calgary Flames - Edmonton Oilers', teams=['Calgary Flames', 'Edmonton Oilers'])
        later = dict(a, start_ms=NOW + 4 * 3600_000)
        self.assertFalse(cp.same_game(a, b))
        self.assertFalse(cp.same_game(a, later))


class KeeperCatalogTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown

    async def test_catalog_url_opens_as_user_source_and_stays_recoverable(self):
        self.k.catalog.urls = {'https://rotating.example/embed/x'}
        self.k._companion_info = {'firefox': {'capabilities': ['user-source-v1']}}
        self.k.command = AsyncMock(return_value={'url': 'https://rotating.example/embed/x', 'userSource': True})
        await self.k._open('g', 'https://rotating.example/embed/x', 'Game', 'firefox', 's')
        self.assertIs(self.k.command.call_args.kwargs['user_source'], True)
        self.assertEqual(self.k._recovery['g']['catalog'], True)
        self.assertTrue(self.k.active_streams['g'].user_source)
        restored = fixtures.RegularBrowserKeeper(self.config)
        self.assertTrue(restored._recovery['g']['catalog'])

    async def test_catalog_url_requires_user_source_companion(self):
        self.k.catalog.urls = {'https://rotating.example/embed/x'}
        with self.assertRaisesRegex(ValueError, 'catalog sources'):
            await self.k._open('g', 'https://rotating.example/embed/x', 'Game', 'firefox', 's')
        self.k.command.assert_not_awaited()

    async def test_unknown_non_allowlisted_url_is_still_rejected(self):
        with self.assertRaisesRegex(ValueError, 'allowlisted'):
            await self.k._open('g', 'https://unknown.example/embed/x', 'Game', 'firefox', 's')

    async def test_session_returns_502_with_reason_when_every_provider_fails(self):
        self.k._client = fake_client({})
        async with TestClient(TestServer(StreamKeeperAPI(self.k, self.config).app)) as client:
            resp = await client.post('/session', json={'action': 'plan', 'sports': ['hockey']}, headers={'Authorization': 'Bearer test-key'})
            body = await resp.json()
        self.assertEqual(resp.status, 502)
        self.assertIn('No stream catalog reachable', body['message'])
        self.assertIn('existing streams preserved', body['message'])

    async def test_status_reports_provider_consistency(self):
        self.k._client = fake_client(all_routes())
        await self.k.catalog.fetch(self.k._client, now_ms=NOW)
        providers = self.k.extra_status()['catalog']['providers']
        self.assertEqual(set(providers), {p.name for p in cp.PROVIDERS})
        self.assertTrue(providers['ppv']['last_ok'])


if __name__ == '__main__':
    unittest.main()


class NhlCityNameTests(unittest.TestCase):
    def test_city_and_nickname_are_the_same_club(self):
        for a, b in (('NY Rangers', 'Rangers'), ('Vancouver', 'Canucks'), ('St. Louis', 'Blues'), ('Vegas', 'Golden Knights')):
            self.assertTrue(cp.same_team(a, b), (a, b))
        self.assertFalse(cp.same_team('Kitchener Rangers', 'Rangers'))
        self.assertFalse(cp.same_team('Boston University', 'Bruins'))


class VipRowTests(unittest.TestCase):
    PAGE = ('window.ftbPageData = { sports: {"id":6,"name":"Ice Hockey","slug":"ice-hockey"}, schedule: {'
            '"1":{"id":1,"name":"Vancouver Canucks - New York Rangers","start":"1794621600","end":"1794632400",'
            '"links":"[{\\"name\\":\\"NHL\\",\\"url\\":\\"https://todaystreams.cc/play/10\\",\\"quality\\":\\"HD\\"}]"},'
            '"2":{"id":2,"name":"No Links - Yet","start":"1794621600","end":"1794632400"}}, x: 1 }')

    def test_only_games_with_embeds_become_events(self):
        events = cp.parse_viprow(self.PAGE, 1794621700000)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['category'], 'hockey')
        self.assertEqual(events[0]['streams'][0]['url'], 'https://todaystreams.cc/play/10')
        self.assertTrue(events[0]['streams'][0]['hd'])

    def test_missing_schedule_is_a_provider_failure(self):
        with self.assertRaises(ValueError):
            cp.parse_viprow('<html></html>', 0)


class LiveFlagTests(unittest.TestCase):
    def test_stale_not_live_flag_does_not_hide_a_game_past_kickoff(self):
        now = 1794623000000
        start = now - 20 * 60_000
        events = [cp._event('ppv', 'a', 'Houston Cougars at Colorado Buffaloes', 'american-football', start,
                            [cp._stream('https://a.example/1', 'x')], live=False, end_ms=start + 3 * 3600_000),
                  cp._event('matchora', 'b', 'Houston Cougars at Colorado Buffaloes', 'american-football', start,
                            [cp._stream('https://b.example/1', 'y')], end_ms=start + 3 * 3600_000)]
        with tempfile.TemporaryDirectory() as d:
            matches = cp.Catalog(Path(d) / 'h.json')._merge(events, now)
        self.assertEqual(len(matches), 1)
        self.assertTrue(matches[0]['live'])


class HockeyDefaultTests(unittest.TestCase):
    def test_hockey_defaults_to_onhockey_but_other_sports_do_not(self):
        with tempfile.TemporaryDirectory() as d:
            catalog = cp.Catalog(Path(d) / 'h.json')
            sources = [dict(cp._stream('https://a.example/1', 'a', viewers=900), provider='ppv'),
                       dict(cp._stream('https://www.onhockey.tv/np_stream400.php?channel=//x/1', 'b'), provider='onhockey')]
            self.assertEqual(catalog.rank(sources, 'hockey')[0]['provider'], 'onhockey')
            self.assertEqual(catalog.rank(sources, 'basketball')[0]['provider'], 'ppv')


class StreamicTests(unittest.TestCase):
    def test_only_english_http_embeds_are_kept_and_polish_categories_map(self):
        feed = [{'id': 'x', 'title': 'Toronto Maple Leafs - Edmonton Oilers', 'category': 'hokej', 'startTime': 1794700800,
                 '_embeds': [{'language': 'English | Premier Sports 2', 'embeds': {'1': {'embed': 'https://streamic.st/e/vip/EN/premiersports2.php', 'label': 'HD'},
                                                                                 '2': {'embed': 'https://google.com/play', 'label': 'SD'}}},
                             {'language': 'Deutsch | Sky', 'embeds': {'1': {'embed': 'https://de.example/s', 'label': 'HD'}}}]},
                {'id': 'y', 'title': 'No English - Anywhere', 'category': 'hokej', 'startTime': 1794700800,
                 '_embeds': [{'language': 'Deutsch | Sky', 'embeds': {'1': {'embed': 'https://de.example/s', 'label': 'HD'}}}]}]
        events = [e for e in cp.parse_streamic(feed, 0) if e]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['category'], 'hockey')
        self.assertEqual([s['url'] for s in events[0]['streams']], ['https://streamic.st/e/vip/EN/premiersports2.php'])


class FailureMemoryTests(unittest.TestCase):
    def test_a_source_that_just_failed_is_tried_last_for_any_game(self):
        with tempfile.TemporaryDirectory() as d:
            catalog = cp.Catalog(Path(d) / 'h.json')
            sources = [dict(cp._stream('https://a.example/1', 'a', viewers=900), provider='ppv'),
                       dict(cp._stream('https://b.example/1', 'b', viewers=1), provider='matchora')]
            self.assertEqual(catalog.rank(sources, 'basketball')[0]['url'], 'https://a.example/1')
            catalog.note_failure('https://a.example/1')
            self.assertEqual(catalog.rank(sources, 'basketball')[0]['url'], 'https://b.example/1')


SUNDAY_3PM_ET = 1795377600_000  # 2026-11-22 15:00 America/New_York


class RedZoneTests(unittest.TestCase):
    def payloads(self):
        streamfree = {'streams': [{'id': 'sf-rz', 'name': 'RedZone', 'category': 'football', 'league': 'NFL', 'match_timestamp': 1789318200,
                                   'iframe': 'https://strmfree.st/embed/football/redzone1080p', 'sources': []}]}
        ninety = {'streams': [{'category_name': '24/7-streams', 'streams': [
            {'id': '247-nfl-network', 'name': 'NFL Network', 'always_live': 1, 'starts_at': 1795398571, 'status': 'live',
             'sources': [{'name': 'NFL Network', 'embed': 'https://damitv.st/embed/?id=247-nfl-network'},
                         {'name': 'NFL RedZone', 'embed': 'https://damitv.st/player/hls/?v=542&name=NFL%20RedZone'}]}]}]}
        reed = [{'category': 'american-football', 'date': 1795370400000, 'ends_at': 1795395600000, 'id': 'nfl-redzone', 'title': 'NFL RedZone',
                 'league_name': 'NFL', 'sources': [{'embedUrl': 'https://taifood-blog.asia/embed/nfl-redzone-32681', 'name': 'HD | NFL RedZone'},
                                                    {'embedUrl': 'https://taifood-blog.asia/embed/nfl-redzone-32681_540p', 'name': 'SD | NFL RedZone'}]}]
        tva = ('<a class="game" data-game="" data-sport="NFL" data-status="hot" data-search="NFL Redzone"\n'
               '   href="https://thetvapp.plus/live/nfl/nfl-redzone-live-streaming">')
        ppv = {'streams': [{'category': '24/7', 'streams': [{'id': 9, 'name': 'NFL RedZone', 'always_live': 1, 'iframe': 'https://ppv.example/rz'}]}]}
        return [cp.parse_streamfree(streamfree, SUNDAY_3PM_ET), cp.parse_ninetyminutes(ninety, SUNDAY_3PM_ET),
                cp.normalize_redzone(cp.parse_reedstreams(reed, SUNDAY_3PM_ET), SUNDAY_3PM_ET),
                cp.parse_thetvapp(tva, SUNDAY_3PM_ET), cp.parse_ppv(ppv, SUNDAY_3PM_ET)]

    def test_sunday_morning_redzone_is_selectable_but_not_live(self):
        morning = SUNDAY_3PM_ET - 6 * 3600_000
        events = cp.normalize_redzone([e for group in self.payloads() for e in group if e], morning)
        with tempfile.TemporaryDirectory() as d:
            matches = cp.Catalog(Path(d) / 'h.json')._merge(events, morning)
        self.assertEqual([m['id'] for m in matches], ['2026-11-22-nfl-redzone'])
        self.assertFalse(matches[0]['live'])
        self.assertGreater(matches[0]['date'], morning)
        from session_planner import build_plan
        broncos = dict(id='broncos', title='Denver Broncos vs Raiders', category='american-football',
                       date=matches[0]['date'] + 900_000, sources=[])
        plan = build_plan(matches + [broncos], set(), {}, {'sports': ['american-football']},
                          {'laptop': dict(x=0, y=0, width=1920, height=1080)}, morning)
        self.assertEqual([g['title'] for g in plan['pending']], ['NFL RedZone', broncos['title']])

    def test_every_provider_channel_merges_into_one_live_redzone_game(self):
        events = [e for evs in self.payloads() for e in evs if e]
        self.assertEqual({e['provider'] for e in events}, {'streamfree', 'ninetyminutes', 'reedstreams', 'thetvapp', 'ppv'})
        with tempfile.TemporaryDirectory() as d:
            matches = cp.Catalog(Path(d) / 'h.json')._merge(events, SUNDAY_3PM_ET)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]['id'], '2026-11-22-nfl-redzone')
        self.assertTrue(matches[0]['live'])
        self.assertEqual(len(matches[0]['sources']), 6)

    def test_redzone_is_dropped_outside_the_sunday_broadcast(self):
        monday = SUNDAY_3PM_ET + 86400_000
        self.assertEqual(cp.parse_streamfree({'streams': [{'id': 'x', 'name': 'RedZone', 'match_timestamp': 1, 'iframe': 'https://a.example/rz', 'sources': []}]}, monday), [None])
        self.assertEqual(cp.normalize_redzone([cp._event('reedstreams', 1, 'NFL RedZone', 'american-football', monday, [cp._stream('https://a.example/rz', 'x')])], monday), [])


class NflNameTests(unittest.TestCase):
    def test_nickname_listing_merges_with_full_name_listing(self):
        a = cp._event('timstreams', 1, 'Vikings @ 49ers', 'american-football', NOW, [cp._stream('https://a.example/1', 'a')])
        b = cp._event('matchora', 2, 'Minnesota Vikings @ San Francisco 49ers', 'american-football', NOW, [cp._stream('https://b.example/1', 'b')])
        self.assertTrue(cp.same_game(a, b))

    def test_college_mascot_does_not_match_nfl_club(self):
        self.assertFalse(cp.same_team('Louisville Cardinals', 'Arizona Cardinals', 'american-football'))
        self.assertFalse(cp.same_team('Cardinals', 'Louisville Cardinals', 'american-football'))
