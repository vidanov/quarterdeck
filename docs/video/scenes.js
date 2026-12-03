// Quarterdeck promo scenes. Every pixel is a function of scene-local time t.
const CUR = '<svg width="34" height="40" viewBox="0 0 34 40"><path d="M3 2 L3 32 L11 25 L17 38 L23 35 L17 22 L28 22 Z" fill="#fff" stroke="#111" stroke-width="2.5" stroke-linejoin="round"/></svg>';

function WIN(parent, x, y, w, h, src, title = 'Quarterdeck', dark = false) {
  const el = D(parent, `left:${x}px;top:${y}px;width:${w}px;height:${h}px`, '', 'win' + (dark ? ' dark' : ''));
  D(el, '', `<i style="background:#ff5f57"></i><i style="background:#febc2e"></i><i style="background:#28c840"></i><span>${title}</span>`, 'bar');
  const vp = D(el, `top:34px`, '', 'vp');
  const world = D(vp, '', `<img src="assets/${src}.png">`, 'world');
  return { el, vp, world, w, h: h - 34 };
}
function camAt(keys, t) { // keys: [time, cx, cy, z, dur]
  let [, cx, cy, z] = keys[0];
  for (let i = 1; i < keys.length; i++) { const k = keys[i]; const p = P(t, k[0], k[4] || 1.1, EIO); cx = L(cx, k[1], p); cy = L(cy, k[2], p); z = L(z, k[3], p); }
  return [cx, cy, z];
}
function cam(win, keys, t) {
  const [cx, cy, z] = camAt(keys, t); const s = win.w / 1600 * z;
  let tx = win.w / 2 - cx * s, ty = win.h / 2 - cy * s;
  tx = Math.min(0, Math.max(win.w - 1600 * s, tx)); ty = Math.min(0, Math.max(win.h - 1000 * s, ty));
  win.world.style.transform = `translate(${tx.toFixed(2)}px,${ty.toFixed(2)}px) scale(${s.toFixed(4)})`; win.s = s; return s;
}
function RING(world, x, y, w, h, cls = '') { return D(world, `left:${x - 6}px;top:${y - 6}px;width:${w + 12}px;height:${h + 12}px;opacity:0`, '', 'ring ' + cls); }
function ringP(r, t, t0, t1 = 1e9) { const p = P(t, t0, .4) * (1 - P(t, t1, .4)); r.style.opacity = p.toFixed(3); r.style.transform = `scale(${L(1.06, 1, p).toFixed(3)})`; }
function CURSOR(world) { const c = D(world, 'left:0;top:0;opacity:0;z-index:5;transform-origin:0 0', CUR); c._rip = D(world, 'left:0;top:0;width:60px;height:60px;margin:-30px 0 0 -30px;border-radius:50%;border:3px solid #3fbf6f;opacity:0'); return c; }
function cursorUpd(c, keys, t, s, clicks = []) {
  let x = keys[0][1], y = keys[0][2];
  for (let i = 1; i < keys.length; i++) { const p = P(t, keys[i][0] - .7, .7, EIO); x = L(x, keys[i][1], p); y = L(y, keys[i][2], p); }
  c.style.left = x + 'px'; c.style.top = y + 'px'; c.style.opacity = P(t, keys[0][0], .3).toFixed(2);
  let sc = 1 / s; for (const ck of clicks) { const d = t - ck; if (d > 0 && d < .25) sc *= 0.85; }
  c.style.transform = `scale(${sc.toFixed(3)})`;
  const r = c._rip; r.style.left = x + 'px'; r.style.top = y + 'px'; r.style.opacity = 0;
  for (const ck of clicks) { const d = t - ck; if (d > 0 && d < .6) { r.style.opacity = (1 - d / .6).toFixed(2); r.style.transform = `scale(${(L(.4, 1.6, d / .6) / s).toFixed(3)})`; } }
}
function CAP(r, tag, head, sub, y = 300) {
  const o = {}; const box = D(r, `left:110px;top:${y}px;width:480px`);
  o.tag = D(box, 'margin-bottom:18px', tag, 'tag');
  o.h = KW(box, 'font-size:62px;margin-bottom:26px', head, 'Hn');
  o.sub = D(box, '', sub, 'sub');
  return o;
}
function capUpd(o, t, t0, tsub) { pop(o.tag, P(t, t0 - .3, .5), 16); rev(o.h, t, t0 - .2, .06, .5); pop(o.sub, P(t, tsub, .6), 20); }
const RIGHT = [650, 140, 1180, 34 + 738]; // x, y, w, h of the right-hand window (1180/1600 = .7375)

