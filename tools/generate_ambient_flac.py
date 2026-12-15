#!/usr/bin/env python3
"""Generate 12 seamless-looping 48kHz stereo FLAC ambient soundscapes for ThinkSmart View.

Every track is constructed with exact circular periodicity (FFT spectral synthesis + modulo-wrapped
events), so `ffmpeg -stream_loop -1` loops sample-exactly with zero clicks or seams.
"""
from __future__ import annotations

import argparse
import math
import subprocess
import sys
from pathlib import Path

import numpy as np

SR = 48000


def _fft_noise(n: int, rng: np.random.Generator, env_fn, *, corr: float = 0.25) -> tuple[np.ndarray, np.ndarray]:
    """Generate seamless periodic stereo noise shaped by env_fn(freqs)."""
    freqs = np.fft.rfftfreq(n, d=1.0 / SR)
    f_safe = np.maximum(freqs, 0.25)
    env = env_fn(f_safe).astype(np.float64)
    env[0] = 0.0
    m = freqs.shape[0]
    ph_c = rng.uniform(0.0, 2.0 * math.pi, size=m)
    ph_l = rng.uniform(0.0, 2.0 * math.pi, size=m)
    ph_r = rng.uniform(0.0, 2.0 * math.pi, size=m)
    c_spec = env * np.exp(1j * ph_c)
    l_spec = math.sqrt(corr) * c_spec + math.sqrt(1.0 - corr) * env * np.exp(1j * ph_l)
    r_spec = math.sqrt(corr) * c_spec + math.sqrt(1.0 - corr) * env * np.exp(1j * ph_r)
    l = np.fft.irfft(l_spec, n=n).astype(np.float32)
    r = np.fft.irfft(r_spec, n=n).astype(np.float32)
    rms = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    if rms > 1e-12:
        inv = np.float32(1.0 / rms)
        l *= inv
        r *= inv
    return l, r


def _add_wrapped(buf_l: np.ndarray, buf_r: np.ndarray, start: int, sig: np.ndarray, pan: float = 0.5, gain: float = 1.0):
    """Add mono event `sig` into stereo buffers with circular wraparound for seamless looping."""
    n = len(buf_l)
    m = len(sig)
    gl = np.float32(gain * math.cos(pan * math.pi * 0.5))
    gr = np.float32(gain * math.sin(pan * math.pi * 0.5))
    idx = start % n
    end = idx + m
    if end <= n:
        buf_l[idx:end] += sig * gl
        buf_r[idx:end] += sig * gr
    else:
        first = n - idx
        buf_l[idx:] += sig[:first] * gl
        buf_r[idx:] += sig[:first] * gr
        rem = m - first
        buf_l[:rem] += sig[first:] * gl
        buf_r[:rem] += sig[first:] * gr


def _normalize_stereo(l: np.ndarray, r: np.ndarray, target_rms: float = 0.14, peak_cap: float = 0.85) -> np.ndarray:
    """Normalize stereo track to consistent comfortable RMS with soft peak limiting."""
    rms = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    if rms > 1e-12:
        scale = target_rms / rms
        l = l * scale
        r = r * scale
    peak = max(float(np.max(np.abs(l))), float(np.max(np.abs(r))))
    if peak > peak_cap:
        # Gentle tanh soft clip
        l = np.tanh(l / peak_cap) * peak_cap
        r = np.tanh(r / peak_cap) * peak_cap
    stereo = np.empty((len(l), 2), dtype=np.float32)
    stereo[:, 0] = np.clip(l, -0.95, 0.95)
    stereo[:, 1] = np.clip(r, -0.95, 0.95)
    return stereo


def gen_white_noise(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(1011)
    l, r = _fft_noise(n, rng, lambda f: 1.0 / (1.0 + (75.0 / f) ** 2) / (1.0 + (f / 10500.0) ** 3), corr=0.15)
    return _normalize_stereo(l, r, target_rms=0.11)


def gen_pink_noise(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(1122)
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.5) / (1.0 + (45.0 / f) ** 2) / (1.0 + (f / 8500.0) ** 3), corr=0.20)
    return _normalize_stereo(l, r, target_rms=0.13)


