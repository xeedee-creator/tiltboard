"""tb_fits - Tiltboard plugin: numpy-accelerated FITS render fast path.

SUPPORTS: .fit / .fits. The core (_fits_rasterize) keeps the full pure-python
pipeline; when numpy is importable it delegates the whole Bayer branch here via
bayer_np(...) - same math, same pass order, same endpoints, only the 8M-pixel
python loops become array ops. Any exception in here falls through to the
untouched slow path in core, so a numpy quirk can never break a render.

Zero-dependency contract: numpy is only touched inside bayer_np (the core
already found numpy before calling in), and the whole module only loads when a
.fit/.fits file is previewed.

The two core helpers this path finishes with - _fits_poststretch (saturation
lift) and _fits_sky_smooth (grain smoothing) - stay in app.py because the
pure-python path uses them too; the core passes them in as hooks.
"""

SUPPORTS = [".fit", ".fits"]

def _dbg_detector(np, vals, nax1, nax2, w2, h2, xoff, yoff, map_a, map_b, seam_blk, lo0, med0, hi0, flat, npix, idx_s):
    A = flat.reshape(h2, w2, 3)
    hi_ = np.maximum(np.maximum(A[..., 0], A[..., 1]), A[..., 2])
    lo2_ = (A[..., 0] + A[..., 1] + A[..., 2]) - hi_ - np.minimum(np.minimum(A[..., 0], A[..., 1]), A[..., 2])
    cand = (lo2_ < 8.0) & (hi_ > 64.0)
    dom_ = np.argmax(A, axis=2)
    if not cand.any():
        return None, None, None, None, None, cand, hi_, A, None, None
    PA = np.pad(A, ((1, 1), (1, 1), (0, 0)), mode="edge")
    domc = dom_.astype(np.int32)
    IMAX = np.iinfo(np.int32).max
    L = np.where(cand, np.arange(npix, dtype=np.int32).reshape(h2, w2), IMAX)
    # ---- v2.8.0r5b: two-phase labeling. The old 10-iteration min-propagation only reached 10 hops, so a star core wider than that never converged: its root label stopped 10 px inside the blob and the bincounted sizes undercounted - the core split into fragments that all looked like <=8px components and got WRONGLY ACCEPTED (the r5 global-diff culprit). Phase 1 propagates only BOUNDARY pixels (those with a same-channel 8-neighbour candidate) until no change - interior pixels of a blob keep their own index and need no iteration; phase 2 resolves each boundary pixel's root by pointer-jumping over the label array itself (L[p] = L[L[p]] until stable), which converges in O(log) rounds regardless of chain length - no fixed hop budget anymore ----
    B = np.zeros((h2, w2), dtype=bool)
    for sy in (-1, 0, 1):
        for sx in (-1, 0, 1):
            if sy == 0 and sx == 0: continue
            ys0 = max(0, -sy); ye0 = h2 + min(0, -sy); xs0 = max(0, -sx); xe0 = w2 + min(0, -sx)
            ys1 = ys0 + sy; ye1 = ye0 + sy; xs1 = xs0 + sx; xe1 = xe0 + sx
            same = (domc[ys1:ye1, xs1:xe1] == domc[ys0:ye0, xs0:xe0]) & (L[ys0:ye0, xs0:xe0] < IMAX)
            B[ys1:ye1, xs1:xe1] |= same
    _p1r = 0
    for _p1r in range(1, 65):   # phase 1: boundary-only min-propagation; accepted clusters (<=8px) converge in <=7 rounds, the cap only guards pathological rings
        Ln = L.copy()
        for sy in (-1, 0, 1):
            for sx in (-1, 0, 1):
                if sy == 0 and sx == 0: continue
                ys0 = max(0, -sy); ye0 = h2 + min(0, -sy); xs0 = max(0, -sx); xe0 = w2 + min(0, -sx)
                ys1 = ys0 + sy; ye1 = ye0 + sy; xs1 = xs0 + sx; xe1 = xe0 + sx
                nb = L[ys0:ye0, xs0:xe0]
                same = (domc[ys1:ye1, xs1:xe1] == domc[ys0:ye0, xs0:xe0]) & (nb < IMAX) & B[ys1:ye1, xs1:xe1]
                Ln[ys1:ye1, xs1:xe1] = np.minimum(Ln[ys1:ye1, xs1:xe1], np.where(same, nb, Ln[ys1:ye1, xs1:xe1]))
        if (Ln == L).all(): break
        L = Ln
    _p2r = 0
    for _p2r in range(1, 33):   # phase 2: pointer-jump the label array - each round doubles the resolved chain length (L[p] <- min(L[p], L[L[p]])), 32 rounds resolve chains up to 2^32 px; a pixel whose label is already a root (L[L[p]]==L[p]) is done
        Lj = L.ravel()
        safe = np.where(Lj < IMAX, Lj, 0)   # non-candidates carry IMAX - clamp the gather index so Lj[Lj] stays in bounds
        L2 = np.where(Lj < IMAX, np.minimum(Lj, Lj[safe]), IMAX).reshape(h2, w2)
        if (L2 == L).all(): break
        L = L2
    seeds = np.where(cand, L, -1)   # each pixel's seed index; a pixel equal to its own seed is a component root
    roots = np.unique(seeds[cand])   # ascending = row-major seed order, same as the BFS visited order
    sizes = np.bincount(np.where(cand, L, 0).ravel(), minlength=npix + 1)   # sizes[p>0] = members whose seed is p; index 0 = non-candidates, ignored
    flat_i = np.arange(npix, dtype=np.int32).reshape(h2, w2)
    is_root = (seeds == flat_i) & cand
    root_y, root_x = np.nonzero(is_root)
    root_flat = root_y * w2 + root_x
    root_ok = (sizes[root_flat] <= 8)   # v2.8.0: old BFS stopped growing at 8 members - anything bigger is a star/gradient, not a hot-pixel cluster
    big = sizes[root_flat] > 4
    if big.any():   # v2.8.0r4 flatness gate only for 5-8 px groups - a 2-4 px group with a big spread is unequal hot pixels (the user's R maps), not a star gradient; diag on 0083.fits: 91833 rejects were ALL spread>=24, mostly size-2 R pairs at 1000+ ADU. r5: vectorized per-component min/max via sort+reduceat (was a full-array scan per root - 31s)
        hf = hi_.ravel(); sflat = seeds.ravel()
        sel = cand.ravel()
        comp = sflat[sel]; hv = hf[sel]
        order = np.argsort(comp, kind='stable')
        comp_s = comp[order]; hv_s = hv[order]
        bnd = np.flatnonzero(np.r_[True, comp_s[1:] != comp_s[:-1]])
        spread = np.zeros(npix, dtype=hi_.dtype)
        spread[comp_s[bnd]] = np.maximum.reduceat(hv_s, bnd) - np.minimum.reduceat(hv_s, bnd)
        root_ok[big] &= spread[root_flat[big]] < 24.0
    acc = np.isin(L.ravel(), root_flat[root_ok]) & cand.ravel()   # EVERY member of an accepted component is replaced (BFS semantics) - marking only the root left ~half the cluster untouched and shifted the pool refit
    acc = acc.reshape(h2, w2)
    Aflat = A.reshape(npix, 3)
    accf = acc.ravel()
    nb_sum = np.zeros((h2, w2, 3)); nb_cnt = np.zeros((h2, w2), dtype=np.int32)
    notacc = (~acc).astype(PA.dtype)   # r5d: sibling values must leave the SUM too, not just the count - the twin skips cid>=0 neighbours entirely and never adds the centre's own slot; leaking the spike value into the sum while subtracting it from n was the r5 global-diff culprit (pool refit shifted)
    for sy in (-1, 0, 1):   # 3x3 window sums of the ORIGINAL planes (double-buffered by construction, no already-replaced value leaks into a neighbour's window), accepted siblings masked out of both sum and count
        for sx in (-1, 0, 1):
            if sy == 0 and sx == 0: continue
            ys0 = max(0, -sy); ye0 = h2 + min(0, -sy)   # source region = target shifted by -s (same convention as the label loop above)
            xs0 = max(0, -sx); xe0 = w2 + min(0, -sx)
            ys1 = ys0 + sy; ye1 = ye0 + sy               # target region
            xs1 = xs0 + sx; xe1 = xe0 + sx
            nb_sum[ys1:ye1, xs1:xe1] += PA[1+ys0:1+ye0, 1+xs0:1+xe0] * notacc[ys0:ye0, xs0:xe0, None]
            nb_cnt[ys1:ye1, xs1:xe1] += acc[ys0:ye0, xs0:xe0]
    n = 8 - nb_cnt   # in-bounds non-sibling neighbours EXCLUDING the centre (twin's `if dy or dx` skips it) - the r4 corner guard (n=0 -> keep own value) falls out as "skip where n<=0"
    idx = np.nonzero(accf & (n.ravel() > 0))[0]
    if len(idx):   # AVG replacement: neighbours read from the ORIGINAL PA planes, accepted siblings excluded
        Aflat[idx] = nb_sum.reshape(npix, 3)[idx] / n.ravel()[idx, None]
    # replacements read the ORIGINAL PA planes and only accepted positions are written - double-buffered by construction, no already-replaced value leaks into a neighbour's window
    return acc, sizes, root_flat, root_ok, big, cand, hi_, A, L, seeds


