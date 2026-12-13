import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from regular_browser import RegularBrowserKeeper


class FirefoxDemand(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.keeper = object.__new__(RegularBrowserKeeper)
        self.keeper._firefox_lock = asyncio.Lock()
        self.keeper._firefox_retry_at = 0
        self.keeper._browser_ready = {}
        self.keeper.connections = {}

    async def test_single_launch_waits_for_inventory(self):
        async def inventory(_):
            self.keeper._browser_ready['firefox'] = True

        with patch('asyncio.create_subprocess_exec', new_callable=AsyncMock) as spawn, patch('asyncio.sleep', inventory):
            spawn.return_value.wait.return_value = 1
            await asyncio.gather(self.keeper.ensure_firefox(), self.keeper.ensure_firefox())
            self.assertEqual(spawn.await_count, 2)
            spawn.assert_awaited_with('firefox', start_new_session=True)

    async def test_running_without_inventory_freezes_and_backs_off(self):
        with patch('asyncio.create_subprocess_exec', new_callable=AsyncMock) as spawn, patch('asyncio.sleep', new_callable=AsyncMock):
            spawn.return_value.wait.return_value = 0
            with self.assertRaisesRegex(ValueError, 'inventory'):
                await self.keeper.ensure_firefox()
            with self.assertRaisesRegex(ValueError, 'retry'):
                await self.keeper.ensure_firefox()
            self.assertEqual(spawn.await_count, 1)

    async def test_api_requires_auth_and_waits_for_keeper(self):
        from aiohttp.test_utils import TestClient, TestServer
        from api_server import StreamKeeperAPI
        self.keeper.ensure_firefox = AsyncMock()
        api = StreamKeeperAPI(self.keeper, {'api': {'api_key': 'fixture'}})
        async with TestClient(TestServer(api.app)) as client:
            path = '/browser/ensure-firefox'
            self.assertEqual((await client.post(path)).status, 401)
            self.keeper.ensure_firefox.assert_not_awaited()
            response = await client.post(path, headers={'Authorization': 'Bearer fixture'})
            self.assertTrue((await response.json())['success'])
            self.keeper.ensure_firefox.assert_awaited_once()