def gen_brown_noise(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(1233)
    l, r = _fft_noise(n, rng, lambda f: (f ** -1.0) / (1.0 + (32.0 / f) ** 3) / (1.0 + (f / 1600.0) ** 3), corr=0.30)
    return _normalize_stereo(l, r, target_rms=0.16)


def gen_rain(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(101)
    t = np.arange(n, dtype=np.float32) / SR
    # Steady soft rain sheet (mid-high gentle hiss) with slow breeze swell
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.35) / (1.0 + (220.0 / f) ** 2) / (1.0 + (f / 7000.0) ** 2.5), corr=0.20)
    swell = (0.88 + 0.12 * np.sin(2.0 * math.pi * (2.0 / dur) * t)).astype(np.float32)
    l *= swell
    r *= swell
    # Warm distant roof rumble
    rl, rr = _fft_noise(n, rng, lambda f: (f ** -0.8) / (1.0 + (80.0 / f) ** 2) / (1.0 + (f / 900.0) ** 3), corr=0.45)
    l += rl * 0.35
    r += rr * 0.35
    # Individual raindrop plinks on eaves & leaves
    drop_len = int(SR * 0.035)
    dt = np.arange(drop_len, dtype=np.float32) / SR
    num_drops = dur * 28
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    for _ in range(num_drops):
        pos = int(rng.integers(0, n))
        f0 = float(rng.uniform(900.0, 3400.0))
        decay = float(rng.uniform(0.004, 0.014))
        env = np.exp(-dt / decay) * (1.0 - np.exp(-dt / 0.0005))
        # Subtle upward pitch chirp characteristic of water drops
        sig = (np.sin(2.0 * math.pi * f0 * (1.0 + 3.5 * dt) * dt) * env).astype(np.float32)
        pan = float(rng.uniform(0.08, 0.92))
        amp = float(rng.uniform(0.18, 0.65)) * rms_bed
        _add_wrapped(l, r, pos, sig, pan=pan, gain=amp)
    return _normalize_stereo(l, r, target_rms=0.14)


def gen_waves(dur: int = 32) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(303)
    t = np.arange(n, dtype=np.float32) / SR
    # 4 ocean waves over 32s (~8s per wave) with stereo phase slight offset
    p_l = 0.5 - 0.5 * np.cos(2.0 * math.pi * (4.0 / dur) * t)
    p_r = 0.5 - 0.5 * np.cos(2.0 * math.pi * (4.0 / dur) * t - 0.22)
    # Secondary gentle swell
    s_mod = 0.85 + 0.15 * np.sin(2.0 * math.pi * (2.0 / dur) * t + 0.6)
    surf_l = ((0.22 + 0.78 * (p_l ** 1.7)) * s_mod).astype(np.float32)
    surf_r = ((0.22 + 0.78 * (p_r ** 1.7)) * s_mod).astype(np.float32)
    # Frothy surf wash
    wl, wr = _fft_noise(n, rng, lambda f: (f ** -0.45) / (1.0 + (150.0 / f) ** 2) / (1.0 + (f / 4800.0) ** 2.5), corr=0.25)
    # Deep rolling ocean bass
    bl, br = _fft_noise(n, rng, lambda f: (f ** -1.1) / (1.0 + (35.0 / f) ** 3) / (1.0 + (f / 420.0) ** 3), corr=0.55)
    l = wl * surf_l + bl * (0.5 + 0.6 * p_l).astype(np.float32) * 0.9
    r = wr * surf_r + br * (0.5 + 0.6 * p_r).astype(np.float32) * 0.9
    return _normalize_stereo(l, r, target_rms=0.15)


def gen_forest(dur: int = 32) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(404)
    t = np.arange(n, dtype=np.float32) / SR
    # Gentle rustling foliage breeze with slow stereo drift
    wl, wr = _fft_noise(n, rng, lambda f: (f ** -0.55) / (1.0 + (180.0 / f) ** 2.5) / (1.0 + (f / 3200.0) ** 3), corr=0.20)
    mod_l = (0.65 + 0.35 * np.sin(2.0 * math.pi * (2.0 / dur) * t)).astype(np.float32)
    mod_r = (0.65 + 0.35 * np.sin(2.0 * math.pi * (2.0 / dur) * t + 1.1)).astype(np.float32)
    l = wl * mod_l
    r = wr * mod_r
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    # Soft distant bird calls (gentle frequency-modulated harmonic chirps)
    for _ in range(10):
        base_pos = int(rng.integers(0, n))
        pan = float(rng.uniform(0.1, 0.9))
        notes = int(rng.integers(2, 4))
        base_f = float(rng.uniform(2100.0, 3400.0))
        for k in range(notes):
            dur_n = float(rng.uniform(0.11, 0.19))
            m = int(SR * dur_n)
            nt = np.arange(m, dtype=np.float32) / SR
            env = np.sin(math.pi * nt / dur_n) ** 1.5
            sweep = base_f * (1.0 + float(rng.uniform(-0.12, 0.18)) * (nt / dur_n))
            phase = 2.0 * math.pi * np.cumsum(sweep) / SR
            sig = (np.sin(phase) * env).astype(np.float32)
            _add_wrapped(l, r, base_pos + int(k * SR * 0.22), sig, pan=pan, gain=0.45 * rms_bed)
    return _normalize_stereo(l, r, target_rms=0.13)


