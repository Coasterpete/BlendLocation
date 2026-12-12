"""Explicit, cached Photon searches and a Blender-independent search worker.

Provider terms: https://photon.komoot.io/ (reasonable use, no availability SLA).
No requests run on keystrokes or map movements. Coordinates resolve locally.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import hashlib
from http.client import HTTPException
import json
from math import isfinite
import os
from pathlib import Path
import queue
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from .geo import Area
from .map_imagery import USER_AGENT, _expiry, _write_atomic, cache_root


PHOTON_URL = "https://photon.komoot.io/api/"
ATTRIBUTION = "© OpenStreetMap contributors"
MAX_QUERY_LENGTH = 256
MAX_RESULTS = 5
MAX_RESPONSE_BYTES = 256_000
# Shared by all picker sessions, including a closed picker's in-flight request.
_REQUEST_LOCK = threading.Lock()
_next_request = 0.0
_retry_after = 0.0

_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_ANGLE = rf"({_NUMBER})\s*(?:°\s*(?:({_NUMBER})\s*['′]\s*(?:({_NUMBER})\s*[\"″]\s*)?)?)?\s*([NSEW])?"
_PAIR = re.compile(rf"\s*{_ANGLE}(?:\s*[,;]\s*|\s+){_ANGLE}\s*", re.IGNORECASE)


def normalize_query(query):
    query = " ".join(query.split())
    if not query:
        raise ValueError("Enter a place, address, or latitude, longitude")
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError(f"Search must be at most {MAX_QUERY_LENGTH} characters")
    return query


@dataclass(frozen=True)
class Place:
    label: str
    latitude: float
    longitude: float


def parse_coordinates(query):
    """Return a Place for lat/lon decimal degrees or DMS; None for a name.

    Invalid coordinate-looking input raises instead of being sent to a service.
    WGS84 validity is checked here; the complete terrain footprint is checked
    when selecting the result, before modifying any picker state.
    """
    text = query.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    match = _PAIR.fullmatch(text)
    if match is None:
        numeric = re.sub(r"\b(?:nan|inf(?:inity)?)\b", "0", text, flags=re.IGNORECASE)
        if re.search(r"\d", numeric) and re.fullmatch(r"[\d\s+.,;()°'′\"″NSEW-]+", numeric, re.IGNORECASE):
            raise ValueError("Use latitude, longitude (decimal degrees or degrees/minutes/seconds)")
        return None

    values = []
    for offset, directions in ((0, "NS"), (4, "EW")):
        degree, minute, second, direction = match.groups()[offset:offset + 4]
        direction = (direction or "").upper()
        if direction and direction not in directions:
            raise ValueError("Coordinates must be in latitude, longitude order")
        degrees, minutes, seconds = float(degree), float(minute or 0), float(second or 0)
        if not all(isfinite(value) for value in (degrees, minutes, seconds)):
            raise ValueError("Coordinates must be finite")
        if not (0 <= minutes < 60 and 0 <= seconds < 60):
            raise ValueError("Coordinate minutes and seconds must be between 0 and 60")
        if minute is not None and degrees != int(degrees):
            raise ValueError("Use whole degrees when specifying minutes or seconds")
        if direction and ((degree.startswith("-") and direction in "NE")
                          or (degree.startswith("+") and direction in "SW")):
            raise ValueError("Coordinate sign conflicts with its hemisphere")
        negative = direction in ("S", "W") or degree.startswith("-")
        value = abs(degrees) + minutes / 60 + seconds / 3600
        values.append(-value if negative else value)
    latitude, longitude = values
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("Latitude must be within ±90° and longitude within ±180°")
    return Place(f"Coordinates: {latitude:.6f}, {longitude:.6f}", latitude, longitude)


class Geocoder(ABC):
    @abstractmethod
    def search(self, query: str, stop=None) -> list[Place]:
        """Resolve one explicitly submitted query into WGS84 locations."""


class SearchCancelled(RuntimeError):
    pass


def _check_cancelled(stop):
    if stop.is_set():
        raise SearchCancelled("Search cancelled")


def _places(payload):
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection" or not isinstance(payload.get("features"), list):
        raise ValueError("Photon returned invalid search data")
    results = []
    for feature in payload["features"][:MAX_RESULTS]:
        try:
            geometry, properties = feature["geometry"], feature["properties"]
            if geometry["type"] != "Point":
                continue
            longitude, latitude = map(float, geometry["coordinates"])
            if not (isfinite(latitude) and isfinite(longitude) and -90 <= latitude <= 90 and -180 <= longitude <= 180):
                continue
            street = " ".join(str(properties.get(key) or "") for key in ("housenumber", "street")).strip()
            city = next((properties.get(key) for key in ("city", "town", "village", "locality") if properties.get(key)), "")
            parts = []
            for value in (properties.get("name"), street, city, properties.get("postcode"), properties.get("state"), properties.get("country")):
                if isinstance(value, str):
                    value = " ".join(value.split())
                    if value and value not in parts:
                        parts.append(value)
            if not parts:
                continue
            place = Place(", ".join(parts)[:512], latitude, longitude)
            if place not in results:
                results.append(place)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            continue
    if payload["features"] and not results:
        raise ValueError("Photon returned invalid search results")
    return results


class PhotonGeocoder(Geocoder):
    """Bounded fair-use client; an environment override supports private servers.

    Requests are serialized and paced at one per second per Blender process.
    HTTP 429/503 pause subsequent requests, honoring Retry-After. No retries,
    autocomplete, reverse lookup, prefetching, or bulk lookup are performed.
    """

    def __init__(self, root=None, opener=urlopen, endpoint=None):
        self.root = Path(root) if root else cache_root().parent / "geocoding" / "photon"
        self.opener = opener
        self.endpoint = endpoint or os.environ.get("BLENDLOCATION_PHOTON_URL", PHOTON_URL)

    def search(self, query, stop=None):
        global _next_request, _retry_after
        stop = stop if stop is not None else threading.Event()
        query = normalize_query(query)
        coordinate = parse_coordinates(query)
        if coordinate:
            return [coordinate]
        endpoint = urlsplit(self.endpoint)
        if endpoint.scheme not in {"http", "https"} or not endpoint.netloc or endpoint.query or endpoint.fragment:
            raise ValueError("Set BLENDLOCATION_PHOTON_URL to a valid Photon API URL")
        params = urlencode({"q": query, "limit": MAX_RESULTS, "lang": "en"})
        url = f"{self.endpoint}?{params}"
        path = self.root / f"{hashlib.sha256(url.encode('utf8')).hexdigest()}.json"
        _check_cancelled(stop)
        # The lock also coalesces identical requests from overlapping sessions.
        while not _REQUEST_LOCK.acquire(timeout=.1):
            _check_cancelled(stop)
        try:
            _check_cancelled(stop)
            try:
                with path.open("rb") as file:
                    cached = json.loads(file.read(MAX_RESPONSE_BYTES * 2 + 1))
                if cached["expires"] > time.time():
                    return _places(cached["response"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if time.monotonic() < _retry_after:
                raise RuntimeError("Photon is limiting searches; try again later")
            if stop.wait(max(0, _next_request - time.monotonic())):
                raise SearchCancelled("Search cancelled")
            _next_request = time.monotonic() + 1.0
            try:
                request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json, application/json"})
                with self.opener(request, timeout=10) as response:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                    headers = response.headers
                _check_cancelled(stop)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError("Photon search response exceeds the size limit")
                payload = json.loads(raw)
                results = _places(payload)
            except HTTPError as exc:
                if exc.code in {429, 503}:
                    retry = exc.headers.get("Retry-After", "60") if exc.headers else "60"
                    try:
                        delay = max(1, float(retry))
                    except ValueError:
                        try:
                            delay = max(1, parsedate_to_datetime(retry).timestamp() - time.time())
                        except (ValueError, TypeError, OverflowError):
                            delay = 60
                    _retry_after = time.monotonic() + delay
                raise RuntimeError(f"Photon search failed (HTTP {exc.code}); try again later") from exc
            except (URLError, TimeoutError, OSError, HTTPException) as exc:
                raise RuntimeError("Photon search failed; check your network and try again") from exc
            except (ValueError, UnicodeError) as exc:
                raise RuntimeError("Photon returned invalid search data; try again later") from exc
            if not any(value in headers.get("Cache-Control", "").lower() for value in ("no-store", "no-cache")):
                try:
                    _write_atomic(path, json.dumps({"expires": _expiry(headers), "response": payload}, ensure_ascii=False).encode("utf8"))
                except (OSError, ValueError, TypeError, OverflowError):
                    pass  # Cache failures must not discard a successful search.
            return results
        finally:
            _REQUEST_LOCK.release()


class LocationSearch:
    """Queue/worker lifecycle polled by the picker's existing main-thread timer.

    At most one worker runs per session. Repeated submissions replace the pending
    query; an in-flight HTTP call is left to its socket timeout, without a join.
    """

    def __init__(self, provider):
        self.provider = provider
        self.places = []
        self.status = "Place, address, or latitude, longitude"
        self.generation = 0
        self.loading = False
        self.closed = False
        self._results = queue.Queue()
        self._worker = None
        self._stop = threading.Event()
        self._pending = None

    def submit(self, query, online=True):
        if self.closed:
            return
        self.generation += 1
        self._stop.set()
        self._stop = threading.Event()
        self._pending = None
        self.places = []
        self.loading = False
        try:
            query = normalize_query(query)
            coordinate = parse_coordinates(query)
        except ValueError as exc:
            self.status = str(exc)
            return
        if coordinate:
            self.places = [coordinate]
            self.status = "1 coordinate result · select to move selection"
            return
        if not online:
            self.status = "Enable Blender online access to search places and addresses"
            return
        self.status = "Searching…"
        self.loading = True
        self._pending = (self.generation, query, self._stop)
        self._start_pending()

    def _start_pending(self):
        if self._pending and (self._worker is None or not self._worker.is_alive()):
            args, self._pending = self._pending, None
            self._worker = threading.Thread(target=self._fetch, args=args, daemon=True)
            self._worker.start()

    def _fetch(self, generation, query, stop):
        try:
            places = self.provider.search(query, stop)
            if not stop.is_set():
                self._results.put((generation, places, None))
        except (RuntimeError, OSError, ValueError) as exc:
            if not stop.is_set():
                self._results.put((generation, [], str(exc)))

    def poll(self):
        if self.closed:
            return
        while True:
            try:
                generation, places, error = self._results.get_nowait()
            except queue.Empty:
                break
            if generation == self.generation:
                self.places = places
                self.loading = False
                self.status = error or (f"{len(places)} result(s) · select to move selection" if places else "No results; try a more specific place or address")
        self._start_pending()

    def selection(self, index, generation, area):
        if self.closed or generation != self.generation or not (0 <= index < len(self.places)):
            raise ValueError("Search results changed; submit your search again")
        place = self.places[index]
        selected = Area(place.latitude, place.longitude, area.width_m, area.height_m)
        selected.validate()
        self.status = f"Selected: {place.label}"
        return selected

    def close(self):
        self.closed = True
        self.generation += 1
        self._stop.set()
        self._pending = None
        self.places = []
        self.loading = False
