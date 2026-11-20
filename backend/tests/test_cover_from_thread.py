"""推薦のスレッド（並行に動かすスレッドを含む）から表紙を確かめる（routers/recommendations._cover_from_thread）。"""
import asyncio
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import routers.recommendations as rr


class CoverFromThreadTest(unittest.TestCase):
    def test_runs_on_app_loop_from_any_thread(self):
        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        try:
            with mock.patch.object(rr, "_main_loop", loop), \
                    mock.patch("routers.search.fetch_cover", mock.AsyncMock(side_effect=lambda i: f"u/{i}" if i != "x" else None)):
                with ThreadPoolExecutor(max_workers=3) as ex:   # 推薦の中の並行のスレッドと同じ
                    got = list(ex.map(rr._cover_from_thread, ["a", "x", "b"]))
            self.assertEqual(got, ["u/a", None, "u/b"])
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(5)
            loop.close()

    def test_without_loop_is_unchecked(self):
        with mock.patch.object(rr, "_main_loop", None):
            self.assertEqual(rr._cover_from_thread("a"), "unchecked")