def gen_stream(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(455)
    # Sparkling brook water bed
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.25) / (1.0 + (320.0 / f) ** 2.5) / (1.0 + (f / 6800.0) ** 2.5), corr=0.18)
    # Flowing low-mid current
    cl, cr = _fft_noise(n, rng, lambda f: (f ** -0.7) / (1.0 + (90.0 / f) ** 2) / (1.0 + (f / 900.0) ** 3), corr=0.35)
    l += cl * 0.5
    r += cr * 0.5
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    # Rapid babbling water bubbles & resonant gurgles
    bub_len = int(SR * 0.045)
    dt = np.arange(bub_len, dtype=np.float32) / SR
    for _ in range(dur * 38):
        pos = int(rng.integers(0, n))
        f0 = float(rng.uniform(550.0, 2400.0))
        f1 = f0 * float(rng.uniform(1.25, 1.85))
        tau = float(rng.uniform(0.008, 0.022))
        env = np.exp(-dt / tau) * (1.0 - np.exp(-dt / 0.0012))
        freq_t = f0 + (f1 - f0) * (1.0 - np.exp(-dt / 0.012))
        phase = 2.0 * math.pi * np.cumsum(freq_t) / SR
        sig = (np.sin(phase) * env).astype(np.float32)
        _add_wrapped(l, r, pos, sig, pan=float(rng.uniform(0.1, 0.9)), gain=float(rng.uniform(0.25, 0.75)) * rms_bed)
    return _normalize_stereo(l, r, target_rms=0.14)


def gen_night(dur: int = 32) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(505)
    t = np.arange(n, dtype=np.float32) / SR
    # Calm soft summer night breeze
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.85) / (1.0 + (70.0 / f) ** 2.5) / (1.0 + (f / 1600.0) ** 3), corr=0.35)
    l *= (0.85 + 0.15 * np.sin(2.0 * math.pi * (1.0 / dur) * t)).astype(np.float32)
    r *= (0.85 + 0.15 * np.cos(2.0 * math.pi * (1.0 / dur) * t)).astype(np.float32)
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    # 3 gentle crickets at different stereo positions & pitches
    crickets = [
        (4150.0, 0.22, 1.6, 0.0),
        (4480.0, 0.78, 2.0, 0.7),
        (3920.0, 0.48, 3.2, 1.3),
    ]
    chirp_len = int(SR * 0.28)
    ct = np.arange(chirp_len, dtype=np.float32) / SR
    for cf, pan, period, offset in crickets:
        # 4 rapid pulses per chirp
        pulse = (0.5 - 0.5 * np.cos(2.0 * math.pi * 24.0 * ct)) * (np.sin(math.pi * ct / 0.28) ** 1.2)
        sig = ((0.85 * np.sin(2.0 * math.pi * cf * ct) + 0.15 * np.sin(2.0 * math.pi * (cf * 2.0) * ct)) * pulse).astype(np.float32)
        pos_s = offset
        while pos_s < dur - 0.1:
            _add_wrapped(l, r, int(pos_s * SR), sig, pan=pan, gain=0.52 * rms_bed)
            pos_s += period
    return _normalize_stereo(l, r, target_rms=0.12)