// ---------------------------------------------------------------- hook
SC.hook = { ch: '', build(r) {
  const o = {}; const T = [
    ['mobile-app', ['> Fix the crash in the share sheet', 'reading ShareViewController.swift', 'running xcodebuild test ...', '']],
    ['data-pipeline', ['> Backfill November events', 'batch 11/30  1.38M rows ok', 'batch 12/30  1.41M rows ok', '']],
    ['billing-api', ['> Apply the migration to staging', 'alembic upgrade head --sql | psql', '<span class="amb">Allow this action? [y/n/t]</span>', '']],
    ['docs-site', ['> Rewrite the quick start', 'docs/quickstart.md  212 lines', 'wrote 74 lines', '']],
  ];
  o.t = T.map((tt, i) => { const e = D(r, `left:${760 + (i % 2) * 560}px;top:${150 + Math.floor(i / 2) * 340}px`, `<div class="tb"><i></i><i></i><i></i><span>${tt[0]} - kiro-cli</span></div><div class="lines"></div>`, 'term'); e._l = tt[1]; return e; });
  o.k1 = KW(r, 'left:110px;top:380px;width:640px;font-size:80px', 'Four agents. | Four terminals.', 'Hn');
  o.k2 = KW(r, 'left:110px;top:380px;width:640px;font-size:80px', 'One is waiting. | *Which* *one?*', 'Hn');
  return o;
}, upd(t, A, o) {
  o.t.forEach((e, i) => { const t0 = A.c.h1 + i * .25; S(e, { o: P(t, t0, .5), y: (1 - P(t, t0, .6)) * 40 });
    const n = Math.floor(cl((t - t0 - .3) / .55, 0, 4)); e.querySelector('.lines').innerHTML = e._l.slice(0, n).map(s => `<div>${s}</div>`).join('');
    if (i === 2) e.style.borderColor = `rgba(227,166,63,${(.12 + .5 * P(t, A.w('h2', 'waiting'), .5)).toFixed(2)})`; });
  rev(o.k1, t, A.c.h1); o.k1.style.opacity = 1 - P(t, A.c.h2 - .3, .3);
  rev(o.k2, t, A.c.h2, .09);
}};

// ---------------------------------------------------------------- intro
SC.intro = { ch: '', build(r) {
  const o = {};
  o.logo = D(r, 'left:0;right:0;top:250px;text-align:center', '<img src="assets/icon-512.png" style="width:200px;height:200px">');
  o.name = D(r, 'left:0;right:0;top:470px;text-align:center;font-size:120px', 'Quarterdeck', 'Hn');
  o.sub = D(r, 'left:0;right:0;top:620px;text-align:center', 'A control surface for <span class="acc">Kiro CLI</span> on your Mac', 'sub');
  o.win = WIN(r, 260, 110, 1400, 34 + 875, 'home_clear');
  return o;
}, upd(t, A, o) {
  const out = P(t, A.c.i2 - .2, .7, EIO);
  popS(o.logo, P(t, A.c.i1 - .3, .7)); S(o.logo, { o: cl(P(t, A.c.i1 - .3, .5) * 1.5) * (1 - out), s: L(.6, 1, EB(P(t, A.c.i1 - .3, .7))), y: -out * 120 });
  S(o.name, { o: P(t, A.w('i1', 'control'), .5) * (1 - out), y: (1 - P(t, A.w('i1', 'control'), .6)) * 30 - out * 120 });
  S(o.sub, { o: P(t, A.w('i1', 'Kiro'), .5) * (1 - out), y: (1 - P(t, A.w('i1', 'Kiro'), .6)) * 20 - out * 120 });
  S(o.win.el, { o: P(t, A.c.i2, .6), y: (1 - P(t, A.c.i2, .9, E3)) * 500, s: L(.92, 1, P(t, A.c.i2, .9)) });
  cam(o.win, [[0, 800, 500, 1], [A.w('i2', 'one window'), 800, 480, 1.04, 2]], t);
}};

