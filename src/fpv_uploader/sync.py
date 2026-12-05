"""Synchronisation automatique vidéo / blackbox.

Le mouvement de l'image (flux optique entre images successives) est comparé au gyroscope du drone :
lacet <-> translation horizontale, tangage <-> translation verticale, roulis <-> rotation de l'image.
On cherche le modèle d'horloge  t_fc = (1 + derive) * t_video + decalage  qui maximise la corrélation.

1. recherche globale, sans a priori, de tous les décalages possibles (corrélation de Pearson par FFT) ;
2. affinage fin du décalage et de la dérive sur la corrélation exacte ;
3. vérification par fenêtres glissantes de 10 s (les fenêtres isolées sont écartées), avec des contrôles de confiance.
Tout échec lève une erreur : aucune vidéo n'est produite avec une synchronisation douteuse.
"""
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from .errors import FpvError
from .flightdata import Flight
from .media import run_ffprobe

FLOW_W, FLOW_H = 360, 288
MAX_PAIR_GAP = 0.12            # s : au-delà, deux images ne sont pas consécutives
BIN = 0.02                     # s : pas de la recherche globale
DRIFTS = np.arange(-0.005, 0.00501, 0.0005)  # dérives testées (s/s) : ±5 ms/s
MIN_OVERLAP_S = 20.0           # recouvrement minimal vidéo / journaux pour une corrélation
MIN_PEAK_RATIO = 1.3           # meilleur pic / meilleur pic concurrent (> 1 s)
WINDOW = 10.0
WINDOW_STEP = 5.0
MIN_WINDOW_SCORE = 1.5         # somme des |r| sur les 3 axes dans une fenêtre
MIN_WINDOW_SHARPNESS = 1.8     # score du pic / score médian autour
MIN_WINDOWS = 3
MAX_RESIDUAL_STD = 0.020       # s
MAX_RESIDUAL = 0.050           # s
MAX_BIAS = 0.015               # s
MIN_AGREEING = 0.8             # part minimale des fenêtres en accord avec la médiane (à MAX_RESIDUAL près)


class SyncError(FpvError):
    """Synchronisation vidéo / blackbox impossible ou douteuse."""


@dataclass
class ClockModel:
    drift: float      # s/s
    offset: float     # s

    def to_fc(self, v: np.ndarray | float) -> np.ndarray | float:
        return v * (1 + self.drift) + self.offset


# ---------------------------------------------------------------------------------------------- flux optique
def video_frame_times(ffprobe: Path, video: Path) -> np.ndarray:
    """PTS (s) des images réellement présentes.

    Les paquets vides des AVI représentent environ 15 % d'images manquantes.
    Les PTS des images présentes sont fiables et servent directement à la synchronisation.
    """
    stdout = run_ffprobe(ffprobe, video, ["-select_streams", "v:0", "-show_entries", "packet=pts_time,size"], "csv=p=0")
    times = []
    for line in stdout.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or parts[0] in ("", "N/A"):
            continue
        if int(parts[1]) > 0:
            times.append(float(parts[0]))
    pts = np.array(times)
    if len(pts) < 2 or np.any(np.diff(pts) <= 0):
        raise SyncError(f"Horodatage des images illisible pour {video}.")
    return pts


def compute_flow(
    ffmpeg: Path, video: Path, pts: np.ndarray, progress: Callable[[int, int], None] | None = None
) -> np.ndarray:
    """Mouvement entre images successives : colonnes t0, t1, dx (px), dy (px), angle (°)."""
    command = [str(ffmpeg), "-nostdin", "-v", "error", "-i", str(video), "-map", "0:v:0", "-fps_mode", "passthrough",
               "-vf", f"scale={FLOW_W}:{FLOW_H},format=gray", "-f", "rawvideo", "-"]
    mask = np.full((FLOW_H, FLOW_W), 255, np.uint8)
    mask[int(FLOW_H * 0.72):, :] = 0   # bloc OSD du bas
    mask[:int(FLOW_H * 0.08), :] = 0   # bande du haut
    centre = np.array([FLOW_W / 2, FLOW_H / 2])
    size = FLOW_W * FLOW_H
    rows = []
    prev = None
    index = 0
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        while True:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            img = np.frombuffer(buf, np.uint8).reshape(FLOW_H, FLOW_W)
            if prev is not None and index < len(pts):
                dx = dy = ang = np.nan
                p0 = cv2.goodFeaturesToTrack(prev, 200, 0.01, 8, mask=mask)
                if p0 is not None and len(p0) >= 12:
                    p1, st, _ = cv2.calcOpticalFlowPyrLK(prev, img, p0, None, winSize=(21, 21), maxLevel=3)
                    good = st.ravel() == 1
                    if good.sum() >= 12:
                        cv2.setRNGSeed(0x5EED)  # RANSAC reproductible
                        m, inliers = cv2.estimateAffinePartial2D(
                            p0[good], p1[good], method=cv2.RANSAC, ransacReprojThreshold=2.0)
                        if m is not None and inliers.sum() >= 10:
                            dx, dy = m[:, :2] @ centre + m[:, 2] - centre
                            ang = float(np.degrees(np.arctan2(m[1, 0], m[0, 0])))
                rows.append((pts[index - 1], pts[index], dx, dy, ang))
            prev = img
            index += 1
            if progress is not None and index % 30 == 0:
                progress(index, len(pts))
    finally:
        proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        code = proc.wait()
    if code != 0:
        raise SyncError(f"ffmpeg a échoué en lisant {video} : {stderr.strip()[-500:]}")
    if index != len(pts):
        raise SyncError(f"{index} images décodées pour {len(pts)} horodatages : vidéo inexploitable.")
    if progress is not None:
        progress(index, len(pts))
    return np.array(rows, dtype=float).reshape(-1, 5)


