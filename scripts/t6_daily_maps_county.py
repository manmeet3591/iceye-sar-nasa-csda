"""Testbed phase 6: daily flood maps along the whole Barren River in Warren County.

Extends phase 5 (reliable within ~6 km of the Bowling Green gauge) to the ~102 km of river
in the county.
  - USGS 3DEP 1 m lidar (KY_WesternKY_A22) for a 2 km corridor, averaged to 3 m
    (phase 5's mosaic code; <store>/phase6/dem_3m.tif)
  - channel and along-river distance from the USGS NHD Barren River flowline
  - the corridor is processed in river segments (phase6.segment_km of river each) so it
    fits in memory: each pixel belongs to the segment of its nearest river point, while
    connectivity uses all river in the segment's window
  - the river's rise is not equal everywhere. Gauges cannot pin it down here: the upstream
    gauge (Barren River near Finney) sits below the Barren River Lake dam and the
    downstream one (Woodbury) is on the Green River; their fitted relations to Bowling
    Green are recorded as a diagnostic. Instead each segment gets its own offset to the
    Bowling Green rise, calibrated against Sentinel-1 water on open fields (16 high-water
    passes), compared with one offset for the whole river, both leave-one-pass-out.

    python scripts/t6_daily_maps_county.py

Large rasters -> <store>/phase6; summary, CSVs and figure -> outputs/<name>/phase6.
"""

import json
import math
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import ndimage

sys.path.insert(0, "src")
sys.path.insert(0, "scripts")
from iceye_csda import floodmodel as fm  # noqa: E402
from iceye_csda import gauges, s1rtc  # noqa: E402
from iceye_csda import testbed as tb  # noqa: E402
from iceye_csda.config import load_config  # noqa: E402
from t5_daily_maps import FACTOR, FINE, FT, coarse_window, lidar_grid, mosaic_dem  # noqa: E402

warnings.simplefilter("ignore", RuntimeWarning)
LEVEL_BINS = np.arange(-5.0, 30.0001, 0.01)        # m, for fast daily areas


def river_line(fc, crs):
    from pyproj import Transformer
    from shapely.geometry import shape
    from shapely.ops import linemerge, transform, unary_union

    m = linemerge(unary_union([shape(f["geometry"]) for f in fc["features"] if "Line" in f["geometry"]["type"]]))
    if m.geom_type != "LineString":
        m = max(m.geoms, key=lambda g: g.length)
    return transform(Transformer.from_crs(4326, crs, always_xy=True).transform, m)


def chainage_of(line, xy):
    import shapely
    return shapely.line_locate_point(line, shapely.points(xy[:, 0], xy[:, 1]))


def rise_relation(iv_bg, iv_g, alt_bg, alt_g, z_bg, min_bg_ft):
    """Fit rise_g = a + b * rise_bg over times with Bowling Green >= min_bg_ft (hourly means).

    rise_bg = WSE_BG - lidar river surface at the BG gauge; rise_g = WSE_g - WSE_g's median
    at times when Bowling Green is within 0.15 m of that lidar surface (survey-like flow).
    """
    h = pd.concat({"bg": iv_bg.resample("1h").mean(), "g": iv_g.resample("1h").mean()}, axis=1).dropna()
    wse_bg = (h.bg + alt_bg) * FT
    wse_g = (h.g + alt_g) * FT
    base = wse_g[(wse_bg - z_bg).abs() < .15].median()
    r_bg, r_g = wse_bg - z_bg, wse_g - base
    hi = h.bg >= min_bg_ft
    b, a = np.polyfit(r_bg[hi], r_g[hi], 1)
    resid = r_g[hi] - (a + b * r_bg[hi])
    return {"a": float(a), "b": float(b), "base_m": float(base), "n_hours": int(hi.sum()),
            "rmse_m": float(np.sqrt((resid ** 2).mean())), "corr": float(np.corrcoef(r_bg[hi], r_g[hi])[0, 1])}