def gen_sleep_piano(dur: int = 32) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(606)
    # Very gentle rain backdrop
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.5) / (1.0 + (200.0 / f) ** 2) / (1.0 + (f / 4200.0) ** 3), corr=0.25)
    l *= 0.30
    r *= 0.30
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    # Warm felt-piano chord progression (Cmaj9 -> Am9 -> Fmaj7 -> G6) over 32s (8s each)
    chords = [
        (0.0, [261.63, 329.63, 392.00, 493.88, 587.33]),   # Cmaj9
        (8.0, [220.00, 261.63, 329.63, 392.00, 493.88]),   # Am9
        (16.0, [174.61, 261.63, 329.63, 440.00, 523.25]),  # Fmaj7
        (24.0, [196.00, 293.66, 329.63, 392.00, 493.88]),  # G6
    ]
    note_len = int(SR * 6.5)
    nt = np.arange(note_len, dtype=np.float32) / SR
    for t_start, freqs_c in chords:
        for i, freq in enumerate(freqs_c):
            onset = t_start + i * 0.45
            # Felt piano timbre: soft attack, rich fundamental + soft 2nd/3rd harmonics
            env = (1.0 - np.exp(-nt / 0.035)) * np.exp(-nt / 2.2)
            sig = (
                0.72 * np.sin(2.0 * math.pi * freq * nt)
                + 0.20 * np.sin(2.0 * math.pi * freq * 2.0 * nt) * np.exp(-nt / 1.1)
                + 0.08 * np.sin(2.0 * math.pi * freq * 3.0 * nt) * np.exp(-nt / 0.6)
            ) * env
            pan = 0.25 + 0.50 * (i / max(1, len(freqs_c) - 1))
            _add_wrapped(l, r, int(onset * SR), sig.astype(np.float32), pan=pan, gain=1.65 * rms_bed)
    return _normalize_stereo(l, r, target_rms=0.14)


def gen_fireplace(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(717)
    t = np.arange(n, dtype=np.float32) / SR
    # Warm roaring hearth low-mid rumble
    l, r = _fft_noise(n, rng, lambda f: (f ** -1.05) / (1.0 + (40.0 / f) ** 2.5) / (1.0 + (f / 750.0) ** 3), corr=0.45)
    flicker = (0.78 + 0.22 * np.sin(2.0 * math.pi * (5.0 / dur) * t) * np.cos(2.0 * math.pi * (3.0 / dur) * t)).astype(np.float32)
    l *= flicker
    r *= flicker
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    # Crisp pine-wood crackles & pops
    pop_len = int(SR * 0.018)
    pt = np.arange(pop_len, dtype=np.float32) / SR
    for _ in range(dur * 16):
        pos = int(rng.integers(0, n))
        # High-frequency crackle burst
        burst = rng.standard_normal(pop_len).astype(np.float32)
        burst[1:] = burst[1:] - 0.85 * burst[:-1]  # crisp high-pass
        tau = float(rng.uniform(0.0012, 0.0045))
        env = np.exp(-pt / tau)
        sig = burst * env
        # Occasional deeper wood snap
        if rng.random() < 0.25:
            sig = sig + 0.5 * np.sin(2.0 * math.pi * float(rng.uniform(220.0, 520.0)) * pt) * np.exp(-pt / 0.004)
        _add_wrapped(l, r, pos, sig.astype(np.float32), pan=float(rng.uniform(0.15, 0.85)), gain=float(rng.uniform(0.6, 2.0)) * rms_bed)
    return _normalize_stereo(l, r, target_rms=0.14)


def gen_library(dur: int = 30) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(828)
    # Ultra-quiet warm room tone
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.8) / (1.0 + (55.0 / f) ** 2) / (1.0 + (f / 1400.0) ** 3), corr=0.40)
    rms_bed = math.sqrt(0.5 * (float(np.mean(l * l)) + float(np.mean(r * r))))
    # Soft pencil writing strokes (gentle mid-high friction bursts)
    st_len = int(SR * 0.14)
    st_t = np.arange(st_len, dtype=np.float32) / SR
    for _ in range(dur * 3):
        pos = int(rng.integers(0, n))
        raw = rng.standard_normal(st_len).astype(np.float32)
        # Band-limit roughly via diff + smooth
        raw[1:] = raw[1:] - 0.7 * raw[:-1]
        env = np.sin(math.pi * st_t / 0.14) ** 2
        _add_wrapped(l, r, pos, (raw * env).astype(np.float32), pan=float(rng.uniform(0.25, 0.75)), gain=0.42 * rms_bed)
    # Occasional gentle page turns (0.45s swish)
    pg_len = int(SR * 0.45)
    pg_t = np.arange(pg_len, dtype=np.float32) / SR
    for k in range(4):
        pos = int((k * (dur / 4.0) + float(rng.uniform(1.0, 4.0))) * SR)
        raw = rng.standard_normal(pg_len).astype(np.float32)
        raw = np.convolve(raw, np.array([0.25, 0.5, 0.25], dtype=np.float32), mode='same')
        raw[1:] = raw[1:] - 0.6 * raw[:-1]
        env = (np.sin(math.pi * pg_t / 0.45) ** 1.6) * (0.6 + 0.4 * np.sin(2.0 * math.pi * 4.0 * pg_t))
        _add_wrapped(l, r, pos, (raw * env).astype(np.float32), pan=float(rng.uniform(0.2, 0.8)), gain=0.85 * rms_bed)
    return _normalize_stereo(l, r, target_rms=0.10)


