# Lidar profile: the canopy's vertical plant-area profile from airborne lidar

A stand's leaves and wood are spread over height, and an airborne lidar measures how. These two tools
turn a discrete-return point cloud into a profile of plant area per metre of height, to set beside the
heights at which a run holds its leaf and wood area.

| Tool | What it does |
|---|---|
| [`fetch_neon_lidar.py`](fetch_neon_lidar.py) | downloads NEON's point cloud for a site and keeps only the rectangles asked for |
| [`lidar_profile.py`](lidar_profile.py) | the profile of plant area density over those rectangles |

Both need `numpy`, `scipy` and `laspy` with a LAZ backend (`pip install "laspy[lazrs]"`), which
[`environment.yml`](../../environment.yml) does not install. The tests need only `numpy`.

## 1. Fetch a point cloud

NEON flies each site most years and delivers the point cloud as 1 km tiles, about 100 GB a flight.
The tool fetches only the tiles that touch a rectangle and keeps the returns inside it:

```
python fetch_neon_lidar.py HARV <out> --plots <data>/neon/DP1.10098.001 --dry-run   # sizes only
python fetch_neon_lidar.py HARV <out> --plots <data>/neon/DP1.10098.001
python fetch_neon_lidar.py HARV <out> --regions my_boxes.csv --months 2019-08
```

- `--plots` takes NEON's vegetation structure tables (one subfolder a month) and makes a 100 m window on
  every plot's centre, and one box around the tower plots.
- `--regions` takes a CSV with the header `region,xmin,xmax,ymin,ymax`, in the site's UTM zone: a mapped
  census plot, a tower's footprint.
- A NEON API token (free with a NEON account) is read from `$NEON_API_TOKEN` or `--token-file`.

A rerun fetches only what is missing. NEON's data are CC BY 4.0: cite NEON, the product's DOI and
release, and the download date. Any other point cloud works with the next step, as long as its ground
returns are classified (ASPRS class 2) and it carries return numbers and GPS time.

## 2. The profile

```
python lidar_profile.py <out>/DP1.30003.001/2019-08/*.laz --box XMIN,XMAX,YMIN,YMAX --out harvard_2019
python lidar_profile.py <clips>/*.laz --columns cells.csv --out stand --ground-pai 4.8
python lidar_profile.py <clips>/*.laz --columns cells.csv --out spread --estimators pulse intensity first all
```

It writes `<prefix>_profile.csv`, the mean plant area density [m² m⁻³] in each layer (`pad_pulse`), and
`<prefix>_columns.csv`, each column's returns and plant area index. It prints the pulse density, the
returns per pulse, and the total.

**The method.** The share of the laser pulses that reaches below a height is the canopy's gap fraction
down to it, and the drop of that share across a layer gives the layer's plant area (MacArthur and Horn
1969):

```math
\mathrm{PAD} = \cos\theta\;\frac{\ln\left(W_\mathrm{top}/W_\mathrm{bottom}\right)}{k\,\Delta z}
```

with $`W_\mathrm{top}`$ the weight of the returns from below the layer's top, $`W_\mathrm{bottom}`$ that
from below its bottom, $`\theta`$ the scan angle, $`k`$ the extinction per unit of plant area and
$`\Delta z`$ the layer's thickness. A height above ground is the return's elevation less a surface made
from the ground-classified returns.

**How a return is counted.** A pulse gives up to several returns, the later ones from lower down, so the
weight a return carries decides the profile. The default counts each pulse once; `--estimators` adds the
others, whose range after calibration is a measure of the method's uncertainty:

| `pad_` column | Weight of a return | Behaviour |
|---|---|---|
| `pulse` (default) | 1 / the pulse's number of returns: each pulse counts once | needs no intensity, treats sensors with few and many returns alike, and keeps nearly every column |
| `intensity` | the return's share of its pulse's intensity (Arnqvist et al. 2020) | follows the energy a return carries; poor where the intensity is coarsely recorded |
| `first` | 1 for a first return, 0 otherwise | overstates the plant area, more so where the beam is wider than the gaps; few columns keep a ground return |
| `all` | 1 for every return | counts more returns than pulses, so it changes with the sensor's returns per pulse |

**What to set.**

- `--cell` (20 m): the columns' side. The profile is worked out in each column and then averaged,
  because the logarithm of a mean gap is not the mean of the logarithms: pooling a mixed stand into one
  column lowers its total. Columns of 10 m or more keep a ground return almost everywhere and are stable
  down to a few pulses per m² (Kamoske et al. 2019; Almeida et al. 2019). `--columns` gives the
  footprints instead: a census's cells, numbered as [`make_census.py`](../prepare_input/census/README.md)
  numbers its patches.
- `--k` (0.5): the extinction. 0.5 is randomly oriented, unclumped foliage seen from above; the totals
  scale as 1/k. **Calibrate it**: with `--ground-pai`, a ground measurement of the same area's plant area
  index (an LAI-2000 survey, hemispherical photographs), the tool prints the k that makes the total
  match. Fit it for each flight: it changes with the sensor. Divide the profile by `k_fit / k`. The methods differ much less after this than before.
- `--z-min` (1 m): returns below it count as ground, and the profile starts there.

**What it cannot tell.** The lidar sees leaves and wood alike, and every plant, censused or not. Its
total is an effective plant area: clumped foliage, conifers' above all, counts for less than its area.
Below `--z-min` it sees nothing. Flights by different sensors differ in the lowest metres, where the
sampling is thinnest; compare shapes before totals.

## Tests

```
python -m pytest scripts/lidar_profile/tests
```

Every point cloud is synthetic: pulses sent through a canopy of known plant area.

## References

- Almeida, D. R. A., et al. (2019). Optimizing the remote detection of tropical rainforest structure with
  airborne lidar: leaf area profile sensitivity to pulse density and spatial sampling. *Remote Sensing*,
  11, 92. doi:10.3390/rs11010092
- Arnqvist, J., Freier, J., & Dellwik, E. (2020). Robust processing of airborne laser scans to plant area
  density profiles. *Biogeosciences*, 17, 5939–5952. doi:10.5194/bg-17-5939-2020
- Kamoske, A. G., Dahlin, K. M., Stark, S. C., & Serbin, S. P. (2019). Leaf area density from airborne
  LiDAR: comparing sensors and resolutions in a temperate broadleaf forest ecosystem. *Forest Ecology and
  Management*, 433, 364–375. doi:10.1016/j.foreco.2018.11.017
- MacArthur, R. H., & Horn, H. S. (1969). Foliage profile by vertical measurements. *Ecology*, 50,
  802–804. doi:10.2307/1933693
- Yin, T., et al. (2020). Modeling small-footprint airborne lidar-derived estimates of gap probability and
  leaf area index. *Remote Sensing*, 12, 4. doi:10.3390/rs12010004
