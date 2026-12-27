from pathlib import Path
import functools
import logging
import sys

import numpy as np
import pandas as pd

from utils.mzml_reader import iter_scans  # LCMSpector's streaming mzML reader

logger = logging.getLogger(__name__)

MZ_TOL_PPM = 20.0
RT_WINDOW_MIN = 0.5
APEX_RT_TOL_MIN = 0.1       # skip an ion if its 20 ppm apex is this far from the processing RT
SECONDS_SPAN_MIN = 180.0    # a run spanning more than this in RT units is treated as seconds
MS_LEVEL = 1

GRADES = ["noise", "tailing", "fronting", "split", "flat_top",
          "broad", "jagged", "elevated", "sloped", "coeluting"]
FEATURE_COLS = ["apex_height", "area", "fwhm_min", "asymmetry", "snr",
                "baseline_level", "baseline_slope", "n_subpeaks", "n_points"]

_trapz = np.trapezoid if hasattr(np, "trapezoid") else np.trapz


def _model_dirs():
    yield Path(__file__).resolve().parent.parent / "models"      # source / dev layout
    exe_dir = Path(sys.argv[0]).resolve().parent                 # packaged build (next to exe)
    yield exe_dir / "models"
    yield exe_dir / "lcmspector" / "models"


@functools.lru_cache(maxsize=1)
def _load_models():
    try:
        import joblib
    except Exception as e:
        logger.warning("peak grading disabled: %s", e)
        return {}
    for d in _model_dirs():
        if not any((d / f"{g}.joblib").exists() for g in GRADES):
            continue
        models = {}
        for g in GRADES:
            f = d / f"{g}.joblib"
            if f.exists():
                try:
                    models[g] = joblib.load(f)
                except Exception as e:
                    logger.warning("could not load grade model %s: %s", g, e)
        if models:
            return models
    logger.info("no grade models found; grading will be skipped")
    return {}


def _rt_to_minutes(rts):
    # iter_scans returns raw scan times without unit conversion; normalize seconds to minutes
    if len(rts) > 1 and (rts[-1] - rts[0]) > SECONDS_SPAN_MIN:
        return 1.0 / 60.0
    return 1.0


def build_xics(filepath, target_mzs, tol_ppm=MZ_TOL_PPM):
    # one streaming pass: keep only the XIC intensities and retention times, not the raw spectra
    tm = np.asarray(target_mzs, dtype=float)
    tol = tm * tol_ppm * 1e-6
    los, his = tm - tol, tm + tol
    rts, cols = [], []
    for scan_time, _tic, ms_level, mz, inten in iter_scans(str(filepath)):
        if ms_level != MS_LEVEL:
            continue
        mz = np.asarray(mz)
        order = np.argsort(mz)  # searchsorted needs ascending m/z
        mz = mz[order]
        csum = np.concatenate(([0.0], np.cumsum(np.asarray(inten)[order])))
        lo_idx = np.searchsorted(mz, los, side="left")
        hi_idx = np.searchsorted(mz, his, side="right")
        cols.append(csum[hi_idx] - csum[lo_idx])
        rts.append(float(scan_time))
    if not rts:
        return np.empty(0), np.empty((0, len(tm)))
    rts = np.asarray(rts, dtype=float)
    o = np.argsort(rts)
    return rts[o], np.asarray(cols)[o]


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
    if abs(t[apex_i] - target_rt) > APEX_RT_TOL_MIN:  # 20 ppm apex must be the reported peak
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


def grade_compounds(filepath, compounds):
    try:
        models = _load_models()
        if not models:
            return compounds

        ions = sorted({float(ion) for c in compounds for ion in c.ions})
        if not ions:
            return compounds
        rts, X = build_xics(filepath, ions)
        if len(rts) == 0:
            return compounds
        scale = _rt_to_minutes(rts)
        rts = rts * scale
        col = {mz: i for i, mz in enumerate(ions)}

        feats, targets = [], []
        for compound in compounds:
            for ion, info in compound.ions.items():
                rt = info.get("RT")
                if rt is None:
                    continue
                try:
                    f = peak_features(rts, X[:, col[float(ion)]], float(rt) * scale)
                except Exception as e:
                    logger.warning("grading features failed for m/z %s: %s", ion, e)
                    continue
                if f is not None:
                    feats.append(f)
                    targets.append(info)

        if feats:
            Xf = pd.DataFrame(feats)[FEATURE_COLS]
            preds = {g: np.clip(m.predict(Xf), 1, 5) for g, m in models.items()}
            for i, info in enumerate(targets):
                info["Quality Grades"] = {g: float(preds[g][i]) for g in models}
    except Exception as e:
        logger.error("peak grading failed (processing unaffected): %s", e)
    return compounds
