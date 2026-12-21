"""Standalone reference-guided pitch imitation & tuning backend for REAPER.

The REAPER action supports Melodyne 5 and OpenTune. The CLI also offers Praat PSOLA.

Can be invoked via:
  1) REAPER Lua job manifest: python mimic_tune.py --job <job.json>
  2) Direct WAV CLI:          python mimic_tune.py --target dry.wav --ref ref.wav --out tuned.wav
"""
from __future__ import annotations

import argparse
import base64
import json
import hashlib
import project_safety
import math
import os
import re
import shutil
import subprocess as sp
import sys
import tempfile
import time
import traceback
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy import ndimage as nd, signal
from scipy.fft import dct

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import parselmouth as pm
from parselmouth.praat import call

FS = 48000
import reaper_host as host
OPENTUNE_TEMPLATE = HERE / "OpenTune空轨.rpp"
KEY_NAMES = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
MODES = (
    "melodyne_wav",
    "melodyne_edit",
    "opentune_edit",
    "imitate_psola",
    "psola_ref",
    "imitate_opentune",
)
JUCE_ALPHABET = np.frombuffer(
    b".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+",
    dtype=np.uint8,
)


class CancelledError(RuntimeError):
    """Raised when the caller requests cancellation via cancel_file."""


def atomic_write_json(path: Path | None, payload: dict) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class Reporter:
    def __init__(self, progress_file: Path | None = None, cancel_file: Path | None = None):
        self.progress_file = progress_file
        self.cancel_file = cancel_file

    def check_cancel(self) -> None:
        if self.cancel_file and self.cancel_file.exists():
            raise CancelledError("已取消修音任务")

    def update(self, percent: float, stage: str) -> None:
        self.check_cancel()
        pct = max(0.0, min(100.0, float(percent)))
        atomic_write_json(
            self.progress_file,
            {"percent": round(pct, 1), "stage": stage, "ts": time.time()},
        )


def read_audio(path: Path, target_sr: int = FS) -> tuple[np.ndarray, int]:
    """Read audio as float32 (N, C) resampled to target_sr."""
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    if sr != target_sr:
        g = math.gcd(int(sr), int(target_sr))
        up, down = target_sr // g, sr // g
        cols = [signal.resample_poly(data[:, ch], up, down).astype(np.float32) for ch in range(data.shape[1])]
        data = np.column_stack(cols)
    return data, target_sr


def to_mono(data: np.ndarray) -> np.ndarray:
    if data.ndim == 1:
        return data.astype(np.float32, copy=False)
    if data.shape[1] == 1:
        return data[:, 0].astype(np.float32, copy=False)
    mono = data.mean(axis=1)
    # Guard against inverted stereo channels cancelling out.
    if float(np.mean(mono * mono)) < 0.05 * float(np.mean(data * data)):
        mono = (data[:, 0] - data[:, 1]) * 0.5
    return mono.astype(np.float32, copy=False)


def _fade_curve(n: int, shape: int, is_out: bool) -> np.ndarray:
    """Approximate REAPER fade shapes (0..6) cleanly."""
    if n <= 0:
        return np.empty(0, dtype=np.float32)
    u = np.linspace(0.0, 1.0, n, dtype=np.float32)
    if is_out:
        u = 1.0 - u
    if shape == 0:  # linear
        curve = u
    elif shape == 1:  # equal-power / fast-start convex
        curve = np.sin(u * (math.pi * 0.5))
    elif shape == 2:  # slow-start / equal-power concave
        curve = 1.0 - np.cos(u * (math.pi * 0.5))
    elif shape == 3:  # sharp fast start
        curve = np.sqrt(np.clip(u, 0.0, 1.0))
    elif shape == 4:  # sharp slow start
        curve = u * u
    elif shape in (5, 6):  # S-curve
        curve = 0.5 - 0.5 * np.cos(u * math.pi)
    else:
        curve = u
    return curve.astype(np.float32, copy=False)


def mix_track_items(
    items: list[dict],
    total_frames: int,
    sr: int = FS,
    channels: int = 2,
    reporter: Reporter | None = None,
) -> np.ndarray:
    """Mix REAPER exported item WAVs onto a common timeline buffer."""
    out = np.zeros((total_frames, channels), dtype=np.float32)
    for item in items:
        if reporter:
            reporter.check_cancel()
        wav_path = Path(item["wav"])
        data, _ = read_audio(wav_path, sr)
        if data.shape[0] == 0:
            continue
        if data.shape[1] == 1 and channels == 2:
            data = np.column_stack((data[:, 0], data[:, 0]))
        elif data.shape[1] > channels:
            data = data[:, :channels]
        elif data.shape[1] < channels:
            pad = np.repeat(data[:, -1:], channels - data.shape[1], axis=1)
            data = np.concatenate([data, pad], axis=1)

        vol = float(item.get("vol", 1.0))
        if vol != 1.0:
            data = data * np.float32(vol)

        # Fade coordinates are relative to the full original item; account for left/right clipping.
        item_len_samples = max(1, int(round(float(item.get("full_length", data.shape[0] / sr)) * sr)))
        clip_left = int(round(float(item.get("clip_left", 0.0)) * sr))
        n_seg = data.shape[0]

        fadein_n = int(round(float(item.get("fadein", 0.0)) * sr))
        if fadein_n > 0 and clip_left < fadein_n:
            fi_curve = _fade_curve(fadein_n, int(item.get("fadein_shape", 0)), is_out=False)
            seg_end = min(n_seg, fadein_n - clip_left)
            if seg_end > 0:
                data[:seg_end] *= fi_curve[clip_left : clip_left + seg_end, None]

        fadeout_n = int(round(float(item.get("fadeout", 0.0)) * sr))
        if fadeout_n > 0:
            fo_start_in_item = max(0, item_len_samples - fadeout_n)
            seg_start_in_item = clip_left
            seg_end_in_item = clip_left + n_seg
            if seg_end_in_item > fo_start_in_item:
                fo_curve = _fade_curve(fadeout_n, int(item.get("fadeout_shape", 0)), is_out=True)
                ov_l = max(seg_start_in_item, fo_start_in_item)
                ov_r = min(seg_end_in_item, item_len_samples)
                if ov_r > ov_l:
                    data[ov_l - seg_start_in_item : ov_r - seg_start_in_item] *= fo_curve[
                        ov_l - fo_start_in_item : ov_r - fo_start_in_item, None
                    ]

        pos = int(round(float(item.get("offset", 0.0)) * sr))
        src_l = max(0, -pos)
        dst_l = max(0, pos)
        copy_n = min(n_seg - src_l, total_frames - dst_l)
        if copy_n > 0:
            out[dst_l : dst_l + copy_n] += data[src_l : src_l + copy_n]
    return out


