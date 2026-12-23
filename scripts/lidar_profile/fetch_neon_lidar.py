#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Download NEON's airborne lidar point cloud for one site, keeping only chosen rectangles (README.md).

NEON delivers the discrete-return point cloud (DP1.30003.001, CC BY 4.0) as 1 km tiles over a
flight box of 100 km2 or more, about 100 GB a flight. This tool downloads only the tiles that
touch a rectangle, keeps the returns inside the rectangles, and deletes the tile: a few GB a site.

The rectangles come from either or both of:
  --regions FILE   a CSV with the header region,xmin,xmax,ymin,ymax in the site's UTM zone
  --plots DIR      a folder of NEON vegetation structure (DP1.10098.001, one subfolder a month):
                   a window on every plot's centre, and one box around the tower plots

Usage:
    python fetch_neon_lidar.py HARV <out> --plots <data>/neon/DP1.10098.001 [--token-file <file>]
    python fetch_neon_lidar.py HARV <out> --regions my_boxes.csv --months 2019-08 --dry-run

It writes <out>/regions.csv (every rectangle used), <out>/DP1.30003.001/YYYY-MM/<tile>_clip.laz
(each with all the returns' attributes and the tile's coordinate system) and <out>/MANIFEST.json
(each tile's URL, size, md5, returns read and kept). A rerun fetches only what is missing.

The token is read from $NEON_API_TOKEN or --token-file and sent only as NEON's X-API-Token header.

Dependencies: numpy, laspy with a LAZ backend (pip install "laspy[lazrs]").
"""
import argparse
import concurrent.futures as cf
import csv
import glob
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np

API = "https://data.neonscience.org/api/v0"
UA = {"User-Agent": "ED-MORE-lidar-profile (urllib)"}
PRODUCT = "DP1.30003.001"
TILE = 1000.0                   # [m] the tiles' side
TILE_NAME = re.compile(r"_(\d{6})_(\d{7})_classified_point_cloud(_colorized)?\.laz$")
CHUNK = 2_000_000               # returns read at a time
TRIES = 6


def get_json(url, token):
    req = urllib.request.Request(url, headers=dict(UA, **{"X-API-Token": token}))
    for attempt in range(TRIES):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)
        except Exception as exc:
            if attempt == TRIES - 1:
                raise SystemExit(f"{url}: {exc} (check the NEON token)")
            time.sleep(15 * (attempt + 1))


def plot_regions(vst_dir, plot_half, tower_margin):
    """Rectangles from NEON's plot table: a window of half-width `plot_half` on each plot's centre,
    and the tower plots' bounding box widened by `tower_margin`."""
    plots = {}
    for path in sorted(glob.glob(os.path.join(vst_dir, "*", "*vst_perplotperyear*.csv"))):
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    plots[r["plotID"]] = (r["plotType"], float(r["easting"]), float(r["northing"]))
                except (KeyError, ValueError):
                    pass
    if not plots:
        raise SystemExit(f"no vst_perplotperyear table under {vst_dir}")
    regions = []
    tower = [(e, n) for kind, e, n in plots.values() if kind == "tower"]
    if tower:
        es, ns = zip(*tower)
        regions.append(("tower_box", min(es) - tower_margin, max(es) + tower_margin,
                        min(ns) - tower_margin, max(ns) + tower_margin))
    for pid, (kind, e, n) in sorted(plots.items()):
        regions.append((f"plot_{pid}_{kind}", e - plot_half, e + plot_half, n - plot_half, n + plot_half))
    return regions


def read_regions(path):
    with open(path, newline="") as fh:
        return [(r["region"], float(r["xmin"]), float(r["xmax"]), float(r["ymin"]), float(r["ymax"]))
                for r in csv.DictReader(fh)]


def touching(regions, east, north):
    """The rectangles that overlap the tile whose south-west corner is (east, north)."""
    return [r for r in regions if r[1] < east + TILE and r[2] > east and r[3] < north + TILE and r[4] > north]


def inside_any(x, y, regions):
    keep = np.zeros(len(x), dtype=bool)
    for _, x0, x1, y0, y1 in regions:
        keep |= (x >= x0) & (x <= x1) & (y >= y0) & (y <= y1)
    return keep


def clip_tile(job):
    """Download one tile, write the returns inside its rectangles, delete the tile."""
    import laspy

    url, size, md5, name, tmp_dir, out_path, regions = job
    tmp = Path(tmp_dir) / name
    for attempt in range(TRIES):
        try:
            digest = hashlib.md5()
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=600) as r, \
                    open(tmp, "wb") as fh:
                for block in iter(lambda: r.read(1 << 22), b""):
                    fh.write(block)
                    digest.update(block)
            if tmp.stat().st_size != size:
                raise OSError(f"{tmp.stat().st_size} bytes, expected {size}")
            if md5 and digest.hexdigest() != md5:
                raise OSError("md5 mismatch")
            break
        except Exception as exc:
            if attempt == TRIES - 1:
                tmp.unlink(missing_ok=True)
                return name, {"error": str(exc)}
            time.sleep(20 * (attempt + 1))

    read = kept = 0
    part = Path(str(out_path) + ".part")
    try:
        with laspy.open(tmp) as reader:
            writer = None
            for points in reader.chunk_iterator(CHUNK):
                keep = inside_any(np.asarray(points.x), np.asarray(points.y), regions)
                read += len(keep)
                if keep.any():
                    if writer is None:
                        writer = laspy.open(part, mode="w", header=reader.header, do_compress=True)
                    writer.write_points(points[keep])
                    kept += int(keep.sum())
            if writer is not None:
                writer.close()
                part.rename(out_path)
    except Exception as exc:
        part.unlink(missing_ok=True)
        return name, {"error": f"clipping: {exc}"}
    finally:
        tmp.unlink(missing_ok=True)
    return name, {"url": url.split("?")[0], "size": size, "md5": md5, "returns_read": read,
                  "returns_kept": kept, "regions": [r[0] for r in regions]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("site", help="NEON's four-letter site code")
    ap.add_argument("out", type=Path)
    ap.add_argument("--regions", help="a CSV of rectangles: region,xmin,xmax,ymin,ymax")
    ap.add_argument("--plots", help="a folder of NEON vegetation structure (DP1.10098.001)")
    ap.add_argument("--plot-half", type=float, default=50.0, help="[m] half-width of a plot's window (default 50)")
    ap.add_argument("--tower-margin", type=float, default=100.0,
                    help="[m] margin around the tower plots' bounding box (default 100)")
    ap.add_argument("--months", nargs="+", help="only these flights, as YYYY-MM")
    ap.add_argument("--workers", type=int, default=4, help="tiles handled at once (default 4)")
    ap.add_argument("--token-file", type=Path, help="a file holding the NEON API token")
    ap.add_argument("--dry-run", action="store_true", help="list the tiles and their size, fetch nothing")
    a = ap.parse_args(argv)
    token = a.token_file.expanduser().read_text().strip() if a.token_file else os.environ.get("NEON_API_TOKEN", "")
    if not token:
        raise SystemExit("a NEON API token is needed: set NEON_API_TOKEN or pass --token-file")
    regions = (read_regions(a.regions) if a.regions else []) + \
              (plot_regions(a.plots, a.plot_half, a.tower_margin) if a.plots else [])
    if not regions:
        raise SystemExit("give --regions, --plots or both")

    a.out.mkdir(parents=True, exist_ok=True)
    with open(a.out / "regions.csv", "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["region", "xmin", "xmax", "ymin", "ymax"])
        out.writerows(regions)
    sites = get_json(f"{API}/products/{PRODUCT}", token)["data"]["siteCodes"]
    months = next((s["availableMonths"] for s in sites if s["siteCode"] == a.site), [])
    if a.months:
        months = [m for m in months if m in a.months]
    if not months:
        raise SystemExit(f"no {PRODUCT} flight at {a.site} for the months asked")
    manifest_path = a.out / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    tmp_dir = a.out / "tiles_in_progress"

    failed = 0
    for month in months:
        tiles = {}
        for f in get_json(f"{API}/data/{PRODUCT}/{a.site}/{month}", token)["data"]["files"]:
            m = TILE_NAME.search(f["name"])
            if m and ((int(m.group(1)), int(m.group(2))) not in tiles or m.group(3)):
                tiles[(int(m.group(1)), int(m.group(2)))] = f      # the colorized tile, where both exist
        jobs = {}
        for (east, north), f in sorted(tiles.items()):
            key = f"{PRODUCT}/{month}/{f['name']}"
            hit = touching(regions, east, north)
            if hit and "returns_kept" not in manifest.get(key, {}):
                jobs[key] = (f["url"], int(f["size"]), f.get("md5"), f["name"], str(tmp_dir),
                             a.out / PRODUCT / month / f["name"].replace(".laz", "_clip.laz"), hit)
        size = sum(j[1] for j in jobs.values()) / 1e9
        print(f"{month}: {len(tiles)} tiles in the flight, {len(jobs)} to fetch, {size:.1f} GB", flush=True)
        if a.dry_run or not jobs:
            continue
        tmp_dir.mkdir(exist_ok=True)
        (a.out / PRODUCT / month).mkdir(parents=True, exist_ok=True)
        with cf.ProcessPoolExecutor(max_workers=a.workers) as pool:
            running = {pool.submit(clip_tile, job): key for key, job in jobs.items()}
            for done in cf.as_completed(running):
                name, record = done.result()
                manifest[running[done]] = record
                manifest_path.write_text(json.dumps(manifest, indent=1))
                if "error" in record:
                    failed += 1
                    print(f"  FAILED {name}: {record['error']}", flush=True)
    if tmp_dir.exists() and not any(tmp_dir.iterdir()):
        tmp_dir.rmdir()
    if failed:
        raise SystemExit(f"{failed} tiles failed; run again to retry them")
    return 0


if __name__ == "__main__":
    sys.exit(main())
