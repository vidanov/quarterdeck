const cl = (x, a = 0, b = 1) => Math.max(a, Math.min(b, x));
const E3 = x => 1 - Math.pow(1 - x, 3);
const EIO = x => x < .5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
const EB = x => { const c1 = 1.70158, c3 = c1 + 1; return 1 + c3 * Math.pow(x - 1, 3) + c1 * Math.pow(x - 1, 2); };
const P = (t, a, d = .6, e = E3) => e(cl((t - a) / d));
const L = (a, b, p) => a + (b - a) * p;
const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

function $(tag, parent, style = '', html = '', cls = '') {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (!/position\s*:/.test(style) && /(^|;)\s*(left|top|right|bottom)\s*:/.test(style)) style = 'position:absolute;' + style;
  e.style.cssText = style; e.innerHTML = html; parent.appendChild(e); return e;
}
const D = (p, st, html = '', cls = '') => $('div', p, st, html, cls);

function S(el, o) {
  let tr = '';
  if (o.x !== undefined || o.y !== undefined) tr += `translate(${(o.x || 0).toFixed(2)}px,${(o.y || 0).toFixed(2)}px) `;
  if (o.s !== undefined) tr += `scale(${o.s.toFixed(4)}) `;
  if (o.r) tr += `rotate(${o.r.toFixed(2)}deg) `;
  el.style.transform = tr;
  if (o.o !== undefined) el.style.opacity = cl(o.o).toFixed(3);
  if (o.b !== undefined) el.style.filter = o.b > 0.1 ? `blur(${o.b.toFixed(1)}px)` : 'none';
}

const pop = (el, p, dy = 28) => S(el, { o: p, y: (1 - p) * dy });
const popS = (el, p) => S(el, { o: cl(p * 1.5), s: L(.62, 1, EB(cl(p))) });

function KW(parent, style, text, cls = 'Hn') {
  const d = D(parent, style, '', cls); d._w = [];
  text.split(' ').forEach(w => {
    if (w === '|') { d.appendChild(document.createElement('br')); return; }
    let c = 'w';
    if (w.includes('*')) { w = w.replace(/\*/g, ''); c += ' lime'; }
    const s = document.createElement('span'); s.className = c; s.textContent = w + ' ';
    d.appendChild(s); d._w.push(s);
  });
  return d;
}

function rev(d, t, t0, stg = .08, dur = .5) {
  d._w.forEach((s, i) => {
    const p = P(t, t0 + i * stg, dur);
    S(s, { o: p, y: (1 - p) * 40, b: (1 - p) * 7 });
  });
}

function TY(el, s, t, t0, cps = 32) {
  el.textContent = s.slice(0, Math.floor(cl((t - t0) * cps, 0, s.length)));
}

function TYH(el, segs, t, t0, cps = 38, caret = true) {
  let n = Math.floor(Math.max(0, (t - t0) * cps));
  const total = segs.reduce((a, s) => a + s[1].length, 0); let h = '';
  for (const [c, s] of segs) {
    if (n <= 0) break; const part = s.slice(0, n); n -= part.length;
    h += c ? `<span class="${c}">${esc(part)}</span>` : esc(part);
  }
  if (caret && t >= t0 && (t - t0) * cps < total + 6)
    h += `<span style="background:var(--lime);color:transparent">_</span>`;
  el.innerHTML = h;
}

const CHECK = (sz = 56, col = '#00d45f') => `<svg width="${sz}" height="${sz}" viewBox="0 0 60 60"><circle cx="30" cy="30" r="26" fill="none" stroke="${col}" stroke-width="4" class="cc" stroke-dasharray="164" stroke-dashoffset="164"/><path d="M18 31 L26 39 L43 22" fill="none" stroke="${col}" stroke-width="5" stroke-linecap="round" class="ck" stroke-dasharray="40" stroke-dashoffset="40"/></svg>`;
function drawCheck(el, p) {
  const c = el.querySelector('.cc'), k = el.querySelector('.ck');
  if (c) c.style.strokeDashoffset = 164 * (1 - cl(p * 1.6));
  if (k) k.style.strokeDashoffset = 40 * (1 - cl(p * 2 - .8));
}

const SC = {};
