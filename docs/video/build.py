import json, sys, os, numpy as np, soundfile as sf
from scipy.signal import butter, sosfilt
from script import SCENES, SPEAKER

FPS = 25; SR = 24000
LEAD, GAP, TAIL, XF = 0.6, 0.45, 0.9, 0.7

def timeline():
    meta = json.load(open("audio/meta.json"))
    t = 0.0; scenes = []; subs = []; chunks = []; tracks = []
    for sid, segs in SCENES:
        start = t; cues = {}; segd = {}; lt = LEAD
        chunks.append(np.zeros(int(LEAD * SR), np.float32))
        for i, (cue, vo, text) in enumerate(segs):
            a, sr = sf.read(meta[f"{sid}/{cue}"]["file"], dtype="float32")
            cues[cue] = lt; segd[cue] = len(a) / SR
            subs.append((start + lt, start + lt + len(a) / SR, SPEAKER[vo] + text))
            tracks.append((start + lt, len(a) / SR, vo))
            chunks.append(a); lt += len(a) / SR
            is_last_seg = (i == len(segs) - 1)
            is_last_scene = (sid == SCENES[-1][0])
            g = (3.5 if is_last_scene else TAIL) if is_last_seg else GAP
            chunks.append(np.zeros(int(g * SR), np.float32)); lt += g
        scenes.append({"id": sid, "start": start, "dur": lt, "cues": cues, "segd": segd})
        t += lt

    audio = np.concatenate(chunks)
    audio = audio / (np.abs(audio).max() + 1e-9) * 0.89
    sf.write("narration.wav", audio, SR)

    nfr = int(np.ceil(len(audio) / SR * FPS))
    hop = SR // FPS
    amp = {v: [0] * nfr for v in set(x[2] for x in tracks)}
    env = np.array([np.sqrt(np.mean(audio[i*hop:(i+1)*hop] ** 2)) if i*hop < len(audio) else 0 for i in range(nfr)])
    env /= env.max() + 1e-9
    for s0, L, vo in tracks:
        for f in range(int(s0 * FPS), min(nfr, int((s0 + L) * FPS) + 1)):
            amp[vo][f] = round(float(env[f]), 3)

    tl = {
        "scenes": scenes, "xf": XF, "total": len(audio) / SR,
        "amp": amp,
        "texts": {sid: {c: tx for c, v, tx in segs} for sid, segs in SCENES}
    }
    json.dump(tl, open("timeline.json", "w"))

    ts = lambda x: f"{int(x//3600):02d}:{int(x%3600//60):02d}:{x%60:06.3f}".replace('.', ',')
    with open("subs.srt", "w") as f:
        for i, (a, b, tx) in enumerate(subs, 1):
            f.write(f"{i}\n{ts(a)} --> {ts(b)}\n{tx}\n\n")

    print(f"total  {tl['total']:.1f}s")
    for s in scenes:
        print(f"  {s['id']:10s}  start={s['start']:5.1f}  dur={s['dur']:5.1f}")


def page_ctx(p):
    b = p.chromium.launch(channel="chrome", args=["--force-color-profile=srgb"])
    pg = b.new_page(viewport={"width": 1920, "height": 1080})
    msgs = []
    pg.on('console', lambda m: msgs.append(m.text))
    pg.on('pageerror', lambda e: msgs.append('ERR ' + str(e)))
    pg.goto("file://" + os.path.abspath("scenes.html"))
    pg.wait_for_load_state("networkidle")
    pg.evaluate("document.fonts.ready")
    pg.evaluate(f"TL={open('timeline.json').read()}")
    return b, pg, msgs


def preview(specs):
    from playwright.sync_api import sync_playwright
    from PIL import Image
    tl = json.load(open('timeline.json'))
    S = {s['id']: s for s in tl['scenes']}
    times = []
    for sp in specs:
        p = sp.split(':')
        if len(p) == 1:
            times.append(float(p[0]))
        elif len(p) == 2:
            s = S[p[0]]; v = float(p[1])
            times.append(s['start'] + (s['dur'] + v if v < 0 else v))
        else:
            s = S[p[0]]
            times.append(s['start'] + s['cues'][p[1]] + s['segd'][p[1]] * float(p[2]))

    os.makedirs('prev', exist_ok=True)
    for f in os.listdir('prev'): os.remove('prev/' + f)

    with sync_playwright() as pw:
        b, pg, msgs = page_ctx(pw)
        for i, t in enumerate(times):
            pg.evaluate(f'renderAt({t})')
            pg.screenshot(path=f'prev/{i:02d}.png')
        b.close()

    if msgs: print('\n'.join(sorted(set(msgs))))
    fs = sorted(os.listdir('prev'))
    for k in range(0, len(fs), 4):
        c = Image.new('RGB', (1920, 1080), (20, 20, 20))
        for j, fn in enumerate(fs[k:k+4]):
            c.paste(Image.open('prev/' + fn).resize((960, 540)), ((j % 2) * 960, (j // 2) * 540))
        c.save(f'prev/sheet{k // 4}.png')
        print(f"  prev/sheet{k // 4}.png")


def render(part, nparts):
    from playwright.sync_api import sync_playwright
    tl = json.load(open("timeline.json"))
    N = int(np.ceil(tl["total"] * FPS))
    os.makedirs("frames", exist_ok=True)
    lo = N * part // nparts; hi = N * (part + 1) // nparts
    print(f"render part {part}/{nparts}: frames {lo}–{hi}")
    with sync_playwright() as p:
        b, pg, _ = page_ctx(p)
        for f in range(lo, hi):
            pg.evaluate(f"renderAt({f / FPS})")
            pg.screenshot(path=f"frames/{f:06d}.jpg", type="jpeg", quality=92)
        b.close()
    open(f"frames/done_{part}", "w").write(str(hi - lo))
    print(f"part {part} done")


if __name__ == "__main__":
    c = sys.argv[1]
    if c == "timeline": timeline()
    elif c == "preview": preview(sys.argv[2:])
    elif c == "render": render(int(sys.argv[2]), int(sys.argv[3]))
