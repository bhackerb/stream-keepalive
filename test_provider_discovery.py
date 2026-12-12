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
        with patch('provider_discovery.time.time', side_effect=[100, 200, 300]):
            first = await scan(client, limit=1)
            second = await scan(client, first, limit=1)
            third = await scan(client, second, limit=1)
        self.assertEqual(second['probed'], 1)
        self.assertEqual([r['probed_at'] for r in second['candidates']], [100, 200])
        self.assertFalse(second['candidates'][0]['new'])
        self.assertEqual(third['seen'], {'https://a.example/': 300})
        self.assertEqual(len(third['candidates']), 1)
        self.assertEqual(third['candidates'][0]['coverage'], 'unavailable')
        self.assertEqual(third['candidates'][0]['evidence'], {})
