"""Small, opt-in preview profiler; never sends automated OSM tile requests.

python tools/profile_preview.py --source dist/preview-baseline --output dist/preview-before.json
Add --live-usgs for one catalog/export view, or run in Blender for decode/GPU timings.
"""
import argparse
import importlib
import json
from pathlib import Path
import sys
import tempfile
import time
import types
import struct
import zlib


def fixture_png(width=256, height=256):
    """Deterministic RGB raster at actual preview dimensions, no dependencies."""
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    raw = b"".join(b"\0" + bytes(v for x in range(width) for v in
                                  ((x * 17 + y * 3) % 256, (x ^ y) % 256, (x * y) % 256)) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live-usgs", action="store_true")
    parser.add_argument("--live-search", action="store_true", help="One explicit Photon search for Redhaw, Ohio, then a cache revisit")
    parser.add_argument("--latitude", type=float, default=40.639)
    parser.add_argument("--longitude", type=float, default=-82.191)
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else None)
    package = types.ModuleType("preview_profile")
    package.__path__ = [str(args.source.resolve()), str(Path(__file__).resolve().parents[1])]
    sys.modules[package.__name__] = package
    imagery = importlib.import_module("preview_profile.map_imagery")
    math = importlib.import_module("preview_profile.map_math")
    view = math.MapView(args.latitude, args.longitude, 15, 768, 512)
    data = fixture_png()
    report = {"source": str(args.source), "view": vars(view), "tiles": len(view.tiles())}
    requests = []

    class Response:
        headers = {"Cache-Control": "max-age=604800"}
        def __enter__(self): return self
        def __exit__(self, *unused): pass
        def read(self, limit): return data

    def opener(request, timeout):
        start = time.perf_counter()
        time.sleep(.03)  # controlled latency, not a live-service benchmark
        requests.append(time.perf_counter() - start)
        return Response()

    with tempfile.TemporaryDirectory() as root:
        provider = imagery.OpenStreetMapProvider(root, opener)
        for name in ("cold", "warm"):
            count = len(requests)
            start = time.perf_counter()
            paths = list(provider.fetch(view))
            report[name] = {"seconds": time.perf_counter() - start, "requests": len(requests) - count}
        report["simulated_network_seconds"] = sum(requests)
        try:
            import bpy
            import gpu
        except ImportError:
            pass
        else:
            load, pixels, texture = [], [], []
            for key, path in paths:
                start = time.perf_counter()
                image = bpy.data.images.load(str(path), check_existing=False)
                load.append(time.perf_counter() - start)
                start = time.perf_counter()
                image.pixels[0]  # force lazy PNG decoding separately
                pixels.append(time.perf_counter() - start)
                if not bpy.app.background:
                    start = time.perf_counter()
                    tex = gpu.texture.from_image(image)
                    texture.append(time.perf_counter() - start)
                    del tex
                bpy.data.images.remove(image)
            report["blender"] = {"version": bpy.app.version_string, "image_load_seconds": sum(load),
                                 "decode_seconds": sum(pixels), "texture_seconds": sum(texture) if texture else None,
                                 "fixture_bytes": len(data), "images": len(paths)}
    if args.live_usgs:
        from urllib.request import urlopen
        live_requests = []
        def live_opener(request, timeout):
            start = time.perf_counter()
            record = {"url": request.full_url, "timeout": timeout}
            live_requests.append(record)
            try:
                return urlopen(request, timeout=timeout)
            except Exception as exc:
                record["error"] = str(exc)
                raise
            finally:
                record["open_seconds"] = time.perf_counter() - start
        with tempfile.TemporaryDirectory() as root:
            start = time.perf_counter()
            try:
                result = list(imagery.USGSNAIPProvider(root, live_opener).fetch(view))
                report["live_usgs"] = {"images": len(result)}
            except Exception as exc:
                report["live_usgs"] = {"error": str(exc)}
            report["live_usgs"].update(seconds=time.perf_counter() - start, requests=live_requests)
    if args.live_search:
        from urllib.request import urlopen
        geocoding = importlib.import_module("preview_profile.geocoding")
        calls = []
        def search_opener(request, timeout):
            calls.append(request.full_url)
            return urlopen(request, timeout=timeout)
        with tempfile.TemporaryDirectory() as root:
            geocoder = geocoding.PhotonGeocoder(root, search_opener)
            report["live_search"] = {}
            for name in ("cold", "warm"):
                count, start = len(calls), time.perf_counter()
                try:
                    places = geocoder.search("Redhaw, Ohio")
                    sample = {"results": [vars(place) for place in places]}
                except Exception as exc:
                    sample = {"error": str(exc)}
                sample.update(seconds=time.perf_counter() - start, requests=len(calls) - count)
                report["live_search"][name] = sample
                if "error" in sample:
                    break  # an unavailable service is not retried automatically
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps(report, indent=2), flush=True)
    try:
        import bpy
        bpy.context.preferences.view.use_save_prompt = False
        bpy.ops.wm.quit_blender()
    except ImportError:
        pass


if __name__ == "__main__":
    main()
