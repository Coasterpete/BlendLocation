"""Bounded, cancellable HTTP byte ranges for Rasterio's filesystem opener.

No GDAL-owned networking: every request passes the same budget/cancellation
checks. Cached blocks are keyed by URL + server validator, length checked and
checksummed, and finalized atomically. Servers without ranges require local DEMs.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .imagery import check_cancel

TIMEOUT = 20


def request(url, stop=None, headers=None, method=None, limit=8_000_000):
    for attempt in range(3):
        check_cancel(stop)
        try:
            with urlopen(Request(url, headers={"User-Agent": "BlendLocation/0.5.0", **(headers or {})},
                                 method=method), timeout=TIMEOUT) as response:
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("USGS response exceeds the bounded request size")
                check_cancel(stop)
                return data, dict(response.headers), response.status
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            if isinstance(exc, HTTPError) and exc.code not in {408, 429, 500, 502, 503, 504}:
                raise ValueError(f"USGS HTTP request failed: {exc}") from exc
            if attempt == 2:
                raise ValueError(f"USGS request failed after 3 attempts: {exc}") from exc
            if stop is not None:
                stop.wait(2 ** attempt)
            else:
                import time
                time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as file:
            name = file.name
            file.write(data)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


class RangeBudget:
    def __init__(self, max_bytes=128_000_000, max_requests=1024):
        self.bytes = self.requests = 0
        self.max_bytes, self.max_requests = max_bytes, max_requests

    def consume(self, size, attempts=1):
        self.bytes += size
        self.requests += attempts
        if self.bytes > self.max_bytes or self.requests > self.max_requests:
            raise ValueError("USGS byte-range budget exceeded; reduce the site or import a downloaded local GeoTIFF")


class RangeFS:
    block_size = 65536

    def __init__(self, url, cache_dir, stop=None, budget=None):
        self.url, self.stop = url, stop
        self.budget = budget or RangeBudget()
        self.budget.consume(0, attempts=3)
        _, headers, _ = request(url, stop, method="HEAD", limit=0)
        headers = {k.lower(): v for k, v in headers.items()}
        self.length = int(headers.get("content-length", 0))
        self.etag = headers.get("etag")
        self.modified = headers.get("last-modified")
        if self.length <= 0 or not (self.etag or self.modified):
            raise ValueError("DEM server lacks size/version metadata; download the GeoTIFF and use Local DEM")
        key = hashlib.sha256(json.dumps([url, self.length, self.etag, self.modified]).encode()).hexdigest()
        self.cache = Path(cache_dir) / key

    def isfile(self, path):
        return path == self.url

    def isdir(self, path):
        return False

    def ls(self, path):
        return []

    def mtime(self, path):
        return 0

    def size(self, path):
        return self.length if self.isfile(path) else 0

    def open(self, path, mode="rb"):
        if not self.isfile(path) or mode not in {"r", "rb"}:
            raise FileNotFoundError(path)
        return RangeFile(self)

    def block(self, index, last=None):
        check_cancel(self.stop)
        start = index * self.block_size
        end = min(self.length, start + self.block_size) - 1
        size = end - start + 1
        path = self.cache / str(index)
        if path.is_file():
            # Read a bounded amount even if a corrupt cache file is huge.
            with path.open("rb") as file:
                cached = file.read(size + 33)
            data = cached[32:]
            if len(data) == size and hashlib.sha256(data).digest() == cached[:32]:
                return data
            path.unlink(missing_ok=True)
        # GDAL often asks for a compressed strip spanning many cache blocks.
        # Combine only contiguous misses within this read. Keep individual
        # checksums and cap the additional response buffer at 1 MB.
        final = index
        while (last is not None and final < last and (final - index + 2) * self.block_size <= 1_000_000
               and not (self.cache / str(final + 1)).is_file()):
            final += 1
        end = min(self.length, (final + 1) * self.block_size) - 1
        size = end - start + 1
        # Count retry allowance as well, so failures cannot escape the budget.
        self.budget.consume(size * 3, attempts=3)
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        headers["If-Match" if self.etag else "If-Unmodified-Since"] = self.etag or self.modified
        data, response, status = request(self.url, self.stop, headers, limit=size)
        response = {k.lower(): v for k, v in response.items()}
        if (status != 206 or response.get("content-range") != f"bytes {start}-{end}/{self.length}"
                or len(data) != size or (self.etag and response.get("etag") != self.etag)):
            raise ValueError("DEM server returned invalid byte ranges or changed version; use a local GeoTIFF")
        for offset in range(0, size, self.block_size):
            check_cancel(self.stop)
            block = data[offset:offset + self.block_size]
            path = self.cache / str(index + offset // self.block_size)
            atomic(path, hashlib.sha256(block).digest() + block)
        return data[:self.block_size]


class RangeFile(io.RawIOBase):
    def __init__(self, fs):
        self.fs, self.position = fs, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        position = offset + (0 if whence == 0 else self.position if whence == 1 else self.fs.length)
        if position < 0:
            raise ValueError("Negative raster seek")
        self.position = position
        return position

    def read(self, size=-1):
        size = self.fs.length - self.position if size < 0 else size
        # GDAL should always issue small reads; reject an unbounded full-file read.
        if size > 8_000_000:
            raise ValueError("Unbounded raster read rejected; use a tiled GeoTIFF/COG")
        end, result = min(self.fs.length, self.position + size), bytearray()
        while self.position < end:
            index, offset = divmod(self.position, self.fs.block_size)
            block = self.fs.block(index, (end - 1) // self.fs.block_size)
            count = min(end - self.position, len(block) - offset)
            result.extend(block[offset:offset + count])
            self.position += count
        return bytes(result)

    def readinto(self, target):
        data = self.read(len(target))
        target[:len(data)] = data
        return len(data)
