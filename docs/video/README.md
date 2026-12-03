# Quarterdeck promo video

Output: `docs/assets/quarterdeck-promo.mp4` (1920x1080, 25 fps, English narration, soft English subtitles) and `docs/assets/quarterdeck-promo-poster.png`.

Method: deterministic HTML scenes rendered frame by frame (narrated-motion-video pipeline). Narration is offline Kokoro TTS (voice `af_heart`). The music bed is synthesized in NumPy by `music.py`, so it carries no license.

## What is real and what is not

- Every app screen is a screenshot of the real Quarterdeck UI from this branch, served by a dev backend.
- The backend ran with `HOME` pointed at a fake home built by `demo-data/make_fakehome.py`. All projects, sessions, prompts, credits and the held tool call are synthetic.
- The side-chat answer is illustrative and labelled so on screen: opening a side chat starts a real kiro-cli helper, so `capture.py` stubs its endpoints.
- `capture.py` shows the fake home path as `~` in the screenshots, because it sits under a temp folder that names the real user.

## Rebuild

Needs: Python 3.12 with `kokoro-onnx soundfile scipy pillow playwright numpy`, Google Chrome, ffmpeg, the Kokoro model files in `~/models/kokoro/`.

1. Fake home: start four `sleep 14400` processes and run `python demo-data/make_fakehome.py <fakehome> <pid> <pid> <pid> <pid>`. Create tmux sessions `kiro-<id>` for the four live sessions on a private tmux socket (`TMUX_TMPDIR=/tmp/qdp`) and list them in `<fakehome>/.osa-kiro/managed.json`, so they show as managed.
2. Dev backend: `HOME=<fakehome> TMUX_TMPDIR=/tmp/qdp DECK_DEV=1 venv/bin/uvicorn backend.api:app --port 19451`, with `frontend/dist` built.
3. Screens: `FAKEHOME=<fakehome> python capture.py <outdir> home2 billing` gives the two screens with a held tool call (scenes 01 and 02). For every other scene, capture with no pending approval: `NOGATE=1 SHOT_WAIT=3500 FAKEHOME=<fakehome> python capture.py <outdir2> home2 billing mobile foldermenu modelmenu stats collections stackview sidechat dark phone`. Copy the PNGs to `assets/`, the clean `home2` and `billing` as `home_clear.png` and `billing_clear.png`.
4. Audio: `python tts.py`, `python build.py timeline`, `python music.py`.
5. Check frames: `python build.py preview scene:cue:0.9 scene:-0.3`, then look at `prev/sheet*.png`.
6. Render: `python build.py render <part> 3` for parts 0, 1, 2 in parallel, then encode with the ffmpeg command in `encode.sh`.

Scene code: `scenes.js` (one block per scene), `scenes.html` (styles), `lib.js` and `runtime.js` (helpers, timeline). Narration text: `script.py`.
