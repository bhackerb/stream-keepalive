import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from provider_discovery import SportsLinks, public_origin, PublicResolver, scan, save_report, DIRECTORY, configured_origins


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def page(self,text,status=200):
        r=MagicMock(status=status)
        async def chunks(*_):yield text.encode()
        r.content.iter_chunked=chunks
        cm=MagicMock();cm.__aenter__=AsyncMock(return_value=r);cm.__aexit__=AsyncMock(return_value=False)
        return cm

    def test_only_sports_https_origins_and_no_private_targets(self):
        p=SportsLinks();p.feed('<h3 id="movies">Movies</h3><a href="https://movie.example">Movie</a>'
            '<h3 id="live-sports">Sports</h3><a href="https://sports.example/path?q=x">Sports</a>'
            '<a href="https://sports.example/mirror">Mirror</a><a href="https://127.0.0.1/x">Bad</a>'
            '<h3 id="other">Other</h3><a href="https://other.example">Other</a>')
        self.assertEqual(p.links,{'https://sports.example/':'Sports'})
        for url in ['http://a.example','https://10.1.1.1','https://[::1]/','https://a.local/','https://u:p@a.example/','https://@a.example/','https://a.example:8890/']:
            self.assertIsNone(public_origin(url))
        self.assertIn('https://ppv.st/',configured_origins())
        self.assertIn('https://onhockey.tv/',configured_origins())

    async def test_probe_budget_rotation_and_report_only(self):
        html='<h3 id="live-sports">Sports</h3>'+''.join(f'<a href="https://p{i}.example/x">P{i}</a>'for i in range(4))
        client=MagicMock();client.get.side_effect=lambda url,**kw:self.page(html if url==DIRECTORY else 'hello')
        report=await scan(client,{'seen':{'https://p0.example/':100}},limit=2)
        self.assertEqual(report['probed'],2)
        self.assertEqual([x['url']for x in report['candidates']],['https://p1.example/','https://p2.example/'])
        self.assertTrue(all(not x['playback_verified']for x in report['candidates']))
        self.assertTrue(all(call.kwargs['allow_redirects']is False for call in client.get.call_args_list))
        with tempfile.TemporaryDirectory()as t:
            path=Path(t)/'report.json';save_report(path,report);self.assertEqual(path.stat().st_mode&0o777,0o600)
        client.get.side_effect=lambda *a,**kw:self.page('<h3>Changed layout</h3>')
        with self.assertRaises(ValueError):await scan(client)

    async def test_dns_private_results_are_rejected(self):
        with patch('provider_discovery.DefaultResolver.resolve',new=AsyncMock(return_value=[{'host':'127.0.0.1'}])):
            resolver=PublicResolver()
            try:
                with self.assertRaises(OSError):await resolver.resolve('public.example')
            finally:await resolver.close()

    async def test_rank_local_evidence_without_following_links(self):
        pages = [
            'Football streams',
            '<script>NFL schedule</script><a href="/?q=soccer">Home</a>',
            '<title>Just a moment...</title>NFL schedule',
            '<a href="/nfl">NFL</a>',
            '<h2>Premier League fixtures</h2><a href="/college-football/schedule">Today</a>',
            '<a href="/nfl/event/12?token=secret">Denver vs Seattle</a>',
            'NFL schedule',
        ]
        html = '<h3 id="live-sports">Sports</h3>' + ''.join(
            f'<a href="https://p{i}.example/">Site</a>' for i in range(len(pages)))
        client = MagicMock()
        client.get.side_effect = [self.page(html)] + [
            self.page(body, 403 if i == 6 else 200) for i, body in enumerate(pages)]
        report = await scan(client)
        rows = report['candidates']
        self.assertEqual(client.get.call_count, 8)
        self.assertEqual([r['coverage'] for r in rows],
                         ['event_link', 'schedule', 'sport_only', 'generic', 'no_evidence', 'blocked', 'blocked'])
        self.assertEqual(rows[0]['evidence']['nfl']['cue'], 'event')
        self.assertEqual(set(rows[1]['evidence']), {'soccer', 'college_football'})
        self.assertFalse(rows[-1]['evidence'] or rows[-2]['evidence'])
        self.assertNotIn('secret', str(report))

    async def test_rotation_retains_then_replaces_and_prunes(self):
        directory = '<h3 id="live-sports">Sports</h3><a href="https://a.example/">A</a>'
        both = directory + '<a href="https://b.example/">B</a>'
        client = MagicMock()
        client.get.side_effect = [self.page(both), self.page('NFL schedule'),
                                  self.page(both), self.page('hello'),
                                  self.page(directory), self.page('redirect', 302)]
        with patch('provider_discovery.time.time', side_effect=[100, 200, 604900]):
            first = await scan(client, limit=1)
            second = await scan(client, first, limit=1)
            third = await scan(client, second, limit=1)
        self.assertEqual(second['probed'], 1)
        self.assertEqual([r['probed_at'] for r in second['candidates']], [100, 200])
        self.assertFalse(second['candidates'][0]['new'])
        self.assertEqual(third['seen'], {'https://a.example/': 604900})
        self.assertEqual(len(third['candidates']), 1)
        self.assertEqual(third['candidates'][0]['coverage'], 'unavailable')
        self.assertEqual(third['candidates'][0]['evidence'], {})

    async def run_week(self, pages, now, previous=None, limit=20):
        directory = '<h3 id="live-sports">Sports</h3>' + ''.join(
            f'<a href="{url}">Site</a>' for url in pages)
        client = MagicMock()
        client.get.side_effect = lambda url, **kw: self.page(directory if url == DIRECTORY else pages[url])
        with patch('provider_discovery.time.time', return_value=now):
            report = await scan(client, previous, limit)
        probes = [call.args[0] for call in client.get.call_args_list[1:]]
        self.assertEqual(len(set(probes)), report['probed'])
        self.assertEqual(len(probes), report['probed'])
        return report, set(probes)

    async def test_weekly_refresh_and_immediate_catch_up(self):
        urls = [f'https://p{i}.example/' for i in range(74)]
        pages = dict.fromkeys(urls, 'Football')
        pages[urls[0]] = 'Soccer fixtures'
        pages[urls[1]] = '<a href="/nfl/event/1">Game</a>'
        pages[urls[2]] = 'NCAAF schedule'
        pages[urls[3]] = 'NFL'
        start = 1800000000
        report, first = await self.run_week(pages, start)
        report, extra = await self.run_week(pages, start + 60, report)
        self.assertFalse(first & extra)
        self.assertEqual(report['seen'][urls[0]], start)
        for week in range(1, 6):
            now = start + week * 7 * 86400 - 3600
            report, probes = await self.run_week(pages, now, report)
            self.assertEqual(len(probes), 20)
            self.assertTrue(set(urls[:3]) <= probes)
            if week == 1:
                self.assertNotIn(urls[3], probes)
            fresh = {r['url'] for r in report['candidates']
                     if r['coverage'] in ('schedule', 'event_link') and now - r['probed_at'] < 8 * 86400}
            self.assertEqual(fresh, set(urls[:3]))
        self.assertTrue(all(t > start + 60 for t in report['seen'].values()))

    async def test_oversubscribed_rechecks_leave_room_for_rotation(self):
        urls = [f'https://p{i}.example/' for i in range(74)]
        pages = dict.fromkeys(urls, 'Soccer schedule')
        pages[urls[18]] = 'NFL schedule'
        pages[urls[19]] = 'College football schedule'
        start = 1800000000
        report, first = await self.run_week(pages, start)
        for week in range(1, 9):
            report, probes = await self.run_week(pages, start + week * 604800, report, limit=100)
            self.assertEqual(len(probes), 20)
            self.assertTrue(set(urls[18:20]) <= probes)
            if week == 1:
                self.assertEqual(len(first & probes), 8)
        self.assertTrue(all(t > start for t in report['seen'].values()))

    async def test_catch_up_with_spare_capacity_preserves_positive_timestamp(self):
        pages = {'https://a.example/': 'NFL schedule'}
        report, _ = await self.run_week(pages, 100)
        retained, probes = await self.run_week(pages, 160, report)
        self.assertFalse(probes)
        self.assertEqual(retained['candidates'][0]['probed_at'], 100)
        self.assertEqual(retained['candidates'][0]['coverage'], 'schedule')

    async def test_new_arrivals_cannot_displace_all_stale_observations(self):
        pages = {'https://old.example/': 'Football'}
        report, _ = await self.run_week(pages, 100)
        for week in (1, 2):
            pages.update({f'https://w{week}p{i}.example/': 'Football' for i in range(25)})
            report, probes = await self.run_week(pages, 100 + week * 604800, report)
            self.assertEqual('https://old.example/' in probes, week == 2)
            self.assertEqual(len(probes), 20)