def window_for(geom, grid, pad_m):
    """Window of the 3 m grid around geom, snapped to whole 30 m cells."""
    from rasterio.windows import Window
    _, tf, shape = grid
    w, s_, e, n = geom.buffer(pad_m).bounds
    c0 = max(0, int(math.floor((w - tf.c) / FINE / FACTOR)) * FACTOR)
    c1 = min(shape[1] // FACTOR * FACTOR, int(math.ceil((e - tf.c) / FINE / FACTOR)) * FACTOR)
    r0 = max(0, int(math.floor((tf.f - n) / FINE / FACTOR)) * FACTOR)
    r1 = min(shape[0] // FACTOR * FACTOR, int(math.ceil((tf.f - s_) / FINE / FACTOR)) * FACTOR)
    return Window(c0, r0, c1 - c0, r1 - r0)


def subgrid(grid, win):
    from rasterio.windows import transform as wtf
    return grid[0], wtf(win, grid[1]), (int(win.height), int(win.width))


def crop_coarse(arr, sub, county, fill):
    """The 30 m county-grid cells under a 3 m window; cells outside the county grid get `fill`."""
    _, tf, shape = sub
    _, ctf, cshape = county
    r0 = int(round((ctf.f - tf.f) / 30))
    c0 = int(round((tf.c - ctf.c) / 30))
    nr, nc = shape[0] // FACTOR, shape[1] // FACTOR
    out = np.full((nr, nc), fill, dtype=arr.dtype)
    rr0, cc0 = max(r0, 0), max(c0, 0)
    rr1, cc1 = min(r0 + nr, cshape[0]), min(c0 + nc, cshape[1])
    if rr1 > rr0 and cc1 > cc0:
        out[rr0 - r0:rr1 - r0, cc0 - c0:cc1 - c0] = arr[rr0:rr1, cc0:cc1]
    return out


def segment_levels(dem, channel, line, s0, s1, sub):
    """Connected flood level (m above the local river surface) for pixels whose nearest
    river point lies between river km s0 and s1; NaN elsewhere."""
    surf = fm.river_surface(dem, channel, window_px=11)
    has = np.isfinite(surf)
    dist, (iy, ix) = ndimage.distance_transform_edt(~has, return_indices=True)
    fa = (dem - surf[iy, ix]).astype("float32")
    fa[~np.isfinite(dem) | (dist > 2000 / FINE)] = np.nan
    cy, cx = np.nonzero(has)
    tf = sub[1]
    ch = np.full(dem.shape, np.nan, "float32")
    ch[cy, cx] = chainage_of(line, np.c_[tf.c + (cx + .5) * FINE, tf.f - (cy + .5) * FINE]) / 1000
    chain = ch[iy, ix]
    own = np.isfinite(fa) & (chain >= s0) & (chain < s1)
    lvl = fm.connected_level(fa, channel)
    lvl[~own] = np.nan
    return lvl, surf


def main():
    import rasterio
    from shapely.ops import substring

    cfg = load_config(sys.argv[1] if len(sys.argv) > 1 else "config/warren.yaml")
    p1, p2, p6 = cfg["phase1"], cfg["phase2"], cfg["phase6"]
    store = Path(p2["store"])
    prod, out = store / "phase6", cfg["paths"]["outputs"] / "phase6"
    prod.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    anc = cfg["paths"]["testbed"] / "s1"
    with rasterio.open(anc / "aoi.tif") as s:
        county = (s.crs, s.transform, s.shape)
    tiles = [store / "lidar_1m" / Path(t["url"]).name
             for t in json.load(open(store / "phase5" / "lidar_corridor_tiles.json"))]
    grid = lidar_grid(tiles, county[1], county[0])
    dem_p = prod / "dem_3m.tif"
    if not dem_p.exists():
        s1rtc.write_grid(dem_p, mosaic_dem(tiles, grid), grid)
    print(f"3 m grid {grid[2]} over {len(tiles)} lidar tiles")

    fc = json.load(open(store / "phase5" / "nhd_barren_full.geojson"))
    line = river_line(fc, grid[0])
    from pyproj import Transformer
    from shapely.geometry import shape
    from shapely.ops import transform
    aoi = transform(Transformer.from_crs(4326, grid[0], always_xy=True).transform,
                    shape(json.load(open(cfg["paths"]["testbed"] / "boundary.geojson"))))
    inside = line.intersection(aoi)
    pts = [p for g in getattr(inside, "geoms", [inside]) for p in (g.coords[0], g.coords[-1])]
    ks = chainage_of(line, np.array(pts)) / 1000
    k_lo, k_hi = float(ks.min()), float(ks.max())

    ids = {"bg": p1["calibration_gauge"], "up": p6["upstream_gauge"], "down": p6["downstream_gauge"]}
    info = gauges.fetch_sites_by_id(list(ids.values()))
    from rasterio.warp import transform as wtransform
    pos = {}
    for k, sid in ids.items():
        (x_,), (y_,) = wtransform("EPSG:4326", grid[0], [float(info[sid]["dec_long_va"])],
                                  [float(info[sid]["dec_lat_va"])])
        pos[k] = float(chainage_of(line, np.array([[x_, y_]]))[0]) / 1000
    alt = {k: float(info[sid]["alt_va"]) for k, sid in ids.items()}

    # river surface at the Bowling Green gauge (lidar survey day)
    from shapely.geometry import Point
    gx, gy = line.interpolate(pos["bg"] * 1000).coords[0]
    gwin = window_for(Point(gx, gy), grid, 1500)
    gsub = subgrid(grid, gwin)
    with rasterio.open(dem_p) as src:
        gdem = src.read(1, window=gwin)
    gch = fm.channel_from_nhd(fc, gsub, widen_px=3) & np.isfinite(gdem)
    gsurf = fm.river_surface(gdem, gch, window_px=11)
    grr, gcc = s1rtc.gauge_pixel(float(info[ids["bg"]]["dec_long_va"]), float(info[ids["bg"]]["dec_lat_va"]), gsub)
    cy, cx = np.nonzero(np.isfinite(gsurf))
    k0 = int(np.argmin(np.hypot(cy - grr, cx - gcc)))
    z_bg = float(np.nanmedian(gsurf[s1rtc.reach_mask(int(cy[k0]), int(cx[k0]), gsub, 60) & np.isfinite(gsurf)]))

    iv = {k: tb.gauge_iv(sid, cfg["start"], cache=store / f"iv_{sid}.csv") for k, sid in ids.items()}
    rel = {k: rise_relation(iv["bg"], iv[k], alt["bg"], alt[k], z_bg, p6["fit_min_bg_ft"]) for k in ("up", "down")}

    # Sentinel-1 inputs (30 m county grid)
    lc_all = s1rtc.read_grid(anc / "worldcover_2021.tif")
    cut = float(pd.read_csv(cfg["paths"]["outputs"] / "phase2" / "per_pass.csv").loo_db.median())
    passes = pd.read_csv(store / "high_water_passes.csv")
    sar = []
    for r in passes.itertuples():
        stem = store / "s1" / f"{r.date}_T{int(r.track):03d}"
        sar.append({"date": r.date, "rise": (getattr(r, f"stage_{ids['bg']}_ft") + alt["bg"]) * FT - z_bg,
                    "wet": np.nan_to_num(s1rtc.read_grid(Path(f"{stem}_VV_db.tif")), nan=99) < cut,
                    "valid": s1rtc.read_grid(Path(f"{stem}_valid.tif")) == 1})
    offsets = np.round(np.arange(-3.0, 1.51, 0.1), 2)

    # output raster for the per-pixel level
    lvl_p = prod / "level_3m.tif"
    with rasterio.open(dem_p) as src:
        prof = src.profile
    prof.update(dtype="float32", nodata=np.nan, compress="deflate", tiled=True, blockxsize=512, blockysize=512,
                SPARSE_OK=True, BIGTIFF="IF_SAFER")
    if not lvl_p.exists():
        with rasterio.open(lvl_p, "w", **prof):
            pass

    edges = np.arange(k_lo, k_hi + 1e-6, p6["segment_km"])
    if k_hi - edges[-1] > .5:
        edges = np.append(edges, k_hi)
    else:
        edges[-1] = k_hi
    segs, counts, hists = [], [], []
    for i, (s0, s1) in enumerate(zip(edges[:-1], edges[1:])):
        seg_line = substring(line, s0 * 1000, s1 * 1000)
        win = window_for(seg_line, grid, 2300)
        sub = subgrid(grid, win)
        cache = prod / f"segment_{i:02d}_{s0:.1f}_{s1:.1f}.npz"
        mid = (s0 + s1) / 2
        meta = {"segment": i, "river_km_from": round(s0, 2), "river_km_to": round(s1, 2),
                "km_from_gauge": round(mid - pos["bg"], 1),
                "window": [int(win.col_off), int(win.row_off), int(win.width), int(win.height)]}
        if cache.exists():                         # finished in an earlier run
            z = np.load(cache)
            counts.append(z["counts"])
            hists.append(z["hist"])
            segs.append(meta | {"land_px": int(z["land_px"]), "open_field_cells": int(z["dom"])})
            print(f"  segment {i}: cached")
            continue
        with rasterio.open(dem_p) as src:
            dem = src.read(1, window=win)
        channel = fm.channel_from_nhd(fc, sub, widen_px=3) & np.isfinite(dem)
        lvl, _ = segment_levels(dem, channel, line, s0, s1, sub)
        with rasterio.open(lvl_p, "r+") as dst:
            cur = dst.read(1, window=win)
            fill = np.isfinite(lvl)
            cur[fill] = lvl[fill]
            dst.write(cur, 1, window=win)
        own_land = np.isfinite(lvl) & ~channel
        h, _ = np.histogram(lvl[own_land], bins=LEVEL_BINS)
        hists.append(h)
        lc = crop_coarse(lc_all, sub, county, 0)
        nr, nc = lvl.shape[0] // FACTOR, lvl.shape[1] // FACTOR
        blk = lvl[:nr * FACTOR, :nc * FACTOR].reshape(nr, FACTOR, nc, FACTOR)
        own30 = np.mean(np.isfinite(blk), axis=(1, 3)) >= .5
        lmin = np.nanmin(blk, axis=(1, 3))
        dom = np.isin(lc, (30, 40)) & own30 & (lmin < 10)
        # A 30 m cell is wet when >= half its 100 sub-pixels are below the level, i.e. when its
        # 50th-lowest sub-pixel level is below it: compute that once, then compare.
        q50 = np.partition(np.where(np.isfinite(blk), blk, np.inf).transpose(0, 2, 1, 3)
                           .reshape(nr, nc, FACTOR * FACTOR), FACTOR * FACTOR // 2 - 1,
                           axis=-1)[..., FACTOR * FACTOR // 2 - 1]
        c = np.zeros((len(offsets), len(sar), 3), int)
        for j, sv in enumerate(sar):
            wet = crop_coarse(sv["wet"], sub, county, False)
            valid = crop_coarse(sv["valid"], sub, county, False) & dom
            for k, o in enumerate(offsets):
                c[k, j] = s1rtc.confusion(q50 < sv["rise"] + o, wet, valid)
        counts.append(c)
        np.savez(cache, counts=c, hist=h, land_px=int(own_land.sum()), dom=int(dom.sum()))
        segs.append(meta | {"land_px": int(own_land.sum()), "open_field_cells": int(dom.sum())})
        print(f"  segment {i}: river km {s0:.1f}-{s1:.1f} ({mid - pos['bg']:+.1f} km from the gauge), "
              f"window {win.width}x{win.height}, open-field cells {dom.sum()}")
    counts = np.array(counts)                      # seg x offset x pass x 3
    np.save(prod / "calibration_counts.npy", counts)
    np.save(prod / "level_histograms.npy", np.array(hists))

    f1 = lambda c: s1rtc.scores(*c)[0]  # noqa: E731
    n_off, n_pass = len(offsets), len(sar)
    g_best = offsets[int(np.nanargmax([f1(counts[:, k].sum((0, 1))) for k in range(n_off)]))]
    seg_best = []
    for i in range(len(segs)):
        n_sar = counts[i, 0, :, 0].sum() + counts[i, 0, :, 2].sum()
        fs = [f1(counts[i, k].sum(0)) for k in range(n_off)]
        seg_best.append(float(offsets[int(np.nanargmax(fs))]) if n_sar >= p6["min_sar_cells"] and
                        np.isfinite(np.nanmax(fs)) else float(g_best))
    rows = []
    for i, sg in enumerate(segs):
        cg, cs = np.zeros(3, int), np.zeros(3, int)
        for j in range(n_pass):
            keep = [q for q in range(n_pass) if q != j]
            og = int(np.nanargmax([f1(counts[:, k, keep].sum((0, 1))) for k in range(n_off)]))
            fs = [f1(counts[i, k, keep].sum(0)) for k in range(n_off)]
            os_ = int(np.nanargmax(fs)) if np.isfinite(np.nanmax(fs)) and \
                counts[i, 0, keep, 0].sum() + counts[i, 0, keep, 2].sum() >= p6["min_sar_cells"] else og
            cg += counts[i, og, j]
            cs += counts[i, os_, j]
        rows.append(sg | {"sar_water_cells": int(counts[i, 0, :, 0].sum() + counts[i, 0, :, 2].sum()),
                          "offset_one_m": float(g_best), "f1_one_offset_loo": f1(cg),
                          "offset_segment_m": seg_best[i], "f1_segment_offset_loo": f1(cs)})
    segdf = pd.DataFrame(rows)
    segdf.drop(columns=["window"]).to_csv(out / "segments.csv", index=False)

    # daily flooded area along the whole river
    daily = pd.read_csv(cfg["paths"]["testbed"] / f"gauge_{ids['bg']}.csv", parse_dates=["date"]).dropna(
        subset=["stage_max_ft"])
    daily["bg_rise_m"] = (daily.stage_max_ft + alt["bg"]) * FT - z_bg
    cum = np.cumsum(np.array(hists), axis=1)
    def area(r):
        tot_ = 0
        for i in range(len(segs)):
            k = np.searchsorted(LEVEL_BINS, r + seg_best[i]) - 1
            tot_ += cum[i, min(max(k, -1), cum.shape[1] - 1)] if k >= 0 else 0
        return tot_ * FINE * FINE / 1e6
    daily["flooded_km2"] = [area(r) for r in daily.bg_rise_m]
    daily[["date", "stage_max_ft", "bg_rise_m", "flooded_km2"]].to_csv(out / "daily_flooded_area.csv", index=False)

    # 3 m flood maps for the three highest days (one per month)
    picks, seen = [], set()
    for r in daily.sort_values("stage_max_ft", ascending=False).itertuples():
        if r.date.strftime("%Y-%m") not in seen:
            picks.append(r)
            seen.add(r.date.strftime("%Y-%m"))
        if len(picks) == 3:
            break
    maps = []
    from rasterio.windows import Window
    for r in picks:
        mp = prod / f"wet_3m_{r.date:%Y-%m-%d}.tif"
        pr = prof | {"dtype": "uint8", "nodata": 0}
        with rasterio.open(mp, "w", **pr):
            pass
        for i, sg in enumerate(segs):
            win = Window(*sg["window"])
            with rasterio.open(lvl_p) as src:
                lv = src.read(1, window=win)
            own = np.isfinite(lv)
            with rasterio.open(mp, "r+") as dst:
                cur = dst.read(1, window=win)
                seg_mask = own & (lv < r.bg_rise_m + seg_best[i])
                cur[own] = np.where(seg_mask[own], 1, cur[own])
                dst.write(cur, 1, window=win)
        maps.append((r, mp))

    def fmt_rel(k):
        return (f"rise = {rel[k]['a']:+.2f} + {rel[k]['b']:.2f} x Bowling Green (r {rel[k]['corr']:.2f}, "
                f"rmse {rel[k]['rmse_m']:.2f} m)")
    c_one = sum(counts[i, list(offsets).index(g_best)].sum(0) for i in range(len(segs)))
    c_seg = sum(counts[i, list(offsets).index(seg_best[i])].sum(0) for i in range(len(segs)))
    lines = [f"Lidar corridor: {len(tiles)} USGS 3DEP 1 m tiles at 3 m; Barren River in the county: river km "
             f"{k_lo:.1f}-{k_hi:.1f} on the NHD line ({k_hi - k_lo:.1f} km), {len(segs)} segments of "
             f"~{p6['segment_km']} km",
             f"Lidar river surface at the Bowling Green gauge: {z_bg:.2f} m NAVD88 (river km {pos['bg']:.1f})", "",
             "Why other gauges cannot set the rise along the river (hours with Bowling Green >= "
             f"{p6['fit_min_bg_ft']} ft):",
             f"  upstream {ids['up']} (river km {pos['up']:.1f}, below Barren River Lake dam): {fmt_rel('up')}",
             f"  downstream {ids['down']} (Green River at Woodbury): {fmt_rel('down')}", "",
             f"One offset for the whole river: {g_best:+.1f} m; pooled F1 vs Sentinel-1 on open fields "
             f"{f1(c_one):.2f}",
             f"Offset per segment (>= {p6['min_sar_cells']} Sentinel-1 water cells, else the single offset): "
             f"pooled F1 {f1(c_seg):.2f} (in-sample)", "",
             "Per segment, leave-one-pass-out F1 (one offset | own offset):"]
    for r in rows:
        lines.append(f"  km {r['river_km_from']:6.1f}-{r['river_km_to']:6.1f} ({r['km_from_gauge']:+6.1f} from gauge) "
                     f"| SAR water {r['sar_water_cells']:5d} | {r['f1_one_offset_loo']:.2f} | "
                     f"{r['f1_segment_offset_loo']:.2f} (offset {r['offset_segment_m']:+.1f} m)")
    lines += ["", f"Days since 2016 with > 1 km2 flooded along the river: {(daily.flooded_km2 > 1).sum()}; maximum "
              f"{daily.flooded_km2.max():.1f} km2 on {daily.loc[daily.flooded_km2.idxmax(), 'date']:%Y-%m-%d}",
              "3 m flood maps: " + ", ".join(f"{r.date:%Y-%m-%d} ({r.stage_max_ft:.1f} ft, {r.flooded_km2:.1f} km2)"
                                            for r, _ in maps)]
    (out / "summary.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    plot(daily, segdf, maps, dem_p, out / "daily_maps_county.png")


def plot(daily, segdf, maps, dem_p, path):
    import matplotlib
    import rasterio
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import ListedColormap
    from rasterio.enums import Resampling

    fig = plt.figure(figsize=(22, 12), constrained_layout=True)
    gs = fig.add_gridspec(2, 3)
    a = fig.add_subplot(gs[0, :2])
    a.plot(daily.date, daily.flooded_km2, lw=.8)
    a.set_ylabel("flooded area outside the river (km²)")
    a.set_title("Daily flood extent along the Barren River through Warren County (gauge + 1 m lidar)")
    b = fig.add_subplot(gs[0, 2])
    x = segdf.km_from_gauge
    b.plot(x, segdf.f1_one_offset_loo, "o-", label="one offset for the river")
    b.plot(x, segdf.f1_segment_offset_loo, "s-", label="offset per segment")
    b.axvline(0, color="grey", ls=":")
    b.set_xlabel("river km from the Bowling Green gauge (− upstream, + downstream)")
    b.set_ylabel("held-out F1 vs Sentinel-1 (open fields)")
    b.legend()
    with rasterio.open(dem_p) as src:
        f = 10
        dem = src.read(1, out_shape=(src.height // f, src.width // f), resampling=Resampling.average)
    for i, (r, p) in enumerate(maps):
        ax = fig.add_subplot(gs[1, i])
        ax.imshow(dem, cmap="gray", vmin=np.nanpercentile(dem, 2), vmax=np.nanpercentile(dem, 98))
        with rasterio.open(p) as src:
            w = src.read(1, out_shape=(src.height // f, src.width // f), resampling=Resampling.average,
                         masked=False).astype(float)
        w[~(w > 0)] = np.nan                        # any flooded sub-pixel in the 30 m display cell
        ax.imshow(w, cmap=ListedColormap(["#1f77b4"]), interpolation="nearest")
        ax.set_title(f"{r.date:%d %b %Y}: {r.stage_max_ft:.1f} ft, {r.flooded_km2:.1f} km²")
        ax.set_axis_off()
    fig.savefig(path, dpi=90)


if __name__ == "__main__":
    main()
