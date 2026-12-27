from pathlib import Path
import functools
import logging

import numpy as np
import pandas as pd

from utils.mzml_reader import iter_scans  # LCMSpector's streaming mzML reader

logger = logging.getLogger(__name__)

MZ_TOL_PPM = 20.0
RT_WINDOW_MIN = 0.5
MS_LEVEL = 1
MODELS_DIR = Path(__file__).resolve().parent.parent / "models"

GRADES = ["noise", "tailing", "fronting", "split", "flat_top",
          "broad", "jagged", "elevated", "sloped", "coeluting"]
FEATURE_COLS = ["apex_height", "area", "fwhm_min", "asymmetry", "snr",
                "baseline_level", "baseline_slope", "n_subpeaks", "n_points"]

_trapz = np.trapezoid if hasattr(np, "trapezoid") else np.trapz


@functools.lru_cache(maxsize=1)
def _load_models():
    try:
        import joblib
    except Exception as e:
        logger.warning("peak grading disabled: %s", e)
        return {}
    models = {}
    for g in GRADES:
        f = MODELS_DIR / f"{g}.joblib"
        if f.exists():
            try:
                models[g] = joblib.load(f)
            except Exception as e:
                logger.warning("could not load grade model %s: %s", g, e)
    if not models:
        logger.info("no grade models found in %s; grading will be skipped", MODELS_DIR)
    return models


def load_ms1(filepath):
    rts, mzs, ints = [], [], []
    for scan_time, _tic, ms_level, mz, inten in iter_scans(str(filepath)):
        if ms_level != MS_LEVEL:
            continue
        mz = np.asarray(mz)
        order = np.argsort(mz)  # searchsorted needs ascending m/z
        rts.append(float(scan_time))
        mzs.append(mz[order])
        ints.append(np.asarray(inten)[order])
    rts = np.asarray(rts, dtype=float)
    o = np.argsort(rts)
    return rts[o], [mzs[i] for i in o], [ints[i] for i in o]


def build_xic(rts, mzs, ints, mz, tol_ppm=MZ_TOL_PPM):
    tol = mz * tol_ppm * 1e-6
    lo, hi = mz - tol, mz + tol
    xic = np.empty(len(rts))
    for k in range(len(rts)):
        a = mzs[k]
        i0 = np.searchsorted(a, lo, "left")
        i1 = np.searchsorted(a, hi, "right")
        xic[k] = ints[k][i0:i1].sum()
    return xic


def peak_features(rt, xic, target_rt, rt_window=RT_WINDOW_MIN):
    win = (rt >= target_rt - rt_window) & (rt <= target_rt + rt_window)
    if win.sum() < 5:
        return None
    t, y = rt[win], xic[win]
    baseline = np.percentile(y, 10)
    yc = y - baseline
    apex_i = int(np.argmax(yc))
    apex = float(yc[apex_i])
    if apex <= 0:
        return None
    noise = np.std(y[y <= np.percentile(y, 25)])
    noise = max(noise, 0.001 * apex)
    half = apex / 2.0
    above = np.where(yc >= half)[0]
    if len(above) > 1:
        fwhm = float(t[above[-1]] - t[above[0]])
        left_w = float(t[apex_i] - t[above[0]])
        right_w = float(t[above[-1]] - t[apex_i])
        asymmetry = (right_w / left_w) if left_w > 0 else np.nan
    else:
        fwhm = 0.0
        asymmetry = np.nan
    from scipy.signal import find_peaks
    sub_peaks, _ = find_peaks(yc, height=apex * 0.2)
    return {
        "apex_height": apex,
        "area": float(_trapz(np.clip(yc, 0, None), t)),
        "fwhm_min": fwhm,
        "asymmetry": float(asymmetry) if np.isfinite(asymmetry) else np.nan,
        "snr": apex / noise,
        "baseline_level": float(baseline),
        "baseline_slope": float(np.polyfit(t, y, 1)[0]),
        "n_subpeaks": int(len(sub_peaks)),
        "n_points": int(win.sum()),
    }


def grade_compounds(filepath, compounds, scans=None):
    try:
        models = _load_models()
        if not models:
            return compounds
        rts, mzs, ints = scans if scans is not None else load_ms1(filepath)
        if len(rts) == 0:
            return compounds

        feats, targets = [], []
        for compound in compounds:
            for ion, info in compound.ions.items():
                rt = info.get("RT")
                if rt is None:
                    continue
                try:
                    xic = build_xic(rts, mzs, ints, float(ion))
                    f = peak_features(rts, xic, float(rt))
                except Exception as e:
                    logger.warning("grading features failed for m/z %s: %s", ion, e)
                    continue
                if f is not None:
                    feats.append(f)
                    targets.append(info)

        if feats:
            X = pd.DataFrame(feats)[FEATURE_COLS]
            preds = {g: np.clip(m.predict(X), 1, 5) for g, m in models.items()}
            for i, info in enumerate(targets):
                info["Quality Grades"] = {g: float(preds[g][i]) for g in models}
    except Exception as e:
        logger.error("peak grading failed (processing unaffected): %s", e)
    return compounds
