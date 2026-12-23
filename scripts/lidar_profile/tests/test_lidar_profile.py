# SPDX-License-Identifier: Apache-2.0
"""Tests of the lidar profile tool. Every point cloud is synthetic: pulses sent through a canopy of
known plant area, so each check has an answer that does not come from the code under test. Run with:
    python -m pytest scripts/lidar_profile/tests
"""
import os
import sys

import numpy as np
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import lidar_profile as lp   # noqa: E402

K = 0.5
EDGES = np.arange(0.0, 31.0, 1.0)


def single_return_cloud(density, n_pulse, rng, cos_angle=1.0):
    """Vertical-equivalent pulses through layers of plant area `density` [m2 m-3] per metre, each
    pulse returning once: from the first layer that stops it, or from the ground (height 0).
    A slanted pulse (cos_angle < 1) crosses 1/cos_angle of canopy per metre of height."""
    heights = np.zeros(n_pulse)
    alive = np.ones(n_pulse, bool)
    for i in range(len(density) - 1, -1, -1):          # from the top layer down
        stopped = alive & (rng.random(n_pulse) < 1.0 - np.exp(-K * density[i] / cos_angle))
        heights[stopped] = i + rng.random(stopped.sum())
        alive &= ~stopped
    return heights


def test_first_returns_recover_a_known_profile():
    rng = np.random.default_rng(1)
    density = np.zeros(30)
    density[18:26] = 0.4                                # an upper canopy of 3.2
    density[3:10] = 0.15                                # and an understory of 1.05
    h = single_return_cloud(density, 400_000, rng)
    w = lp.return_weights("first", np.ones(len(h)), np.ones(len(h)))
    mean, cols = lp.stand_profile(h, w, 1.0, np.ones(len(h), int), EDGES, z_min=1.0, k=K)
    assert list(cols) == [1]
    assert mean.sum() == pytest.approx(density.sum(), rel=0.03)
    assert mean[18:26] == pytest.approx(0.4, rel=0.06)
    assert mean[3:10] == pytest.approx(0.15, rel=0.12)
    assert mean[12:17] == pytest.approx(0.0, abs=0.01)  # the empty gap between them


def test_scan_angle_correction_removes_the_longer_path():
    rng = np.random.default_rng(2)
    density = np.zeros(30)
    density[15:25] = 0.3
    cos_angle = np.cos(np.radians(25.0))
    h = single_return_cloud(density, 300_000, rng, cos_angle)
    w = np.ones(len(h))
    slanted, _ = lp.stand_profile(h, w, cos_angle, np.ones(len(h), int), EDGES, k=K)
    uncorrected, _ = lp.stand_profile(h, w, 1.0, np.ones(len(h), int), EDGES, k=K)
    assert slanted.sum() == pytest.approx(3.0, rel=0.03)
    assert uncorrected.sum() == pytest.approx(3.0 / cos_angle, rel=0.03)


def test_weights_count_each_pulse_once():
    # Three pulses: one, two and three returns.
    rn = np.array([1, 1, 2, 1, 2, 3])
    nr = np.array([1, 2, 2, 3, 3, 3])
    pulse = np.array([10, 20, 20, 30, 30, 30])
    intensity = np.array([8.0, 6.0, 2.0, 0.0, 0.0, 0.0])
    assert lp.return_weights("first", rn, nr).tolist() == [1, 1, 0, 1, 0, 0]
    assert lp.return_weights("all", rn, nr).tolist() == [1] * 6
    by_pulse = lp.return_weights("pulse", rn, nr)
    by_intensity = lp.return_weights("intensity", rn, nr, intensity, pulse)
    for w in (by_pulse, by_intensity):
        assert np.bincount(pulse, weights=w)[[10, 20, 30]] == pytest.approx([1.0, 1.0, 1.0])
    assert by_intensity[1:3] == pytest.approx([0.75, 0.25])
    assert by_intensity[3:] == pytest.approx([1 / 3] * 3)     # no intensity: equal shares
    with pytest.raises(ValueError):
        lp.return_weights("intensity", rn, nr)
    with pytest.raises(ValueError):
        lp.return_weights("last", rn, nr)


def test_columns_are_averaged_not_pooled():
    # Half the area bare, half under a canopy of 4: the mean is 2, and pooling the returns gives less.
    rng = np.random.default_rng(3)
    density = np.zeros(30)
    density[20:24] = 1.0
    canopy = single_return_cloud(density, 200_000, rng)
    bare = np.zeros(200_000)
    h = np.concatenate([canopy, bare])
    col = np.concatenate([np.full(len(canopy), 1), np.full(len(bare), 2)])
    w = np.ones(len(h))
    mean, cols = lp.stand_profile(h, w, 1.0, col, EDGES, k=K)
    pooled, _ = lp.stand_profile(h, w, 1.0, np.ones(len(h), int), EDGES, k=K)
    assert sorted(cols) == [1, 2]
    assert mean.sum() == pytest.approx(2.0, rel=0.03)
    assert pooled.sum() < 0.6 * mean.sum()


def test_a_column_without_ground_returns_is_left_out():
    h = np.concatenate([np.full(1000, 20.5), np.zeros(2), np.full(500, 20.5), np.zeros(500)])
    col = np.concatenate([np.full(1002, 1), np.full(1000, 2)])
    mean, cols = lp.stand_profile(h, np.ones(len(h)), 1.0, col, EDGES, k=K, min_ground=5.0)
    assert list(cols) == [2]
    assert mean.sum() == pytest.approx(np.log(2.0) / K)
    with pytest.raises(ValueError):
        lp.stand_profile(h[:1002], np.ones(1002), 1.0, col[:1002], EDGES, k=K)


def test_returns_below_z_min_count_as_ground():
    h = np.concatenate([np.full(500, 0.6), np.full(500, 10.5), np.zeros(1000)])
    mean, _ = lp.stand_profile(h, np.ones(len(h)), 1.0, np.ones(len(h), int), EDGES, z_min=1.0, k=K)
    assert mean[0] == 0.0
    assert mean.sum() == pytest.approx(np.log(2000 / 1500) / K)


def test_grid_columns_number_like_census_cells():
    cols = lp.grid_columns((100.0, 160.0, 0.0, 40.0), 20.0)
    assert [c[0] for c in cols] == [1, 2, 3, 4, 5, 6]
    assert cols[3][1:] == (100.0, 120.0, 20.0, 40.0)           # second row starts in the west
    x, y = np.array([105.0, 159.0, 119.9, 500.0]), np.array([5.0, 39.0, 20.0, 5.0])
    assert lp.assign_columns(x, y, cols).tolist() == [1, 6, 4, -1]


def test_fitted_extinction_scales_the_total_to_the_ground_value():
    assert lp.fitted_extinction(total_at_k=6.0, k=0.5, ground_pai=4.8) == pytest.approx(0.625)


def test_the_default_estimator_counts_each_pulse_once():
    assert lp.DEFAULT_ESTIMATOR == "pulse"
    assert lp.DEFAULT_ESTIMATOR in lp.ESTIMATORS
