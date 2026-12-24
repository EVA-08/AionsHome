from __future__ import annotations

import asyncio
import unittest

import background_tasks


class BackgroundTasksTests(unittest.IsolatedAsyncioTestCase):
    async def test_spawn_background_task_runs_and_releases_reference(self):
        done = asyncio.Event()

        async def work():
            done.set()
            return 42

        task = background_tasks.spawn_background_task(work(), name="bg-test")
        self.assertEqual(task.get_name(), "bg-test")
        await asyncio.wait_for(done.wait(), timeout=1)
        self.assertEqual(await task, 42)
        await asyncio.sleep(0)
        self.assertNotIn(task, background_tasks._background_tasks)
