#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The vertical profile of plant area from an airborne lidar point cloud (README.md).

A discrete-return lidar gives, for each laser pulse, up to several returns: the heights at which
part of the pulse was reflected. The share of the pulses that reaches below a height is the
canopy's gap fraction down to that height, and the drop of that share across a layer gives the
layer's plant area (MacArthur and Horn 1969):

    plant area density of a layer = cos(scan angle) * ln(W_top / W_bottom) / (k * dz)

W_top is the weight of the returns from below the layer's top (the pulses that entered it),
W_bottom the weight from below its bottom (those that left it), k the extinction per unit of
plant area, and dz the layer's thickness. The methods differ in the weight a return carries:

    pulse      1 / (the pulse's number of returns): each pulse counts once (the default)
    intensity  the return's share of its pulse's intensity (Arnqvist et al. 2020)
    first      1 for a pulse's first return, 0 for the others
    all        1 for every return

The default needs no intensity and treats sensors with few and many returns a pulse alike. The
others are for a spread: --estimators pulse intensity first all.

The profile is worked out in square columns and then averaged, because the logarithm of a mean
gap is not the mean of the logarithms: pooling a mixed stand into one column lowers its total.

Usage:
    python lidar_profile.py CLOUD.laz [MORE.laz ...] --box XMIN,XMAX,YMIN,YMAX --out harvard_2019
    python lidar_profile.py CLOUD.laz --columns cells.csv --out stand --ground-pai 4.8

Dependencies: numpy, scipy, laspy with a LAZ backend (pip install "laspy[lazrs]").
"""
import argparse
import csv
import sys

import numpy as np

ESTIMATORS = ("pulse", "intensity", "first", "all")
DEFAULT_ESTIMATOR = "pulse"
GROUND_CLASS = 2                # the ASPRS class of a ground return
NOISE_CLASSES = (7, 18)         # low and high noise
SCAN_ANGLE_UNIT = 0.006         # [degree] the unit of `scan_angle` in LAS point formats 6 and above


# --------------------------------------------------------------------------------------------- #
#  Weights and profiles: plain arrays in, plain arrays out                                       #
# --------------------------------------------------------------------------------------------- #
def return_weights(estimator, return_number, number_of_returns, intensity=None, pulse_id=None):
    """The weight each return carries under `estimator`. `pulse_id` groups the returns of one pulse
    (the GPS time does); only "intensity" needs it, with the returns' intensities."""
    return_number = np.asarray(return_number)
    number_of_returns = np.maximum(np.asarray(number_of_returns), 1)
    if estimator == "first":
        return (return_number == 1).astype(float)
    if estimator == "all":
        return np.ones(len(return_number))
    if estimator == "pulse":
        return 1.0 / number_of_returns
    if estimator == "intensity":
        if intensity is None or pulse_id is None:
            raise ValueError("the intensity estimator needs each return's intensity and pulse")
        intensity = np.asarray(intensity, float)
        _, pulse = np.unique(pulse_id, return_inverse=True)
        total = np.bincount(pulse, weights=intensity)
        seen = np.bincount(pulse)
        # A pulse whose returns all read zero intensity falls back to equal shares.
        share = np.where(total[pulse] > 0, intensity / np.maximum(total[pulse], 1e-30), 1.0 / seen[pulse])
        return share
    raise ValueError(f"unknown estimator {estimator!r}; one of {ESTIMATORS}")


def column_profile(height, weight, cos_angle, edges, z_min, k, min_ground):
    """One column's plant area density [m2 m-3] in the layers between `edges` [m above ground].

    Layers below `z_min` are left at zero: returns that low cannot be told from the ground. The
    column is unusable (None) when fewer than `min_ground` of weight reaches below `z_min`, since
    the lowest layers then divide by almost nothing.
    """
    below = np.array([weight[height < z].sum() for z in edges])
    first = int(np.searchsorted(edges, z_min))
    if below[first] < min_ground:
        return None
    pad = np.zeros(len(edges) - 1)
    pad[first:] = cos_angle * np.log(below[first + 1:] / below[first:-1]) / (k * np.diff(edges)[first:])
    return pad


def stand_profile(height, weight, cos_angle, column, edges, z_min=1.0, k=0.5, min_ground=5.0):
    """The mean profile over the usable columns, and each column's own.

    `column` is each return's column number (negative: outside every column). Returns
    (mean_profile, {column: profile}); a column with too little ground weight is left out.
    """
    height, weight, column = np.asarray(height), np.asarray(weight), np.asarray(column)
    cos_angle = np.broadcast_to(np.asarray(cos_angle, float), height.shape)
    profiles = {}
    for c in np.unique(column[column >= 0]):
        m = column == c
        p = column_profile(height[m], weight[m], cos_angle[m].mean(), edges, z_min, k, min_ground)
        if p is not None:
            profiles[int(c)] = p
    if not profiles:
        raise ValueError("no column has enough ground returns; use larger columns")
    return np.mean(list(profiles.values()), axis=0), profiles


def fitted_extinction(total_at_k, k, ground_pai):
    """The extinction that makes the lidar's total match a ground measurement of the same stand.
    The total scales as 1/k, so k_fit = k * total / ground."""
    return k * total_at_k / ground_pai


# --------------------------------------------------------------------------------------------- #
#  Reading a point cloud                                                                         #
# --------------------------------------------------------------------------------------------- #
def read_clouds(paths, box=None):
    """The returns of one or more LAS/LAZ files inside `box` (xmin, xmax, ymin, ymax), as a dict of
    arrays. Noise returns are dropped. The pulse number is unique across the files."""
    import laspy  # here, so the functions above work without it

    keep = {k: [] for k in ("x", "y", "z", "cls", "rn", "nr", "intensity", "angle", "pulse")}
    offset = 0
    for path in paths:
        las = laspy.read(path)
        x, y = np.asarray(las.x), np.asarray(las.y)
        cls = np.asarray(las.classification)
        m = ~np.isin(cls, NOISE_CLASSES)
        if box is not None:
            m &= (x >= box[0]) & (x <= box[1]) & (y >= box[2]) & (y <= box[3])
        if not m.any():
            continue
        names = set(las.point_format.dimension_names)
        if "scan_angle_rank" in names:
            angle = np.asarray(las.scan_angle_rank, float)
        else:
            angle = np.asarray(las.scan_angle, float) * SCAN_ANGLE_UNIT
        _, pulse = np.unique(np.asarray(las.gps_time), return_inverse=True)
        for key, val in (("x", x), ("y", y), ("z", np.asarray(las.z)), ("cls", cls),
                         ("rn", np.asarray(las.return_number)), ("nr", np.asarray(las.number_of_returns)),
                         ("intensity", np.asarray(las.intensity, float)), ("angle", angle),
                         ("pulse", pulse + offset)):
            keep[key].append(val[m])
        offset += int(pulse.max()) + 1
    if not keep["x"]:
        raise SystemExit("no returns inside the box")
    return {k: np.concatenate(v) for k, v in keep.items()}


def height_above_ground(cloud, grid=2.0):
    """Each return's height above a ground surface: the mean elevation of the ground-classified
    returns on a `grid`-metre mesh, with empty meshes taking the nearest filled one's."""
    from scipy import ndimage

    x, y, z = cloud["x"], cloud["y"], cloud["z"]
    ground = cloud["cls"] == GROUND_CLASS
    if not ground.any():
        raise SystemExit("the point cloud has no ground-classified returns (class 2)")
    x0, y0 = x.min(), y.min()
    nx, ny = int((x.max() - x0) / grid) + 1, int((y.max() - y0) / grid) + 1
    ix, iy = ((x - x0) / grid).astype(int), ((y - y0) / grid).astype(int)
    total, count = np.zeros((nx, ny)), np.zeros((nx, ny))
    np.add.at(total, (ix[ground], iy[ground]), z[ground])
    np.add.at(count, (ix[ground], iy[ground]), 1)
    surface = np.where(count > 0, total / np.maximum(count, 1), np.nan)
    nearest = ndimage.distance_transform_edt(np.isnan(surface), return_distances=False, return_indices=True)
    return z - surface[tuple(nearest)][ix, iy]


# --------------------------------------------------------------------------------------------- #
#  Columns                                                                                       #
# --------------------------------------------------------------------------------------------- #
def grid_columns(box, cell):
    """Square columns of side `cell` tiling `box`, numbered west to east along each row and rows
    south to north, from 1: the numbering of a census's cells (scripts/prepare_input/census)."""
    nx = max(int(np.ceil((box[1] - box[0]) / cell - 1e-9)), 1)
    ny = max(int(np.ceil((box[3] - box[2]) / cell - 1e-9)), 1)
    return [(iy * nx + ix + 1, box[0] + ix * cell, box[0] + (ix + 1) * cell,
             box[2] + iy * cell, box[2] + (iy + 1) * cell) for iy in range(ny) for ix in range(nx)]


def read_columns(path):
    """Columns from a CSV with the header column,xmin,xmax,ymin,ymax (any footprints: a census's
    cells, a set of plots)."""
    with open(path, newline="") as fh:
        return [(int(r["column"]), float(r["xmin"]), float(r["xmax"]), float(r["ymin"]), float(r["ymax"]))
                for r in csv.DictReader(fh)]


def assign_columns(x, y, columns):
    """Each return's column number, or -1 outside every column."""
    out = np.full(len(x), -1, dtype=int)
    for cid, x0, x1, y0, y1 in columns:
        out[(x >= x0) & (x < x1) & (y >= y0) & (y < y1)] = cid
    return out


# --------------------------------------------------------------------------------------------- #
#  Command line                                                                                  #
# --------------------------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("clouds", nargs="+", help="LAS or LAZ files with ground-classified returns")
    ap.add_argument("--out", required=True, help="prefix of the two CSVs written")
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--box", help="XMIN,XMAX,YMIN,YMAX in the cloud's coordinates, tiled by --cell")
    where.add_argument("--columns", help="a CSV of footprints: column,xmin,xmax,ymin,ymax")
    ap.add_argument("--estimators", nargs="+", choices=ESTIMATORS, default=[DEFAULT_ESTIMATOR],
                    help=f"how a return is weighted (default {DEFAULT_ESTIMATOR}); several give a spread")
    ap.add_argument("--cell", type=float, default=20.0, help="[m] the columns' side with --box (default 20)")
    ap.add_argument("--dz", type=float, default=1.0, help="[m] layer thickness (default 1)")
    ap.add_argument("--z-max", type=float, default=60.0, help="[m] the profile's top (default 60)")
    ap.add_argument("--z-min", type=float, default=1.0,
                    help="[m] lowest height told from the ground (default 1)")
    ap.add_argument("--k", type=float, default=0.5, help="extinction per unit plant area (default 0.5)")
    ap.add_argument("--min-ground", type=float, default=5.0,
                    help="weight of returns below --z-min a column needs (default 5)")
    ap.add_argument("--ground-pai", type=float,
                    help="a ground measurement of the stand's plant area index: prints the fitted k")
    a = ap.parse_args(argv)
    chosen = list(dict.fromkeys(a.estimators))

    if a.box:
        box = tuple(float(v) for v in a.box.split(","))
        columns = grid_columns(box, a.cell)
    else:
        columns = read_columns(a.columns)
        box = (min(c[1] for c in columns), max(c[2] for c in columns),
               min(c[3] for c in columns), max(c[4] for c in columns))
    margin = 10.0                                  # ground returns just outside steady the surface's edge
    cloud = read_clouds(a.clouds, (box[0] - margin, box[1] + margin, box[2] - margin, box[3] + margin))
    height = height_above_ground(cloud)
    column = assign_columns(cloud["x"], cloud["y"], columns)
    inside = (column >= 0) & (height < a.z_max)
    cos_angle = np.cos(np.radians(cloud["angle"]))
    edges = np.arange(0.0, a.z_max + 0.5 * a.dz, a.dz)

    means, by_column = {}, {}
    for est in chosen:
        w = return_weights(est, cloud["rn"], cloud["nr"], cloud["intensity"], cloud["pulse"])
        means[est], by_column[est] = stand_profile(height[inside], w[inside], cos_angle[inside], column[inside],
                                                   edges, a.z_min, a.k, a.min_ground)

    with open(a.out + "_profile.csv", "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["height_mid_m"] + [f"pad_{e}" for e in chosen])
        for i in range(len(edges) - 1):
            out.writerow([f"{0.5 * (edges[i] + edges[i + 1]):.2f}"] + [f"{means[e][i]:.5f}" for e in chosen])
    with open(a.out + "_columns.csv", "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["column", "returns", "mean_cos_scan_angle"] + [f"pai_{e}" for e in chosen])
        for cid, *_ in columns:
            m = inside & (column == cid)
            row = [cid, int(m.sum()), f"{cos_angle[m].mean():.4f}" if m.any() else ""]
            out.writerow(row + [f"{by_column[e][cid].sum() * a.dz:.4f}" if cid in by_column[e] else ""
                                for e in chosen])

    first = (cloud["rn"] == 1) & inside
    area = sum((c[2] - c[1]) * (c[4] - c[3]) for c in columns)
    print(f"{len(columns)} columns, {area / 1e4:.2f} ha; {first.sum() / area:.1f} pulses per m2, "
          f"{inside.sum() / max(first.sum(), 1):.2f} returns per pulse; "
          f"scan angle median {np.median(np.abs(cloud['angle'][inside])):.0f} degrees")
    print(f"{'estimator':<11}{'columns':>8}{'plant area index':>18}" + ("  fitted k" if a.ground_pai else ""))
    for est in chosen:
        total = means[est].sum() * a.dz
        fit = f"{fitted_extinction(total, a.k, a.ground_pai):>10.2f}" if a.ground_pai else ""
        print(f"{est:<11}{len(by_column[est]):>8}{total:>18.2f}{fit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
