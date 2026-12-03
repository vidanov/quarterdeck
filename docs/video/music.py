"""Ambient music bed for ai-ready-repo video — synthesized in NumPy at 48 kHz."""
import numpy as np, json, soundfile as sf
from scipy.signal import butter, sosfilt
from scipy.signal import resample_poly

SR = 48000

def lpf(a, fc, sr=SR): return sosfilt(butter(4, fc, fs=sr, output='sos'), a)
def bpf(a, lo, hi, sr=SR): return sosfilt(butter(4, [lo, hi], 'band', fs=sr, output='sos'), a)
def norm(a): return a / (np.abs(a).max() + 1e-9)


def chord_pad(freqs, dur, vol=0.18, detune=0.003):
    """Warm, slightly detuned pad from harmonics."""
    n = int(dur * SR); t = np.linspace(0, dur, n, False)
    sig = np.zeros(n, np.float32)
    for f in freqs:
        for k in range(1, 6):
            amp = vol / (k ** 1.4)
            d = 1 + detune * (np.random.rand() * 2 - 1)
            sig += (amp * np.sin(2 * np.pi * f * k * d * t)).astype(np.float32)
    return lpf(sig.astype(np.float64), 1400).astype(np.float32)


def pluck(f, dur=0.8, vol=0.06):
    """Simple plucked string (Karplus–Strong-ish with exp decay)."""
    n = int(dur * SR); t = np.linspace(0, dur, n, False)
    sig = vol * np.sin(2 * np.pi * f * t) * np.exp(-t * 6)
    return bpf(sig.astype(np.float64), 300, 3000).astype(np.float32)


def sub_pulse(f=55, bpm=100, bars=4, vol=0.06):
    """Very soft sub bass pulse on beats."""
    beat = SR * 60 // bpm; n = beat * 4 * bars
    sig = np.zeros(n, np.float32)
    for b in range(bars * 4):
        t = np.linspace(0, 0.12, int(0.12 * SR), False)
        s = (vol * np.sin(2 * np.pi * f * t) * np.exp(-t * 30)).astype(np.float32)
        start = b * beat
        sig[start:start + len(s)] += s
    return sig