// ---------------------------------------------------------------- needs
SC.needs = { ch: '01 · WHAT NEEDS YOU', build(r) {
  const o = CAP(r, 'Needs you', 'Attention *first.*', 'Blocked calls, errors and stalled runs sit at the top of the sidebar.');
  o.win = WIN(r, ...RIGHT, 'home2');
  o.r1 = RING(o.win.world, 387, 175, 351, 180, 'amber'); o.r2 = RING(o.win.world, 10, 259, 243, 76, 'amber');
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.n1, A.c.n2);
  const tb = A.w('n2', 'Blocked'), ts = A.w('n2', 'sidebar');
  cam(o.win, [[0, 800, 500, 1], [tb - .3, 560, 290, 1.9], [ts - .4, 260, 300, 1.9]], t);
  ringP(o.r1, t, tb + .4); ringP(o.r2, t, ts + .3);
}};

// ---------------------------------------------------------------- gate
SC.gate = { ch: '02 · APPROVAL GATE', build(r) {
  const o = CAP(r, 'preToolUse hook', 'Nothing runs | *until* *you* *say* *so.*', 'Gating holds each tool call in a hook. Allow or deny from the app.');
  o.win = WIN(r, ...RIGHT, 'billing');
  o.rb = RING(o.win.world, 297, 16, 1259, 99, 'amber');
  o.ra = RING(o.win.world, 1426, 61, 55, 25); o.rd = RING(o.win.world, 1489, 61, 55, 25);
  o.cur = CURSOR(o.win.world);
  o.cmd = D(r, 'left:730px;top:640px;width:1020px;padding:26px 30px;border-radius:16px;background:#141a16;border:1.5px solid rgba(227,166,63,.5);box-shadow:0 30px 80px rgba(0,0,0,.6)',
    '<div class="tag" style="color:var(--amber);margin-bottom:12px">execute_bash · held</div><div class="mono" style="font-size:30px;color:#f1f3f5">alembic upgrade head --sql | psql $STAGING_DB</div>');
  o.exit = D(r, 'left:730px;top:640px;width:1020px;padding:30px;border-radius:16px;background:#141a16;border:1.5px solid rgba(63,191,111,.5);box-shadow:0 30px 80px rgba(0,0,0,.6);display:flex;gap:60px;justify-content:center;font-size:34px;font-weight:700',
    '<span><span class="mono acc">exit 0</span> allow</span><span><span class="mono" style="color:var(--red)">exit 2</span> deny</span><span class="mut" style="font-weight:500">the agent waits</span>');
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.g1, A.w('g1', 'hook'));
  const tc = A.w('g2', 'exact'), ta = A.w('g2', 'Allow'), td = A.w('g2', 'deny');
  const s = cam(o.win, [[0, 800, 500, 1], [A.w('g1', 'approval') - .3, 1180, 120, 1.7]], t);
  ringP(o.rb, t, A.w('g1', 'holds'), tc);
  pop(o.cmd, P(t, tc - .1, .5) * (1 - P(t, A.c.g3 - .2, .4)), 30);
  cursorUpd(o.cur, [[ta - 1.2, 1100, 300], [ta - .1, 1450, 76]], t, s, [ta + .2]);
  ringP(o.ra, t, ta + .2, td); ringP(o.rd, t, td + .1, A.c.g3);
  pop(o.exit, P(t, A.c.g3, .5), 30);
}};

// ---------------------------------------------------------------- phone
SC.phone = { ch: '03 · FROM YOUR PHONE', build(r) {
  const o = CAP(r, 'Tailscale', 'Answer from *your* *phone.*', 'The same page, reached over your tailnet. One token per device, revocable in Settings.');
  o.ph = D(r, 'left:1150px;top:90px', '<div class="notch"></div><img src="assets/phone.png">', 'phone');
  o.ring = RING(o.ph, 20 + 11, 20 + 667, 368, 131);
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.p1, A.w('p1', 'Tailscale'));
  S(o.ph, { o: P(t, A.c.p1, .6), y: (1 - P(t, A.c.p1, .9)) * 300 });
  ringP(o.ring, t, A.c.p2);
}};

