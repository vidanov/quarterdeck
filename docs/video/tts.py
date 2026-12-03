import soundfile as sf, json, os, hashlib
from kokoro_onnx import Kokoro
from script import SCENES, say, VOICES

k = Kokoro(os.path.expanduser("~/models/kokoro/kokoro-v1.0.onnx"), os.path.expanduser("~/models/kokoro/voices-v1.0.bin"))
meta = {}
os.makedirs("audio", exist_ok=True)

for sid, segs in SCENES:
    for cue, vo, text in segs:
        voice = VOICES[vo]
        sp = 1.0
        s = say(text)
        h = hashlib.md5((voice + str(sp) + s).encode()).hexdigest()[:8]
        fn = f"audio/{sid}_{cue}_{h}.wav"
        if not os.path.exists(fn):
            print(f"  synth {sid}/{cue}: {s!r}")
            a, sr = k.create(s, voice=voice, speed=sp, lang="en-us")
            sf.write(fn, a, sr)
        meta[f"{sid}/{cue}"] = {"file": fn, "dur": sf.info(fn).duration}
        print(f"  {sid}/{cue}  {meta[f'{sid}/{cue}']['dur']:.2f}s")

json.dump(meta, open("audio/meta.json", "w"), indent=1)
print("done — audio/meta.json written")
