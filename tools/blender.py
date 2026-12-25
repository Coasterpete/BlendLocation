"""Locate a supported Blender, build the extension ZIP, and run isolated smoke tests."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def find_blender(override=None, minimum=(5, 2, 2)):
    candidates = []
    if override or os.environ.get("BLENDER_EXECUTABLE"):
        candidates.append(Path(override or os.environ["BLENDER_EXECUTABLE"]))
    else:
        candidates.extend(sorted((ROOT / "dist" / "runtime").glob("blender-*/blender.exe")))
        located = shutil.which("blender")
        if located:
            candidates.append(Path(located))
        if sys.platform == "win32":
            for base in (Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Blender Foundation",
                         Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Steam" / "steamapps" / "common" / "Blender"):
                candidates.extend(sorted(base.glob("Blender */blender.exe"), reverse=True))
                candidates.append(base / "blender.exe")
        elif sys.platform == "darwin":
            candidates.append(Path("/Applications/Blender.app/Contents/MacOS/Blender"))
    for candidate in candidates:
        if candidate.is_file():
            result = subprocess.run([str(candidate), "--version"], capture_output=True, text=True)
            version = re.search(r"^Blender (\d+)\.(\d+)\.(\d+)\b", result.stdout)
            if result.returncode == 0 and version and tuple(map(int, version.groups())) >= minimum:
                return candidate.resolve()
    raise SystemExit(f"Blender {'.'.join(map(str, minimum))}+ not found. Set BLENDER_EXECUTABLE or pass --blender PATH.")


def run(args, env=None):
    print("+", " ".join(map(str, args)), flush=True)
    subprocess.run(list(map(str, args)), cwd=ROOT, env=env, check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("build", "test"))
    parser.add_argument("--blender", help="Path to a supported Blender executable")
    parser.add_argument("--live-provider", choices=("USGS", "OHIO"), help="Opt-in 5 km live provider and Blender acceptance test")
    parser.add_argument("--geodeps", type=Path, help="Optional Rasterio/pyproj module directory matching Blender's Python ABI")
    parser.add_argument("--package", type=Path, help="Test an existing ZIP without rebuilding it")
    parser.add_argument("--live-usgs-dem", action="store_true", help="Opt-in genuine 50 m USGS 1 m DEM acquisition and headless import")
    parser.add_argument("--live-output", type=Path, help="Keep live test reports and scenes in a separate directory")
    parser.add_argument("--live-size", type=int, default=5000, help="Site width and height in meters for --live-provider")
    args = parser.parse_args()
    if args.package and args.action != "test":
        parser.error("--package is only supported with test")
    if args.live_usgs_dem and not args.geodeps:
        parser.error("--live-usgs-dem requires --geodeps for the selected Blender")
    manifest = tomllib.loads((ROOT / "blender_manifest.toml").read_text(encoding="utf8"))
    blender = find_blender(args.blender, tuple(map(int, manifest["blender_version_min"].split("."))))
    output = args.package.resolve() if args.package else ROOT / "dist" / f"blendlocation-{manifest['version']}.zip"
    output.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="blendlocation-test-", dir=ROOT / "dist") as tmp:
        env = os.environ.copy()
        # Blender ignores user path overrides if their directories do not exist.
        for variable, folder in (("BLENDER_USER_RESOURCES", "resources"),
                                 ("BLENDER_USER_CONFIG", "config"),
                                 ("BLENDER_USER_SCRIPTS", "scripts"),
                                 ("BLENDER_USER_EXTENSIONS", "extensions")):
            path = Path(tmp) / folder
            path.mkdir()
            env[variable] = str(path)
        if not args.package:
            run([blender, "--command", "extension", "validate"], env)
            run([blender, "--command", "extension", "build", "--source-dir", ROOT,
                 "--output-filepath", output], env)
            print(f"Built {output}")
        run([blender, "--command", "extension", "validate", output], env)
        if args.action == "test":
            env["BLENDLOCATION_TEST_DIR"] = tmp
            env.pop("BLENDLOCATION_TEST_GEODEPS", None)
            if args.geodeps:
                env["BLENDLOCATION_TEST_GEODEPS"] = str(args.geodeps.resolve())
            repository = Path(tmp) / "repo"
            run([blender, "--command", "extension", "repo-add", "blendlocation_test",
                 "--name", "BlendLocation Test", "--directory", repository], env)
            run([blender, "--command", "extension", "install-file", "-r", "blendlocation_test", "-e", output], env)
            run([blender, "--background", "--python-exit-code", "1", "--python", ROOT / "tests" / "blender_picker_search.py"], env)
            run([blender, "--background", "--python-exit-code", "1", "--python", ROOT / "tests" / "blender_preview.py"], env)
            run([blender, "--background", "--python-exit-code", "1", "--python", ROOT / "tests" / "blender_smoke.py"], env)
            run([blender, "--background", Path(tmp) / "site.blend", "--python-exit-code", "1", "--python",
                 ROOT / "tests" / "blender_smoke.py", "--", "--reopen"], env)
            run([blender, "--background", "--python-exit-code", "1", "--python", ROOT / "tests" / "blender_terrain_m3.py"], env)
            run([blender, "--background", "--online-mode", "--python-exit-code", "1", "--python",
                 ROOT / "tests" / "blender_imagery_m1.py"], env)
            m2_args = [blender, "--background", "--online-mode", "--python-exit-code", "1", "--python", ROOT / "tests" / "blender_terrain_m2.py"]
            if args.live_usgs_dem:
                env["BLENDLOCATION_USGS_PROBE_DIR"] = str(args.live_output.resolve() / "usgs-live" if args.live_output else ROOT / "dist" / "usgs-live")
                env["BLENDLOCATION_USGS_CACHE_DIR"] = str(ROOT / "dist" / "usgs-live" / "cache")
                m2_args.extend(["--", "--live-usgs"])
            run(m2_args, env)
            if args.live_provider:
                env["BLENDLOCATION_LIVE_PROVIDER"] = args.live_provider
                env["BLENDLOCATION_LIVE_DIR"] = str(args.live_output.resolve() / "live-validation" if args.live_output else ROOT / "dist" / "live-validation")
                env["BLENDLOCATION_LIVE_SIZE"] = str(args.live_size)
                run([blender, "--background", "--online-mode", "--python-exit-code", "1", "--python",
                     ROOT / "tests" / "blender_live.py"], env)


if __name__ == "__main__":
    main()
