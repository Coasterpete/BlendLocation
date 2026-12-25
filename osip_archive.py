"""State-published OSIP ZIP tiles. Read FGDC ground dates before fetching pixels."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from .imagery import MAX_BYTES, USER_AGENT, check_cancel

TAIL = 65536
MAX_TIFF = 420_000_000
ARCHIVE = "https://gis1.oit.ohio.gov/ZIPARCHIVES"


@dataclass(frozen=True)
class Archive:
    url: str
    size: int
    etag: str
    dates: tuple
    credit: str
    publication: str
    constraints: str

    @property
    def requests(self):
        return (self.size + MAX_BYTES - 1) // MAX_BYTES


def _range(url, stop, start=None, end=None, source=None):
    if not re.fullmatch(r"https://gis1\.oit\.ohio\.gov/ZIPARCHIVES(?:_II|_III|_IV)?/IMAGERY/[-a-zA-Z0-9_/]+\.zip", url):
        raise ValueError("Unexpected Ohio archive URL")
    check_cancel(stop)
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity",
               "Range": f"bytes={start}-{end}" if source else f"bytes=-{TAIL}"}
    if source:
        headers["If-Match"] = source.etag
    started = time.monotonic()
    with urlopen(Request(url, headers=headers), timeout=20) as response:
        etag = response.headers.get("ETag")
        size = int(response.headers.get("Content-Range", "/0").split("/")[-1])
        if not source:
            start, end = size - TAIL, size - 1
        if (response.status != 206 or response.url != url or not etag or size < TAIL
                or (source and (etag != source.etag or size != source.size))
                or response.headers.get("Content-Range") != f"bytes {start}-{end}/{size}"
                or not 0 < end - start + 1 <= MAX_BYTES):
            raise ValueError("OSIP range or archive version changed. Refresh available imagery")
        block = bytearray()
        while len(block) < end - start + 1:
            check_cancel(stop)
            data = response.read(min(65536, end - start + 1 - len(block)))
            if not data or time.monotonic() - started > 60:
                raise ValueError("Incomplete or slow Ohio archive transfer")
            block.extend(data)
    return block, size, etag


def inspect(url, stop=None):
    for attempt in range(3):
        try:
            data, size, etag = _range(url, stop)
            break
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            if isinstance(error, HTTPError):
                if error.code == 404:
                    return None
                if error.code not in {408, 429, 500, 502, 503, 504}:
                    raise
            if attempt == 2:
                raise
            if stop is None:
                time.sleep(2 ** attempt)
            else:
                stop.wait(2 ** attempt)
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = [i for i in archive.infolist() if i.filename.lower().endswith(".tif.xml")]
            if len(entries) != 1 or entries[0].header_offset < 0 or entries[0].file_size > 250_000:
                return None
            xml = archive.read(entries[0])
        if b"<!ENTITY" in xml.upper():
            raise ValueError("Unexpected OSIP XML declaration")
        info = ElementTree.fromstring(xml).find("idinfo")
    except (BadZipFile, ElementTree.ParseError) as exc:
        raise ValueError("Invalid OSIP tile metadata") from exc
    if info is None or "ground" not in info.findtext("timeperd/current", "").lower():
        return None
    dates = tuple(sorted({node.text for node in info.findall("timeperd/timeinfo//caldate")
                          if node.text and re.fullmatch(r"\d{4}(?:\d{2}){0,2}", node.text)}))
    if not dates:
        return None
    access = info.findtext("accconst", "").strip()
    usage = info.findtext("useconst", "").strip()
    if not ((access.lower() == usage.lower() == "none") or "public domain" in access.lower()):
        return None
    return Archive(url, size, etag, dates, info.findtext("datacred", ""),
                   info.findtext("citation/citeinfo/pubdate", ""), access + " " + usage)


def _digest(path, stop):
    digest = hashlib.sha256()
    with path.open("rb") as src:
        while data := src.read(1024 * 1024):
            check_cancel(stop)
            digest.update(data)
    return digest.hexdigest()


def download(source, root, stop, refresh=False, progress=lambda: None):
    """Never extract archive paths or retain partial files. Cache by ETag and length."""
    key = hashlib.sha256(str((source.url, source.size, source.etag)).encode()).hexdigest()
    if source.requests > 64:
        raise ValueError("Archive exceeds imagery request limit")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (key + ".zip")
    checksum = path.with_suffix(".sha256")
    if (not refresh and path.is_file() and path.stat().st_size == source.size and checksum.is_file()
            and checksum.stat().st_size == 64 and checksum.read_text("ascii") == _digest(path, stop)):
        for _ in range(source.requests):
            progress()
        return path
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        part = Path(tmp) / "tile.zip"
        digest = hashlib.sha256()
        with part.open("wb") as out:
            for start in range(0, source.size, MAX_BYTES):
                block, _, _ = _range(source.url, stop, start, min(start + MAX_BYTES, source.size) - 1, source)
                out.write(block)
                digest.update(block)
                del block
                progress()
        check_cancel(stop)
        part.replace(path)
        stamp = Path(tmp) / "checksum"
        stamp.write_text(digest.hexdigest(), encoding="ascii")
        stamp.replace(checksum)
    return path


@contextmanager
def geotiff(path, stop):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        target = Path(tmp) / "ortho.tif"
        with ZipFile(path) as archive:
            tiles = [i for i in archive.infolist() if i.filename.lower().endswith(".tif")]
            if len(tiles) != 1 or not 1 <= tiles[0].file_size <= MAX_TIFF:
                raise ValueError("Expected one bounded Ohio GeoTIFF")
            with archive.open(tiles[0]) as src, target.open("wb") as out:
                while data := src.read(1024 * 1024):
                    check_cancel(stop)
                    out.write(data)
        yield target
