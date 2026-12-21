"""Automated tests for standalone mimic_tune.py backend."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mimic_tune as mt


def synth_vocal(f0_hz: np.ndarray, sr: int = 48000, amp: float = 0.25) -> np.ndarray:
    """Synthesize a rich harmonic vocal-like tone with an instantaneous f0 contour."""
    phase = 2.0 * np.pi * np.cumsum(f0_hz) / sr
    y = (
        0.55 * np.sin(phase)
        + 0.28 * np.sin(2.0 * phase)
        + 0.14 * np.sin(3.0 * phase)
        + 0.06 * np.sin(4.0 * phase)
    )
    # Envelope fades at edges and silence where f0 == 0
    env = (f0_hz > 0).astype(np.float64)
    from scipy.ndimage import gaussian_filter1d

    env = gaussian_filter1d(env, sigma=int(sr * 0.01))
    out = y * env * amp
    return out.astype(np.float32)


def make_melody_pair(sr: int = 48000, octave_down: bool = False):
    """Create a 4-second 3-note reference & slightly off-pitch/slightly delayed target."""
    dur = 4.0
    n = int(dur * sr)
    t = np.arange(n) / sr
    # C4 (60) -> D4 (62) -> E4 (64)
    ref_midi = np.zeros(n, dtype=np.float64)
    ref_midi[(t >= 0.3) & (t < 1.3)] = 60.0
    ref_midi[(t >= 1.45) & (t < 2.45)] = 62.0
    ref_midi[(t >= 2.6) & (t < 3.6)] = 64.0

    # Target: +45 cents flat/sharp drift and +35ms timing lag
    shift_oct = -12.0 if octave_down else 0.0
    tgt_midi = np.zeros(n, dtype=np.float64)
    tgt_midi[(t >= 0.335) & (t < 1.335)] = 60.0 + shift_oct - 0.55
    tgt_midi[(t >= 1.485) & (t < 2.485)] = 62.0 + shift_oct + 0.50
    tgt_midi[(t >= 2.635) & (t < 3.635)] = 64.0 + shift_oct - 0.45

    ref_hz = np.where(ref_midi > 0, 440.0 * 2.0 ** ((ref_midi - 69.0) / 12.0), 0.0)
    tgt_hz = np.where(tgt_midi > 0, 440.0 * 2.0 ** ((tgt_midi - 69.0) / 12.0), 0.0)
    return synth_vocal(tgt_hz, sr), synth_vocal(ref_hz, sr), ref_midi, shift_oct


class MimicTuneTest(unittest.TestCase):
    def test_imitate_psola_improves_pitch(self):
        tgt, ref, _, _ = make_melody_pair()
        out, stats = mt.run_tune_arrays(tgt[:, None], ref[:, None], mt.FS, mode="imitate_psola", strength=0.95)
        self.assertEqual(out.shape, (len(tgt), 1))
        self.assertTrue(stats["changed"])
        self.assertTrue(np.isfinite(out).all())
        self.assertLess(float(np.max(np.abs(out))), 0.99)

        T = np.arange(0.005, len(tgt) / mt.FS, 0.005)
        p_in = mt.extract_pitch_praat(tgt, mt.FS, T)
        p_ref = mt.extract_pitch_praat(ref, mt.FS, T)
        p_out = mt.extract_pitch_praat(out[:, 0], mt.FS, T)
        mask = np.isfinite(p_in) & np.isfinite(p_ref) & np.isfinite(p_out)
        err_before = float(np.median(np.abs(p_in[mask] - p_ref[mask])) * 100.0)
        err_after = float(np.median(np.abs(p_out[mask] - p_ref[mask])) * 100.0)
        self.assertLess(err_after, err_before * 0.45, f"before={err_before:.1f}c after={err_after:.1f}c")

    def test_imitate_psola_cross_octave(self):
        tgt, ref, _, _ = make_melody_pair(octave_down=True)
        out, stats = mt.run_tune_arrays(tgt[:, None], ref[:, None], mt.FS, mode="imitate_psola", strength=0.95)
        self.assertEqual(stats["octave_shift"], -12)
        T = np.arange(0.005, len(tgt) / mt.FS, 0.005)
        p_in = mt.extract_pitch_praat(tgt, mt.FS, T)
        p_ref = mt.extract_pitch_praat(ref, mt.FS, T) - 12.0
        p_out = mt.extract_pitch_praat(out[:, 0], mt.FS, T)
        mask = np.isfinite(p_in) & np.isfinite(p_ref) & np.isfinite(p_out)
        err_before = float(np.median(np.abs(p_in[mask] - p_ref[mask])) * 100.0)
        err_after = float(np.median(np.abs(p_out[mask] - p_ref[mask])) * 100.0)
        self.assertLess(err_after, err_before * 0.5, f"cross-oct before={err_before:.1f}c after={err_after:.1f}c")

    def test_psola_ref_mode(self):
        tgt, ref, _, _ = make_melody_pair()
        out, stats = mt.run_tune_arrays(
            np.column_stack((tgt, tgt)), ref[:, None], mt.FS, mode="psola_ref", strength=0.95, vocal_key=0
        )
        self.assertEqual(out.shape, (len(tgt), 2))
        self.assertTrue(stats["changed"])
        self.assertTrue(np.isfinite(out).all())

    def test_mix_track_items_and_job_runner(self):
        tgt, ref, _, _ = make_melody_pair()
        half = len(tgt) // 2
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            clips = td / "clips"
            clips.mkdir()
            c1, c2, rf = clips / "tgt_1.wav", clips / "tgt_2.wav", clips / "ref_1.wav"
            sf.write(c1, tgt[: half + 2400], mt.FS, subtype="FLOAT")
            sf.write(c2, tgt[half - 2400 :], mt.FS, subtype="FLOAT")
            sf.write(rf, ref, mt.FS, subtype="FLOAT")

            out_wav = td / "out" / "tuned.wav"
            prog = td / "progress.json"
            res = td / "result.json"
            job = td / "job.json"
            spec = {
                "mode": "imitate_psola",
                "strength": 0.9,
                "ref_shift": 0.0,
                "vocal_key": -1,
                "sr": mt.FS,
                "channels": 2,
                "t_start": 10.0,
                "duration": len(tgt) / mt.FS,
                "target_items": [
                    {"wav": str(c1), "offset": 0.0, "clip_left": 0.0, "full_length": (half + 2400) / mt.FS, "vol": 1.0, "fadein": 0.01, "fadeout": 0.05, "fadein_shape": 0, "fadeout_shape": 1},
                    {"wav": str(c2), "offset": (half - 2400) / mt.FS, "clip_left": 0.0, "full_length": (len(tgt) - half + 2400) / mt.FS, "vol": 1.0, "fadein": 0.05, "fadeout": 0.01, "fadein_shape": 1, "fadeout_shape": 0},
                ],
                "ref_items": [
                    {"wav": str(rf), "offset": 0.0, "clip_left": 0.0, "full_length": len(ref) / mt.FS, "vol": 1.0, "fadein": 0.0, "fadeout": 0.0, "fadein_shape": 0, "fadeout_shape": 0},
                ],
                "output_wav": str(out_wav),
                "progress_file": str(prog),
                "result_file": str(res),
                "cleanup_dir": str(clips),
            }
            job.write_text(json.dumps(spec), encoding="utf-8")
            mt.run_job(job)

            self.assertTrue(out_wav.is_file())
            self.assertFalse(clips.exists(), "cleanup_dir should be removed")
            result = json.loads(res.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            info = sf.info(str(out_wav))
            self.assertEqual(info.samplerate, mt.FS)
            self.assertEqual(info.channels, 2)
            self.assertEqual(info.subtype, "PCM_24")


if __name__ == "__main__":
    unittest.main()