def noise_swell(dur=1.2, vol=0.04):
    """Band-passed noise swell."""
    n = int(dur * SR)
    noise = np.random.randn(n).astype(np.float32) * vol
    env = np.linspace(0, 1, n // 2)
    env = np.concatenate([env, np.linspace(1, 0, n - len(env))])
    return bpf((noise * env).astype(np.float64), 400, 2000).astype(np.float32)


def build_music(total_sec):
    """Build looping music bed to cover `total_sec`."""
    # Chord progression: Am9, Fmaj7, Cadd9, G6 (MIDI freqs, root notes)
    CHORDS = [
        [220.0, 261.6, 329.6, 392.0, 493.9],   # Am9
        [174.6, 220.0, 261.6, 329.6, 440.0],   # Fmaj7
        [130.8, 164.8, 196.0, 261.6, 329.6],   # Cadd9
        [196.0, 246.9, 293.7, 392.0, 493.9],   # G6
    ]
    ARPS = [
        [220.0, 261.6, 329.6, 392.0],
        [174.6, 220.0, 261.6, 329.6],
        [130.8, 196.0, 261.6, 329.6],
        [196.0, 246.9, 329.6, 392.0],
    ]

    chord_dur = 8.0  # seconds per chord
    loop_dur = chord_dur * len(CHORDS)
    loops_needed = int(np.ceil((total_sec + 4) / loop_dur)) + 1
    full_n = int(loops_needed * loop_dur * SR)
    music = np.zeros(full_n, np.float32)

    bpm = 100; beat = SR * 60 // bpm
    t_pos = 0

    for _ in range(loops_needed):
        for ci, (chord, arp) in enumerate(zip(CHORDS, ARPS)):
            n = int(chord_dur * SR)
            pad = chord_pad(chord, chord_dur)
            if len(pad) < n: pad = np.pad(pad, (0, n - len(pad)))
            # Arpeggio: 8th notes at bpm=100 → 16 plucks per 8-bar chord
            arp_track = np.zeros(n, np.float32)
            interval = beat // 2
            for bi in range(int(chord_dur * SR / interval)):
                f = arp[bi % len(arp)]
                p = pluck(f * (1 + 0.001 * np.random.randn()))
                pos = bi * interval
                end = min(pos + len(p), n)
                arp_track[pos:end] += p[:end - pos]
            # Sub pulse
            sub = sub_pulse(vol=0.06, bpm=bpm, bars=int(chord_dur // (60 / bpm * 4)))
            sub = sub[:n] if len(sub) >= n else np.pad(sub, (0, n - len(sub)))
            # Noise swell at start of chord
            swell = noise_swell(1.0, 0.04)
            chunk = pad + bpf(arp_track.astype(np.float64), 300, 3000).astype(np.float32) + sub
            chunk[:len(swell)] += swell
            if t_pos + n <= full_n:
                music[t_pos:t_pos + n] += chunk
            t_pos += n

    music = lpf(music.astype(np.float64), 5000).astype(np.float32)
    return music[:int((total_sec + 4) * SR)]


def duck_music(music, narration_sr, narration, total_sec):
    """Duck music under voice using narration envelope."""
    # Resample narration to SR
    nar = resample_poly(narration.astype(np.float64), SR, narration_sr).astype(np.float32)
    n = int(total_sec * SR)
    nar = nar[:n] if len(nar) >= n else np.pad(nar, (0, n - len(nar)))
    music = music[:n] if len(music) >= n else np.pad(music, (0, n - len(music)))

    # Voice envelope: 50 ms moving RMS
    win = int(0.05 * SR); env = np.zeros(n, np.float32)
    for i in range(0, n, win // 4):
        rms = float(np.sqrt(np.mean(nar[i:i+win] ** 2))) if i + win < n else 0
        env[i:i + win // 4] = rms
    # Smooth envelope
    smooth_win = int(0.4 * SR)
    kernel = np.ones(smooth_win) / smooth_win
    env_s = np.convolve(env.astype(np.float64), kernel, mode='same').astype(np.float32)
    # Duck factor: 0.18 when voice active (env > threshold), 0.42 in gaps
    threshold = 0.01
    duck = np.where(env_s > threshold, 0.18, 0.42).astype(np.float32)
    # Smooth duck transitions
    duck = np.convolve(duck.astype(np.float64), np.ones(int(0.1 * SR)) / int(0.1 * SR), mode='same').astype(np.float32)

    # Fade in/out
    fade_in = int(3.0 * SR); fade_out = int(4.0 * SR)
    duck[:fade_in] *= np.linspace(0, 1, fade_in, dtype=np.float32)
    duck[-fade_out:] *= np.linspace(1, 0, fade_out, dtype=np.float32)

    return (music * duck).astype(np.float32)


if __name__ == "__main__":
    tl = json.load(open("timeline.json"))
    total = tl["total"]

    print(f"Building music for {total:.1f}s...")
    music = build_music(total)

    # Load narration
    nar, nar_sr = sf.read("narration.wav", dtype="float32")

    print("Ducking music under voice...")
    ducked = duck_music(music, nar_sr, nar, total)

    # Resample narration to 48kHz for mix
    nar_48 = resample_poly(nar.astype(np.float64), SR, nar_sr).astype(np.float32)
    n = int(total * SR)
    nar_48 = nar_48[:n] if len(nar_48) >= n else np.pad(nar_48, (0, n - len(nar_48)))

    mix = nar_48 * 0.89 + ducked
    mix = mix / (np.abs(mix).max() + 1e-9) * 0.95

    sf.write("mix.wav", mix, SR)
    print(f"mix.wav written ({total:.1f}s @ {SR}Hz)")