# ---------------------------------------------------------------------------------------------- corrélations
def _image_rates(flow: np.ndarray):
    t0, t1, dx, dy, ang = flow.T
    dt = t1 - t0
    ok = np.isfinite(dx) & (dt < MAX_PAIR_GAP)
    # axe gyro k (0 roulis, 1 tangage, 2 lacet) <-> mouvement d'image
    img = [np.where(ok, ang, 0) / dt, np.where(ok, dy, 0) / dt, np.where(ok, dx, 0) / dt]
    return t0, t1, ok, img


class _Logs:
    def __init__(self, flights: list[Flight]):
        self.items = []
        for f in flights:
            cums = [np.concatenate([[0.0], np.cumsum((g[1:] + g[:-1]) / 2 * np.diff(f.t))]) for g in f.gyro.T]
            self.items.append((f.t, cums))
        self.start = min(f.start for f in flights)
        self.end = max(f.end for f in flights)

    def scores(self, t0, t1, ok, img, offset, drift):
        """Somme sur les 3 axes de |r| entre gyro moyenné sur chaque intervalle d'images et mouvement d'image."""
        a = t0 * (1 + drift) + offset
        b = t1 * (1 + drift) + offset
        g = [[], [], []]
        im = [[], [], []]
        for tg, cums in self.items:
            sel = ok & (a > tg[0]) & (b < tg[-1])
            if not sel.any():
                continue
            for k in range(3):
                g[k].append((np.interp(b[sel], tg, cums[k]) - np.interp(a[sel], tg, cums[k])) / (b[sel] - a[sel]))
                im[k].append(img[k][sel])
        n = sum(len(x) for x in g[0])
        if n < 40:
            return None, n
        total = 0.0
        for k in range(3):
            x, y = np.concatenate(g[k]), np.concatenate(im[k])
            if x.std() == 0 or y.std() == 0:
                return None, n
            total += abs(float(np.corrcoef(x, y)[0, 1]))
        return total, n


class _Spectra:
    """Transformées de Fourier des séries gyro (fixes), mises en cache par taille de transformée."""

    def __init__(self, gyro: list[np.ndarray], mask: np.ndarray):
        self.gyro, self.mask = gyro, mask
        self.cache: dict[int, tuple] = {}

    def get(self, size: int):
        if size not in self.cache:
            rf = np.fft.rfft
            self.cache[size] = (rf(self.mask, size), [(rf(y, size), rf(y * y, size)) for y in self.gyro])
        return self.cache[size]


