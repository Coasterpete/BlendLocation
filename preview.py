"""Latest-view preview scheduling, with no Blender or main-thread network work."""
from collections import deque
from dataclasses import replace
import queue
import threading
import time

from .map_imagery import PreviewCancelled, PreviewMetrics, PROVIDERS, file_identity


def view_key(view, provider):
    return (provider, round(view.latitude, 7), round(view.longitude, 7),
            view.zoom, view.width, view.height)


class PreviewLoader:
    """One bounded worker per provider; repeated views replace pending work.

    A socket already reading cannot be interrupted safely by urllib. Separate
    provider lanes let Map proceed while a cancelled Aerial socket times out.
    All Blender image/texture operations remain in the caller's UI timer.
    """
    def __init__(self, providers=None, debounce=.25, clock=time.monotonic):
        self.providers = providers if providers is not None else {key: cls() for key, cls in PROVIDERS.items()}
        self.debounce, self.clock = debounce, clock
        self.generation = 0
        self.key = None
        self.closed = False
        self.metrics = deque(maxlen=40)
        self._workers = {}
        self._stop = threading.Event()
        self._pending = None
        self._rejected = {provider: deque(maxlen=40) for provider in self.providers}
        self._results = queue.Queue(maxsize=24)  # at most 20 visible tiles + completion

    def request(self, view, provider, force=False):
        key = view_key(view, provider)
        if self.closed or (key == self.key and not force):
            return False
        self.generation += 1  # invalidate even during the debounce window
        self._stop.set()
        self._stop = threading.Event()
        self.key = key
        self._pending = (self.generation, replace(view), provider, self._stop)
        self._changed = self.clock()
        self._drain()
        return True

    def _drain(self):
        while True:
            try:
                self._results.get_nowait()
            except queue.Empty:
                return

    def _emit(self, generation, stop, kind, payload):
        if not stop.is_set() and not self.closed:
            try:
                self._results.put_nowait((generation, kind, payload))
            except queue.Full:
                pass  # stale work is bounded and never blocks a worker

    def _fetch(self, generation, view, provider, stop):
        metrics = PreviewMetrics()
        try:
            rejected = self._rejected[provider]
            while rejected:
                if stop.is_set():
                    return
                path, identity = rejected.popleft()
                self.providers[provider].invalidate(path, identity)
            for key, path in self.providers[provider].fetch(view, stop=stop, metrics=metrics):
                self._emit(generation, stop, "image", (key, str(path), file_identity(path)))
            metrics.total_s = time.monotonic() - metrics.started
            self._emit(generation, stop, "done", metrics)
        except PreviewCancelled:
            pass
        except Exception as exc:
            # Worker failures must always leave a terminal UI state, including
            # interrupted HTTP bodies and unexpected provider/cache failures.
            metrics.total_s = time.monotonic() - metrics.started
            self._emit(generation, stop, "error", (str(exc), metrics))

    def poll(self, limit=4):
        if self.closed:
            return []
        if self._pending and self.clock() - self._changed >= self.debounce:
            provider = self._pending[2]
            worker = self._workers.get(provider)
            if worker is None or not worker.is_alive():
                args, self._pending = self._pending, None
                worker = threading.Thread(target=self._fetch, args=args, daemon=True, name=f"BlendLocation-{provider}")
                self._workers[provider] = worker
                worker.start()
        events = []
        for _ in range(limit):
            try:
                generation, kind, payload = self._results.get_nowait()
            except queue.Empty:
                break
            if generation == self.generation:
                events.append((kind, payload))
                if kind in {"done", "error"}:
                    self.metrics.append(payload if kind == "done" else payload[1])
        return events

    def close(self):
        self.closed = True
        self.generation += 1
        self._stop.set()
        self._pending = None
        self._drain()

    def invalidate_image(self, provider, path, identity):
        if not self.closed and hasattr(self.providers[provider], "invalidate"):
            self._rejected[provider].append((path, identity))
