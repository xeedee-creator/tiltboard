# FITS preview configuration (v2.9.0)

> **Status: internal / historical.** This document and `fits_config.json` were
> used to debug and fine-tune the `.fit` / `.fits` preview pipeline during the
> internal **2.9.0 fork** (which is not distributed). Tiltboard **3.0.0** keeps
> only the tuned base FIT(S) workflow — Bayer demosaic, hot-pixel fix, asinh
> stretch — with **no config knobs**, so this file is not needed on a 3.0.0
> install. The tuning knobs may come back in a later release, or as a standalone
> FITS plugin with its own `fits_config.json` for fine tuning. Kept here as a
> record of the working baseline and what each knob did.

Extra config file for `.fit` / `.fits` astronomy previews.
All `fits_*` parameters moved out of `config.json` into this side file so the
main config stays clean for board/server tuning.

- Location: `tiltboard/fits_config.json` (next to `config.json`)
- If the file is missing, the app writes it out with the working baseline below
- If a `fits_*` key still sits in `config.json` (old install), `fits_config.json`
  wins per key and the server logs which keys are superseded
- Pipeline code stays in `app.py` for this version; the unsuccessful algorithm
  variants get cleaned out to a backup fork in the next release

## After editing the file

1. **Restart the server** (config is loaded once at import)
2. **Delete the render cache** so images re-render: `tiltboard/_cache/fits/*.png`
   (also `_cache/fit/` for the `.fit` extension)

## Parameters (working baseline = v2.9.0 release-test set)

| Key                 | Type        | Baseline  | Meaning                                                                                                                                          |
| ------------------- | ----------- | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `fits_stretch`      | string      | `"asinh"` | Tone curve: `auto` (log for bias-detected, asinh otherwise), `asinh`, `log`, `linear`                                                            |
| `fits_asinh_alpha`  | number      | `50`      | arcsinh strength `asinh(a*u)/asinh(a)`; larger lifts faint nebulosity harder                                                                     |
| `fits_contrast`     | number 0..1 | `0`       | Post-stretch S-curve contrast; `0` = identity/off (default off on request), `1` = strongest midtone punch                                        |
| `fits_color_boost`  | number 0..2 | `1`       | Saturation lift `c' = luma + (1+b)*(c-luma)`; `0` = colors untouched                                                                             |
| `fits_green_boost`  | number      | `0.95`    | Green/violet balance; `1.0` = auto-balanced, `1.5` = 50% more green, `0.5` = half green                                                          |
| `fits_green_cap`    | number      | `0`       | Caps excess green channel; `0` = off                                                                                                             |
| `fits_denoise`      | number      | `0`       | Stage-2 thresholded median; `0` = off, positive = deviation gate in byte levels (destructive on 12-bit data - keep 0)                            |
| `fits_float_median` | 0/1         | `0`       | Pre-stretch 3x3 median per channel on 16-bit planes (cosmetic correction); `1` adds fine noise on this data                                      |
| `fits_median`       | 0/1         | `0`       | 3x3 median on stretched display bytes (order statistic, 3 channels together); `0` = off                                                          |
| `fits_med_subtract` | 0/1         | `1`       | Per-channel sky-median subtraction in linear signal space before stretch (kills the green cast at its source); `1` = on, `0` = off               |
| `fits_smooth`       | number      | `0.55`    | Hat-kernel smoothing strength; `0` = off                                                                                                         |
| `fits_grain_smooth` | number      | `64`      | Value-gated 3x3 box mean over display bytes; `0` = off, positive = gate width in byte levels (1 = dead-flat only, 24-32 balanced, 64 aggressive) |
| `fits_wide5`        | 0/1         | `0`       | 5x5 wide smoothing variant; only effective on the full-res fast path                                                                             |
| `fits_black_point`  | number 0..1 | `0.55`    | Quantile over the 4096-sample pool that becomes pure black; `0.5` = median, higher kills gray sky, `1.0` = pool max. Useful range ~0.7-0.95      |

## Example

```json
{
  "fits_stretch": "asinh",
  "fits_asinh_alpha": 50,
  "fits_contrast": 0,
  "fits_color_boost": 1,
  "fits_green_boost": 0.95,
  "fits_green_cap": 0,
  "fits_denoise": 0,
  "fits_float_median": 0,
  "fits_median": 0,
  "fits_med_subtract": 1,
  "fits_smooth": 0.55,
  "fits_grain_smooth": 64,
  "fits_wide5": 0,
  "fits_black_point": 0.55
}
```