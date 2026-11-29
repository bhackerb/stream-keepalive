"""Regressions from the 2026-11-29 buffering/failover audit."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

import catalog_providers as cp
from unittest.mock import AsyncMock
import test_regular_browser as fixtures
import test_stream_recovery as recovery


class ShortStallTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown
    plan = fixtures.RegularTests.plan

    def stall_cycle(self, now):
        with patch('regular_browser.time.time', return_value=now):
            self.k._count_buffering('0', 'PLAYING')
            self.k._count_buffering('0', 'STALL')
            self.k._count_buffering('0', 'PLAYING')

    def test_three_short_stalls_in_ten_minutes_switch_provider(self):
        self.stall_cycle(1000); self.stall_cycle(1100)
        self.assertFalse(self.k._recovery['0'].get('buffer_switch'))
        self.stall_cycle(1200)
        self.assertTrue(self.k._recovery['0']['buffer_switch'])

    def test_spread_out_short_stalls_do_not_switch(self):
        for at in (1000, 1700, 2400, 3100):
            self.stall_cycle(at)
        self.assertEqual(self.k._buffer_watch['0']['episodes'], 4)
        self.assertFalse(self.k._recovery['0'].get('buffer_switch'))

    def test_stall_before_any_playback_is_startup_not_buffering(self):
        self.k._count_buffering('0', 'STALL')
        self.assertEqual(self.k._buffer_watch['0']['episodes'], 0)

    def test_short_stall_that_becomes_long_counts_as_long(self):
        with patch('regular_browser.time.time', return_value=1000):
            for state in ('PLAYING', 'STALL', 'LOADING', 'PLAYING', 'STALL', 'LOADING'):
                self.k._count_buffering('0', state)
        self.assertEqual(self.k._buffer_watch['0']['long'], 2)
        self.assertTrue(self.k._recovery['0']['buffer_switch'])

    async def test_playing_report_with_stalled_progress_is_a_stall(self):
        await recovery.RecoveryTests.setup_stream(self)
        def health(now, t, stall):
            return self.k._event('firefox', {'event': 'health', 'stream_id': '0', 'frame_id': 0, 'health': {
                'state': 'PLAYING', 'current_time': t, 'width': 1280, 'height': 720, 'decoded_frames': int(t * 30), 'stall_seconds': stall}})
        with patch('regular_browser.time.time', return_value=1000): await health(1000, 10, 0)
        with patch('regular_browser.time.time', return_value=1003): await health(1003, 13, 0)
        with patch('regular_browser.time.time', return_value=1009): await health(1009, 13, 6)
        self.assertEqual(self.k._buffer_watch['0']['episodes'], 1)


class CatalogClassificationTests(unittest.TestCase):
    def test_afc_prefix_merges_with_bare_club_name(self):
        self.assertTrue(cp.same_team('Bournemouth', 'AFC Bournemouth', 'football'))
        self.assertTrue(cp.same_team('SC Freiburg', 'Freiburg', 'football'))
        self.assertFalse(cp.same_team('Manchester City', 'Manchester United', 'football'))

    def test_known_url_survives_catalog_rotation_for_the_day(self):
        cls = next(getattr(cp, n) for n in dir(cp) if isinstance(getattr(cp, n), type) and hasattr(getattr(cp, n), 'known_url'))
        catalog = cls.__new__(cls)
        catalog.urls, catalog._previous_urls = set(), set()
        catalog._seen_urls = {'https://todaystreams.cc/play/115': time.time() - 3600}
        self.assertTrue(catalog.known_url('https://todaystreams.cc/play/115'))
        catalog._seen_urls = {'https://todaystreams.cc/play/115': time.time() - 13 * 3600}
        self.assertFalse(catalog.known_url('https://todaystreams.cc/play/115'))


class SinglePlanFetchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown

    async def test_concurrent_catalog_requests_share_one_sweep(self):
        calls = []
        async def fetch(client):
            calls.append(1); await asyncio.sleep(0.05)
            self.k.catalog.last, self.k.catalog.last_at = {'matches': []}, time.time()
            return self.k.catalog.last
        self.k.catalog.fetch = fetch
        await asyncio.gather(*(self.k._catalog() for _ in range(4)))
        self.assertEqual(len(calls), 1)
        await self.k._catalog(max_age=45)
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()


class SameFeedTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown

    async def test_buffer_switch_prefers_a_different_upstream_feed(self):
        current = 'https://taifood-blog.asia/embed/pl/2026-11-29/bha-new_540p'
        same = 'https://ondemand.st/embed/?id=pl%2F2026-11-29%2Fbha-new_540p'
        other = 'https://todaystreams.cc/play/115'
        row = {'id': 'g', 'category': 'football', 'sources': [
            {'url': current, 'provider': 'ppv'}, {'url': same, 'provider': 'ninetyminutes'}, {'url': other, 'provider': 'viprow'}]}
        self.k.catalog.last = None
        self.k.catalog.rank = lambda sources, sport: sources
        self.k._source_alive = AsyncMock(return_value=True)
        self.assertEqual(await self.k._recovery_sources(row, current, [], 'ppv'), other)
        self.assertEqual(await self.k._recovery_sources(row, current, [other], 'ppv'), same)


class StaleWhileRevalidateTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown

    async def test_stale_catalog_returns_now_and_refreshes_behind(self):
        fresh = {'matches': [{'id': 'new'}]}
        async def fetch(client):
            await asyncio.sleep(0.05)
            self.k.catalog.last, self.k.catalog.last_at = fresh, time.time()
            return fresh
        self.k.catalog.fetch = fetch
        stale = {'matches': []}
        self.k.catalog.last, self.k.catalog.last_at = stale, time.time() - 120
        self.assertIs(await self.k._catalog(max_age=45, stale_ok=300), stale)
        await asyncio.sleep(0.1)
        self.assertIs(self.k.catalog.last, fresh)
        self.k.catalog.last_at = time.time() - 400
        self.assertIs(await self.k._catalog(max_age=45, stale_ok=300), fresh)


class ReviewFollowupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown
    plan = fixtures.RegularTests.plan

    def test_prefix_strip_needs_identical_remainder(self):
        self.assertFalse(cp.same_team('FC Tokyo', 'Tokyo Verdy', 'football'))
        self.assertFalse(cp.same_team('FC United', 'United States', 'football'))
        self.assertTrue(cp.same_team('AFC Bournemouth', 'Bournemouth', 'football'))

    async def test_rewinding_player_with_advancing_frames_is_not_a_stall(self):
        await recovery.RecoveryTests.setup_stream(self)
        async def health(now, t, frames, stall):
            with patch('regular_browser.time.time', return_value=now):
                await self.k._event('firefox', {'event': 'health', 'stream_id': '0', 'frame_id': 0, 'health': {
                    'state': 'PLAYING', 'current_time': t, 'width': 1280, 'height': 720, 'decoded_frames': frames, 'stall_seconds': stall}})
        await health(1000, 9, 270, 0); await health(1003, 12, 360, 0)
        self.k._count_buffering('0', 'PLAYING')
        await health(1006, 1, 450, 3); await health(1009, 2, 540, 6)
        self.assertEqual(self.k._buffer_watch['0']['episodes'], 0)

    async def test_stale_catalog_is_only_for_browse_plans(self):
        self.k.catalog.last, self.k.catalog.last_at = {'matches': []}, time.time() - 120
        calls = []
        async def fetch(client):
            calls.append(1); self.k.catalog.last_at = time.time(); return self.k.catalog.last
        self.k.catalog.fetch = fetch
        await self.k._catalog(max_age=45, stale_ok=0)
        self.assertEqual(len(calls), 1)


class LaunchFastFailTests(unittest.IsolatedAsyncioTestCase):
    """A new source that never plays is replaced within seconds, not after the steady-state waits."""
    asyncSetUp = fixtures.RegularTests.asyncSetUp
    asyncTearDown = fixtures.RegularTests.asyncTearDown
    plan = fixtures.RegularTests.plan

    async def ready(self, opened=1000):
        await recovery.RecoveryTests.setup_stream(self)
        self.k.active_streams['0'].launch['opened_at'] = opened
        self.k._last_refresh_pass = 10**12  # keep the 10-minute refresh pass out of these ticks
        self.k._recovery_sources = AsyncMock(return_value='https://streamed.pk/watch/0/golf/2')
        async def commands(browser, op, **args):
            if op == 'inventory': return {'0': {}} if '0' in self.k.active_streams else {}
            if op == 'close': await self.k._event('firefox', {'event': 'closed', 'stream_id': '0'})
            return True
        self.k.command = AsyncMock(side_effect=commands)

    async def tick(self, now, health):
        self.k._frames[('0', 0)] = (now, health)
        with patch('regular_browser.time.time', return_value=now):
            await self.k._recover_no_video(self.p)

    def ops(self):
        return [c.args[1] for c in self.k.command.await_args_list]

    async def test_autoplay_giving_up_switches_source_without_reload(self):
        await self.ready()
        self.k.active_streams['0'].health_monitor.stats['autoplay'] = {'step': None, 'state': 'needs_click'}
        await self.tick(1050, {'state': 'LOADING', 'width': 0})
        self.assertEqual(self.ops(), ['inventory', 'close', 'inventory', 'open'])
        record = self.k._recovery['0']
        self.assertEqual((record['attempts'], record['launch_switches']), (0, 1))
        self.assertEqual(self.k.active_streams['0'].url, 'https://streamed.pk/watch/0/golf/2')

    async def test_error_page_switches_after_three_seconds(self):
        await self.ready()
        await self.tick(1002, {'state': 'NO_VIDEO', 'page_error': True})
        self.assertEqual(self.ops(), [])
        await self.tick(1003, {'state': 'NO_VIDEO', 'page_error': True})
        self.assertIn('open', self.ops())

    async def test_loading_source_gets_the_autoplay_window(self):
        await self.ready()
        await self.tick(1040, {'state': 'LOADING', 'width': 0})
        self.assertEqual(self.ops(), [])
        await self.tick(1075, {'state': 'LOADING', 'width': 0})
        self.assertIn('open', self.ops())

    async def test_source_that_played_is_left_to_normal_recovery(self):
        await self.ready()
        self.k._progress[('0', 0)] = 1010
        self.k.active_streams['0'].health_monitor.stats['autoplay'] = {'step': None, 'state': 'needs_click'}
        await self.tick(1080, {'state': 'LOADING', 'width': 0})
        self.assertNotIn('open', self.ops())

    async def test_recent_reload_goes_to_alternate_instead_of_stalling(self):
        await self.ready()
        self.k._reload_times['0'] = 1000
        self.k._recovery['0'] = {'attempts': 0, 'tried': [], 'since': 900, 'last_action': 0}
        with patch('regular_browser.LAUNCH_NO_VIDEO_S', 10**9):
            await self.tick(1065, {'state': 'NO_VIDEO'})
        self.assertIn('open', self.ops())

    async def test_exhausted_list_waits_then_cycles(self):
        await self.ready()
        self.k._recovery_sources.return_value = None
        self.k._recovery['0'] = {'attempts': 0, 'tried': ['a', 'b'], 'since': 900}
        self.k.active_streams['0'].health_monitor.stats['autoplay'] = {'step': None, 'state': 'needs_click'}
        await self.tick(1050, {'state': 'LOADING', 'width': 0})
        record = self.k._recovery['0']
        self.assertEqual(record['tried'], [self.k.active_streams['0'].url])
        self.assertEqual(record['next_launch_at'], 1053)
        await self.tick(1054, {'state': 'LOADING', 'width': 0})
        self.assertEqual(record['next_launch_at'], 1054 + 45)

    async def test_stale_ladder_does_not_act_on_replacement(self):
        await self.ready()
        stream = self.k.active_streams['0']
        self.k._start_autoplay('0')
        token = stream.launch['ladder']
        stream.launch['ladder'] = object()
        self.k._autoplay_step = AsyncMock()
        with patch('regular_browser.AUTOPLAY_GRACE', 0):
            await self.k._run_autoplay_ladder('0', token)
        self.k._autoplay_step.assert_not_awaited()
