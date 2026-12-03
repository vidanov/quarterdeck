#!/bin/sh
# Encode the rendered frames, the narration (no music) and the subtitles into the promo MP4.
set -e
cd "$(dirname "$0")"
ffmpeg -y -framerate 25 -i frames/%06d.jpg -i narration.wav -i subs.srt -vf format=yuv420p -c:v libx264 -preset slow -crf 22 -r 25 \
  -c:a aac -b:a 128k -c:s mov_text -metadata:s:s:0 language=eng -map 0:v -map 1:a -map 2:s -movflags +faststart \
  ../assets/quarterdeck-promo.mp4