def bayer_np(np, vals, nax1, nax2, w2, h2, xoff, yoff, map_a, map_b, seam_blk, lo0, med0, hi0, dst, poststretch=None, sky_smooth=None):
    """v2.8rc5: numpy-accelerated twin of the Bayer branch inside _fits_rasterize - SAME math, SAME pass order, SAME endpoints, only the 8M-pixel python loops become array ops (the whole render drops from ~5min to seconds).

    Fidelity contract with the slow path: upper-middle-of-sorted medians (len//2) everywhere instead of np.median, the same stride max(1, npix//4096) sampling, the same clamped-edge 3x3 windows, the same byte_of curve formulas - so a given frame renders byte-identical (modulo float reassociation) whichever path ran. The call site wraps this in try/except and falls through on ANY exception, so a numpy quirk can never break a render that the slow path already proved works."""
    from PIL import Image    # lazy on purpose - same zero-dependency contract as the slow path's own import (file_preview=0 imports nothing)
    V = np.asarray(vals, dtype=np.float64).reshape(nax2, nax1)    # vals arrives as one flat decoded list - plane() indexes it as the full sensor grid
    npix = w2 * h2

    def plane(off):
        r0 = yoff + off // nax1
        c0 = xoff + off % nax1
        return V[r0:r0 + 2 * h2:2, c0:c0 + 2 * w2:2]

    # ---- demosaic (seam split identical: columns >= seam_blk take the row-flipped map_b) ----
    R = plane(map_a[0]); G = (plane(map_a[1]) + plane(map_a[3])) * 0.5; B = plane(map_a[2])
    if map_b is not None:
        cols = np.arange(w2)[None, :]
        R = np.where(cols < seam_blk, R, plane(map_b[0]))
        G = np.where(cols < seam_blk, G, (plane(map_b[1]) + plane(map_b[3])) * 0.5)
        B = np.where(cols < seam_blk, B, plane(map_b[2]))
    rgb = np.stack((R, G, B), axis=-1)

    sst = max(1, npix // 4096)
    idx_s = np.arange(0, npix, sst)
    raw_samp = [rgb.reshape(npix, 3)[idx_s, ch] for ch in range(3)]   # pre-subtract sample per channel - the smooth's noise calibration must read this, not the floored planes

    # ---- msub: per-channel sky median subtracted in linear space, floored at zero ----
    msub_on = True   # v2.8.0: always on (validated)
    if msub_on:
        flat = rgb.reshape(npix, 3)
        samp = flat[idx_s]
        for ch in range(3):
            med_c = np.sort(samp[:, ch])[len(samp) // 2]
            flat[:, ch] = np.maximum(flat[:, ch] - med_c, 0.0)
        # gtail/gboost: one top-100 median per channel of the post-subtract residuals, auto violet/green balance (re-sampled AFTER the floor - the slow path reads rgb_f here, not the pre-subtract draw)
        psamp = flat[idx_s]
        gtail = []
        for ch in range(3):
            t_all = np.sort(psamp[:, ch])
            tail = t_all[-100:] if len(t_all) >= 3 else t_all
            gtail.append(tail[len(tail) // 2])
        rb_mid = (gtail[0] + gtail[2]) * 0.5
        auto_g = (rb_mid / gtail[1]) if (gtail[1] > 1e-9 and rb_mid > 1e-9) else 1.0
        gboost = min(8.0, max(0.0, auto_g * 0.95))   # v2.8.0: validated auto violet/green balance x0.95
        if gboost != 1.0:
            flat[:, 1] *= gboost
        # ---- v2.8.0 hot-pixel one-pass detector (replaces the old fits_median3 / float-median idea): a hot pixel is a saturated single-channel spike - after demosaic one channel reads bright while the other two sit at the zero floor (his FF0000 / 00FF00 / 0000FF rule in display space). v2.8.0r2: the old isolation gate (all 8 neighbours dark) only ever fixed the OUTERmost member of a touching cluster, leaving the R/G/B "maps" half-cleaned - candidacy now has NO isolation requirement, candidates are grouped into 8-connected components and a component is accepted only when COMPACT (<=8 px) and FLAT-TOPPED (max-min of the bright channel inside it < 24 ADU): star cores have gradients and are bigger, so they survive untouched. Each accepted pixel is replaced by the average of its 8 neighbours from the ORIGINAL planes, EXCLUDING other members of the same component (3x3 block falls back to the plain 8-neighbour average). Runs BEFORE the pool refit so the mapper endpoints follow the cleaned data. Gates are ADU thresholds in this linear signal space. Numpy twin of the slow-path loop - same gates, same replacement ----
        if w2 >= 3 and h2 >= 3:
            A = flat.reshape(h2, w2, 3)   # flat is a view of the demosaic output - writes land in rgb itself, no second buffer needed
            hi_ = np.maximum(np.maximum(A[..., 0], A[..., 1]), A[..., 2])
            lo2_ = (A[..., 0] + A[..., 1] + A[..., 2]) - hi_ - np.minimum(np.minimum(A[..., 0], A[..., 1]), A[..., 2])   # second-largest of the three channels without a sort
            cand = (lo2_ < 8.0) & (hi_ > 64.0)   # two channels at the zero floor AND one clear spike - no isolation gate any more, clusters qualify as candidates too
            dom_ = np.argmax(A, axis=2)   # v2.8.0r3: dominant channel per pixel - components only link SAME-channel candidates, so touching R/G/B maps stay separate groups instead of merging into one rejectable blob
            if cand.any():
                PA = np.pad(A, ((1, 1), (1, 1), (0, 0)), mode="edge")
                # ---- v2.8.0r5: numpy label propagation replaces the per-seed python BFS - same components (same-channel 8-connected candidates, row-major seed order irrelevant since the gates are order-independent), only the grouping becomes array ops ----
                acc, sizes, root_flat, root_ok, big, cand, hi_, A, L, seeds = _dbg_detector(np, vals, nax1, nax2, w2, h2, xoff, yoff, map_a, map_b, seam_blk, lo0, med0, hi0, flat, npix, idx_s)
        # pool refit: mapper endpoints follow the post-subtract data (median black point, R/B-only top-100 white point)
        ps = np.sort(flat[idx_s].ravel())
        med0 = ps[len(ps) // 2]
        rb = np.sort(flat[idx_s][:, [0, 2]].ravel())
        hi0 = rb[-100:][min(len(rb), 100) // 2]
        if hi0 <= med0: hi0 = ps[-1]
        lo0 = ps[0]
        _bp2 = ps[min(len(ps) - 1, max(0, int(0.55 * (len(ps) - 1))))]   # v2.8.0: validated 0.55 black-point quantile
        med0 = _bp2   # v2.8rc5: the dial value IS the black point at every position (0=max-pool -> sky reads pure 0, per his "1=top 4096 of black" spec)
        if hi0 <= med0: hi0 = med0 + 1.0   # ...and when the dial lands at/above the white point, raise the effective ceiling one ADU over it (this block owns med0/hi0 from here on, the caller's values never reach to8)

    # ---- smooth: linear-space edge-preserving (hat-kernel) blend before stretch ----
    _sm_v = 0.55   # v2.8.0: validated smooth strength (was fits_smooth knob)
    wide_on = False   # v2.8.0: wide5 off (was fits_wide5 knob)
    if _sm_v > 0:
        sig_max = 0.0
        for rs in raw_samp:
            if not len(rs): continue
            rs_s = np.sort(rs)
            m0 = rs_s[len(rs_s) // 2]
            dev = np.sort(np.abs(rs - m0))
            sig_max = max(sig_max, dev[len(dev) // 2] * 1.4826)
        s_eff = (sig_max if sig_max > 1e-9 else 1.0) * _sm_v
        if npix > 8_000_000 and w2 >= 8 and h2 >= 8:
            wq = (w2 - 4) // 4 + 1
            hq = (h2 - 4) // 4 + 1
            C = rgb[:4 * hq, :4 * wq].reshape(hq, 4, wq, 4, 3).sum(axis=(1, 3)) * 0.0625
        else:
            wq, hq = w2, h2
            C = rgb
        inv_s2 = 1.0 / (s_eff * s_eff)
        wr = 1
        P = np.pad(C, ((wr, wr), (wr, wr), (0, 0)), mode="edge")
        acc = np.zeros_like(C); wsum = np.zeros_like(C)
        for dy in range(-wr, wr + 1):
            for dx in range(-wr, wr + 1):
                if not (dy or dx): continue
                u = P[wr + dy:wr + dy + hq, wr + dx:wr + dx + wq]
                d = np.abs(C - u)
                wgt = np.where(d < s_eff, 1.0 - d * d * inv_s2, 0.0)
                acc += wgt * u; wsum += wgt
        C = (C + acc) / (1.0 + wsum)
    else:
        wq, hq = w2, h2

    # ---- to8: asinh-50 mapper, vectorized (v2.8.0: only the validated asinh curve remains) ----
    arr = C if _sm_v > 0 else rgb
    if hi0 == lo0:
        out8 = np.full((hq, wq), 127, dtype=np.uint8)
        out = np.repeat(out8[:, :, None], 3, axis=-1)
    else:
        u = (arr - med0) / (hi0 - med0)
        t = np.arcsinh(np.maximum(u, 0.0) * 50.0) / np.arcsinh(50.0)
        out = np.floor(t * 255.0 + 0.5)
        out = np.where(u <= 0.0, 0.0, out)
        out = np.clip(out, 0, 255).astype(np.uint8)

    buf8 = bytearray(np.ascontiguousarray(out).tobytes())
    if poststretch is not None: poststretch(buf8, wq, hq, 3)
    if sky_smooth is not None: sky_smooth(buf8, wq, hq, 64.0)   # v2.8.0: 64-ADU grain smoothing on the smoothed-grid exit (validated)
    im = Image.frombytes("RGB", (wq, hq), bytes(buf8))
    im.save(dst, "PNG")
    return True

