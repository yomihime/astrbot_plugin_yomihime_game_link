import asyncio
import threading
import unittest

from ygl_test_subject.presentation.bitmap_worker import render_bitmap


class BitmapWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_and_cancelled_paints_do_not_block_the_loop_or_allocate_a_third_image(
        self,
    ):
        loop = asyncio.get_running_loop()
        started = [asyncio.Event(), asyncio.Event()]
        release = threading.Event()
        loop_thread = threading.get_ident()

        def paint(index, *, image=True):
            if not image:
                return "text"
            self.assertNotEqual(threading.get_ident(), loop_thread)
            loop.call_soon_threadsafe(started[index].set)
            release.wait(2)
            return "image"

        tasks = [asyncio.create_task(render_bitmap(paint, i)) for i in range(2)]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(flag.wait() for flag in started)), 1
            )
            tasks[0].cancel()
            await asyncio.sleep(0)
            self.assertEqual(await render_bitmap(paint, 2), "text")
        finally:
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(results[1], "image")