def extract_pitch_praat(audio_mono: np.ndarray, sr: int, times: np.ndarray) -> np.ndarray:
    """Extract MIDI pitch contour using Praat autocorrelation."""
    g = math.gcd(sr, 8000)
    down8k = signal.resample_poly(audio_mono, 8000 // g, sr // g).astype(np.float64)
    q = pm.Sound(down8k, 8000).to_pitch_ac(
        time_step=0.005,
        pitch_floor=83,
        pitch_ceiling=630,
        voicing_threshold=0.51,
        octave_cost=0.022,
    )
    if q.n_frames <= 0:
        return np.full(len(times), np.nan, dtype=np.float64)
    idx = np.clip(np.rint((times - q.x1) / q.dx).astype(int), 0, q.n_frames - 1)
    freq = q.selected_array["frequency"][idx]
    return np.where(freq > 0, 69.0 + 12.0 * np.log2(np.clip(freq, 1.0, None) / 440.0), np.nan)


def _filled(z: np.ndarray) -> np.ndarray:
    k = np.flatnonzero(np.isfinite(z))
    if len(k) == 0:
        return np.zeros_like(z, dtype=np.float64)
    return np.interp(np.arange(len(z)), k, z[k])


def _runs(mask: np.ndarray) -> np.ndarray:
    return np.flatnonzero(np.diff(np.r_[False, mask, False])).reshape(-1, 2)


def _dtw_features(audio_mono: np.ndarray, sr: int, f0_half: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    g = math.gcd(sr, 8000)
    v = signal.resample_poly(audio_mono, 8000 // g, sr // g).astype(np.float32)
    v = np.pad(v, (160, 480))
    n_target = len(f0_half)
    frames = np.lib.stride_tricks.sliding_window_view(v, 320)[::80]
    if len(frames) < n_target:
        pad_rows = np.zeros((n_target - len(frames), 320), dtype=np.float32)
        frames = np.vstack([frames, pad_rows])
    else:
        frames = frames[:n_target]
    spec = np.abs(np.fft.rfft(frames * np.hanning(320).astype(np.float32), n=400))
    bands = np.array([np.log(0.005 + q.mean(axis=1)) for q in np.array_split(spec[:, 6:186], 24, axis=1)]).T
    cep = dct(bands, axis=1, norm="ortho")[:, 1:9]
    cep = (cep - cep.mean(axis=0)) / np.clip(cep.std(axis=0), 0.1, None)
    level = np.log(0.0005 + frames.std(axis=1))
    level = np.clip(level - np.percentile(level, 90), -4.0, 0.0)
    return nd.gaussian_filter1d(cep, 1.3, axis=0), level, np.isfinite(f0_half), f0_half


def _extract_ref_pitch(
    ref_x: np.ndarray,
    sr: int,
    T: np.ndarray,
    *,
    ref_semitones: float = 0.0,
    ref_melodyne: dict | None = None,
    t_start: float = 0.0,
) -> tuple[np.ndarray, bool]:
    """Extract reference MIDI pitch contour, transparently reading Melodyne 5 ARA edits when present."""
    b_praat = extract_pitch_praat(ref_x, sr, T)
    used_melodyne = False
    if ref_melodyne and ref_melodyne.get("rpp") and ref_melodyne.get("items"):
        import melodyne_ara as ma

        rpp_p = Path(ref_melodyne["rpp"])
        if rpp_p.is_file():
            b_mel, applied = ma.extract_reference_pitch_from_melodyne(
                rpp_p, ref_melodyne["items"], T, b_praat, t_start=t_start
            )
            if applied >= 15:
                b_praat = b_mel
                used_melodyne = True
    return b_praat + float(ref_semitones), used_melodyne


def compute_imitate_detail(
    x: np.ndarray,
    ref_x: np.ndarray,
    sr: int,
    *,
    strength: float = 0.90,
    ref_semitones: float = 0.0,
    ref_melodyne: dict | None = None,
    t_start: float = 0.0,
    reporter: Reporter | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[list[float]], np.ndarray, np.ndarray, dict]:
    """DTW syllable alignment + reference pitch curve & portamento imitation (full detail)."""
    T = np.arange(0.005, len(x) / sr, 0.005)
    if len(T) < 20:
        raise ValueError("待修人声过短，请至少选择 0.2 秒以上有效音频")

    if reporter:
        reporter.update(18, "分析待修人声与参考轨音高…")
    a = extract_pitch_praat(x, sr, T)
    b, used_mel_ref = _extract_ref_pitch(
        ref_x, sr, T, ref_semitones=ref_semitones, ref_melodyne=ref_melodyne, t_start=t_start
    )

    voiced_a = np.isfinite(a)
    voiced_b = np.isfinite(b)
    if voiced_a.sum() < 25:
        raise ValueError("待修轨未检测到足够带音人声，请确认选对了人声轨")
    if voiced_b.sum() < 25:
        raise ValueError("参考轨未检测到足够带音人声，请确认选对了参考轨")

    if reporter:
        reporter.update(34, "音节级 DTW 对齐参考轨唱腔…")
    a_half = a[1::2]
    b_half = b[1::2]
    N = len(a_half)
    if N < 4:
        raise ValueError("音频时长不足以进行模仿对齐")

    u, eu, vu, pu = _dtw_features(x, sr, a_half)
    v, ev, vv, pv = _dtw_features(ref_x, sr, b_half)

    width = min(36, max(4, N // 3))
    ds = np.arange(-width, width + 1)
    cost = np.empty((N, len(ds)), dtype=np.float64)
    idx_base = np.arange(N)
    for j, delay in enumerate(ds):
        ids = np.clip(idx_base + delay, 0, N - 1)
        # Octave-invariant pitch class distance so male/female register differences still align!
        z_pc = np.abs(((pu - pv[ids] + 6.0) % 12.0) - 6.0)
        cost[:, j] = (
            0.28 * np.minimum(np.abs(u - v[ids]), 2.0).mean(axis=1)
            + 0.25 * np.abs(eu - ev[ids])
            + 1.15 * (vu != vv[ids])
            + 0.12 * np.nan_to_num(z_pc, nan=0.0).clip(0.0, 4.0)
            + 0.32 * (delay / 23.0) ** 2
        )

    D = np.full_like(cost, np.inf)
    D[0] = cost[0]
    way = np.zeros_like(D, dtype=np.int8)
    D[1] = D[0] + cost[1]
    for i in range(2, N):
        if i % 4000 == 0 and reporter:
            reporter.check_cancel()
        r_mat = np.stack([D[i - 1], np.roll(D[i - 1], 1) + 0.18, np.roll(D[i - 2] + cost[i - 1], -1) + 0.18])
        r_mat[1, 0] = np.inf
        r_mat[2, -1] = np.inf
        way[i] = r_mat.argmin(axis=0)
        D[i] = r_mat.min(axis=0) + cost[i]

    i = N - 1
    j = int(D[i].argmin())
    path = []
    while i >= 0:
        path.append((i, i + int(ds[j])))
        z = int(way[i, j])
        i -= 2 if z == 2 else 1
        j += int(z == 2) - int(z == 1)
        j = max(0, min(len(ds) - 1, j))
    ix_p, iy_p = np.array(path[::-1]).T
    t_half = T[1::2]
    mapped = np.interp(T, t_half[ix_p], t_half[np.clip(iy_p, 0, N - 1)])
    Y = b[np.clip(np.rint(mapped * 200.0 - 1.0).astype(int), 0, len(b) - 1)]

    if reporter:
        reporter.update(52, "生成参考模仿音高曲线…")

    lead = nd.median_filter(_filled(a), 7)
    reference = nd.median_filter(_filled(Y), 9)

    # First fold global octave register difference, then fold any isolated octave jumps.
    joint = voiced_a & np.isfinite(Y)
    if joint.sum() >= 15:
        global_oct = round(float(np.median(lead[joint] - reference[joint])) / 12.0) * 12.0
        reference = reference + global_oct
    else:
        global_oct = 0.0
    reference = reference + 12.0 * np.where(np.abs(lead - reference) > 8.0, np.rint((lead - reference) / 12.0), 0.0)

    trust = np.isfinite(Y) & voiced_a & (np.abs(lead - reference) < 5.6)
    base = nd.gaussian_filter1d(lead, 5.5)
    mel = nd.gaussian_filter1d(reference, 4.2)

    c = np.zeros(len(a), dtype=np.float64)
    target_curve = a.copy()
    segments: list[list[float]] = []
    eff_strength = float(np.clip(strength, 0.0, 1.0)) * 0.97

    for seg_l, seg_r in _runs(voiced_a):
        if seg_r - seg_l < 9:
            continue
        known = np.flatnonzero(trust[seg_l:seg_r]) + seg_l
        if not len(known):
            continue
        ix = np.arange(seg_l, seg_r)
        dist = nd.distance_transform_edt(~trust[seg_l:seg_r])
        anchor = np.interp(ix, known, mel[known])
        w = np.clip((36.0 - dist) / 26.0, 0.0, 1.0)
        change = np.clip((anchor - base[ix]) * eff_strength, -4.8, 4.8)
        if len(known) < 8:
            w *= 0.35
        c[ix] = nd.gaussian_filter1d(change * w, 3.6)
        target_curve[ix] = lead[ix] + c[ix]

        sm = nd.gaussian_filter1d(target_curve[ix], 4.5)
        grad = np.abs(np.gradient(sm))
        cuts = signal.find_peaks(grad, height=0.052, distance=19, prominence=0.022)[0]
        cuts = cuts[(cuts >= 12) & (cuts < len(ix) - 12)]
        edges = np.r_[seg_l, seg_l + cuts, seg_r]
        for l_idx, h_idx in zip(edges, edges[1:]):
            trim = min(10, (h_idx - l_idx) // 5)
            core = slice(l_idx + trim, max(l_idx + trim + 1, h_idx - trim))
            m_val = float(np.median(a[core]))
            n_val = float(np.median(a[core] + c[core]))
            if np.isfinite(m_val) and np.isfinite(n_val):
                segments.append([
                    float(T[l_idx]),
                    float(T[h_idx - 1]),
                    m_val,
                    n_val,
                    float(trust[l_idx:h_idx].mean()),
                    float((n_val - m_val) * 100.0),
                ])

    # Detect systematic global key mismatch (e.g. unshifted reference track vs transposed backing).
    key_mismatch_semi = 0
    if joint.sum() >= 60:
        d_pc = ((lead[joint] - reference[joint] + 6.0) % 12.0) - 6.0
        med_dpc = float(np.median(d_pc))
        iqr_dpc = float(np.percentile(d_pc, 75) - np.percentile(d_pc, 25))
        if abs(med_dpc) >= 0.75 and iqr_dpc <= 4.0:
            key_mismatch_semi = int(round(med_dpc))

    stats = {
        "voiced_sec": round(float(voiced_a.sum() / 200.0), 2),
        "matched_sec": round(float(trust.sum() / 200.0), 2),
        "segments": len(segments),
        "octave_shift": int(round(global_oct)),
        "key_mismatch_semi": key_mismatch_semi,
        "ref_from_melodyne": used_mel_ref,
        "median_shift_cents": round(float(np.median(np.abs(c[voiced_a])) * 100.0), 1) if voiced_a.any() else 0.0,
        "p95_shift_cents": round(float(np.percentile(np.abs(c[voiced_a]), 95) * 100.0), 1) if voiced_a.any() else 0.0,
    }
    return T, a, c, segments, reference, trust, stats


def compute_imitate_curve(
    x: np.ndarray,
    ref_x: np.ndarray,
    sr: int,
    *,
    strength: float = 0.90,
    ref_semitones: float = 0.0,
    ref_melodyne: dict | None = None,
    t_start: float = 0.0,
    reporter: Reporter | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[list[float]], dict]:
    """DTW syllable alignment + reference pitch curve & portamento imitation."""
    T, a, c, segments, _, _, stats = compute_imitate_detail(
        x,
        ref_x,
        sr,
        strength=strength,
        ref_semitones=ref_semitones,
        ref_melodyne=ref_melodyne,
        t_start=t_start,
        reporter=reporter,
    )
    return T, a, c, segments, stats


def compute_psola_ref_curve(
    x: np.ndarray,
    ref_x: np.ndarray,
    sr: int,
    *,
    vocal_key: int | None = None,
    strength: float = 0.90,
    ref_semitones: float = 0.0,
    ref_melodyne: dict | None = None,
    t_start: float = 0.0,
    reporter: Reporter | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[list[float]], dict]:
    """Reference-guided Viterbi scale & note voting correction (from stages.py:psola)."""
    T = np.arange(0.005, len(x) / sr, 0.005)
    if len(T) < 20:
        raise ValueError("待修人声过短，请至少选择 0.2 秒以上有效音频")

    if reporter:
        reporter.update(20, "分析待修人声与参考轨音高…")
    a = extract_pitch_praat(x, sr, T)
    b, used_mel_ref = _extract_ref_pitch(
        ref_x, sr, T, ref_semitones=ref_semitones, ref_melodyne=ref_melodyne, t_start=t_start
    )

    voiced = np.isfinite(a)
    if voiced.sum() < 25:
        raise ValueError("待修轨未检测到足够带音人声")
    if np.isfinite(b).sum() < 25:
        raise ValueError("参考轨未检测到足够带音人声")

    if reporter:
        reporter.update(45, "结合参考轨计算音阶与目标音符…")
    if vocal_key is None or vocal_key < 0 or vocal_key > 11:
        scale = np.argsort(np.bincount(np.rint(b[np.isfinite(b)]).astype(int) % 12, minlength=12))[-7:]
        use_fixed_key = False
    else:
        scale = (np.array([0, 2, 4, 5, 7, 9, 11]) + int(vocal_key)) % 12
        use_fixed_key = True

    notes = np.array([n for n in range(39, 89) if n % 12 in scale])
    diff = (a - b + 6.0) % 12.0 - 6.0
    drift = []
    for j in range(0, len(T), 1000):
        v = diff[max(j - 1700, 0) : j + 1700]
        v = v[np.abs(v) < 2.1]
        drift.append(float(np.clip(np.median(v) if len(v) > 50 else 0.48, -0.1, 1.05)))
    bias = np.interp(np.arange(len(T)), np.arange(len(drift)) * 1000, drift)
    lead = nd.gaussian_filter1d(nd.median_filter(_filled(a), size=7), 3)
    ref_s = nd.median_filter(_filled(b), size=7)
    votes = np.array(
        [nd.gaussian_filter1d(np.exp(-0.5 * (((ref_s - n + 6.0) % 12.0 - 6.0) / 0.53) ** 2) * np.isfinite(b), 15) for n in notes]
    ).T
    high = np.clip((lead - 60.0) / 5.0, 0.0, 1.0)
    if use_fixed_key:
        err = np.abs(lead[:, None] - np.clip(bias[:, None], -0.25, 0.25) - notes)
        cost = np.minimum(err ** 2, 7.0) * 0.8 - 0.65 * votes
    else:
        err = np.abs(lead[:, None] - (bias[:, None] * high[:, None] + 0.16 * (1.0 - high[:, None])) - notes)
        cost = np.minimum(err ** 2, 7.0) * 0.54 - (0.65 + 2.0 * high[:, None]) * votes
    cost[~voiced] = 0.0

    path = np.zeros(len(T), dtype=int)
    for seg_i, seg_j in _runs(nd.binary_closing(voiced, structure=np.ones(10))):
        acc = cost[seg_i].copy()
        base_idx = np.zeros(seg_j - seg_i, dtype=int)
        switches = np.zeros((seg_j - seg_i, len(notes)), dtype=bool)
        for k in range(seg_i + 1, seg_j):
            z = int(acc.argmin())
            base_idx[k - seg_i] = z
            alt = acc[z] + 10.5
            switches[k - seg_i] = acc > alt
            acc = cost[k] + np.minimum(acc, alt)
        z = int(acc.argmin())
        for k in range(seg_j - 1, seg_i - 1, -1):
            path[k] = z
            if switches[k - seg_i, z]:
                z = int(base_idx[k - seg_i])

    change = np.zeros(len(T), dtype=np.float64)
    segments: list[list[float]] = []
    scale_strength = float(np.clip(strength, 0.0, 1.0))

    for seg_i, seg_j in _runs(voiced):
        edges = np.r_[seg_i, seg_i + 1 + np.flatnonzero(np.diff(path[seg_i:seg_j])), seg_j]
        for l_idx, h_idx in zip(edges, edges[1:]):
            if h_idx - l_idx < 10:
                continue
            n = int(notes[path[l_idx]])
            pad = min((h_idx - l_idx) // 5, 12)
            core = a[l_idx + pad : h_idx - pad]
            mid = float(np.median(core))
            if abs(n - mid) > 2.25 or float(np.percentile(np.abs(core - mid), 75)) > 1.2:
                continue
            if use_fixed_key and abs(n - mid) > 1.25:
                continue
            support = float(votes[l_idx:h_idx, path[l_idx]].mean())
            st_val = 0.94 if support > 0.29 else (0.79 if support > 0.13 else 0.62)
            if mid < 63.5:
                if abs(n - mid) > 1.24 or support < 0.12:
                    st_val = min(st_val, 0.28)
                elif support > 0.48:
                    st_val = 0.93
                elif support < 0.32:
                    st_val = min(st_val, 0.58)
            if h_idx - l_idx < 19:
                st_val *= 0.75
            if use_fixed_key and support < 0.12 and abs(n - mid) > 0.7:
                st_val *= 0.3
            st_val *= scale_strength
            v_loc = nd.gaussian_filter1d(lead[l_idx:h_idx], 11)
            adj = (n - mid) * st_val - (0.51 * scale_strength) * np.clip(v_loc - mid, -0.82, 0.82)
            change[l_idx:h_idx] = np.clip(adj, -1.95, 1.95)
            segments.append([float(T[l_idx]), float(T[h_idx - 1]), mid, float(n), support, float(np.median(change[l_idx:h_idx]) * 100.0)])

    c = nd.gaussian_filter1d(change, 5) / np.clip(nd.gaussian_filter1d(voiced.astype(float), 5), 0.40, None)
    stats = {
        "voiced_sec": round(float(voiced.sum() / 200.0), 2),
        "matched_sec": round(float(np.count_nonzero(np.abs(c) > 0.03) / 200.0), 2),
        "segments": len(segments),
        "ref_from_melodyne": used_mel_ref,
        "median_shift_cents": round(float(np.median(np.abs(c[voiced])) * 100.0), 1) if voiced.any() else 0.0,
        "p95_shift_cents": round(float(np.percentile(np.abs(c[voiced]), 95) * 100.0), 1) if voiced.any() else 0.0,
    }
    return T, a, c, segments, stats


def synth_psola(
    x: np.ndarray,
    sr: int,
    T: np.ndarray,
    a: np.ndarray,
    c: np.ndarray,
    reporter: Reporter | None = None,
) -> np.ndarray:
    """Chunked Praat PSOLA overlap-add resynthesis with unvoiced/consonant dry crossfade."""
    out = x.astype(np.float64, copy=True)
    with tempfile.TemporaryDirectory() as tmp:
        tier = Path(tmp) / "v.PitchTier"
        edges = [0]
        silence = nd.gaussian_filter1d(np.isfinite(a).astype(float), 20)
        for sec_mark in range(16, max(16, int(T[-1]) - 4), 16):
            lo_idx = max(0, (sec_mark - 3) * 200)
            hi_idx = min(len(T), (sec_mark + 3) * 200)
            if hi_idx > lo_idx:
                best = lo_idx + int(np.argmin(silence[lo_idx:hi_idx]))
                edges.append(round(float(T[best]) * sr))
        edges.append(len(x))

        total_chunks = max(1, len(edges) - 1)
        for chunk_idx, (st_idx, en_idx) in enumerate(zip(edges, edges[1:])):
            if reporter:
                reporter.update(60.0 + 34.0 * chunk_idx / total_chunks, f"PSOLA 合成中 ({chunk_idx + 1}/{total_chunks})…")
            if en_idx <= st_idx:
                continue
            l_pad = max(0, st_idx - sr // 3)
            r_pad = min(len(x), en_idx + sr // 3)
            seg_len = r_pad - l_pad
            if seg_len < int(sr * 0.08):
                continue
            manip = call(pm.Sound(x[l_pad:r_pad].astype(np.float64), sr), "To Manipulation", 0.005, 83, 630)
            q_tier = call(manip, "Extract pitch tier")
            q_tier.save(str(tier), "SHORT_TEXT")
            lines = tier.read_text(encoding="utf-8").splitlines()
            if len(lines) < 6 or int(lines[5]) == 0:
                continue
            v = np.array(lines[6:], dtype=np.float64).reshape(-1, 2)
            t_abs = v[:, 0] + l_pad / sr
            idx = np.clip(np.searchsorted(T, t_abs), 0, len(T) - 1)
            shift = np.interp(t_abs, T, c)
            conf = np.isfinite(a[idx]) & (np.abs(69.0 + 12.0 * np.log2(np.clip(v[:, 1], 1.0, None) / 440.0) - a[idx]) < 1.4)
            shift *= nd.gaussian_filter1d(conf.astype(float), 2)
            v[:, 1] *= 2.0 ** (shift / 12.0)
            tier.write_text("\n".join(lines[:6]) + "\n" + "\n".join(map(str, v.ravel())) + "\n", encoding="utf-8")
            call([manip, pm.Data.read(str(tier))], "Replace pitch tier")
            y = call(manip, "Get resynthesis (overlap-add)").values[0]
            if len(y) < seg_len:
                y = np.pad(y, (0, seg_len - len(y)))
            ok = np.zeros(1 + seg_len // 240, dtype=np.float64)
            ix = np.clip(np.rint(v[:, 0] * 200.0).astype(int), 0, len(ok) - 1)
            ok[ix] = conf & (np.abs(shift) > 0.015)
            gate = nd.gaussian_filter1d(nd.maximum_filter1d(ok, 9), 1.5)
            mix = np.interp(np.arange(st_idx - l_pad, en_idx - l_pad) / 240.0, np.arange(len(ok)), gate)
            fade_n = min(960, len(mix) // 4)
            if fade_n > 0:
                mix[:fade_n] *= np.linspace(0.0, 1.0, fade_n)
                mix[-fade_n:] *= np.linspace(1.0, 0.0, fade_n)
            out[st_idx:en_idx] += mix * (y[st_idx - l_pad : en_idx - l_pad] - x[st_idx:en_idx])

    std_out = float(np.std(out))
    std_in = float(np.std(x))
    max_out = float(np.max(np.abs(out)))
    if std_out > 1e-8 and max_out > 1e-8:
        scale = min(std_in / std_out if std_in > 1e-8 else 1.0, 0.98 / max_out)
        if np.isfinite(scale) and scale > 0:
            out *= scale
    if not np.isfinite(out).all():
        raise ValueError("PSOLA 合成结果包含非有限值")
    return out.astype(np.float32)


def _juce_encode(arr: np.ndarray) -> str:
    u = np.asarray(arr, dtype="<f4").view(np.uint8)
    bits = np.unpackbits(u, bitorder="little")
    bits = np.pad(bits, (0, (-len(bits)) % 6))
    vals = bits.reshape(-1, 6) @ np.array([1, 2, 4, 8, 16, 32], dtype=np.uint8)
    return f"{len(u)}." + JUCE_ALPHABET[vals].tobytes().decode("ascii")


def _build_opentune_rpp(
    wav_path: Path,
    f0: np.ndarray,
    rms: np.ndarray,
    notes: list[dict],
    pitch_segments: list[tuple[int, int, np.ndarray, float]],
    *,
    t_start: float = 0.0,
    bpm: float = 120.0,
    track_name: str | None = None,
    extra_tracks_rpp: str = "",
) -> str:
    if not OPENTUNE_TEMPLATE.is_file():
        raise FileNotFoundError(f"缺少 OpenTune 模板：{OPENTUNE_TEMPLATE}")
    s = OPENTUNE_TEMPLATE.read_text(encoding="utf-8")
    pat = r"(?ms)(^  <ARA com\.daya\.opentune\.[^\n]+\n    <BIN\n)(.*?)(^    >\n  >)"
    mat = re.search(pat, s)
    if not mat:
        raise ValueError("OpenTune 模板格式异常，未找到 ARA 块")
    binary = base64.b64decode(mat[2])
    prefix, xml_bytes = binary.split(b"<?xml", 1)
    if prefix[:4] != b"CATO":
        raise ValueError("OpenTune 模板 ARA 头校验失败")
    root_el = ET.fromstring(b"<?xml" + xml_bytes.rstrip(b"\0"))
    sw = root_el.find("SourceWindow")
    old_id = sw.get("sourcePersistentId")
    location = "Media\\" + wav_path.name
    duration = sf.info(str(wav_path)).duration
    sw.set("sourcePersistentId", location)
    sw.set("durationSeconds", str(duration))
    edit = root_el.find("EditableContent")
    edit.find("TimeGrid")[-1].attrib.update(sourceSeconds=str(duration), outputSeconds=str(duration))
    edit.attrib.update(notesRevision="2", pitchRevision="2", noteTopologyInitialized="1")
    analysis = root_el.find("AnalysisState")
    analysis.attrib.update(analysisRevision="1", originalF0State="2")
    ET.SubElement(
        analysis,
        "PitchCurve",
        hopSize="160",
        sampleRate="16000.0",
        f0Base64=_juce_encode(f0),
        energyBase64=_juce_encode(rms),
    )
    for n in notes:
        ET.SubElement(edit, "Note", **n)
    for l_idx, h_idx, data_arr, retune_speed in pitch_segments:
        if h_idx <= l_idx:
            continue
        ET.SubElement(
            edit,
            "PitchCorrectionSegment",
            startFrame=str(l_idx),
            endFrame=str(h_idx),
            source="1",
            retuneSpeed=str(retune_speed),
            pitchDriftScale="1",
            vibratoDepth="0",
            vibratoRate="7.5",
            f0Base64=_juce_encode(data_arr),
        )
    if not edit.findall("PitchCorrectionSegment"):
        raise ValueError("OpenTune 没有生成有效的音高修正区间")
    payload = prefix[:12] + location.encode("utf-8") + b"\0" + ET.tostring(root_el, encoding="utf-8", xml_declaration=True) + b"\0"
    enc = base64.b64encode(payload).decode("ascii")
    s = s[: mat.start(2)] + "".join("      " + enc[j : j + 128] + "\n" for j in range(0, len(enc), 128)) + s[mat.end(2) :]
    for block in re.findall(r"(?ms)^  <TRACK .*?^  >\n", s):
        if "OpenTune.vst3" not in block:
            s = s.replace(block, "")
    s = s.replace(old_id, location).replace(old_id.split("\\")[-1], wav_path.name)
    s = re.sub(r"(?m)^  TEMPO .*$", f"  TEMPO {bpm:g} 4 4 0", s)
    s = re.sub(r"(?m)^      POSITION .*$", f"      POSITION {t_start:.9f}", s)
    s = re.sub(r"(?m)^      LENGTH .*$", f"      LENGTH {duration:.12f}", s)
    s = re.sub(r"(?m)^  MARKER .*\n", "", s)
    if track_name:
        s = re.sub(r'(?m)^    NAME "[^"]*"$', lambda _: f'    NAME "{track_name}"', s, count=1)
    if extra_tracks_rpp:
        end_idx = s.rfind("\n>")
        if end_idx != -1:
            s = s[:end_idx] + "\n" + extra_tracks_rpp + s[end_idx:]
    return s


def _render_opentune_headless(work_dir: Path, rpp_source: str, seconds: float, wait: float, reporter: Reporter | None = None) -> Path:
    reaper_exe = host.executable()
    if not reaper_exe.is_file():
        raise FileNotFoundError(f"未找到 REAPER：{reaper_exe}")
    tag = "ot_render"
    output = work_dir / f"{tag}.wav"
    job = "mimic_" + uuid.uuid4().hex[:10]
    rpp = work_dir / f"{job}.rpp"
    lua = work_dir / f"{job}.lua"
    log = work_dir / f"{job}.txt"
    rpp.write_text(rpp_source, encoding="utf-8")
    lua.write_text(
        f"""local r=reaper
local p,path=r.EnumProjects(-1,'')
if not path:find('{job}.rpp',1,true) then return end
local dir=path:match('(.*)[/\\\\]')
local log=assert(io.open(dir..'/{job}.txt','w'))
local start=r.time_precise()
local function run()
 local tr=r.GetTrack(p,0)
 assert(r.TrackFX_GetCount(tr)==1,'FX count')
 local _,name=r.TrackFX_GetFXName(tr,0)
 log:write(name,'\\n');log:flush()
 assert(r.TrackFX_GetEnabled(tr,0) and not r.TrackFX_GetOffline(tr,0),'OpenTune FX offline')
 r.GetSetProjectInfo_String(p,"RENDER_FORMAT","ZXZhdxgAAQ==",true)
 r.GetSetProjectInfo_String(p,"RENDER_FORMAT2","",true)
 r.GetSetProjectInfo_String(p,"RENDER_FILE",dir,true)
 r.GetSetProjectInfo_String(p,"RENDER_PATTERN","{tag}",true)
 for k,v in pairs({{RENDER_SETTINGS=0,RENDER_BOUNDSFLAG=0,RENDER_STARTPOS=0,RENDER_ENDPOS={seconds:.9f},RENDER_CHANNELS=2,RENDER_NORMALIZE=0,RENDER_TAILFLAG=0,RENDER_SRATE=48000,RENDER_ADDTOPROJ=0,RENDER_DITHER=0}}) do r.GetSetProjectInfo(p,k,v,true) end
 r.Main_OnCommand(42230,0)
 r.Main_SaveProject(p,false)
 log:write('OK');log:close()
 r.Main_OnCommand(40004,0)
end
r.defer(function()
 local function loop()
  if r.time_precise()-start<{wait:.2f} then r.defer(loop)
  else
   local ok,err=pcall(run)
   if not ok then log:write(tostring(err));log:close();r.Main_OnCommand(40004,0) end
  end
 end
 loop()
end)
""",
        encoding="utf-8",
    )
    ini = host.config().with_name(f"{job}.ini")
    shutil.copyfile(host.config(), ini)
    si = sp.STARTUPINFO()
    si.dwFlags |= sp.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    proc = None
    deadline = time.time() + max(150.0, seconds * 2.5 + wait + 30.0)
    try:
        proc = sp.Popen([str(reaper_exe), "-newinst", "-nosplash", "-cfgfile", str(ini), str(rpp), str(lua)], startupinfo=si)
        while proc.poll() is None:
            if reporter:
                reporter.check_cancel()
            if time.time() > deadline:
                proc.terminate()
                proc.wait(20)
                raise RuntimeError("OpenTune 后台渲染超时")
            time.sleep(0.25)
    except CancelledError:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except Exception:
                proc.kill()
        raise
    finally:
        if not proc or proc.poll() is not None:
            for f in (ini, ini.with_name(f"{job}-wndpos.ini")):
                f.unlink(missing_ok=True)
    msg = log.read_text(encoding="utf-8", errors="replace") if log.exists() else "no log"
    if not msg.endswith("OK") or "OpenTune" not in msg:
        raise RuntimeError(f"OpenTune 后台渲染失败：{msg}")
    if not output.is_file():
        raise RuntimeError("OpenTune 未输出渲染文件")
    return output


def _prepare_opentune_imitation_data(
    x: np.ndarray,
    a: np.ndarray,
    c: np.ndarray,
    segments: list[list[float]],
) -> tuple[np.ndarray, np.ndarray, list[dict], list[tuple[int, int, np.ndarray, float]]]:
    f0 = np.r_[0.0, np.nan_to_num(440.0 * 2.0 ** ((a[1::2] - 69.0) / 12.0), nan=0.0)]
    c_half = np.r_[0.0, c[1::2]]
    corrected = f0 * 2.0 ** (c_half / 12.0)
    rms = np.sqrt(np.clip(nd.uniform_filter1d(x.astype(float) ** 2, 960, mode="constant")[::480], 0.0, None))
    if len(rms) < len(f0):
        rms = np.pad(rms, (0, len(f0) - len(rms)))
    else:
        rms = rms[: len(f0)]
    rms[f0 == 0.0] = 0.0

    notes = []
    pitch_segs = []
    last = 0
    for left, right, mid, target_m, support, cents in segments:
        l_idx = max(last, int(round(left * 100.0)))
        h_idx = min(len(f0), int(round(right * 100.0)) + 1)
        if h_idx <= l_idx:
            continue
        last = h_idx
        hz = str(float(440.0 * 2.0 ** ((mid - 69.0) / 12.0)))
        notes.append(
            dict(
                start=str(l_idx / 100.0),
                end=str(h_idx / 100.0),
                pitch=hz,
                originalPitch=hz,
                pitchOffset=str(cents / 100.0),
                retuneSpeed="0.15",
                pitchDriftScale="0.49",
                vibratoDepth="0.0",
                vibratoRate="7.5",
                outputGainDb="0",
                isVoiced="1",
            )
        )
        pitch_segs.append((l_idx, h_idx, corrected[l_idx:h_idx], 0.15))

    if not pitch_segs:
        raise ValueError("未生成有效的模仿音高片段，无法写入 OpenTune")
    return f0, rms, notes, pitch_segs


def build_editable_opentune_project(
    target_audio: np.ndarray,
    ref_audio: np.ndarray,
    sr: int,
    rpp_path: Path,
    *,
    t_start: float = 0.0,
    bpm: float = 120.0,
    target_name: str = "人声",
    strength: float = 0.90,
    ref_semitones: float = 0.0,
    ref_melodyne: dict | None = None,
    reporter: Reporter | None = None,
) -> dict:
    """Scheme 1: Build an editable OpenTune ARA REAPER project."""
    import melodyne_ara as ma

    t0 = time.time()
    x_mono = to_mono(target_audio)
    ref_mono = to_mono(ref_audio)
    n = len(x_mono)
    if len(ref_mono) < n:
        ref_mono = np.pad(ref_mono, (0, n - len(ref_mono)))
    elif len(ref_mono) > n:
        ref_mono = ref_mono[:n]

    T, a, c, segments, stats = compute_imitate_curve(
        x_mono,
        ref_mono,
        sr,
        strength=strength,
        ref_semitones=ref_semitones,
        ref_melodyne=ref_melodyne,
        t_start=t_start,
        reporter=reporter,
    )
    if reporter:
        reporter.update(70, "写入可编辑 OpenTune ARA 音符与音高曲线…")

    rpp_path.parent.mkdir(parents=True, exist_ok=True)
    media_dir = rpp_path.parent / "Media"
    media_dir.mkdir(parents=True, exist_ok=True)
    dry_wav = media_dir / f"{rpp_path.stem}_干声.wav"
    ref_wav = media_dir / f"{rpp_path.stem}_参考.wav"
    sf.write(str(dry_wav), np.column_stack((x_mono, x_mono)), sr, subtype="PCM_24")
    sf.write(str(ref_wav), np.column_stack((ref_mono, ref_mono)), sr, subtype="PCM_24")

    f0, rms, notes, pitch_segs = _prepare_opentune_imitation_data(x_mono, a, c, segments)
    dur = len(x_mono) / sr
    extra_tracks = (
        f"""  <TRACK {ma._guid()}
    NAME "参考轨对照（静音）"
    PEAKCOL 23561051
    VOLPAN 0.75 0 -1 -1 1
    MUTESOLO 1 0 0
    ISBUS 0 0
    MAINSEND 1 0
    FX 1
{ma._rpp_item("Media\\" + ref_wav.name, t_start, dur, mute=0)}  >
  <TRACK {ma._guid()}
    NAME "原始干声备份（静音）"
    PEAKCOL 24738169
    VOLPAN 1 0 -1 -1 1
    MUTESOLO 1 0 0
    ISBUS 0 0
    MAINSEND 1 0
    FX 1
{ma._rpp_item("Media\\" + dry_wav.name, t_start, dur, mute=0)}  >"""
    )
    rpp_src = _build_opentune_rpp(
        dry_wav,
        f0,
        rms,
        notes,
        pitch_segs,
        t_start=t_start,
        bpm=bpm,
        track_name=f"{target_name} · OpenTune模仿（可微调）",
        extra_tracks_rpp=extra_tracks,
    )
    rpp_path.write_text(rpp_src, encoding="utf-8")
    stats["mode"] = "opentune_edit"
    stats["elapsed_sec"] = round(time.time() - t0, 2)
    stats["editable_rpp"] = str(rpp_path)
    return stats


def build_editable_melodyne_project(
    target_audio: np.ndarray,
    ref_audio: np.ndarray,
    sr: int,
    rpp_path: Path,
    *,
    render_wav_path: Path | None = None,
    t_start: float = 0.0,
    bpm: float = 120.0,
    target_name: str = "人声",
    strength: float = 0.90,
    ref_semitones: float = 0.0,
    vocal_key: int | None = None,
    ref_melodyne: dict | None = None,
    reporter: Reporter | None = None,
) -> dict:
    """Scheme 2: Zero-GUI native Melodyne 5 ARA analysis + programmatic note pitch imitation."""
    import melodyne_ara as ma

    t0 = time.time()
    x_mono = to_mono(target_audio)
    ref_mono = to_mono(ref_audio)
    n = len(x_mono)
    if len(ref_mono) < n:
        ref_mono = np.pad(ref_mono, (0, n - len(ref_mono)))
    elif len(ref_mono) > n:
        ref_mono = ref_mono[:n]

    if float(np.max(np.abs(x_mono))) < 1e-6:
        raise ValueError("待修轨音频为空或静音，无法修音")
    if float(np.max(np.abs(ref_mono))) < 1e-6:
        raise ValueError("参考轨音频为空或静音，无法参考修音")

    # 1) DTW syllable alignment against reference track
    T, a, c, segments, aligned_ref, trust, align_stats = compute_imitate_detail(
        x_mono,
        ref_mono,
        sr,
        strength=strength,
        ref_semitones=ref_semitones,
        ref_melodyne=ref_melodyne,
        t_start=t_start,
        reporter=reporter,
    )

    # 2) Write Media WAVs & minimal Melodyne 5 shell project
    rpp_path.parent.mkdir(parents=True, exist_ok=True)
    media_dir = rpp_path.parent / "Media"
    media_dir.mkdir(parents=True, exist_ok=True)
    dry_wav = media_dir / f"{rpp_path.stem}_干声.wav"
    ref_wav = media_dir / f"{rpp_path.stem}_参考.wav"
    sf.write(str(dry_wav), np.column_stack((x_mono, x_mono)), sr, subtype="PCM_24")
    sf.write(str(ref_wav), np.column_stack((ref_mono, ref_mono)), sr, subtype="PCM_24")

    dur = len(x_mono) / sr
    shell_rpp = ma.build_melodyne_shell_rpp(
        "Media\\" + dry_wav.name,
        dur,
        t_start=t_start,
        bpm=bpm,
        track_name=f"{target_name} · Melodyne模仿（可微调）",
        ref_rel="Media\\" + ref_wav.name,
        ref_len=dur,
    )
    rpp_path.write_text(shell_rpp, encoding="utf-8")

    # 3) Run headless Melodyne 5 native ARA analysis
    if reporter:
        reporter.update(58, "后台启动 Melodyne 5 原生分析人声音符（零键鼠）…")
    cancel_fn = reporter.check_cancel if reporter else None
    ma.run_melodyne_native_analysis(rpp_path, dur, check_cancel=cancel_fn)

    # 4) Patch Melodyne 5 GNBKVAi ARA archive in-place!
    if reporter:
        reporter.update(76, "直写 Melodyne 5 ARA 音符音高与漂移参数…")
    rpp_txt = rpp_path.read_text(encoding="utf-8")
    match, archive = ma.extract_ara_from_rpp(rpp_txt)
    mel_stats = ma.apply_imitation_to_melodyne_archive(
        archive,
        T,
        aligned_ref,
        trust,
        t_start=t_start,
        strength=strength,
        vocal_key=vocal_key,
        ref_melodyne=ref_melodyne,
        ref_semitones=ref_semitones,
    )
    patched_txt = ma.replace_ara_in_rpp(rpp_txt, match, archive)
    rpp_path.write_text(patched_txt, encoding="utf-8")

    # 5) Optional: render Melodyne 5 audio directly to 24-bit WAV for current project new track
    if render_wav_path is not None:
        if reporter:
            reporter.update(84, "使用 Melodyne 5 引擎渲染修音音频…")
        ma.render_melodyne_rpp_to_wav(rpp_path, t_start, dur, render_wav_path, check_cancel=cancel_fn)

    stats = {
        **align_stats,
        **mel_stats,
        "mode": "melodyne_wav" if render_wav_path is not None else "melodyne_edit",
        "elapsed_sec": round(time.time() - t0, 2),
        "editable_rpp": str(rpp_path),
    }
    return stats


def render_imitate_opentune(
    x: np.ndarray,
    sr: int,
    T: np.ndarray,
    a: np.ndarray,
    c: np.ndarray,
    segments: list[list[float]],
    reporter: Reporter | None = None,
) -> np.ndarray:
    """Render DTW pitch-imitation curve using OpenTune.vst3 via isolated REAPER instance."""
    if reporter:
        reporter.update(60, "准备 OpenTune ARA 工程数据…")
    with tempfile.TemporaryDirectory(prefix="mimic_ot_") as td:
        work = Path(td)
        media = work / "Media"
        media.mkdir(parents=True, exist_ok=True)
        dry_wav = media / "dry.wav"
        sf.write(str(dry_wav), np.column_stack((x, x)), sr, subtype="PCM_24")

        f0, rms, notes, pitch_segs = _prepare_opentune_imitation_data(x, a, c, segments)
        rpp_src = _build_opentune_rpp(dry_wav, f0, rms, notes, pitch_segs)
        duration = len(x) / sr
        wait_sec = max(12.0, min(42.0, duration * 0.16))
        if reporter:
            reporter.update(72, f"后台启动 OpenTune 渲染（预计等待 {int(wait_sec + 8)} 秒）…")
        rendered = _render_opentune_headless(work, rpp_src, math.ceil(duration * 1000.0) / 1000.0, wait_sec, reporter=reporter)
        y_data, _ = read_audio(rendered, sr)
        y = to_mono(y_data)
        if len(y) < len(x):
            y = np.pad(y, (0, len(x) - len(y)))
        else:
            y = y[: len(x)]

        # Crossfade cleanly back to dry audio on unvoiced / consonant / untouched frames.
        mix_t = nd.gaussian_filter1d(nd.maximum_filter1d((np.abs(c) > 0.015).astype(float), 7), 2.0)
        mix = np.interp(np.arange(len(x)) / sr, T, mix_t)
        out = x.astype(np.float64) + (y.astype(np.float64) - x.astype(np.float64)) * mix
        max_out = float(np.max(np.abs(out)))
        if max_out > 0.98:
            out *= 0.98 / max_out
        return out.astype(np.float32)


def run_tune_arrays(
    target_audio: np.ndarray,
    ref_audio: np.ndarray,
    sr: int,
    *,
    mode: str = "imitate_psola",
    strength: float = 0.90,
    ref_semitones: float = 0.0,
    vocal_key: int | None = None,
    ref_melodyne: dict | None = None,
    t_start: float = 0.0,
    reporter: Reporter | None = None,
) -> tuple[np.ndarray, dict]:
    """Run selected pitch-correction mode on equal-length target & reference buffers."""
    if mode not in MODES:
        raise ValueError(f"不支持的修音模式：{mode}")
    x_mono = to_mono(target_audio)
    ref_mono = to_mono(ref_audio)
    n = len(x_mono)
    if len(ref_mono) < n:
        ref_mono = np.pad(ref_mono, (0, n - len(ref_mono)))
    elif len(ref_mono) > n:
        ref_mono = ref_mono[:n]

    if float(np.max(np.abs(x_mono))) < 1e-6:
        raise ValueError("待修轨音频为空或静音，无法修音")
    if float(np.max(np.abs(ref_mono))) < 1e-6:
        raise ValueError("参考轨音频为空或静音，无法参考修音")

    t0 = time.time()
    if mode == "imitate_psola":
        T, a, c, segments, stats = compute_imitate_curve(
            x_mono,
            ref_mono,
            sr,
            strength=strength,
            ref_semitones=ref_semitones,
            ref_melodyne=ref_melodyne,
            t_start=t_start,
            reporter=reporter,
        )
        out_mono = synth_psola(x_mono, sr, T, a, c, reporter=reporter)
    elif mode == "psola_ref":
        T, a, c, segments, stats = compute_psola_ref_curve(
            x_mono,
            ref_mono,
            sr,
            vocal_key=vocal_key,
            strength=strength,
            ref_semitones=ref_semitones,
            ref_melodyne=ref_melodyne,
            t_start=t_start,
            reporter=reporter,
        )
        out_mono = synth_psola(x_mono, sr, T, a, c, reporter=reporter)
    elif mode == "imitate_opentune":
        T, a, c, segments, stats = compute_imitate_curve(
            x_mono,
            ref_mono,
            sr,
            strength=strength,
            ref_semitones=ref_semitones,
            ref_melodyne=ref_melodyne,
            t_start=t_start,
            reporter=reporter,
        )
        out_mono = render_imitate_opentune(x_mono, sr, T, a, c, segments, reporter=reporter)
    else:
        raise ValueError(f"此模式需要使用工程入口：{mode}")

    out_ch = target_audio.shape[1] if target_audio.ndim == 2 else 1
    if out_ch == 1:
        out_arr = out_mono[:, None]
    else:
        out_arr = np.column_stack([out_mono] * out_ch)

    peak = float(np.max(np.abs(out_mono)))
    stats["mode"] = mode
    stats["elapsed_sec"] = round(time.time() - t0, 2)
    stats["peak_db"] = round(20.0 * math.log10(max(peak, 1e-9)), 2)
    stats["changed"] = bool(float(np.std(out_mono - x_mono)) >= 1e-5)
    return out_arr, stats


def analyze_takefx(project, original, spans, duration, check_cancel):
    """Run Melodyne only on a sibling clone so relative media paths remain unchanged."""
    import melodyne_ara as ma
    stage = project.with_name(f".melodyne_bak_work_{uuid.uuid4().hex}.rpp")
    quote = lambda x: json.dumps(str(x), ensure_ascii=False)
    targets = ",".join(f'[{quote(s["guid"])}]={quote(s["source_name"])}' for s in spans)
    script = (f'local run = assert(loadfile({quote(HERE / "takefx_worker.lua")}))\n'
              f'run({quote(stage)}, {{{targets}}}, {float(duration)}, [[__LOG__]])')
    try:
        stage.write_bytes(original)
        info = ma._run_headless_reaper(stage, script, timeout=max(100, min(245, duration + 95)),
                                       check_cancel=check_cancel)
        if info.strip() != "OK_ANALYZED":
            raise RuntimeError(f"原片段 Melodyne 分析失败，主工程未改动。{info}")
        check_cancel()
        text = stage.read_text(encoding="utf-8-sig")
        before = original.decode("utf-8-sig")
        def layout(txt):
            def normalize(m):
                path = project.parent / (m[2] or m[3])
                return m[1] + '"' + os.path.normcase(os.path.abspath(path)) + '"'
            txt = project_safety.MEDIA.sub(normalize, txt)
            return re.findall(r"(?m)^[ \t]*(?:<TRACK |IGUID |POSITION |LENGTH |MUTE |MUTESOLO |PLAYRATE |SOFFS |FILE ).*$",
                              txt.replace("\r\n", "\n"))
        if layout(before) != layout(text):
            from difflib import unified_diff
            detail = ' '.join(unified_diff(layout(before), layout(text), n=0))[:500]
            raise ValueError(f"副本的轨道、片段或素材与原工程不一致，未写回 {detail}")
        return text
    finally:
        for suffix in ("", "-bak", "-UNDO", "-UNDO.bak"):
            Path(str(stage) + suffix).unlink(missing_ok=True)


def run_job(job_path: Path) -> None:
    spec = json.loads(job_path.read_text(encoding="utf-8-sig"))
    host.configure(spec.get("reaper_dir"), spec.get("resource_dir"))
    progress_file = Path(spec["progress_file"]) if spec.get("progress_file") else None
    result_file = Path(spec["result_file"]) if spec.get("result_file") else None
    cancel_file = Path(spec["cancel_file"]) if spec.get("cancel_file") else None
    cleanup_dir = Path(spec["cleanup_dir"]) if spec.get("cleanup_dir") else None
    reporter = Reporter(progress_file, cancel_file)

    try:
        mode = str(spec.get("mode", "melodyne_inplace"))
        vocal_key_raw = spec.get("vocal_key", -1)
        vocal_key = None if vocal_key_raw is None or int(vocal_key_raw) < 0 else int(vocal_key_raw)
        strength = float(spec.get("strength", 0.90))
        ref_shift = float(spec.get("ref_shift", 0.0))
        t_start = float(spec.get("t_start", 0.0))
        bpm = float(spec.get("bpm", 120.0))
        target_name = str(spec.get("target_name", "人声"))

        if mode in ("melodyne_inplace_prep", "melodyne_inplace_patch"):
            raise ValueError("请关闭旧版模仿修音窗口并重新打开，原工程未改动")

        reporter.update(5, "拼合轨道音频片段…")
        sr = int(spec.get("sr", FS))
        duration = float(spec["duration"])
        total_frames = max(1, int(round(duration * sr)))
        target_ch = int(spec.get("channels", 2))
        target_buf = mix_track_items(spec["target_items"], total_frames, sr=sr, channels=target_ch, reporter=reporter)
        ref_buf = mix_track_items(spec["ref_items"], total_frames, sr=sr, channels=1, reporter=reporter)

        ref_melodyne = spec.get("ref_melodyne")

        if mode == "melodyne_takefx":
            t0 = time.time()
            x_mono = to_mono(target_buf)
            ref_mono = to_mono(ref_buf)
            if len(ref_mono) < len(x_mono):
                ref_mono = np.pad(ref_mono, (0, len(x_mono) - len(ref_mono)))
            elif len(ref_mono) > len(x_mono):
                ref_mono = ref_mono[: len(x_mono)]
            if float(np.max(np.abs(x_mono))) < 1e-6:
                raise ValueError("待修轨音频为空或静音，无法修音")
            if float(np.max(np.abs(ref_mono))) < 1e-6:
                raise ValueError("参考轨音频为空或静音，无法参考修音")

            T, a, c, segments, aligned_ref, trust, align_stats = compute_imitate_detail(
                x_mono,
                ref_mono,
                sr,
                strength=strength,
                ref_semitones=ref_shift,
                ref_melodyne=ref_melodyne,
                t_start=t_start,
                reporter=reporter,
            )
            reporter.update(86, "在工程副本中分析原片段 Melodyne 事件 FX…")
            folder = job_path.parent
            spans = spec["target_spans"]
            if not spans or not spec["target_guid"]:
                raise ValueError("缺少原片段定位信息")
            import melodyne_ara as ma
            project = Path(spec["project_rpp"])
            original = (folder / "input.bin").read_bytes()
            project_safety.backup(original, project.parent, Path(spec["backup_rpp"]))
            staged = analyze_takefx(project, original, spans, duration, reporter.check_cancel)
            reporter.update(95, "只写入选区内可安全修改的音符…")
            match, archive = ma.extract_ara_from_rpp(staged)
            mel_stats = ma.apply_imitation_to_melodyne_archive(
                archive, T, aligned_ref, trust, t_start=t_start, strength=strength,
                vocal_key=vocal_key, target_spans=spans,
                ref_melodyne=ref_melodyne, ref_semitones=ref_shift)
            if mel_stats.get("melodyne_skipped", 0) >= mel_stats["melodyne_total_notes"]:
                raise ValueError("没有可写入的音符，未改动原工程")
            candidate = ma.replace_ara_in_rpp(staged, match, archive).encode("utf-8")
            (folder / "candidate.bin").write_bytes(candidate)
            reporter.update(100, "副本已就绪，等待核对工程状态")
            atomic_write_json(result_file, {
                "ok": True, "track_guid": spec["target_guid"],
                "candidate_sha256": hashlib.sha256(candidate).hexdigest(),
                "stats": {**align_stats, **mel_stats, "elapsed_sec": round(time.time() - t0, 2)}
            })
        elif mode == "opentune_edit":
            rpp_path = Path(spec["output_rpp"])
            stats = build_editable_opentune_project(
                target_buf,
                ref_buf,
                sr,
                rpp_path,
                t_start=t_start,
                bpm=bpm,
                target_name=target_name,
                strength=strength,
                ref_semitones=ref_shift,
                ref_melodyne=ref_melodyne,
                reporter=reporter,
            )
            reporter.update(100, "OpenTune 可编辑工程已生成")
            atomic_write_json(result_file, {"ok": True, "rpp": str(rpp_path), "stats": stats})
        elif mode in ("melodyne_edit", "melodyne_wav"):
            rpp_path = Path(spec["output_rpp"])
            wav_path = Path(spec["output_wav"]) if mode == "melodyne_wav" else None
            stats = build_editable_melodyne_project(
                target_buf,
                ref_buf,
                sr,
                rpp_path,
                render_wav_path=wav_path,
                t_start=t_start,
                bpm=bpm,
                target_name=target_name,
                strength=strength,
                ref_semitones=ref_shift,
                vocal_key=vocal_key,
                ref_melodyne=ref_melodyne,
                reporter=reporter,
            )
            reporter.update(100, "Melodyne 5 修音完成")
            payload = {"ok": True, "rpp": str(rpp_path), "stats": stats}
            if wav_path is not None:
                payload["output"] = str(wav_path)
            atomic_write_json(result_file, payload)
        else:
            out_arr, stats = run_tune_arrays(
                target_buf,
                ref_buf,
                sr,
                mode=mode,
                strength=strength,
                ref_semitones=ref_shift,
                vocal_key=vocal_key,
                ref_melodyne=ref_melodyne,
                t_start=t_start,
                reporter=reporter,
            )

            reporter.update(96, "写入修音后音频文件…")
            out_path = Path(spec["output_wav"])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_out = out_path.with_name(f".{out_path.stem}_{uuid.uuid4().hex[:8]}.tmp.wav")
            sf.write(str(tmp_out), out_arr, sr, subtype="PCM_24")
            os.replace(tmp_out, out_path)

            reporter.update(100, "修音完成")
            atomic_write_json(result_file, {"ok": True, "output": str(out_path), "stats": stats})
    except CancelledError as err:
        atomic_write_json(result_file, {"ok": False, "cancelled": True, "error": str(err)})
    except Exception as err:
        atomic_write_json(
            result_file,
            {"ok": False, "error": str(err), "traceback": traceback.format_exc()},
        )
        raise
    finally:
        if spec.get("mode") == "melodyne_takefx" and cancel_file and cancel_file.exists():
            for name in ("disk.bin", "input.bin", "candidate.bin"):
                (job_path.parent / name).unlink(missing_ok=True)
        if (cleanup_dir and cleanup_dir.is_dir() and not cleanup_dir.is_symlink()
                and not cleanup_dir.is_junction()
                and cleanup_dir.resolve() == job_path.parent.resolve() / "clips"):
            shutil.rmtree(cleanup_dir, ignore_errors=True)


def main() -> None:
    cli = argparse.ArgumentParser(description="REAPER 模仿修音")
    cli.add_argument("--job", type=Path, help="REAPER Lua 生成的任务 JSON")
    cli.add_argument("--target", type=Path, help="待修人声 WAV")
    cli.add_argument("--ref", type=Path, help="参考人声 WAV")
    cli.add_argument("--out", type=Path, help="输出修音后 WAV")
    cli.add_argument("--mode", choices=MODES, default="imitate_psola", help="修音模式")
    cli.add_argument("--strength", type=float, default=0.90, help="模仿/修音强度 0.0~1.0")
    cli.add_argument("--ref-shift", type=float, default=0.0, help="参考轨额外移调半音 (-12~12)")
    cli.add_argument("--key", type=int, default=-1, help="指定大调音阶 C=0..B=11，-1 自动，12 半音阶")
    args = cli.parse_args()

    if args.job:
        run_job(args.job.resolve(strict=True))
        return

    if not args.target or not args.ref or not args.out:
        cli.error("请提供 --job，或同时提供 --target、--ref、--out")

    target_buf, sr = read_audio(args.target.resolve(strict=True), FS)
    ref_buf, _ = read_audio(args.ref.resolve(strict=True), FS)
    vocal_key = None if args.key < 0 else args.key
    if args.mode == "opentune_edit":
        rpp_out = args.out.with_suffix(".rpp")
        stats = build_editable_opentune_project(
            target_buf, ref_buf, sr, rpp_out, strength=args.strength, ref_semitones=args.ref_shift
        )
        print(json.dumps({"ok": True, "rpp": str(rpp_out.resolve()), "stats": stats}, ensure_ascii=False, indent=2))
        return
    if args.mode in ("melodyne_edit", "melodyne_wav"):
        rpp_out = args.out.with_suffix(".rpp")
        wav_out = args.out.with_suffix(".wav") if args.mode == "melodyne_wav" else None
        stats = build_editable_melodyne_project(
            target_buf,
            ref_buf,
            sr,
            rpp_out,
            render_wav_path=wav_out,
            strength=args.strength,
            ref_semitones=args.ref_shift,
            vocal_key=vocal_key,
        )
        res = {"ok": True, "rpp": str(rpp_out.resolve()), "stats": stats}
        if wav_out:
            res["output"] = str(wav_out.resolve())
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    out_arr, stats = run_tune_arrays(
        target_buf,
        ref_buf,
        sr,
        mode=args.mode,
        strength=args.strength,
        ref_semitones=args.ref_shift,
        vocal_key=vocal_key,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(args.out), out_arr, sr, subtype="PCM_24")
    print(json.dumps({"ok": True, "output": str(args.out.resolve()), "stats": stats}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