def gen_singing_bowl(dur: int = 32) -> np.ndarray:
    n = SR * dur
    rng = np.random.default_rng(939)
    # Faint warm temple air bed
    l, r = _fft_noise(n, rng, lambda f: (f ** -0.9) / (1.0 + (60.0 / f) ** 2) / (1.0 + (f / 1100.0) ** 3), corr=0.45)
    l *= 0.12
    r *= 0.12
    # 4 ethereal Tibetan singing bowl strikes every 8s with authentic inharmonic partials & slow beating
    strike_len = int(SR * 11.0)
    st = np.arange(strike_len, dtype=np.float32) / SR
    bowls = [
        (0.0, 216.0, 0.35),   # deep resonant bowl
        (8.0, 288.0, 0.65),   # fifth above
        (16.0, 216.0, 0.40),
        (24.0, 324.0, 0.60),  # warm harmonic
    ]
    for onset_s, f0, pan in bowls:
        atk = 1.0 - np.exp(-st / 0.045)
        sig = (
            0.65 * np.sin(2.0 * math.pi * f0 * st) * np.exp(-st / 4.2)
            + 0.25 * np.sin(2.0 * math.pi * (f0 + 0.65) * st) * np.exp(-st / 4.0)  # gentle meditative beating
            + 0.22 * np.sin(2.0 * math.pi * (f0 * 2.756) * st) * np.exp(-st / 2.6)
            + 0.10 * np.sin(2.0 * math.pi * (f0 * 5.404) * st) * np.exp(-st / 1.4)
        ) * atk
        _add_wrapped(l, r, int(onset_s * SR), sig.astype(np.float32), pan=pan, gain=0.35)
    return _normalize_stereo(l, r, target_rms=0.15)


GENERATORS = {
    'white_noise': gen_white_noise,
    'pink_noise': gen_pink_noise,
    'brown_noise': gen_brown_noise,
    'rain': gen_rain,
    'waves': gen_waves,
    'forest': gen_forest,
    'stream': gen_stream,
    'night': gen_night,
    'sleep_piano': gen_sleep_piano,
    'fireplace': gen_fireplace,
    'library': gen_library,
    'singing_bowl': gen_singing_bowl,
}


def write_flac(stereo_f32: np.ndarray, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pcm_s16 = np.clip(stereo_f32 * 32767.0, -32768.0, 32767.0).astype('<i2').tobytes()
    tmp = out_path.with_name(out_path.name + '.tmp.flac')
    proc = subprocess.run(
        [
            'ffmpeg', '-y', '-loglevel', 'error',
            '-f', 's16le', '-ar', str(SR), '-ac', '2', '-i', 'pipe:0',
            '-c:a', 'flac', '-compression_level', '5',
            str(tmp),
        ],
        input=pcm_s16,
        capture_output=True,
    )
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f'ffmpeg failed for {out_path.name}: {proc.stderr.decode("utf-8", "replace")}')
    tmp.replace(out_path)


def main() -> int:
    ap = argparse.ArgumentParser(description='Generate seamless 48kHz stereo ambient FLAC loops')
    ap.add_argument('--out-dir', default='/home/ubuntu/.config/thinksmart-qqmusic/ambient', help='Output directory')
    ap.add_argument('--only', default='', help='Comma-separated preset subset')
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    names = [s.strip() for s in args.only.split(',') if s.strip()] if args.only else list(GENERATORS.keys())
    for name in names:
        if name not in GENERATORS:
            print(f'Unknown preset: {name}', file=sys.stderr)
            return 2
        stereo = GENERATORS[name]()
        dst = out_dir / f'{name}.flac'
        write_flac(stereo, dst)
        print(f'Generated {dst.name} ({dst.stat().st_size // 1024} KiB)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