def _pearson_all_lags(xs: list[np.ndarray], mx: np.ndarray, spectra: _Spectra, n_min: float):
    """Somme sur les axes de |r| de Pearson entre xs[k] (vidéo) et le gyro décalé de chaque lag, via FFT.

    c[L] = sum_i u[i] * v[i + L] pour L de -(nx - 1) à ny - 1. Renvoie (score[lag], lags)."""
    nx, ny = len(mx), len(spectra.mask)
    size = 1 << int(np.ceil(np.log2(nx + ny)))
    f_my, f_gyro = spectra.get(size)

    def xcorr(fu, fv):
        c = np.fft.irfft(np.conj(fu) * fv, size)
        return np.concatenate([c[size - (nx - 1):], c[:ny]]) if nx > 1 else c[:ny]

    f_mx = np.fft.rfft(mx, size)
    n = np.rint(xcorr(f_mx, f_my))
    total = np.zeros(nx + ny - 1)
    for x, (f_y, f_yy) in zip(xs, f_gyro):
        f_x = np.fft.rfft(x, size)
        sx, sy = xcorr(f_x, f_my), xcorr(f_mx, f_y)
        sxx, syy, sxy = xcorr(np.fft.rfft(x * x, size), f_my), xcorr(f_mx, f_yy), xcorr(f_x, f_y)
        with np.errstate(invalid="ignore", divide="ignore"):
            r = (sxy - sx * sy / n) / np.sqrt((sxx - sx * sx / n) * (syy - sy * sy / n))
        r[(n < n_min) | ~np.isfinite(r)] = 0.0
        total += np.abs(r)
    return total, np.arange(-(nx - 1), ny)


def _bin_mean(times, values, start, nbins):
    idx = np.floor((times - start) / BIN).astype(np.int64)
    keep = (idx >= 0) & (idx < nbins)
    s = np.bincount(idx[keep], values[keep], nbins)
    c = np.bincount(idx[keep], None, nbins)
    with np.errstate(invalid="ignore"):
        mean = np.where(c > 0, s / np.maximum(c, 1), 0.0)
    return mean, (c > 0).astype(float)


def _global_search(t0, t1, ok, img, flights: list[Flight], fc_start: float, fc_end: float):
    ny = int(np.ceil((fc_end - fc_start) / BIN)) + 1
    t = np.concatenate([f.t for f in flights])
    gyro = []
    for k in range(3):
        mean, mask = _bin_mean(t, np.concatenate([f.gyro[:, k] for f in flights]), fc_start, ny)
        gyro.append(mean * mask)
    spectra = _Spectra(gyro, mask)
    n_min = MIN_OVERLAP_S / BIN * 0.5
    results = []  # (score[lag], décalages, dérive)
    for drift in DRIFTS:
        centre = (t0[ok] + t1[ok]) / 2 * (1 + drift)
        c0 = centre.min()
        nx = int(np.ceil((centre.max() - c0) / BIN)) + 1
        binned = [_bin_mean(centre, img[k][ok], c0, nx) for k in range(3)]
        mx = binned[0][1]
        score, lags = _pearson_all_lags([mean * mx for mean, _ in binned], mx, spectra, n_min)
        results.append((score, fc_start + lags * BIN - c0, drift))
    best = max(((float(s.max()), float(o[int(np.argmax(s))]), d) for s, o, d in results))
    # meilleur concurrent : le meilleur score à plus de 1 s du pic retenu, toutes dérives confondues
    rival = 0.0
    for s, o, _ in results:
        far = np.abs(o - best[1]) > 1.0
        if far.any():
            rival = max(rival, float(s[far].max()))
    return best, rival


def _refine(logs: _Logs, t0, t1, ok, img, offset, drift, v_mid):
    """Descente par coordonnées sur (décalage au milieu de la vidéo, dérive) : deux paramètres peu corrélés."""
    mid = offset + drift * v_mid  # décalage local au milieu du recouvrement

    def score(m, d):
        s, _ = logs.scores(t0, t1, ok, img, m - d * v_mid, d)
        return -1.0 if s is None else s

    best = score(mid, drift)
    for span, step, dspan, dstep in ((0.1, 0.004, 0.001, 0.0001), (0.02, 0.001, 0.0002, 0.00002),
                                     (0.004, 0.0005, 0.00004, 0.00001)):
        for _ in range(2):
            for m in np.arange(mid - span, mid + span + step / 2, step):
                s = score(float(m), drift)
                if s > best:
                    best, mid = s, float(m)
            for d in np.arange(drift - dspan, drift + dspan + dstep / 2, dstep):
                s = score(mid, float(d))
                if s > best:
                    best, drift = s, float(d)
    return best, mid - drift * v_mid, drift


