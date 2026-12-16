"""Smoothing of 1-D scan data for the plot viewers (Live, MongoDB Browser, HDF5 Viewer).

Qt-free: plain numpy in, numpy out.  Smoothing works on point index (scan order), not on x,
so the x positions and the number of points never change.

Methods (``METHODS``): moving average, Savitzky-Golay (cubic, keeps peak height/width better),
Gaussian (sigma = window / 4, so the kernel reaches +-2 sigma).
"""
from __future__ import annotations

import numpy as np

METHODS = ["—", "Moving avg", "Savitzky-Golay", "Gaussian"]
DEFAULT_WINDOW = 5
MAX_WINDOW = 101


def _kernel(method: str, window: int) -> np.ndarray:
    """Normalised smoothing kernel (odd length) for one of ``METHODS``."""
    w = max(3, int(window) | 1)                       # odd, >= 3
    m = w // 2
    if method == "Moving avg":
        k = np.ones(w)
    elif method == "Gaussian":
        sig = w / 4.0
        k = np.exp(-0.5 * (np.arange(-m, m + 1) / sig) ** 2)
    elif method == "Savitzky-Golay":
        order = min(3, w - 2)
        t = np.arange(-m, m + 1, dtype=float)
        a = np.vander(t, order + 1, increasing=True)      # columns t^0 .. t^order
        k = np.linalg.pinv(a)[0]                          # smoothed value = fit at the centre
        return k
    else:
        raise ValueError(f"unknown smoothing method: {method!r}")
    return k / k.sum()


def _apply_kernel(v: np.ndarray, k: np.ndarray) -> np.ndarray:
    """Convolve with edge handling that keeps the end points (odd reflection of the data)."""
    m = len(k) // 2
    n = len(v)
    if n <= m:                                    # too few points for this window
        return v.copy()
    padded = np.pad(v, m, mode="reflect", reflect_type="odd")
    return np.convolve(padded, k[::-1], mode="valid")


def smooth(y, method: str, window: int = DEFAULT_WINDOW, sigma=None):
    """Return ``(y_smooth, sigma_smooth)``.

    ``y``      1-D array; NaN/inf points are left as NaN and skipped by the filter
               (neighbours are taken from the finite points).
    ``method`` one of ``METHODS``; "—" (or anything falsy) returns the input unchanged.
    ``window`` number of points (made odd, at least 3, never longer than the data).
    ``sigma``  optional 1-D array of uncertainties; propagated through the same linear
               filter: sigma_out = sqrt(conv(sigma^2, kernel^2)).  None -> returned as None.
    """
    y = np.asarray(y, dtype=float)
    sig_out = None if sigma is None else np.asarray(sigma, dtype=float)
    if not method or method == "—" or y.size < 3:
        return y, sig_out

    good = np.isfinite(y)
    n_good = int(good.sum())
    if n_good < 3:
        return y, sig_out
    w = min(int(window) | 1, n_good if n_good % 2 else n_good - 1)
    if w < 3:
        return y, sig_out
    k = _kernel(method, w)

    out = np.full_like(y, np.nan)
    out[good] = _apply_kernel(y[good], k)

    if sig_out is not None:
        s = sig_out.copy()
        sg = good & np.isfinite(s)
        if sg.sum() == n_good:                       # every plotted point has an uncertainty
            # variance of a weighted sum: sum_k w_k^2 sigma_k^2  (edge points padded by repeat)
            m = len(k) // 2
            var = np.convolve(np.pad(s[good] ** 2, m, mode="edge"),
                              (k ** 2)[::-1], mode="valid")
            s = np.full_like(y, np.nan)
            s[good] = np.sqrt(np.maximum(var, 0.0))
            sig_out = s
    return out, sig_out