// ---------------------------------------------------------------- chat
SC.chat = { ch: '04 · TRANSCRIPT AND COMPOSER', build(r) {
  const o = CAP(r, 'One place to type', 'Read it. *Reply.*', 'The transcript, tool calls folded, and one composer at the bottom.');
  o.win = WIN(r, ...RIGHT, 'mobile');
  o.typ = D(o.win.world, 'left:556px;top:780px;width:740px;height:36px;background:#fff;font-size:15.5px;color:#2b2e33;padding:8px 8px;white-space:pre');
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.c1, A.w('c1', 'transcript'));
  cam(o.win, [[0, 800, 250, 1.3], [A.w('c1', 'composer') - .2, 900, 800, 1.45, 1.2]], t);
  const t0 = A.w('c1', 'composer') + .4; o.typ.style.opacity = t > t0 ? 1 : 0;
  TY(o.typ, 'Guard the optional attachment and add a test for an empty share.', t, t0, 42);
}};

// ---------------------------------------------------------------- models
SC.models = { ch: '05 · MODELS', build(r) {
  const o = CAP(r, 'Model per folder', 'The right model, *per* *project.*', 'New sessions in a folder start with its model. The composer shows and switches the model of each session.');
  o.w1 = WIN(r, ...RIGHT, 'foldermenu');
  o.r1 = RING(o.w1.world, 1240, 58, 172, 28); o.r2 = RING(o.w1.world, 1127, 299, 324, 34);
  o.w2 = WIN(r, ...RIGHT, 'modelmenu');
  o.r3 = RING(o.w2.world, 598, 843, 132, 30); o.cur = CURSOR(o.w2.world);
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.m1, A.c.m2);
  cam(o.w1, [[0, 800, 500, 1], [A.w('m1', 'folder') - .2, 1250, 300, 1.7]], t);
  ringP(o.r1, t, A.w('m1', 'folder') + .5); ringP(o.r2, t, A.w('m1', 'start') );
  const x = P(t, A.c.m2 - .3, .6); o.w2.el.style.opacity = x.toFixed(3);
  const s = cam(o.w2, [[0, 760, 820, 1.6], [A.c.m2, 700, 840, 2.1, 1.5]], t);
  ringP(o.r3, t, A.w('m2', 'model') + .2);
  cursorUpd(o.cur, [[A.w('m2', 'One click') - 1, 900, 760], [A.w('m2', 'One click'), 700, 860]], t, s, [A.w('m2', 'switches')]);
}};

// ---------------------------------------------------------------- stats
SC.stats = { ch: '06 · CREDITS', build(r) {
  const o = CAP(r, 'Stats', 'See what *you* *spend.*', 'Credits per day, per project and per model. Deleted sessions still count.');
  o.win = WIN(r, ...RIGHT, 'stats');
  o.rs = [[387, 228, 1080, 85], [387, 325, 1080, 110], [387, 462, 1080, 190], [387, 670, 1080, 125]].map(b => RING(o.win.world, ...b));
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.s1, A.c.s2);
  const td = A.w('s2', 'day'), tp = A.w('s2', 'project'), tm = A.w('s2', 'model');
  cam(o.win, [[0, 927, 290, 1.2], [td - .3, 927, 380, 1.25, .8], [tp - .3, 927, 560, 1.25, .8], [tm - .3, 927, 730, 1.25, .8]], t);
  ringP(o.rs[0], t, A.c.s1 + .3, td - .3); ringP(o.rs[1], t, td, tp - .2); ringP(o.rs[2], t, tp, tm - .2); ringP(o.rs[3], t, tm);
}};