def _check_residuals(residuals: np.ndarray) -> tuple[float, float, float, int]:
    """Écarts des fenêtres au modèle : écarte les fenêtres isolées, puis vérifie les seuils sur les autres.

    Renvoie (écart moyen, écart-type, écart max, nombre de fenêtres écartées)."""
    agreeing = np.abs(residuals - np.median(residuals)) <= MAX_RESIDUAL
    if agreeing.sum() < MIN_WINDOWS or agreeing.mean() < MIN_AGREEING:
        raise SyncError(
            f"Synchronisation incohérente : seules {int(agreeing.sum())} fenêtres de 10 s sur {len(residuals)} "
            "concordent entre elles. La vidéo et les journaux ne semblent pas correspondre.")
    kept = residuals[agreeing]
    bias, std, worst = float(kept.mean()), float(kept.std()), float(np.abs(kept).max())
    if abs(bias) > MAX_BIAS or std > MAX_RESIDUAL_STD or worst > MAX_RESIDUAL:
        raise SyncError(
            f"Synchronisation incohérente (écart moyen {bias * 1e3:+.0f} ms, écart-type {std * 1e3:.0f} ms, max "
            f"{worst * 1e3:.0f} ms) : la vidéo et les journaux ne semblent pas correspondre.")
    return bias, std, worst, int((~agreeing).sum())


def find_clock(flow: np.ndarray, flights: list[Flight], out: Callable[[str], None] = print) -> ClockModel:
    if not np.isfinite(flow[:, 2]).sum() > 100:
        raise SyncError("Pas assez d'images exploitables pour synchroniser la vidéo.")
    t0, t1, ok, img = _image_rates(flow)
    logs = _Logs(flights)

    (score, offset, drift), rival = _global_search(t0, t1, ok, img, flights, logs.start, logs.end)
    ratio = score / rival if rival > 0 else float("inf")
    out(f"    recherche globale : décalage {offset:+.2f} s, dérive {drift * 1e3:+.1f} ms/s, "
        f"pic {ratio:.2f}x plus net que le suivant")
    if score <= 0 or ratio < MIN_PEAK_RATIO:
        raise SyncError(
            f"Synchronisation ambiguë : le meilleur alignement n'est que {ratio:.2f} fois meilleur que le suivant "
            f"(minimum {MIN_PEAK_RATIO}). Le vol contient peut-être trop peu de mouvement.")

    covered = ok & (t0 * (1 + drift) + offset > logs.start) & (t1 * (1 + drift) + offset < logs.end)
    v_mid = float(np.median(t0[covered])) if covered.any() else float(np.median(t0))
    _, offset, drift = _refine(logs, t0, t1, ok, img, offset, drift, v_mid)
    out(f"    affinage : décalage {offset:+.3f} s, dérive {drift * 1e3:+.2f} ms/s")

    # vérification par fenêtres glissantes
    points = []
    for f in flights:
        v_start = (f.start - offset) / (1 + drift)
        v_end = (f.end - offset) / (1 + drift)
        ws = v_start
        while ws + WINDOW * 0.6 <= v_end:
            we = ws + WINDOW
            mid = (ws + we) / 2
            predicted = mid * drift + offset
            grid = np.arange(predicted - 0.3, predicted + 0.3001, 0.002)
            win = (t0 >= ws) & (t1 <= we)
            w_t0, w_t1, w_ok, w_img = t0[win], t1[win], ok[win], [x[win] for x in img]
            scores = []
            for o in grid:
                # décalage local constant sur la fenêtre : t_fc = t + o
                s, _ = logs.scores(w_t0, w_t1, w_ok, w_img, o, 0.0)
                scores.append(np.nan if s is None else s)
            scores = np.array(scores)
            if np.isfinite(scores).any():
                i = int(np.nanargmax(scores))
                sharp = scores[i] / np.nanmedian(scores)
                if scores[i] > MIN_WINDOW_SCORE and sharp > MIN_WINDOW_SHARPNESS:
                    points.append((mid, float(grid[i])))
            ws += WINDOW_STEP
    if len(points) < MIN_WINDOWS:
        raise SyncError(
            f"Synchronisation non vérifiable : {len(points)} fenêtre(s) de 10 s exploitable(s) sur {MIN_WINDOWS} "
            "nécessaires. Le vol contient peut-être trop peu de mouvement.")
    p = np.array(points)
    # écart de chaque fenêtre au modèle retenu (estimé sur toutes les images à la fois). Une fenêtre isolée peut
    # accrocher un faux pic (peu de mouvement, bord de journal) : elle est écartée si la grande majorité concorde.
    residuals = p[:, 1] - (drift * p[:, 0] + offset)
    bias, std, worst, outliers = _check_residuals(residuals)
    out(f"    vérification : {len(points) - outliers} fenêtres de 10 s concordantes"
        + (f" ({outliers} isolée(s) écartée(s))" if outliers else "")
        + f", écart moyen {bias * 1e3:+.1f} ms, écart-type {std * 1e3:.1f} ms, max {worst * 1e3:.1f} ms")
    return ClockModel(drift=drift, offset=offset)
