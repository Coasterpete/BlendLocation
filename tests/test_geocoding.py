"""Offline coordinate, provider policy, and picker search regressions."""
import importlib
from http.client import IncompleteRead
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from test_core import PACKAGE, geo

geocoding = importlib.import_module(f"{PACKAGE}.geocoding")


def feature(name="Berlin", latitude=52.52, longitude=13.4, **properties):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [longitude, latitude]},
            "properties": {"name": name, "city": "Berlin", "country": "Germany", **properties}}


def collection(*features):
    return {"type": "FeatureCollection", "features": list(features)}


class Response:
    headers = {"Cache-Control": "max-age=3600"}

    def __init__(self, payload):
        self.data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, limit):
        return self.data[:limit]


class CoordinateTests(unittest.TestCase):
    def test_decimal_hemispheres_and_dms(self):
        cases = [("40.7, -74.0", 40.7, -74), (" ( +40.7 ; -74 ) ", 40.7, -74),
                 ("40.7 -74", 40.7, -74), (".5, -.25", .5, -.25), ("0, 0", 0, 0),
                 ("40.7° N, 74° W", 40.7, -74), ("33.86s 151.2e", -33.86, 151.2),
                 ("40°42'46\"N, 74°0'21\"W", 40 + 42 / 60 + 46 / 3600, -74 - 21 / 3600),
                 ("33°51′36″S 151°12′0″E", -33.86, 151.2), ("-0°30' 0°15'", -.5, .25),
                 ("90, 180", 90, 180), ("-90, -180", -90, -180)]
        for query, latitude, longitude in cases:
            with self.subTest(query=query):
                place = geocoding.parse_coordinates(query)
                self.assertAlmostEqual(place.latitude, latitude)
                self.assertAlmostEqual(place.longitude, longitude)

    def test_rejects_invalid_coordinate_input(self):
        for query in ("91, 0", "0, 181", "NaN, -74", "40, Infinity", "40,", "40, -74, 1",
                      "40 E, 74 N", "40 N, 74 N", "-40 N, 74 E", "+40 S, 74 E",
                      "40°60'N, 74 W", "40°1'60\"N, 74 W", "40.5°30'N, 74 W", "1e2, 3"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                geocoding.parse_coordinates(query)

    def test_names_and_street_addresses_are_not_coordinates(self):
        for query in ("Berlin", "New York", "1600 Pennsylvania Avenue NW, Washington DC",
                      "10 Downing Street, London", "Nan, Thailand"):
            self.assertIsNone(geocoding.parse_coordinates(query))


class PhotonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        for name in ("_next_request", "_retry_after"):
            patcher = patch.object(geocoding, name, 0.0)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.opener = Mock(return_value=Response(collection(feature())))
        self.provider = geocoding.PhotonGeocoder(self.temporary.name, self.opener)

    def test_name_and_address_parameters_identification_and_cache(self):
        query = "100 Main Street, Montréal & Quebec"
        self.opener.return_value = Response(collection(feature("Town Hall", street="Main Street", housenumber="100", postcode="12345")))
        result = self.provider.search(query)
        self.assertEqual((result[0].latitude, result[0].longitude), (52.52, 13.4))
        self.assertIn("100 Main Street", result[0].label)
        self.assertIn("12345", result[0].label)
        request = self.opener.call_args.args[0]
        params = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(params, {"q": [query], "limit": ["5"], "lang": ["en"]})
        self.assertIn("BlendLocation/", request.get_header("User-agent"))
        self.assertEqual(self.opener.call_args.kwargs["timeout"], 10)
        other = geocoding.PhotonGeocoder(self.temporary.name, self.opener)
        self.assertEqual(other.search(query), result)
        self.opener.assert_called_once()

    def test_empty_results_cached_and_corruption_recovers(self):
        self.opener.return_value = Response(collection())
        self.assertEqual(self.provider.search("No such place"), [])
        self.assertEqual(self.provider.search("No such place"), [])
        self.opener.assert_called_once()
        next(Path(self.temporary.name).glob("*.json")).write_bytes(b"corrupt")
        self.assertEqual(self.provider.search("No such place"), [])
        self.assertEqual(self.opener.call_count, 2)

    def test_expired_cache_reacquired_and_private_endpoint_separated(self):
        self.provider.search("Berlin")
        path = next(Path(self.temporary.name).glob("*.json"))
        cached = json.loads(path.read_bytes())
        cached["expires"] = 0
        path.write_text(json.dumps(cached), encoding="utf8")
        self.provider.search("Berlin")
        with patch.dict("os.environ", {"BLENDLOCATION_PHOTON_URL": "https://private.example/api/"}):
            private = geocoding.PhotonGeocoder(self.temporary.name, self.opener)
            private.search("Berlin")
        self.assertEqual(self.opener.call_count, 3)
        self.assertTrue(self.opener.call_args.args[0].full_url.startswith("https://private.example/api/"))

    def test_no_network_for_coordinates_invalid_or_cancelled_queries(self):
        self.assertEqual(self.provider.search("40, -74")[0].latitude, 40)
        for query in ("", " " * 5, "x" * 257, "NaN, 10", "91, 0"):
            with self.assertRaises(ValueError):
                self.provider.search(query)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(geocoding.SearchCancelled):
            self.provider.search("Berlin", stop)
        self.opener.assert_not_called()

    def test_invalid_oversized_and_network_responses_are_not_cached(self):
        payloads = [b"not json", b"\xff", b"x" * (geocoding.MAX_RESPONSE_BYTES + 1),
                    {}, collection(feature(latitude=float("nan"))), collection(feature(longitude=181)),
                    collection(feature(latitude=10 ** 400))]
        for payload in payloads:
            with self.subTest(payload=str(payload)[:70]):
                self.opener.return_value = Response(payload)
                with self.assertRaisesRegex(RuntimeError, "invalid search data"):
                    self.provider.search("Berlin")
        self.assertEqual(list(Path(self.temporary.name).glob("*.json")), [])
        self.opener.side_effect = URLError("offline")
        with self.assertRaisesRegex(RuntimeError, "check your network"):
            self.provider.search("Berlin")

    def test_interrupted_http_response_becomes_recoverable_search_error(self):
        response = Response(collection())
        response.read = Mock(side_effect=IncompleteRead(b"partial"))
        self.opener.return_value = response
        with self.assertRaisesRegex(RuntimeError, "check your network"):
            self.provider.search("Berlin")
        self.assertEqual(list(Path(self.temporary.name).glob("*.json")), [])

    def test_pacing_and_retry_after_without_automatic_retry(self):
        stop = threading.Event()
        with patch.object(geocoding.time, "monotonic", return_value=100), patch.object(stop, "wait", return_value=False) as wait:
            self.provider.search("Berlin", stop)
            self.provider.search("London", stop)
            self.assertEqual(wait.call_args.args[0], 1)
            self.opener.side_effect = HTTPError("test", 429, "rate limit", {"Retry-After": "120"}, None)
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                self.provider.search("Paris", stop)
            with self.assertRaisesRegex(RuntimeError, "limiting searches"):
                self.provider.search("Rome", stop)
            self.assertEqual(self.opener.call_count, 3)
            self.assertEqual(self.provider.search("Berlin", stop)[0].latitude, 52.52)

    def test_no_store_and_unwritable_cache_still_return_results(self):
        self.opener.return_value.headers = {"Cache-Control": "no-store"}
        self.assertEqual(len(self.provider.search("Berlin")), 1)
        self.assertEqual(list(Path(self.temporary.name).glob("*.json")), [])
        self.opener.return_value = Response(collection(feature()))
        with patch.object(geocoding, "_write_atomic", side_effect=PermissionError("read only")):
            self.assertEqual(len(self.provider.search("London")), 1)


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.provider = Mock()
        self.provider.search.return_value = [geocoding.Place("Berlin", 52.52, 13.4), geocoding.Place("Paris", 48.85, 2.35)]
        self.search = geocoding.LocationSearch(self.provider)
        self.addCleanup(self.search.close)
        self.area = geo.Area(40.7, -74, 1234.5, 678.25)

    def complete(self):
        self.search._worker.join(2)
        self.assertFalse(self.search._worker.is_alive())
        self.search.poll()

    def test_loading_and_selecting_second_result_preserve_current_dimensions(self):
        self.search.submit("Paris")
        self.assertTrue(self.search.loading)
        self.assertEqual(self.search.status, "Searching…")
        self.complete()
        self.assertFalse(self.search.loading)
        # Dimensions edited after submitting must be used at selection time.
        edited = geo.Area(self.area.latitude, self.area.longitude, 6500, 750)
        selected = self.search.selection(1, self.search.generation, edited)
        self.assertEqual(selected, geo.Area(48.85, 2.35, 6500, 750))
        self.assertEqual(self.area, geo.Area(40.7, -74, 1234.5, 678.25))

    def test_coordinates_work_offline_without_provider(self):
        self.search.submit("40.7, -74", online=False)
        self.assertFalse(self.search.loading)
        self.assertEqual(self.search.selection(0, self.search.generation, self.area), self.area)
        self.provider.search.assert_not_called()
        self.search.submit("Berlin", online=False)
        self.assertIn("online access", self.search.status)
        self.provider.search.assert_not_called()

    def test_empty_and_error_states_clear_previous_results_and_allow_retry(self):
        for value, message in (([], "No results"), (RuntimeError("Network unavailable"), "Network unavailable")):
            self.search.submit("40, -74")
            self.assertEqual(len(self.search.places), 1)
            self.provider.search.side_effect = value if isinstance(value, Exception) else None
            self.provider.search.return_value = value
            self.search.submit("Unknown")
            self.complete()
            self.assertEqual(self.search.places, [])
            self.assertIn(message, self.search.status)
        self.provider.search.side_effect = None
        self.provider.search.return_value = [geocoding.Place("Berlin", 52.52, 13.4)]
        self.search.submit("Berlin")
        self.complete()
        self.assertEqual(len(self.search.places), 1)

    def test_stale_queued_results_and_stale_result_buttons_ignored(self):
        self.search.submit("Paris")
        old_generation = self.search.generation
        self.search._worker.join(2)
        self.search.submit("40.7, -74")
        self.search.poll()
        self.assertEqual(self.search.places[0].latitude, 40.7)
        with self.assertRaisesRegex(ValueError, "results changed"):
            self.search.selection(0, old_generation, self.area)
        for index in (-1, 1, 99):
            with self.assertRaises(ValueError):
                self.search.selection(index, self.search.generation, self.area)

    def test_unusable_footprints_rejected_without_changing_selection(self):
        for query in ("90, 0", "0, 180", "85.05, 0"):
            self.search.submit(query)
            with self.assertRaises(ValueError):
                self.search.selection(0, self.search.generation, self.area)
            self.assertEqual(self.area, geo.Area(40.7, -74, 1234.5, 678.25))

    def test_worker_does_not_block_and_only_latest_pending_search_runs(self):
        entered, release = threading.Event(), threading.Event()
        thread_ids, queries = [], []

        def slow(query, stop):
            thread_ids.append(threading.get_ident())
            queries.append(query)
            entered.set()
            release.wait(2)
            return [geocoding.Place(query, 52.52, 13.4)]

        self.provider.search.side_effect = slow
        self.addCleanup(release.set)
        self.search.submit("Old")
        self.assertTrue(entered.wait(1))
        self.assertTrue(self.search.loading)
        self.assertNotEqual(thread_ids[0], threading.get_ident())
        self.search.submit("Superseded")
        self.search.submit("Newest")
        self.assertEqual(queries, ["Old"])
        release.set()
        self.complete()  # Starts the single pending worker.
        self.complete()
        self.assertEqual(queries, ["Old", "Newest"])
        self.assertEqual(self.search.places[0].label, "Newest")

    def test_close_and_reopen_cannot_apply_late_results(self):
        entered, release = threading.Event(), threading.Event()

        def slow(query, stop):
            entered.set()
            release.wait(2)
            return [geocoding.Place("Late", 52.52, 13.4)]

        self.provider.search.side_effect = slow
        self.addCleanup(release.set)
        self.search.submit("Old")
        self.assertTrue(entered.wait(1))
        self.search.close()  # Must return while HTTP is still in progress.
        self.assertTrue(self.search._worker.is_alive())
        reopened = geocoding.LocationSearch(self.provider)
        self.addCleanup(reopened.close)
        reopened.submit("40, -74")
        release.set()
        self.search._worker.join(2)
        self.search.poll()
        self.assertEqual(self.search.places, [])
        self.assertEqual(reopened.places[0].latitude, 40)


if __name__ == "__main__":
    unittest.main()
