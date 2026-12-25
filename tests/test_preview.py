"""Offline scheduler, cancellation, cache and provider regressions."""
from dataclasses import replace
from http.client import IncompleteRead
import importlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from urllib.error import HTTPError

PACKAGE = "blendlocation_preview_tests"
module = types.ModuleType(PACKAGE)
module.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[PACKAGE] = module
imagery = importlib.import_module(f"{PACKAGE}.map_imagery")
preview = importlib.import_module(f"{PACKAGE}.preview")
MapView = importlib.import_module(f"{PACKAGE}.map_math").MapView
PNG = (Path(__file__).parent / "fixtures/map_tile.png").read_bytes()


class Response:
    headers = {"Cache-Control": "max-age=604800", "ETag": '"tile"'}
    def __init__(self, data=PNG): self.data = data
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, size): return self.data


def until(loader, predicate, timeout=1):
    deadline = time.monotonic() + timeout
    events = []
    while time.monotonic() < deadline:
        events.extend(loader.poll())
        if predicate(events): return events
        time.sleep(.001)
    raise AssertionError(f"Preview did not finish: {events}")


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.view = MapView(40, -82, 13, 640, 384)
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.path = Path(self.root.name) / "tile.png"
        self.path.write_bytes(PNG)

    def loader(self, providers, **kwargs):
        result = preview.PreviewLoader(providers, debounce=0, **kwargs)
        self.addCleanup(result.close)
        return result

    def test_rapid_locations_only_latest_pending_runs_and_stale_result_is_discarded(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls, path = [], self.path
        class Provider:
            def fetch(self, view, **kwargs):
                calls.append(view.latitude)
                if len(calls) == 1:
                    entered.set()
                    release.wait(1)
                yield view.latitude, path  # deliberately ignores cancellation
        loader = self.loader({"MAP": Provider()})
        loader.request(self.view, "MAP")
        start = time.perf_counter()
        loader.poll()
        self.assertLess(time.perf_counter() - start, .1)
        self.assertTrue(entered.wait(1))
        for i in range(100):
            loader.request(replace(self.view, latitude=41 + i / 1000), "MAP")
            loader.poll()
        release.set()
        events = until(loader, lambda events: any(kind == "done" for kind, _ in events))
        self.assertEqual(calls, [40, 41.099])
        self.assertEqual([payload[0] for kind, payload in events if kind == "image"], [41.099])
        self.assertEqual(len(loader._workers), 1)

    def test_rapid_provider_switching_map_does_not_wait_for_aerial(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        path = self.path
        class Slow:
            def fetch(self, view, **kwargs):
                entered.set()
                release.wait(1)
                yield "obsolete", path
        class Fast:
            def fetch(self, view, **kwargs): yield "map", path
        loader = self.loader({"AERIAL": Slow(), "MAP": Fast()})
        loader.request(self.view, "AERIAL")
        loader.poll()
        self.assertTrue(entered.wait(1))
        for i in range(50): loader.request(self.view, "AERIAL" if i % 2 == 0 else "MAP")
        events = until(loader, lambda events: any(kind == "done" for kind, _ in events))
        self.assertFalse(release.is_set())
        self.assertEqual([p[0] for k, p in events if k == "image"], ["map"])
        self.assertEqual(len(loader._workers), 2)
        release.set()

    def test_debounce_unchanged_view_and_input_snapshot(self):
        now, calls, path = [0], [], self.path
        class Provider:
            def fetch(self, view, **kwargs):
                calls.append(view.latitude)
                yield "map", path
        loader = preview.PreviewLoader({"MAP": Provider()}, debounce=.25, clock=lambda: now[0])
        self.addCleanup(loader.close)
        for i in range(20):
            loader.request(replace(self.view, latitude=40 + i / 100), "MAP")
            now[0] += .01
            loader.poll()
        self.assertFalse(calls)
        self.assertFalse(loader.request(replace(self.view, latitude=40.19), "MAP"))
        now[0] += .26
        until(loader, lambda events: any(k == "done" for k, _ in events))
        self.assertEqual(calls, [40.19])

    def test_error_retry_and_close_do_not_block(self):
        class Failed:
            def fetch(self, view, **kwargs): raise IncompleteRead(b"partial")
        loader = self.loader({"MAP": Failed()})
        loader.request(self.view, "MAP")
        events = until(loader, lambda events: any(k == "error" for k, _ in events))
        self.assertIn("IncompleteRead", events[0][1][0])
        self.assertTrue(loader.request(self.view, "MAP", force=True))
        loader.close()
        self.assertEqual(loader.poll(), [])
        self.assertFalse(loader.request(self.view, "MAP"))

    def test_close_while_provider_is_blocked_drops_late_images(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        path = self.path
        class Provider:
            def fetch(self, view, **kwargs):
                entered.set()
                release.wait(1)
                yield "late", path
        loader = self.loader({"MAP": Provider()})
        loader.request(self.view, "MAP")
        loader.poll()
        self.assertTrue(entered.wait(1))
        start = time.perf_counter()
        loader.close()
        self.assertLess(time.perf_counter() - start, .1)
        release.set()
        self.assertEqual(loader.poll(), [])


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.view = MapView(40.639, -82.191, 15, 640, 384)

    def test_osm_cache_reuse_and_only_new_visible_tiles_downloaded(self):
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            self.assertLessEqual(timeout, imagery.REQUEST_TIMEOUT)
            return Response()
        provider = imagery.OpenStreetMapProvider(self.root.name, opener)
        metrics = imagery.PreviewMetrics()
        list(provider.fetch(self.view, metrics=metrics))
        self.assertEqual(len(calls), len(self.view.tiles()))
        list(provider.fetch(self.view))
        self.assertEqual(len(calls), len(self.view.tiles()))
        moved = replace(self.view)
        moved.pan(256, 0)
        fresh = set(moved.tiles()) - set(self.view.tiles())
        list(provider.fetch(moved))
        self.assertEqual(len(calls), len(self.view.tiles()) + len(fresh))
        self.assertEqual(metrics.cache_misses, len(self.view.tiles()))
        self.assertEqual(metrics.requests, len(self.view.tiles()))

    def test_cached_tiles_yield_before_any_slow_missing_tile(self):
        provider = imagery.OpenStreetMapProvider(self.root.name, lambda *a, **k: Response())
        key = self.view.tiles()[-1]
        provider._tile(*key)
        provider.opener = lambda *a, **k: self.fail("Network before cached tiles")
        self.assertEqual(next(provider.fetch(self.view))[0], key)

    def test_cancel_before_network_and_between_usgs_coverage_and_export(self):
        stop, calls = threading.Event(), []
        def opener(request, timeout):
            calls.append(request.full_url)
            stop.set()
            return Response(b'{"count":1}')
        provider = imagery.USGSNAIPProvider(self.root.name, opener)
        with self.assertRaises(imagery.PreviewCancelled): list(provider.fetch(self.view, stop=stop))
        self.assertEqual(len(calls), 1)
        with self.assertRaises(imagery.PreviewCancelled): list(provider.fetch(self.view, stop=stop))
        self.assertEqual(len(calls), 1)
        self.assertFalse(list(Path(self.root.name).rglob("*.png")))

    def test_osm_cancel_after_one_tile_does_not_download_another(self):
        stop, calls = threading.Event(), []
        def opener(*args, **kwargs): calls.append(1); return Response()
        provider = imagery.OpenStreetMapProvider(self.root.name, opener)
        iterator = provider.fetch(self.view, stop=stop)
        next(iterator)
        stop.set()
        with self.assertRaises(imagery.PreviewCancelled): next(iterator)
        self.assertEqual(len(calls), 1)

    def test_timeout_failure_deadline_and_no_retry(self):
        calls = []
        def opener(*args, **kwargs):
            calls.append(1)
            raise TimeoutError("timed out")
        for cls in (imagery.OpenStreetMapProvider, imagery.USGSNAIPProvider):
            with self.subTest(provider=cls.__name__):
                calls.clear()
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    list(cls(self.root.name, opener).fetch(self.view))
                self.assertEqual(len(calls), 1)
                metrics = imagery.PreviewMetrics(started=time.monotonic() - 30)
                with self.assertRaisesRegex(TimeoutError, "Preview timed out"):
                    list(cls(self.root.name, opener).fetch(self.view, metrics=metrics))
                self.assertEqual(len(calls), 1)

    def test_conditional_revalidation_preserves_tile_file_and_texture_identity(self):
        provider = imagery.OpenStreetMapProvider(self.root.name, lambda *a, **k: Response())
        key = self.view.tiles()[0]
        path = provider._tile(*key)
        stat = path.stat()
        meta = path.with_suffix(".json")
        meta.write_text(json.dumps({"expires": 0, "etag": '"tile"'}))
        def revalidate(request, timeout):
            self.assertEqual(request.get_header("If-none-match"), '"tile"')
            raise HTTPError(request.full_url, 304, "Not Modified", {"Cache-Control": "max-age=604800"}, None)
        provider.opener = revalidate
        self.assertEqual(provider._tile(*key), path)
        self.assertEqual(path.stat().st_mtime_ns, stat.st_mtime_ns)
        self.assertGreater(json.loads(meta.read_text())["expires"], time.time())

    def test_retry_reacquires_corrupt_map_and_aerial_without_invalidating_newer_files(self):
        view = replace(self.view, width=128, height=128)
        for kind, cls in (("MAP", imagery.OpenStreetMapProvider), ("AERIAL", imagery.USGSNAIPProvider)):
            with self.subTest(provider=kind):
                calls = []
                def opener(request, timeout):
                    calls.append(request.full_url)
                    self.assertIsNone(request.get_header("If-none-match"))
                    return Response(b'{"count":1}' if "/query?" in request.full_url else PNG)
                provider = cls(Path(self.root.name) / kind, opener)
                entries = list(provider.fetch(view))
                path = entries[0][1]
                loader = preview.PreviewLoader({kind: provider}, debounce=0)
                self.addCleanup(loader.close)
                for retry in range(2):
                    path.write_bytes(b"broken PNG")
                    loader.request(view, kind, force=True)
                    events = until(loader, lambda events: any(event == "done" for event, _ in events))
                    old_version = next(payload[2] for event, payload in events
                                       if event == "image" and Path(payload[1]) == path)
                    loader.invalidate_image(kind, str(path), old_version)
                    calls.clear()
                    loader.request(view, kind, force=True)
                    until(loader, lambda events: any(event == "done" for event, _ in events))
                    self.assertEqual(path.read_bytes(), PNG)
                    self.assertEqual(len(calls), 1 if kind == "MAP" else 2)
                    if kind == "MAP":
                        self.assertTrue(path.with_suffix(".json").is_file())
                    self.assertFalse(provider.invalidate(path, old_version))
                    self.assertEqual(path.read_bytes(), PNG)

    def test_interrupted_and_invalid_responses_never_cache(self):
        for error in (IncompleteRead(b"partial"), OSError("offline")):
            def failed(*a, **k): raise error
            with self.assertRaises(RuntimeError):
                list(imagery.USGSNAIPProvider(self.root.name, failed).fetch(self.view))
        with self.assertRaisesRegex(RuntimeError, "invalid image"):
            list(imagery.USGSNAIPProvider(self.root.name, lambda r, **k: Response(
                b'{"count":1}' if "/query?" in r.full_url else b"bad image")).fetch(self.view))
        self.assertFalse(list(Path(self.root.name).rglob("*.png")))

    def test_cancellation_during_chunked_read_closes_response_without_caching(self):
        stop = threading.Event()
        class Chunked(Response):
            closed = False
            def read1(self, size):
                stop.set()
                return PNG[:12]
            def __exit__(self, *args): self.closed = True
        response = Chunked()
        provider = imagery.OpenStreetMapProvider(self.root.name, lambda *a, **k: response)
        with self.assertRaises(imagery.PreviewCancelled): list(provider.fetch(self.view, stop=stop))
        self.assertTrue(response.closed)
        self.assertFalse(list(Path(self.root.name).rglob("*.png")))


if __name__ == "__main__": unittest.main()