// ---------------------------------------------------------------- organise
function CROP(parent, x, y, w, src, reg, label) {
  const sc = w / reg[2], h = reg[3] * sc;
  const el = D(parent, `left:${x}px;top:${y}px;width:${w}px;height:${h}px;border-radius:14px;overflow:hidden;background:#fff;box-shadow:0 30px 80px rgba(0,0,0,.55)`);
  D(el, `left:0;top:0;width:1600px;height:1000px;transform-origin:0 0;transform:translate(${-reg[0] * sc}px,${-reg[1] * sc}px) scale(${sc})`, `<img src="assets/${src}.png" style="width:1600px;height:1000px">`);
  if (label) D(el, 'right:14px;bottom:12px', label, 'label');
  return el;
}
SC.organise = { ch: '07 · ORGANISE', build(r) {
  const o = CAP(r, 'Keep work in order', 'Collect. Queue. *Ask.*', 'Collections start a set of sessions together. A stack feeds the next task when a turn ends.', 260);
  o.c1 = CROP(r, 680, 60, 1000, 'collections', [497, 55, 520, 190]);
  o.c2 = CROP(r, 680, 445, 1120, 'stackview', [375, 50, 740, 180]);
  o.c3 = CROP(r, 680, 737, 1120, 'sidechat', [264, 657, 1000, 190], 'illustrative answer');
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.o1, A.c.o2);
  [[o.c1, A.c.o1], [o.c2, A.c.o2], [o.c3, A.c.o3]].forEach(([e, t0]) => S(e, { o: P(t, t0 - .1, .5), y: (1 - P(t, t0 - .1, .7)) * 50 }));
}};

// ---------------------------------------------------------------- calm
SC.calm = { ch: '08 · CALM BY DEFAULT', build(r) {
  const o = CAP(r, 'Clean lists', 'Only *your* *sessions.*', 'Script runs and helper sessions stay hidden. Light and dark follow macOS.');
  o.w1 = WIN(r, ...RIGHT, 'billing_clear');
  o.w2 = WIN(r, ...RIGHT, 'dark', 'Quarterdeck', true);
  o.line = D(r, `left:0;top:${RIGHT[1]}px;width:3px;height:${RIGHT[3]}px;background:#3fbf6f;box-shadow:0 0 20px #3fbf6f;opacity:0`);
  o.rs = RING(o.w1.world, 8, 255, 250, 205);
  return o;
}, upd(t, A, o) {
  capUpd(o, t, A.c.k1, A.c.k2);
  const keys = [[0, 400, 360, 1.6], [A.c.k2 - .2, 800, 500, 1, 1]];
  cam(o.w1, keys, t); cam(o.w2, keys, t);
  ringP(o.rs, t, A.w('k1', 'helper'), A.c.k2 - .3);
  const p = P(t, A.w('k2', 'dark') - .2, 1.6, EIO), cut = (1 - p) * 100;
  o.w2.el.style.clipPath = `inset(0 0 0 ${cut.toFixed(2)}%)`; o.w2.el.style.opacity = p > 0 ? 1 : 0;
  o.line.style.left = (RIGHT[0] + RIGHT[2] * cut / 100) + 'px'; o.line.style.opacity = (p > 0 && p < 1) ? 1 : 0;
}};

// ---------------------------------------------------------------- outro
SC.outro = { ch: '', build(r) {
  const o = {};
  o.logo = D(r, 'left:0;right:0;top:200px;text-align:center', '<img src="assets/icon-512.png" style="width:180px;height:180px">');
  o.name = D(r, 'left:0;right:0;top:400px;text-align:center;font-size:130px', 'Quarterdeck', 'Hn');
  o.tl = KW(r, 'left:0;right:0;top:570px;text-align:center;font-size:52px;font-weight:600;color:#c9ced4', 'Every Kiro session, one *calm* *control* *surface.*', '');
  o.url = D(r, 'left:0;right:0;top:700px;text-align:center', '<span class="chip">github.com/vidanov/quarterdeck</span>');
  o.meta = D(r, 'left:0;right:0;top:790px;text-align:center;font-size:24px;color:#80868e', 'macOS · Kiro CLI · MIT license');
  return o;
}, upd(t, A, o) {
  popS(o.logo, P(t, A.c.x1 - .4, .7));
  S(o.name, { o: P(t, A.c.x1 - .1, .5), y: (1 - P(t, A.c.x1 - .1, .6)) * 30 });
  rev(o.tl, t, A.c.x2, .07);
  pop(o.url, P(t, A.c.x2 + 1.6, .6), 20); pop(o.meta, P(t, A.c.x2 + 2, .6), 20);
}};
