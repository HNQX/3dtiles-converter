"""Clip an OSM PBF with the bundled/reference Osmium extractor."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading


class ClipCancelled(RuntimeError):
    """The clipping process was cancelled before publishing its output."""


def _validate_geojson(path: Path) -> None:
    with path.open("r", encoding="utf-8-sig") as source:
        data = json.load(source)
    allowed = {"Polygon", "MultiPolygon"}
    if data.get("type") == "Feature":
        geometry = data.get("geometry") or {}
        if geometry.get("type") not in allowed:
            raise ValueError("GeoJSON Feature geometry must be Polygon or MultiPolygon")
    elif data.get("type") == "FeatureCollection":
        features = data.get("features") or []
        if not features or any((f.get("geometry") or {}).get("type") not in allowed for f in features):
            raise ValueError("GeoJSON FeatureCollection must contain Polygon or MultiPolygon features")
    elif data.get("type") not in allowed:
        raise ValueError("GeoJSON must be Polygon, MultiPolygon, Feature, or FeatureCollection")


def osmium_executable() -> Path | None:
    bundled = Path(__file__).resolve().parent / "bin" / "osmium" / ("osmium.exe" if os.name == "nt" else "osmium")
    if bundled.is_file():
        return bundled
    if os.name == "nt":
        return None
    found = shutil.which("osmium")
    return Path(found) if found else None


def clip_pbf(input_path, polygon_path, output_path, cancel_event: threading.Event | None = None, progress=None):
    source = Path(input_path).resolve()
    polygon = Path(polygon_path).resolve()
    destination = Path(output_path).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Input PBF not found: {source}")
    if not polygon.is_file():
        raise FileNotFoundError(f"GeoJSON not found: {polygon}")
    if source == destination:
        raise ValueError("Output PBF cannot be the same as input PBF")
    _validate_geojson(polygon)
    executable = osmium_executable()
    if executable is None:
        raise FileNotFoundError("Could not find bundled bin/osmium/osmium.exe or osmium on PATH")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{destination.stem}.partial.", suffix=destination.suffix or ".osm.pbf", dir=destination.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    command = [str(executable), "extract", "-p", str(polygon), "--strategy=complete_ways", "--overwrite", "-f", "pbf", "-o", str(temporary), str(source)]
    environment = os.environ.copy()
    environment["PATH"] = str(executable.parent) + os.pathsep + environment.get("PATH", "")
    if progress:
        progress("Running Osmium complete_ways extraction")
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace",
                                   env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        details = ""
        while True:
            if cancel_event is not None and cancel_event.is_set():
                process.kill()
                process.wait()
                raise ClipCancelled("PBF clipping cancelled")
            try:
                details, _ = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode != 0:
            details = details.strip() or f"osmium exited with code {process.returncode}"
            raise RuntimeError(details)
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError("Osmium did not produce a valid output PBF")
        if cancel_event is not None and cancel_event.is_set():
            raise ClipCancelled("PBF clipping cancelled")
        os.replace(temporary, destination)
    finally:
        if "process" in locals() and process.poll() is None:
            process.kill()
            process.communicate()
        if "process" in locals() and process.stdout is not None:
            process.stdout.close()
        temporary.unlink(missing_ok=True)
    if progress:
        progress(f"Wrote {destination}")
    return {"output": str(destination), "size": destination.stat().st_size}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--clip", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        result = clip_pbf(args.input, args.clip, args.out,
                          progress=lambda message: print(message, file=sys.stderr, flush=True))
    except KeyboardInterrupt:
        print("PBF clipping cancelled", file=sys.stderr)
        return 130
    except Exception as error:
        print(f"PBF clipping failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
