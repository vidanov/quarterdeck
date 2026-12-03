window.TL = null;
const BUILT = {};

function ensure() {
  if (BUILT._ok) return;
  const st = document.getElementById('stage');
  for (const s of TL.scenes) {
    const root = D(st, '', '', 'scene');
    BUILT[s.id] = { root, o: SC[s.id].build(root) };
  }
  BUILT._ok = true;
}

function mkA(s) {
  const txt = TL.texts[s.id];
  return {
    c: s.cues, d: s.segd, dur: s.dur,
    w(cue, word, off = 0) {
      const tx = txt[cue];
      let i = tx.indexOf(word);
      if (i < 0) i = tx.toLowerCase().indexOf(word.toLowerCase());
      if (i < 0) { console.log('MISSING', s.id, cue, word); i = 0; }
      return s.cues[cue] + s.segd[cue] * (i / tx.length) + off;
    }
  };
}

window.renderAt = function (T) {
  window.__T = T;
  ensure();
  const XF = TL.xf;
  let cur = TL.scenes[0];

  TL.scenes.forEach((s, i) => {
    const b = BUILT[s.id], local = T - s.start, last = i == TL.scenes.length - 1;
    if (!(local >= 0 && (local < s.dur + XF || last))) { b.root.style.visibility = 'hidden'; return; }
    if (local < s.dur || last) cur = s;
    const inP = i > 0 ? E3(cl(local / XF)) : 1;
    const outP = (!last && local > s.dur) ? 1 - E3(cl((local - s.dur) / XF)) : 1;
    b.root.style.visibility = 'visible';
    b.root.style.zIndex = i;
    b.root.style.opacity = Math.min(inP, outP).toFixed(3);
    b.root.style.transform = `scale(${(outP < 1 ? 1 + .05 * (1 - outP) : .985 + .015 * inP).toFixed(4)})`;
    b.root.style.filter = outP < 1 ? `blur(${(6 * (1 - outP)).toFixed(1)}px)` : 'none';
    if (!b.A) b.A = mkA(s);
    SC[s.id].upd(local, b.A, b.o);
  });

  // Scene-adaptive blobs
  const b1 = document.getElementById('b1'), b2 = document.getElementById('b2');
  const isCta = cur.id === 'cta';
  b1.style.background = isCta
    ? 'radial-gradient(circle, rgba(0,180,90,.14) 0%, rgba(0,180,90,0) 60%)'
    : 'radial-gradient(circle, rgba(0,150,100,.11) 0%, rgba(0,150,100,0) 62%)';
  b2.style.background = 'radial-gradient(circle, rgba(80,60,200,.09) 0%, rgba(80,60,200,0) 60%)';
  b1.style.transform = `translate(${(-300 + 260 * Math.sin(T * .05)).toFixed(1)}px,${(-500 + 200 * Math.cos(T * .04)).toFixed(1)}px)`;
  b2.style.transform = `translate(${(1000 + 300 * Math.cos(T * .033)).toFixed(1)}px,${(200 + 220 * Math.sin(T * .044)).toFixed(1)}px)`;

  document.getElementById('grid').style.backgroundPosition =
    `${(-T * 6 % 52).toFixed(1)}px ${(-T * 3 % 52).toFixed(1)}px`;

  const ch = SC[cur.id].ch;
  document.getElementById('hudt').textContent = ch;
  document.getElementById('hud').style.opacity = ch ? 1 : 0;
  document.getElementById('mark').style.opacity = ch ? .6 : 0;
  document.getElementById('prog').style.width = (T / TL.total * 1920).toFixed(1) + 'px';
};
