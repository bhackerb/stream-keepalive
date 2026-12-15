"""Synthetic additive launch through authenticated HTTP and the regular open path."""
import asyncio
import catalog_providers as cp
import copy
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from aiohttp.test_utils import TestClient, TestServer
from api_server import StreamKeeperAPI
from regular_browser import RegularBrowserKeeper


class LaunchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = {'api': {'api_key': 'fixture'}, 'session': {'state_file': str(Path(temp.name)/'state.json')}}
        with patch('regular_browser.probe_displays', return_value={'displays': {}}):
            k = self.k = RegularBrowserKeeper(config)
        k._browser_ready['firefox'] = True
        k._companion_info['firefox'] = {'capabilities':['ipad-launch-v1']}
        k._check_memory = AsyncMock()
        k._start_autoplay = Mock()
        k.catalog.reliability.opened = Mock()
        k.catalog.rank = lambda sources, category: sources
        k.command = AsyncMock(side_effect=lambda browser, op, **args: args)
        k._add('original', dict(url='https://streamed.pk/watch/original', browser='firefox', label='Other'))
        k.session = {'id':'untouched'}
        k.saved_layout = {'example':True}
        self.row = dict(id='game', title='Test', stable_start=True, live=True, date=30000, category='hockey',
                        sources=[{'url':'https://streamed.pk/watch/fixture'}])
        self.approved = dict(id='game', title='Test', sport='hockey', start_ms=30000)
        self.catalog = dict(matches=[self.row], fetched_at=time.time()*1000)
        k._catalog = AsyncMock(return_value=self.catalog)
        self.client = TestClient(TestServer(StreamKeeperAPI(k, config).app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, body, key='fixture'):
        return await self.client.post('/catalog/launch',json=body,headers={'Authorization':'Bearer '+key,'X-Launch-Receipt':'a'*32})

    async def test_concurrent_exact_launch_preserves_existing(self):
        k = self.k
        original = k.active_streams['original']
        before = copy.deepcopy((k.session,k.saved_layout,k.config,k.manual_layout))
        responses = await asyncio.gather(self.post(self.approved),self.post(self.approved))
        self.assertEqual([r.status for r in responses],[200,200])
        results = [await r.json() for r in responses]
        self.assertEqual(sum(r['opened'] for r in results),1)
        k.command.assert_awaited_once()
        self.assertEqual(k.command.call_args.args,('firefox','open'))
        self.assertEqual(k.command.call_args.kwargs['url'],self.row['sources'][0]['url'])
        self.assertIs(original,k.active_streams['original'])
        self.assertEqual(before,(k.session,k.saved_layout,k.config,k.manual_layout))
        k._catalog.assert_awaited_with(max_age=0,stale_ok=0)

    async def test_rejections(self):
        self.assertEqual((await self.post(self.approved,'bad')).status,401)
        for body in (dict(self.approved,url='https://example.invalid'), dict(self.approved,id='unknown'), {'id':'game'}, {}):
            self.assertEqual((await self.post(body)).status,409)
        for field,value in [('date',30001),('category','football'),('title','test'),('stable_start',None),('date',0),('live',False),('sources',[])]:
            with patch.dict(self.row,{field:value}):
                self.assertEqual((await self.post(self.approved)).status,409)
        with patch.dict(self.catalog,{'fetched_at':0}):
            self.assertEqual((await self.post(self.approved)).status,409)
        self.k.max_streams=1
        self.assertEqual((await self.post(self.approved)).status,409)
        self.k.command.assert_not_awaited()

    async def test_poll_time_is_never_a_kickoff(self):
        now = int(time.time()*1000)
        events = cp.parse_bintv({'Live Events': [{
            'id': 'b1', 'name': 'Calgary Flames @ Seattle Kraken', 'category': 'Hockey',
            'streams': [{'name': 'B', 'url': 'https://bintv-sources.pages.dev/?id=y'}]}]}, now)
        [row] = self.k.catalog._merge(events, now)
        self.assertTrue(row['live'] and row['sources'])
        self.assertFalse(row['stable_start'])
        self.catalog['matches'] = [row]
        body = dict(id=row['id'], title=row['title'], sport=row['category'], start_ms=row['date'])
        self.assertEqual((await self.post(body)).status,409)
        self.k.command.assert_not_awaited()
