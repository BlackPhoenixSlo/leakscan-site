// site/video/: overlay prefabs (Google, Google Images, X, Reddit, Mega) on the right half of Jack's take (jack.webm, one take for
// both modes; Jack sits on the left), driven by the video's currentTime. Cues = the data-cue-live / -removed / -out seconds on
// each .vo-pf (site/video/CUES.md, SCRIPT.md). draw(t) is a pure function of t (no CSS transitions): seeking and ?t= show
// the exact frame. URL: ?name=<1-40 letters/digits/space . - _> (texts only) · ?r=<slug> (else the last scan) = a stored scan
// result · ?t=<sec> seek · ?sfx=0 no sound.
// Two modes (html[data-vo-mode]): "generic" (demo persona "JakaBasej": jakabasej.com, @jakabasej; default blurred thumbs, no pill; at data-cue-cta the cta-steps
// end card: a phone replica of the landing, one 10 s take: zoom onto the onlyfans.com/ field, types "Jaka Basej" (or the
// viewer's typed name in its form) as a handle, "Scan now" → "Searching Google, step N of 9…" → the report "87 links found" + tabs + rows →
// "Rewatch this video with YOUR content" + JakaBasej flipping to the typed name (else stays), looping after the video ends) and "named" (?name=, ?r=, the
// last scan or the name bar: her texts, the "for <name>" pill 0 .. 2 s and from data-cue-say (after his last word); nothing is ever spoken (Jack's
// voice only, no speech synthesis); at data-cue-cta the same take typing HER handle (herHandle(): her result's, else a slug of her name),
// "@<her handle>", the report = her result (Links / Sites = the landing's E.reportModel counts, Images = her kept people photos, her top
// titled rows: host + title, her photos blurred, "+N more"; ?name= without a result: her handle on the placeholder rows), ending on a compact
// contact row (no name), held 5 s per loop).
// Production images (named): a scan result (js/scan-engine.js: ?r= → fetchResult(slug) = GET <API>/api/scan-result/<slug>; the
// name bar → runScan = the landing's POST <API>/api/public-scan, onlyfans.com/<handle>) fills the cards like the landing
// hero card (js/inline-scan.js model): Google rows = her real result domains + titles, Google Images grid + every .rm-img
// = her real Google thumbs via <API>/api/thumb (blurred, .rm-img), people photos only: each probed like the landing
// report's gallery() (js/inline-scan.js), kept if it loads >= 16 px and E.isPhoto (js/scan-engine.js) passes, so the
// cards drop the same logos / banners / icons as the report (VideoOverlays.photos = {kept, dropped}); the cta-steps report = hers (above);
// the gap card's wall = her result's sites (hosts, most links first) then his whiteboard names;
// the Mega caption = her folder's size; the after photos = her own SFW photos (GET <API>/api/media/<slug> → /<n>.jpg, unblurred .vo-own; asked for from 5 s of the take),
// else the defaults. A failed scan / read = text only. Leak URLs are read for their host, never rendered.
// While the name bar's scan runs: the .vo-wait status pill ("Searching Google, step N of 9…"); the take plays its intro and
// holds (paused) on the intro's "Building YOUR video…" beat (no intro: just before the first card) until the result lands
// (at most WAIT_MAX s), then plays on.
// Name bar (.vo-nb, under the stage; full screen / theater: the .vo-nb-pill opens it) + the end card's form = rebuild(): in
// place, no reload: named mode + texts, ?name= (then ?r=<slug> once the scan lands) via history.replaceState, the take
// restarts from 0, playing (the submit is the gesture). Reset = generic again.
// Player UI (.vo-ui): full screen = the stage (Fullscreen API, + landscape lock on Android), else (iPhone) a CSS "theater":
// the stage fixed + rotated 90deg (Esc / X / back closes); touch devices: no native controls, own play bar, a tap on the
// stage plays / pauses, "Rotate for full size" hint after the first tap.
// Each prefab: live cue = pops in from the right (0.45 s, scale .6 → 1.08 → 1; google / google-images: SLID_IN, the slide
// only, no pop: the #44 entrance) + kinetic word card; removed cue = the
// snap: 0.25 s shake + flash + "GONE." word card, then the compare wipe (0.95 s; .vo-roll counters roll down meanwhile),
// "Removed" stamp slams in (scale 2 → 1, 0.2 s) + a 12-piece confetti burst; slides out (0.4 s, gone at the out cue).
// google-images taps "Images" at data-cue-tap (default live + 0.6) and shows the image grid 0.3 s later.
// prefers-reduced-motion: css/video.css drops the shake / scale / particles / wipe for plain fades (same custom properties).
// Sound: WebAudio-synthesized pop at live, whoosh + thud at removed, only while playing after the user's play gesture, low volume.
// Captions (.vo-capt): his words as spoken (site/video/transcript.json, same origin, made by tools/video/cues_from_take.py), drawn by
// draw(t): 1-3 words at a time (its chunks), the current word yellow + a small pop, on his left half's lower third or its top
// band while his face is down there (the chunk's band); reduced motion = plain lines (its lines), no pop / highlight; CC toggle
// (.vo-ccb, on by default, localStorage leakscan.cc = '0' off). Never personalized.
// Intro (both modes, the .vo-intro's data-cue-in .. -out, 0.3-9.8 s, before the first card): a compact cta-steps take, the
// SAME engine (steps()) on a runtime clone of the end card's .vo-steps phone, time-warped (no loop): the hero types
// onlyfans.com/jakabasej (generic; the viewer's typed name once typed, as the end card; named: her handle, as the end card), "Scan now", the scan card, then
// the "Building YOUR video…" beat (build()); slides out before the google card. While the name bar's scan runs the take
// holds on that beat (holdAt()). Gap card (.vo-sites, its data-cue-in .. -out, 28.2-34.6 s, "any of these websites…
// like 10,000 of them"): site names from his whiteboard (text only, no logos / URLs) struck "Removed" in turn, the
// counter rolling to 10,000+ (sites()); named + a scan result: her sites' hosts first. Neither is a cued prefab (pfs): no cue rules, no sounds, no confetti.
// Last scan: no ?r= / ?name= → localStorage leakscan.last (js/scan-engine.js remember(), the landing's scan), read at load and
// again on its `storage` event (the landing's mini player iframe, js/pip.js, loaded before her scan finished: it turns hers in place).
// Keys: space = play / pause, Esc closes the theater. textContent only; requests: transcript.json + the scan API above (js/scan-engine.js host) only.
(function () {
  'use strict';
  var root = document.getElementById('vo');
  if (!root) return;
  var IN = 0.45, OUT = 0.4, SHAKE = 0.25, WIPE = 0.95, STAMP = 0.2, BURST = 0.6, KW = 0.6, SLIDE = 160, PILL = 2;   // seconds; px
  var TAP = 0.6, SWAP = 0.3;                // google-images: tap at data-cue-tap (default live + 0.6), grid 0.3 s later
  var SLID_IN = ['google', 'google-images'];   // these slide in from the right (no scale pop)
  var OVERT = [' OnlyFans leaks', ' nude photos', ' leaked videos', ' nudes: full leak'];   // Google rows' titles: <name> + these (= index.html's)
  var GENERIC = 'JakaBasej', WAIT_MAX = 45, HOLD_LEAD = 0.4;   // the scan hold: at most 45 s, 0.4 s before the first card
  // cta-steps: one 10 s take (s into its loop) in a phone replica of the landing: the hero, the camera zooms onto the
  // onlyfans.com/ field, types the name as a handle (DEMO, or what the viewer typed in the form; named: herHandle()), "Scan now"; the scan card
  // ("Searching <place>, step N of 9…", js/scan-engine.js progressInfo); the report card (LEAKS links rolling, tabs, rows)
  // + "Rewatch this video with YOUR content" with the name flip. SCENES = [in, out] per scene (0.2 s fades; the hero fades
  // back in over the loop's last 0.2 s)
  var CYCLE = 10, DEMO = 'Jaka Basej', LEAKS = 87, NSTEP = 9, SCENES = [[0, 4.1], [4.1, 6.8], [6.8, 9.8]];
  var HOLD = 5, SETTLED = 9.65;   // named: the loop holds its settled end (toast + contacts) 5 s, then loops (15 s)
  var INTRO_U = 6.7, BUILD = 6.5, BUILD_BAR = 2.3;   // intro: steps() runs its first 6.7 s (hero + scan card), the beat from 6.5 s in, its bar 2.3 s
  var SITES_STRIKE = 0.7, SITES_STEP = 0.33, SITES_N = 10000, SITES_ROLL = [0.4, 4.6];   // gap card: strike i at 0.7 + i x 0.33 s; the counter 0.4 .. 5 s
  var WHERE = ['Google', 'Google Images', 'X', 'Reddit', 'Mega'], TABS = [LEAKS, 12, 31];   // the placeholder report's tabs
  var q = new URLSearchParams(location.search);
  var video = root.querySelector('.vo-video'), over = root.querySelector('.vo-over'), stage = root.querySelector('.vo-stage');
  var forEl = root.querySelector('.vo-for'), ctaEl = root.querySelector('.vo-cta'), forc = null, ctac = null, who = null, endT = Infinity;
  var introEl = root.querySelector('.vo-intro'), sitesEl = root.querySelector('.vo-sites'), introc = null, sitesc = null;
  if (introEl && ctaEl && ctaEl.querySelector('.vo-steps')) introEl.insertBefore(ctaEl.querySelector('.vo-steps').cloneNode(true), introEl.querySelector('.vo-build'));
  else introEl = null;   // one phone markup: the end card's, cloned (index.html has it once)
  var real = null;   // named + a scan result: report(raw) (her real rows, counts, thumbs); null = the placeholders
  var num = function (el, k) { var v = el.getAttribute(k); return v === null ? NaN : parseFloat(v); };
  var pfs = Array.prototype.map.call(root.querySelectorAll('.vo-pf[data-prefab][data-cue-live]'), function (el) {
    var c = { el: el, id: el.getAttribute('data-prefab'), live: num(el, 'data-cue-live'), removed: num(el, 'data-cue-removed'), out: num(el, 'data-cue-out'),
      tap: num(el, 'data-cue-tap'), rolls: el.querySelectorAll('.vo-roll'), slide: SLID_IN.indexOf(el.getAttribute('data-prefab')) >= 0 };
    if (!isFinite(c.tap)) c.tap = c.live + TAP;
    var burst = document.createElement('span');   // 12 confetti pieces, deterministic spread over the stamp
    burst.className = 'vo-burst';
    for (var i = 0; i < 12; i++) {
      var p = document.createElement('i'), ang = -Math.PI * (0.08 + 0.84 * i / 11), d = 90 + (i * 37) % 70;
      p.style.cssText = '--cx:' + (Math.cos(ang) * d).toFixed(1) + ';--cy:' + (Math.sin(ang) * d).toFixed(1) + ';--cr:' + ((i % 2 ? 1 : -1) * (200 + i * 23)) +
        ';--c:' + ['#ffd400', '#ff3b5c', '#23c483', '#2f80ff'][i % 4] + (i % 3 ? '' : ';border-radius:50%');
      burst.appendChild(p);
    }
    el.appendChild(burst);
    return c;
  });

  var clamp = function (x) { return x < 0 ? 0 : x > 1 ? 1 : x; };
  // captions: CAP.w = [[text, start, end]], CAP.ch / CAP.ln = [[from, to, first, last, band]] (chunks / reduced-motion lines)
  var capEl = root.querySelector('.vo-capt'), CAP = { w: [], ch: [], ln: [], k: null }, CC_POP = 0.12, CC_HOLD = 0.5, WORD_POP = 0.15;
  var ease = function (x) { return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2; };
  var back = function (x) { var c = 1.2, d = x - 1; return 1 + (c + 1) * d * d * d + c * d * d; };   // ease-out with a slight overshoot
  var pop = function (a) { return a < 0.6 ? 0.6 + 0.48 * (1 - Math.pow(1 - a / 0.6, 2)) : 1.08 - 0.08 * ease((a - 0.6) / 0.4); };   // .6 → 1.08 → 1
  var kwPop = function (k) {   // the kinetic word card: [scale, opacity] at k = 0..1 of its 0.6 s
    if (k < 0 || k >= 1) return [1, 0];
    return [k < 0.2 ? 0.4 + 4 * k : k < 0.35 ? 1.2 - (k - 0.2) / 0.75 : 1, k < 0.1 ? k * 10 : k > 0.8 ? (1 - k) * 5 : 1];
  };
  var ROLL = /(\d[\d,]*(?:\.\d+)?)(\s*(?:[KMGT]B|videos?|images?|files?|results?)\b)/g;
  function rolled(src, to, w) {   // every "<n> <unit>" in src rolled from n to `to` over w = 0..1
    if (w <= 0) return src;
    return src.replace(ROLL, function (m, n, unit) {
      var v = parseFloat(n.replace(/,/g, '')), d = (n.split('.')[1] || '').length, x = w >= 1 ? to : to + (v - to) * (1 - w);
      var s = d && w < 1 ? x.toFixed(d) : String(Math.round(x));
      return (n.indexOf(',') >= 0 ? s.replace(/\B(?=(\d{3})+(?!\d))/g, ',') : s) + unit;
    });
  }
  var bump = function (k) { return k > 0 && k < 1 ? Math.sin(Math.PI * k) : 0; };
  var setText = function (el, s) { if (el && el.textContent !== s) el.textContent = s; };
  function typedName() {   // the end card form's name once the viewer typed a valid one, else ''
    var inp = ctaEl && ctaEl.querySelector('input'), v = inp ? inp.value.replace(/\s+/g, ' ').trim() : '';
    return v && NAME_RE.test(v) ? v : '';
  }
  function demoName() { return typedName() || DEMO; }   // what the hero types (generic)
  function herHandle() { return handle(real && real.handle || who || DEMO); }   // named: her result's handle, else a slug of her name
  var handle = function (n) { return n.toLowerCase().replace(/[^\p{L}\p{N}._]/gu, '') || 'creator'; };   // "Jaka Basej" → jakabasej
  var RM = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)');
  function lay(el, pg) {   // el's layout box in its page's px (offsets up to the .vo-pg, untransformed)
    var x = 0, y = 0, w = el.offsetWidth, h = el.offsetHeight;
    for (; el && el !== pg; el = el.offsetParent) { x += el.offsetLeft; y += el.offsetTop; }
    return { x: x, y: y, w: w, h: h };
  }
  function camera(pg, keys, u) {   // keys: [s, [focus x, focus y, scale]] eased between; reduced motion = cuts at the midpoints
    var i = 0, f;
    while (i < keys.length - 1 && u >= keys[i + 1][0]) i++;
    if (i === keys.length - 1 || u < keys[0][0]) f = keys[u < keys[0][0] ? 0 : i][1];
    else {
      var a = keys[i], b = keys[i + 1], w = clamp((u - a[0]) / (b[0] - a[0]));
      w = RM && RM.matches ? (w < 0.5 ? 0 : 1) : ease(w);
      f = [0, 1, 2].map(function (k) { return a[1][k] + (b[1][k] - a[1][k]) * w; });
    }
    var sc = pg.parentNode.parentNode, W = sc.clientWidth, H = sc.clientHeight, T = f[2], pw = pg.offsetWidth * T, ph = pg.offsetHeight * T;
    var x = pw <= W ? (W - pw) / 2 : Math.min(0, Math.max(W - pw, W / 2 - f[0] * T)), y = Math.min(0, Math.max(Math.min(0, H - ph), H / 2 - f[1] * T));
    pg.style.setProperty('--cx', x.toFixed(1));
    pg.style.setProperty('--cy', y.toFixed(1));
    pg.style.setProperty('--cz', T.toFixed(4));
  }
  function steps(c, t) {   // cta-steps at t: u = seconds into its loop (from the card's live cue, = the clip's 0 s)
    var v = c.intro ? Math.min(Math.max(0, t - c.live), INTRO_U) : Math.max(0, t - c.live) % (c.named ? CYCLE + HOLD : CYCLE), u = c.named && !c.intro && v >= SETTLED ? Math.max(SETTLED, v - HOLD) : v;
    var box = c.steps, rr = c.named ? real : null, bs = box.style, h = c.named ? herHandle() : handle(demoName()), q1 = function (s) { return box.querySelector(s); };   // h typed / @ / titles: hers in named mode
    var sc = box.querySelectorAll('.vo-step'), pgs = box.querySelectorAll('.vo-pg'), W = q1('.vo-scr').clientWidth, T0 = W / 390;
    Array.prototype.forEach.call(sc, function (el, i) {
      var a = u - SCENES[i][0], d = SCENES[i][1] - SCENES[i][0], o = i === 0 && u >= SCENES[2][1] ? clamp((u - SCENES[2][1]) / 0.2) : a >= 0 && a < d + 0.2 ? Math.min(i ? clamp(a / 0.2) : 1, clamp((d + 0.2 - a) / 0.2)) : 0;
      el.style.setProperty('--so', o.toFixed(3));
    });
    // 1 the hero: rest → zoom onto the field (caret kept in view) → type → pull back to "Scan now" → press
    var n = Math.round(clamp((u - 1.4) / 1.6) * h.length), typed = h.slice(0, n), pg = pgs[0], fld = lay(q1('.vo-mi'), pg);
    setText(q1('.vo-mi-t'), typed);
    var car = lay(q1('.vo-mi-c'), pg), btn = lay(q1('.vo-mbtn'), pg), TZ = 2.25, vw = W / TZ;
    var rest = [195, 0, T0], field = [Math.max(fld.x + vw / 2 - 10, car.x + 34 - vw / 2), fld.y + fld.h / 2, TZ], press = [195, (fld.y + btn.y + btn.h) / 2, T0];
    camera(pg, u >= SCENES[2][1] ? [[0, rest]] : [[0.6, rest], [1.4, field], [3.1, field], [3.5, press]], u);
    bs.setProperty('--foc', u > 1.2 && u < 3.6 ? '1' : '0');
    bs.setProperty('--caret', u > 1.2 && u < 3.5 && (n < h.length || Math.floor(u * 2.5) % 2 === 0) ? '1' : '0');
    bs.setProperty('--press', bump((u - 3.55) / 0.4).toFixed(3));
    // 2 the scan card: "Searching <place>, step N of 9…", the bar, shimmering skeleton rows
    var p = 1 - Math.pow(1 - clamp((u - 4.4) / 2.2), 2), k = Math.max(1, Math.ceil(p * NSTEP));
    Array.prototype.forEach.call(box.querySelectorAll('.vo-at'), function (el) { setText(el, '@' + h); });
    var card = lay(pgs[1].querySelector('.vo-card'), pgs[1]), top = function (T) { return [card.x - 6 + W / T / 2, card.y - 8 + q1('.vo-scr').clientHeight / T / 2, T]; };
    camera(pgs[1], [[4.1, top(1.3)], [6.8, top(1.42)]], u);
    setText(q1('.vo-ms'), p >= 1 ? 'Done: ' + NSTEP + ' of ' + NSTEP + ' steps' : 'Searching ' + WHERE[Math.min(WHERE.length - 1, Math.floor(p * WHERE.length))] + ', step ' + k + ' of ' + NSTEP + '…');
    bs.setProperty('--bar', p.toFixed(3));
    bs.setProperty('--shim', (1 - (u * 0.8) % 1).toFixed(3));
    // 3 the report card: zoom onto "N links found" while it rolls to LEAKS, pull back over the tabs + rows; the end toast + flip
    var tabs = rr ? [rr.links, rr.nimg, rr.sites] : TABS, L = tabs[0], nr = rr ? Math.min(5, rr.rows.length) : 5;   // her counts (= the landing report's), else the demo's
    var chip = lay(q1('.vo-mc'), pgs[2]), m = Math.round(L * (1 - Math.pow(1 - clamp((u - 7.2) / 0.75), 3))), f = clamp((u - 9.05) / 0.25);
    camera(pgs[2], [[7, top(1.42)], [7.5, [chip.x + chip.w / 2, chip.y + chip.h / 2 - 16, 2.4]], [8.1, [chip.x + chip.w / 2, chip.y + chip.h / 2 - 16, 2.4]], [8.6, top(0.8)]], u);
    setText(q1('.vo-mc-n'), String(m));
    setText(q1('.vo-mc-u'), m === 1 ? ' link found' : ' links found');
    bs.setProperty('--cp', (1 + 0.2 * bump((u - 7.95) / 0.3)).toFixed(3));
    var ttl = [' full set', ' PPV pack', '', ' video bundle', ' photo set'];
    Array.prototype.forEach.call(box.querySelectorAll('.vo-tabs2 b'), function (el, i) { setText(el, String(tabs[i])); });
    setText(q1('.vo-more'), '+ ' + Math.max(0, L - nr) + ' more in the full report');
    Array.prototype.forEach.call(box.querySelectorAll('.vo-row'), function (el, i) {
      var r = rr && rr.rows[i], d = el.querySelector('.vo-dom');   // her top titled rows: host + title (never a URL)
      if (d.__def == null) d.__def = d.textContent;
      setText(d, r ? r.dom : d.__def);
      setText(el.querySelector('.vo-ttl'), r ? r.title : i === 2 ? 'Search results for ' + h : h + ttl[i]);
      el.style.display = rr && !r ? 'none' : '';
      el.style.setProperty('--ro', (u < 7 ? 1 : clamp((u - 8.15 - i * 0.08) / 0.2)).toFixed(3));
    });
    var eo = u < SCENES[2][1] ? clamp((u - 8.75) / 0.3) : clamp((SCENES[2][1] + 0.2 - u) / 0.2);
    bs.setProperty('--eo', eo.toFixed(3));
    bs.setProperty('--es', (0.9 + 0.1 * back(clamp((u - 8.75) / 0.35))).toFixed(4));
    bs.setProperty('--fl', ((f < 0.5 ? f : f - 1) * 180).toFixed(1));   // 0 → 90deg, swap the text, -90 → 0
    setText(q1('.vo-mini-n'), f < 0.5 ? GENERIC : typedName() || GENERIC);   // generic: JakaBasej → the typed name, else stays (named: hidden)
    bs.setProperty('--fp', (1 + 0.3 * bump((u - 9.3) / 0.3)).toFixed(3));
  }
  function build(c, t) {   // the intro's "Building YOUR video…" beat: pops in over the phone, its bar fills
    var s = t - c.live - BUILD, st = c.el.style;
    st.setProperty('--io', clamp(s / 0.25).toFixed(3));
    st.setProperty('--is', (0.85 + 0.15 * back(clamp(s / 0.35))).toFixed(4));
    st.setProperty('--ib', clamp(s / BUILD_BAR).toFixed(3));
  }
  var thousands = function (n) { return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ','); };
  function sites(c, t) {   // the gap card: each site struck + "Removed" in turn (--k 0..1), the counter rolling to 10,000+
    var s = t - c.live, r = clamp((s - SITES_ROLL[0]) / (SITES_ROLL[1] - SITES_ROLL[0])), n = Math.round(SITES_N * (1 - Math.pow(1 - r, 3)));
    setText(c.n, thousands(n) + (r >= 1 ? '+' : ''));
    Array.prototype.forEach.call(c.items, function (el, i) {
      var b = el.querySelector('b'), nm = c.names[i];
      if (b.textContent !== nm) { b.textContent = nm; b.style.setProperty('--fs', Math.min(1, 12 / nm.length).toFixed(3)); }   // a long host shrinks to its tile
      el.style.setProperty('--k', clamp((s - SITES_STRIKE - i * SITES_STEP) / 0.2).toFixed(3));
      el.style.setProperty('--ti', clamp((s - 0.1 - i * 0.04) / 0.15).toFixed(3));
    });
  }
  var cueAt = function (k) { return num(stage, k); };
  var sayEnd = function () { return Math.min(cueAt('data-cue-say'), endT); };   // or when the video ends, if that comes first
  var ctaAt = function () { var c = cueAt('data-cue-cta'); return Math.min(isFinite(c) ? c : cueAt('data-cue-say'), endT); };
  function draw(t) {
    var cards = pfs;
    if (forc) {   // 0 .. PILL s (the take starts talking at once); from the say cue to the cta cue (then the named cta-steps take carries the name)
      var s1 = sayEnd(), early = t < s1;
      forc.live = early ? 0 : s1; forc.out = early ? PILL : ctac ? ctaAt() : Infinity; cards = cards.concat([forc]);
    }
    if (ctac) { ctac.live = ctaAt(); cards = cards.concat([ctac]); }
    if (introc) cards = cards.concat([introc]);
    if (sitesc) cards = cards.concat([sitesc]);
    cards.forEach(function (c) {
      var a = clamp((t - c.live) / IN), b = clamp((t - (c.out - OUT)) / OUT), o = Math.min(clamp(a * 1.5), 1 - b);
      var k = (t - c.removed) / SHAKE, sh = k >= 0 && k < 1 ? 1 - k : 0, r = t - c.removed - SHAKE;
      var w = ease(clamp(r / WIPE)), s = clamp((r - WIPE) / STAMP), bu = clamp((r - WIPE - STAMP) / BURST), st = c.el.style;
      Array.prototype.forEach.call(c.rolls || [], function (el) {
        if (el.__src == null) el.__src = el.textContent;
        var txt = rolled(el.__src, parseFloat(el.getAttribute('data-roll-to')) || 0, w);
        if (el.textContent !== txt) el.textContent = txt;
      });
      if (!(o > 0)) { c.el.setAttribute('data-off', ''); return; }
      c.el.removeAttribute('data-off');
      var kl = kwPop((t - c.live) / KW), kg = kwPop((t - c.removed) / KW);
      st.setProperty('--o', o.toFixed(3));
      st.setProperty('--x', ((1 - back(a)) * SLIDE + b * b * 70 + (sh && sh * 13 * Math.sin(k * 29))).toFixed(2));   // + the snap shake
      st.setProperty('--y', (b * b * 110 + (sh && sh * 8 * Math.cos(k * 37))).toFixed(2));
      st.setProperty('--rot', (sh && sh * 1.6 * Math.sin(k * 23)).toFixed(3));
      st.setProperty('--sc', (c.slide ? 1 : pop(a)).toFixed(4));
      st.setProperty('--f', (sh * sh * 0.85).toFixed(3));
      st.setProperty('--tap', clamp((t - c.tap) / 0.4).toFixed(3));
      st.setProperty('--g', ease(clamp((t - c.tap - SWAP) / 0.3)).toFixed(3));
      st.setProperty('--p', (100 - w * 100).toFixed(2));
      st.setProperty('--w', w.toFixed(3));
      st.setProperty('--h', Math.min(1, 6 * Math.min(w, 1 - w)).toFixed(3));
      st.setProperty('--s', (s * s).toFixed(3));   // ease-in: the stamp slams
      st.setProperty('--b', (1 - Math.pow(1 - bu, 2)).toFixed(3));
      st.setProperty('--bo', (bu > 0 && bu < 1 ? 1 - bu * bu : 0).toFixed(3));
      st.setProperty('--kls', kl[0].toFixed(3));
      st.setProperty('--klo', kl[1].toFixed(3));
      st.setProperty('--kgs', kg[0].toFixed(3));
      st.setProperty('--kgo', kg[1].toFixed(3));
      if (c.steps) steps(c, t);
      if (c.intro) build(c, t);
      if (c.items) sites(c, t);
    });
    captions(t);
    document.documentElement.setAttribute('data-vo-t', t.toFixed(2));
  }
  function capList(words, groups) {   // a chunk / line shows from its first word's start to its last word's end + 0.5 s (or the next one)
    var out = [];
    groups.forEach(function (g, i) {
      var a = words[g[0]], b = words[g[1]], nx = groups[i + 1] && words[groups[i + 1][0]];
      if (a && b) out.push([a[1], Math.min(b[2] + CC_HOLD, nx ? nx[1] : Infinity), g[0], g[1], g[2] === 'hi' ? 'hi' : 'lo']);
    });
    return out;
  }
  function captions(t) {   // pure in t like the cards: seeking / ?t= show the exact words
    if (!capEl) return;
    var plain = !!(RM && RM.matches), list = plain ? CAP.ln : CAP.ch, c = null, i, j;
    for (i = 0; i < list.length && !c; i++) if (list[i][0] <= t && t < list[i][1]) c = list[i];
    if (!c) { if (CAP.k !== null) { CAP.k = null; capEl.setAttribute('data-off', ''); } return; }
    var key = (plain ? 'p' : 'c') + c[2];
    if (CAP.k !== key) {
      CAP.k = key;
      capEl.replaceChildren.apply(capEl, CAP.w.slice(c[2], c[3] + 1).map(function (w) { var e = document.createElement('span'); e.textContent = w[0]; return e; }));
      capEl.setAttribute('data-band', c[4]);
      if (plain) capEl.setAttribute('data-plain', ''); else capEl.removeAttribute('data-plain');
      capEl.removeAttribute('data-off');
    }
    if (plain) return;
    var sp = capEl.children, cur = c[2];
    for (j = c[2]; j <= c[3]; j++) if (CAP.w[j][1] <= t) cur = j;   // the word he is saying (or just said)
    for (j = 0; j < sp.length; j++) {
      var on = c[2] + j === cur, k = (t - CAP.w[c[2] + j][1]) / WORD_POP;
      sp[j].classList.toggle('on', on);
      sp[j].style.setProperty('--ws', (on && k < 1 ? 1 + 0.12 * Math.sin(Math.PI * clamp(k)) : 1).toFixed(3));
    }
    capEl.style.setProperty('--ccs', (0.85 + 0.15 * back(clamp((t - c[0]) / CC_POP))).toFixed(3));
  }
  function fit() { root.querySelector('.vo-box').style.setProperty('--k', (over.clientWidth / 640).toFixed(4)); stage.style.setProperty('--sw', String(stage.clientWidth)); stage.toggleAttribute('data-vo-tiny', stage.clientWidth < 260); }
  fit();
  if (window.ResizeObserver) new ResizeObserver(fit).observe(over); else window.addEventListener('resize', fit);

  // ---------- personalization: values for the [data-vo] slots ----------
  var NAME_RE = /^[\p{L}\p{N} ._-]{1,40}$/u;
  function fill(v) {
    Array.prototype.forEach.call(root.querySelectorAll('[data-vo]'), function (el) {
      var k = el.getAttribute('data-vo');
      if (typeof v[k] !== 'string') return;
      if (el.classList.contains('vo-roll')) el.__src = v[k];
      if (el.textContent !== v[k]) el.textContent = v[k];
    });
  }
  function values(m) {   // m = LeakScanRemovals.model(result) + mine(result), or {name} from ?name= / the generic GENERIC
    var name = m.name, h = (m.handle || name).toLowerCase().replace(/[^a-z0-9_.]/g, '') || 'creator';
    var v = { name: name, site: m.site || (h.replace(/[^a-z0-9-]/g, '') || 'creator') + '.com', ig: m.ig || h, tt: m.tt || m.ig || h, 'mega-title': m.mtitle || name + ' – pack', 'x-l1': m.xtext || name + ' leaked', 'x-l2': m.xtext ? '' : name + ' ' + (m.plat || 'onlyfans'),
      sub: m.sub || 'r/' + (h.replace(/\./g, '').slice(0, 14) || 'creator') + '_leaks', 'rd-title': m.rtitle || name + ' full pack, link in comments' };
    if (m.xat) { v['x-at'] = m.xat; v['x-name'] = m.xat.slice(1); v['x-av'] = m.xat.charAt(1).toUpperCase(); }
    if (m.mmeta) { v['mega-meta'] = m.mmeta; var gb = /\d[\d.,]*\s*[KMGT]B/.exec(m.mmeta); if (gb) v['mega-gb'] = v['mega-cap'] = gb[0]; }
    if (m.mvid != null) v['mega-vid'] = m.mvid + ' files';
    if (m.mimg != null) v['mega-img'] = m.mimg + ' files';
    if (m.host) v.host = m.host;
    if (m.gcount) v['g-count'] = m.gcount;
    return v;
  }
  // her own site + accounts from the raw result, the way personalize.js dict() reads them (it is not loaded here)
  var HANDLE = /^[A-Za-z0-9_.]{1,30}$/, DOMAIN = /^(?=.{4,60}$)[a-z0-9-]+(\.[a-z0-9-]+)+$/;
  function mine(raw) {
    var pr = raw.profile && typeof raw.profile === 'object' ? raw.profile : {}, so = raw.socials && typeof raw.socials === 'object' ? raw.socials : {};
    var ok = function (x) { x = typeof x === 'string' ? x.trim().replace(/^@/, '') : ''; return HANDLE.test(x) ? x : null; };
    var acc = function (k) {
      var a = (Array.isArray(pr.accounts) ? pr.accounts : []).filter(function (a) {
        return a && typeof a.platform === 'string' && a.platform.toLowerCase().replace(/^www\./, '').split('.')[0] === k && ok(a.handle);
      })[0];
      return a ? ok(a.handle) : null;
    };
    var plat = typeof raw.platform === 'string' ? raw.platform.toLowerCase().replace(/^www\./, '').split('.')[0] : '';
    var sd = typeof pr.site_domain === 'string' ? pr.site_domain.trim().toLowerCase() : '', base = ok(pr.username) || ok(raw.handle) || '';
    base = base.toLowerCase().replace(/[^a-z0-9-]/g, '');
    return { site: DOMAIN.test(sd) ? sd : base ? base + '.com' : null,
      ig: ok(so.instagram) || acc('instagram') || (plat === 'instagram' ? ok(raw.handle) : null), tt: acc('tiktok') || (plat === 'tiktok' ? ok(raw.handle) : null) };
  }
  // the scan's thumbs into every .rm-img, cycled, same as js/removals.js render(); a failed one falls back to its default
  function thumbs(list) {   // list = raw scan thumbs, shown via E.put (the probe's cached load, no second request)
    if (!list || !list.length) return;
    Array.prototype.forEach.call(root.querySelectorAll('.rm-img'), function (im, i) {
      var def = im.getAttribute('src');
      im.referrerPolicy = 'no-referrer';
      im.removeAttribute('crossorigin');
      im.addEventListener('error', function () { im.removeAttribute('crossorigin'); im.setAttribute('src', def); }, { once: true });
      E.put(im, list[i % list.length]);
    });
  }
  // ---------- the production scan result → her real rows, counts, thumbs (= js/inline-scan.js model(), not loaded here) ----------
  var E = window.LeakScanEngine, R = window.LeakScanRemovals, noop = function () {};
  if (capEl && window.fetch) fetch('transcript.json', { credentials: 'omit' }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
    var w = j && Array.isArray(j.words) ? j.words : [], ok = w.length && w.every(function (x) { return Array.isArray(x) && typeof x[0] === 'string' && isFinite(x[1]) && isFinite(x[2]); });
    if (!ok) return;
    CAP.w = w; CAP.ch = capList(w, Array.isArray(j.chunks) ? j.chunks : []); CAP.ln = capList(w, Array.isArray(j.lines) ? j.lines : []); CAP.k = null;
    draw(video.currentTime);
  }).catch(noop);
  var GSTATIC = /^https:\/\/[a-z0-9-]+\.gstatic\.com\/[^\s"'<>\\]*$/, okThumb = function (u) { return typeof u === 'string' && u.length <= 600 && GSTATIC.test(u); };
  function str(v, max) {   // text only (never a URL: leak links are read for their host, not shown)
    if (typeof v !== 'string') return null;
    var s = v.replace(/[\u0000-\u001f\u007f\u200b-\u200f\u2028-\u202e]/g, ' ').replace(/\s+/g, ' ').trim();
    return s && s.length <= max && !/[<>{}]|javascript:|data:|https?:\/\/|www\./i.test(s) ? s : null;
  }
  function dom(v) { var d = typeof v === 'string' ? v.trim().toLowerCase().replace(/^www\./, '') : ''; return d.length <= 80 && /^[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(d) ? d : null; }
  function link(u) {
    if (typeof u !== 'string' || u.length > 600 || !/^https?:\/\/[^\s"'<>\\]+$/i.test(u)) return null;
    try { var x = new URL(u); return x.username || x.password ? null : x; } catch (e) { return null; }
  }
  // raw → {slug, handle, links, sites, nimg (the landing card's Links / Sites / Images tabs), rows [{dom, title}] (titled ones),
  // imgs [/api/thumb URLs], gtotal}
  function report(raw) {
    var seen = {}, by = {}, rows = [], res = [], sites = 0, hosts = [];
    var add = function (u, d, title) {
      var x = link(u);
      if (!x || seen[x.href]) return;
      d = dom(d) || dom(x.hostname);
      if (!d) return;
      seen[x.href] = 1;
      rows.push({ dom: d, title: str(title, 200) });
      if (!by[d]) { by[d] = 0; sites++; hosts.push(d); }
      by[d]++;
    };
    (Array.isArray(raw.hits) ? raw.hits : []).slice(0, 1000).forEach(function (h) { if (h) add(h.url, h.domain, h.title); });
    (Array.isArray(raw.results) ? raw.results : []).slice(0, 200).forEach(function (r) {
      if (!r) return;
      add(r.link, r.domain, r.title);
      var x = link(r.link), d = x && (dom(r.domain) || dom(x.hostname));
      if (d) res.push({ link: x.href, domain: d, title: str(r.title, 200), thumb: okThumb(r.thumb) ? r.thumb : null, kind: r.kind === 'video' ? 'video' : 'page' });
    });
    // the landing report's image list (js/inline-scan.js model()): her real images, the ones that open a page first, then
    // video results' stills, 60 at most; people photos only once probed (photoOnly)
    var gi = (Array.isArray(raw.images) ? raw.images : []).slice(0, 200), had = {}, items = E.imageItems(gi, res, okThumb, 60);
    items.forEach(function (it) { had[it.src] = 1; });
    items = items.filter(function (it) { return it.link; }).concat(items.filter(function (it) { return !it.link; }),
      E.imageItems(gi, res, okThumb, Infinity, true).filter(function (it) { return it.video && !had[it.src]; })).slice(0, 60);
    var g = typeof raw.google_total === 'number' && raw.google_total > 0 && raw.google_total < 1e9 ? Math.round(raw.google_total) : null;
    var lm = E.reportModel && E.reportModel(raw, { handle: null, platform: 'onlyfans.com' });   // the landing report's own model: its Links / Sites counts
    return { slug: raw.slug, handle: R && R.model(raw).handle, links: lm ? lm.rows.length : rows.length, sites: lm ? lm.sites.length : sites, nimg: items.length,
      hosts: hosts.sort(function (a, b) { return by[b] - by[a]; }),   // most links first (stable: first seen on a tie)
      rows: rows.filter(function (r) { return r.title; }), imgs: items.map(function (it) { return it.src; }).filter(function (u) { return E.thumb(u); }),   // raw: E.photo / E.put take these
      gtotal: g && 'About ' + g.toLocaleString('en-US') + ' results' };
  }
  function el(tag, cls, kids) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    (kids || []).forEach(function (k) { if (k != null) e.appendChild(typeof k === 'string' ? document.createTextNode(k) : k); });
    return e;
  }
  function pic(src, cls) { var im = el('img', cls); im.alt = ''; im.decoding = 'async'; im.referrerPolicy = 'no-referrer'; E.put(im, src); return im; }   // src: a raw thumb (E.put: the probe's cached load)
  function letter(d, cls) { var s = el('span', cls, [d.charAt(0).toUpperCase()]); s.style.background = E.favColor(d); return s; }
  var swapped = [];   // boxes whose children realize() replaced, each with its default children
  function put(box, kids) {
    if (!box) return;
    if (!box.__kids) { box.__kids = Array.prototype.slice.call(box.childNodes); swapped.push(box); }
    box.replaceChildren.apply(box, kids);
  }
  function unput() { swapped.forEach(function (b) { b.replaceChildren.apply(b, b.__kids); }); }
  // her real hosts + thumbs into the Google / Google Images live layers (titles: <her name> + OVERT) and the cta-steps report (rows' thumbs, the strip)
  function realize() {
    var r = real, im = r.imgs || [], at = function (i) { return im.length ? im[i % im.length] : null; }, q1 = function (s) { return root.querySelector(s); };
    var row = function (x, th, i) {
      return el('div', 'm-result bad', [letter(x.dom, 'fav fav-l'), el('div', '', [el('span', 'm-site', [x.dom]), el('span', 'm-title', [who + OVERT[i]]),
        th.length ? el('span', 'm-thumbs', th.map(function (s, i) { return el('span', 'thumb t' + (i + 1), [pic(s, 'rm-img')]); })) : el('span', 'm-lines', [el('i'), el('i')])])]);
    };
    if (r.rows.length) {
      put(q1('.vo-pf[data-prefab="google"] .rm-live'), r.rows.slice(0, 4).map(function (x, i) { return row(x, i || !im.length ? [] : [at(0), at(1), at(2)], i); }));
      put(q1('.vo-gi .vo-serp'), r.rows.slice(0, 2).map(function (x, i) { return row(x, [], i); }));
      Array.prototype.forEach.call(root.querySelectorAll('.vo-gi .rm-live .gi-cap'), function (b, i) {   // no images yet / none kept: her hosts under the defaults
        var d = r.rows[(i + 2) % r.rows.length].dom;
        put(b, [letter(d, 'gi-fav'), el('span', 'gi-cap-t', [d])]);
      });
    }
    if (im.length) {
      put(q1('.vo-gi .rm-live .vo-grid'), [0, 1, 2, 3, 4, 5].map(function (i) {
        var x = r.rows[i % Math.max(1, r.rows.length)], d = x ? x.dom : r.handle + '.com';
        return el('span', 'vo-gc', [el('span', 'vo-gt', [pic(at(i), 'rm-img')]), el('span', 'gi-cap', [letter(d, 'gi-fav'), el('span', 'gi-cap-t', [d])])]);
      }));
      Array.prototype.forEach.call(root.querySelectorAll('.vo-rows .vo-th, .vo-strip i'), function (b, i) { put(b, [pic(at(i), 'vo-real')]); });   // the end card's report: her people photos, blurred
    }
  }
  // her own SFW photos (the scan's /api/media/<slug>: Instagram etc.) into the Google Images after grid, unblurred; none = defaults
  var owns = root.querySelectorAll('.vo-own');
  Array.prototype.forEach.call(owns, function (im) { im.__def = im.getAttribute('src'); });
  function photos(slug, g, n) {
    if (!window.fetch || !E.clean.slug(slug)) return;
    var base = E.API + '/api/media/' + encodeURIComponent(slug);
    fetch(base, { credentials: 'omit' }).then(function (res) { return res.ok ? res.json() : null; }).then(function (j) {
      if (g !== gen || !j) return;
      var k = Array.isArray(j.images) ? Math.min(j.images.length, 12) : 0;
      if (j.status === 'pending' && (n || 0) < 10) setTimeout(photos, 4000, slug, g, (n || 0) + 1);   // more may come
      if (k) Array.prototype.forEach.call(owns, function (im, i) {
        var src = base + '/' + (i % k) + '.jpg';
        im.referrerPolicy = 'no-referrer';
        im.addEventListener('error', function () { if (im.getAttribute('src') === src) im.setAttribute('src', im.__def); }, { once: true });
        im.setAttribute('src', src);
      });
    }, noop);
  }
  // They wait for PHOTOS_AT s of the take: 600+ KB of them before the first frame compete with it, and they only show from the Images
  // card's after state (~16 s), taking ~8 s next to the video on Slow 4G (measured). Once per result; a ?t= past it or a late result starts them at once.
  var PHOTOS_AT = 5, photosAt = null;
  function photosLater(slug, g) {
    if (photosAt) video.removeEventListener('timeupdate', photosAt);
    var at = photosAt = function () {
      if (g === gen && video.currentTime < PHOTOS_AT) return;
      video.removeEventListener('timeupdate', at);
      if (photosAt === at) photosAt = null;
      if (g === gen) photos(slug, g);
    };
    video.addEventListener('timeupdate', at);
    at();
  }
  // people photos only: each raw thumb's verdict from the engine's E.photo (the landing report's own rule and probe:
  // >= 16 px, E.isPhoto, a 429 retried after RETRY_MS), LANES at a time, GAP s apart (= the engine's paced prober: under
  // /api/thumb's 2/s; a burst got 429s = photos dropped, the Images count below the landing's on iPhone). done(kept) at
  // PROBE_MAX s or once all settled; one settling later → done(kept, true) again: the Images count ends = the landing's.
  // photos: kept / dropped as <API>/api/thumb URLs, settled once every one has its verdict
  var PROBE_MAX = 6, LANES = 2, GAP = 1, people = { kept: [], dropped: [], settled: false };
  function photoOnly(list, done) {
    var left = list.length, ok = {}, fin = false, i = 0, g = gen, end = function (late) {
      if (g !== gen) return;
      if (fin && !late) return;
      fin = true;
      var kept = list.filter(function (u) { return ok[u] === 1; });
      people = { kept: kept.map(E.thumb), dropped: list.filter(function (u) { return ok[u] !== 1; }).map(E.thumb), settled: !left };
      if (api) api.photos = people;
      done(kept, !!late);
    };
    if (!left) return end();
    setTimeout(end, PROBE_MAX * 1000);
    var lane = function () {
      if (i >= list.length || g !== gen) return;
      var u = list[i++];
      E.photo(u, function (v) {
        if (ok[u] != null) return;
        ok[u] = v ? 1 : 0; left--;
        if (!left || fin) end(fin);
        setTimeout(lane, E.paced(u, GAP * 1000));
      });
    };
    for (var k = 0; k < LANES; k++) lane();
  }
  // a scan result → named mode with her texts + real images (people photos only); false if unusable (text only stays);
  // done() once the images are in
  function useResult(raw, done) {
    var m = R && E && R.model(raw);
    if (!m || !E.clean.slug(raw.slug)) return false;
    var o = mine(raw); m.site = o.site; m.ig = o.ig; m.tt = o.tt;
    var r = report(raw);
    m.gcount = r.gtotal;
    apply(values(m));
    personal(m.name);
    photosLater(raw.slug, gen);
    var g = gen, all = r.imgs;
    r.imgs = [];
    real = r;
    wall(r.hosts);
    realize();   // her rows now, her images once probed
    photoOnly(all, function (kept, late) {
      if (g !== gen || real !== r) return;
      r.nimg = kept.length;   // the report's Images tab: what is left, as on the landing
      if (late && r.imgs.length) return draw(video.currentTime);   // a probe past PROBE_MAX: only the count (no thumb reshuffle mid-play)
      r.imgs = kept;
      if (kept.length) thumbs(kept); else if (!all.length) thumbs(m.thumbs);   // all dropped: the defaults stay (text only)
      realize();
      draw(video.currentTime);
      if (done) { done(); done = null; }   // once: a late first photo comes through here too
    });
    draw(video.currentTime);
    return true;
  }
  var seekTo = null;   // the pending ?t=
  function take(at, go) { video.currentTime = at; if (go) video.play().catch(noop); draw(at); }
  function mode(m) { document.documentElement.setAttribute('data-vo-mode', m); }
  var nb = root.querySelector('.vo-nb');
  var cta = function (nm) { return ctaEl ? { el: ctaEl, id: 'cta-steps', out: Infinity, removed: Infinity, tap: Infinity, steps: ctaEl.querySelector('.vo-steps'), named: nm } : null; };
  var timed = function (el, o) {   // the intro / gap card: own data-cue-in .. -out, no snap
    if (!el) return null;
    o.el = el; o.id = el.getAttribute('data-prefab'); o.live = num(el, 'data-cue-in'); o.out = num(el, 'data-cue-out'); o.removed = Infinity; o.tap = Infinity;
    return isFinite(o.live) && isFinite(o.out) ? o : null;
  };
  var intro = function (nm) { return timed(introEl, { steps: introEl && introEl.querySelector('.vo-steps'), named: nm, intro: true }); };
  sitesc = timed(sitesEl, { items: sitesEl && sitesEl.querySelectorAll('.vo-sites-l li'), n: sitesEl && sitesEl.querySelector('.vo-sites-n') });
  var WALL = sitesc ? Array.prototype.map.call(sitesc.items, function (li) { return li.querySelector('b').textContent; }) : [];   // his whiteboard names
  function wall(hosts) { if (sitesc) sitesc.names = hosts.slice(0, WALL.length).concat(WALL).slice(0, WALL.length); }   // her sites first, then his names
  wall([]);
  function personal(n) {
    who = n;
    mode('named');
    ctac = cta(true);   // cta-steps with her name, ending on the contact row
    introc = intro(true);
    if (forEl) forc = { el: forEl, removed: Infinity, tap: Infinity };
    if (nb) { nb.removeAttribute('data-edit'); setText(nb.querySelector('.vo-nb-n'), n); }
  }
  function generic() {   // back to the JakaBasej persona: the end card, no pill
    who = null;
    mode('generic');
    forc = null;
    if (forEl) forEl.setAttribute('data-off', '');
    ctac = cta(false);
    introc = intro(false);
    if (nb) nb.removeAttribute('data-edit');
  }
  // the page's own texts / photos, so a rebuild or Reset starts from them (not from a scan's)
  var slots = root.querySelectorAll('[data-vo]'), imgs = root.querySelectorAll('.rm-img');
  Array.prototype.forEach.call(slots, function (el) { el.__def = el.textContent; });
  Array.prototype.forEach.call(imgs, function (im) { im.__def = im.getAttribute('src'); });
  function apply(v) {
    real = null;
    wall([]);
    unput();
    Array.prototype.forEach.call(slots, function (el) { el.textContent = el.__def; if (el.classList.contains('vo-roll')) el.__src = el.__def; });
    Array.prototype.forEach.call(imgs, function (im) { if (im.getAttribute('src') !== im.__def) im.setAttribute('src', im.__def); });
    Array.prototype.forEach.call(owns, function (im) { if (im.getAttribute('src') !== im.__def) im.setAttribute('src', im.__def); });
    fill(v);
  }
  var gen = 0;   // bumped by every rebuild / Reset: a late scan / media answer for an older one is dropped
  apply(values({ name: GENERIC }));
  generic();
  var name = q.get('name');
  name = name === null ? null : name.replace(/\s+/g, ' ').trim();
  if (name && NAME_RE.test(name)) {   // texts only (no scan without the viewer's submit)
    fill(values({ name: name }));
    personal(name);
  }
  else {   // the shared scan result, same slug rule as js/removals.js (E.currentSlug: ?r= → last scan → none = generic)
    var g0 = gen, load = function (s, g) {
      if (s && E.fetchResult && R) E.fetchResult(s).then(function (raw) { if (g === gen && (who === null || real)) useResult(raw); }, function () { /* generic */ });
    };
    if (E && E.currentSlug && q.get('r') === null) {   // the last scan: also whenever another page of this site (the landing around the mini player) stores a new one
      window.addEventListener('storage', function (e) { if (e.key === 'leakscan.last' && g0 === gen) { var s = E.currentSlug(); if (s && (!real || real.slug !== s)) load(s, gen); } });
    }
    load(E && E.currentSlug ? E.currentSlug() : null, g0);
  }
  var form = ctaEl && ctaEl.querySelector('form'), nbForm = nb && nb.querySelector('form');

  // ---------- clock ----------
  var api = { prefabs: pfs.map(function (c) { return c.id; }).concat(ctac ? [ctac.id] : []), draw: draw, photos: people };
  var gesture = function () { return !navigator.userActivation || navigator.userActivation.hasBeenActive; };

  // ---------- sound effects (synthesized, no files): pop at live, whoosh + thud at removed ----------
  var AC = window.AudioContext || window.webkitAudioContext, SFX = q.get('sfx') !== '0' && !!AC, actx = null, lastT = null, VOL = 0.14;
  function audio() {
    if (!SFX) return null;
    if (!actx) { try { actx = new AC(); } catch (e) { SFX = false; return null; } }
    if (actx.state === 'suspended') actx.resume().catch(function () {});
    return actx;
  }
  function tone(ac, f0, f1, at, dur, vol) {
    var o = ac.createOscillator(), g = ac.createGain();
    o.type = 'sine';
    o.frequency.setValueAtTime(f0, at);
    o.frequency.exponentialRampToValueAtTime(f1, at + dur);
    g.gain.setValueAtTime(vol * VOL, at);
    g.gain.exponentialRampToValueAtTime(0.0001, at + dur);
    o.connect(g).connect(ac.destination);
    o.start(at);
    o.stop(at + dur + 0.02);
  }
  function whoosh(ac, at) {
    var n = Math.round(ac.sampleRate * 0.3), buf = ac.createBuffer(1, n, ac.sampleRate), d = buf.getChannelData(0), seed = 7;
    for (var i = 0; i < n; i++) { seed = (seed * 16807) % 2147483647; d[i] = seed / 1073741823.5 - 1; }
    var src = ac.createBufferSource(), f = ac.createBiquadFilter(), g = ac.createGain();
    src.buffer = buf;
    f.type = 'bandpass';
    f.Q.value = 0.9;
    f.frequency.setValueAtTime(350, at);
    f.frequency.exponentialRampToValueAtTime(2600, at + 0.2);
    g.gain.setValueAtTime(0.0001, at);
    g.gain.exponentialRampToValueAtTime(0.8 * VOL, at + 0.12);
    g.gain.exponentialRampToValueAtTime(0.0001, at + 0.3);
    src.connect(f).connect(g).connect(ac.destination);
    src.start(at);
  }
  var SOUND = { pop: function (ac) { tone(ac, 900, 300, ac.currentTime, 0.12, 1); },
    snap: function (ac) { var t = ac.currentTime; whoosh(ac, t); tone(ac, 150, 45, t + 0.22, 0.3, 1.4); } };
  function sounds(t) {   // a cue crossed during continuous playback (not by a seek)
    var p = lastT;
    lastT = t;
    if (p === null || !(t > p) || t - p > 0.5 || !SFX || !gesture()) return;
    pfs.forEach(function (c) {
      ['live', 'removed'].forEach(function (k) {
        var ac = p < c[k] && c[k] <= t && audio();
        if (ac) SOUND[k === 'live' ? 'pop' : 'snap'](ac);
      });
    });
  }

  var post = null;   // the post-roll clock: after the take ends, cta-steps keeps looping (the take may end ~2 s after its cue)
  function postroll(now) { if (post === null || !video.ended || !ctac) { post = null; return; } draw(video.currentTime + (now - post) / 1000); requestAnimationFrame(postroll); }
  video.addEventListener('play', function () { post = null; if (gesture()) audio(); lastT = video.currentTime; });
  video.addEventListener('seeking', function () { lastT = null; post = null; endT = Infinity; });
  video.addEventListener('ended', function () {
    endT = video.currentTime - IN; draw(video.currentTime);
    if (ctac && post === null) { post = performance.now(); requestAnimationFrame(postroll); }
  });   // a pill / card cue past the end: now, fully popped in

  var looping = false;
  function loop() {
    var t = video.currentTime, h0 = holdAt();
    if (scanning && !held && !video.paused && t >= h0 && t < h0 + 1) { held = true; video.pause(); }   // the scan still runs: wait at the first card
    draw(t); sounds(t); sync();
    if (!video.paused && !video.ended) requestAnimationFrame(loop); else looping = false;
  }
  function kick() { if (!looping) { looping = true; requestAnimationFrame(loop); } }
  video.addEventListener('play', kick);
  ['seeked', 'timeupdate', 'loadeddata', 'pause'].forEach(function (ev) { video.addEventListener(ev, function () { draw(video.currentTime); }); });
  api.seek = function (t) { video.currentTime = t; draw(t); };
  var t = parseFloat(q.get('t'));
  if (isFinite(t) && t >= 0 && t <= 3600) {
    seekTo = t;
    draw(t);
    var go = function () { video.currentTime = t; };
    if (video.readyState >= 1) go(); else video.addEventListener('loadedmetadata', go, { once: true });
  } else draw(0);
  // ---------- player UI: full screen / theater, touch play bar, hint ----------
  var html = document.documentElement, ui = root.querySelector('.vo-ui'), fsBtn = ui && ui.querySelector('.vo-fs'), hintBtn = ui && ui.querySelector('.vo-hint');
  var pp = ui && ui.querySelector('.vo-pp'), seekEl = ui && ui.querySelector('.vo-seek'), touch = !!(window.matchMedia && matchMedia('(pointer: coarse)').matches);
  var pushed = false, hintT = null, dragging = false, started = false, full = function () { return html.getAttribute('data-vo-full'); };
  if (touch) { html.setAttribute('data-vo-touch', ''); video.controls = false; }
  function sync() {
    if (!video.paused && !video.ended) html.setAttribute('data-vo-playing', ''); else html.removeAttribute('data-vo-playing');
    if (pp) pp.setAttribute('aria-label', video.paused ? 'Play' : 'Pause');
    if (seekEl && !dragging && video.duration) seekEl.value = String(Math.round(video.currentTime / video.duration * 1000));
    if (fsBtn) fsBtn.setAttribute('aria-label', full() ? 'Close full screen' : 'Full screen');
  }
  function hint(on) { clearTimeout(hintT); if (on) { html.setAttribute('data-vo-hint', ''); hintT = setTimeout(hint, 6000, false); } else html.removeAttribute('data-vo-hint'); }
  function theater(on, popped) {
    if (on) { html.setAttribute('data-vo-full', 'theater'); history.pushState({ voTheater: 1 }, ''); pushed = true; }
    else if (full() === 'theater') { html.removeAttribute('data-vo-full'); if (pushed && !popped) history.back(); pushed = false; }
    sync();
  }
  function enter() {
    hint(false);
    if (stage.requestFullscreen && document.fullscreenEnabled) {
      stage.requestFullscreen({ navigationUI: 'hide' }).then(function () {
        var o = screen.orientation;
        if (o && o.lock) o.lock('landscape').catch(function () { /* desktop: no lock */ });
      }, function () { theater(true); });
    } else if (stage.webkitRequestFullscreen && document.webkitFullscreenEnabled) stage.webkitRequestFullscreen();
    else theater(true);   // iPhone Safari: no element full screen
  }
  function leave() {
    if (full() === 'theater') theater(false);
    else if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(function () {});
    else if (document.webkitFullscreenElement && document.webkitExitFullscreen) document.webkitExitFullscreen();
  }
  function onFs() {
    if ((document.fullscreenElement || document.webkitFullscreenElement) === stage) html.setAttribute('data-vo-full', 'fs');
    else if (full() === 'fs') { html.removeAttribute('data-vo-full'); try { screen.orientation.unlock(); } catch (e) { /* none */ } }
    sync();
  }
  function toggle() {
    if (!video.paused && !video.ended) { video.pause(); return; }
    video.play().catch(function () {});
    if (!started && touch && !full()) hint(true);
    started = true;
  }
  var own = function (f) { return function (e) { e.stopPropagation(); f(); }; };
  if (fsBtn) fsBtn.addEventListener('click', own(function () { if (full()) leave(); else enter(); }));
  if (hintBtn) hintBtn.addEventListener('click', own(enter));
  if (pp) pp.addEventListener('click', own(toggle));
  var ccBtn = ui && ui.querySelector('.vo-ccb');
  function ccSet(on, save) {   // captions on / off: html[data-vo-cc=off], remembered (localStorage leakscan.cc)
    if (on) html.removeAttribute('data-vo-cc'); else html.setAttribute('data-vo-cc', 'off');
    if (ccBtn) ccBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    if (save) try { localStorage.setItem('leakscan.cc', on ? '1' : '0'); } catch (e) { /* private mode: this page only */ }
  }
  ccSet((function () { try { return localStorage.getItem('leakscan.cc') !== '0'; } catch (e) { return true; } })(), false);
  if (ccBtn) ccBtn.addEventListener('click', own(function () { ccSet(html.getAttribute('data-vo-cc') === 'off', true); }));
  if (seekEl) {
    seekEl.addEventListener('pointerdown', function () { dragging = true; });
    ['pointerup', 'pointercancel', 'change'].forEach(function (ev) { seekEl.addEventListener(ev, function () { dragging = false; }); });
    seekEl.addEventListener('input', function () { if (video.duration) video.currentTime = seekEl.value / 1000 * video.duration; });
  }
  stage.addEventListener('click', function (e) {   // touch: a tap on the stage plays / pauses (not on the controls / the form)
    if (touch && !e.target.closest('button, input, form, a, .vo-ctl')) toggle();
  });
  document.addEventListener('fullscreenchange', onFs);
  document.addEventListener('webkitfullscreenchange', onFs);
  window.addEventListener('popstate', function () { theater(false, true); });
  // ---------- the name: bar + end card form → rebuild() in place; Change / Reset; the full screen pill ----------
  var BAD = 'Use 1-40 letters, digits, spaces or . - _';
  var nbInp = nbForm && nbForm.querySelector('input'), nbErr = nb && nb.querySelector('.vo-nb-err'), nbPill = ui && ui.querySelector('.vo-nb-pill');
  function restart() { endT = Infinity; post = null; lastT = null; }
  // the name bar's scan = the landing's free scan (js/scan-engine.js runScan, as js/inline-scan.js): onlyfans.com/<handle(n)>;
  // .vo-wait shows its progress, the take holds just before the first card until it lands (<= WAIT_MAX s); fail = text only
  var waitEl = root.querySelector('.vo-wait'), scanning = 0, held = false, waitT = null;
  var holdAt = function () { return introc ? introc.out - OUT - 0.1 : pfs.length ? pfs[0].live - HOLD_LEAD : Infinity; };   // on the intro's "Building YOUR video…" beat
  function waiting(on, text) {
    clearTimeout(waitT);
    if (on) { html.setAttribute('data-vo-wait', ''); setText(waitEl, text); return; }
    html.removeAttribute('data-vo-wait');
    scanning = 0;
    if (held) { held = false; video.play().catch(noop); }
  }
  function scanFor(n, g) {
    var h = n.toLowerCase().replace(/[^a-z0-9._]/g, '');
    if (!E || !E.runScan || !R || !E.clean.handle(h)) return;
    scanning = g;
    waiting(true, 'Scanning @' + h + '…');
    waitT = setTimeout(function () { if (scanning === g) waiting(false); }, WAIT_MAX * 1000);
    E.runScan({ platform: 'onlyfans.com', handle: h,
      onProgress: function (t) { if (scanning === g) setText(waitEl, E.progressInfo(t).stage); },
      onResult: function (raw) {
        if (g !== gen) return;
        var go = function () { if (scanning === g) waiting(false); };
        if (useResult(raw, go)) history.replaceState(history.state, '', location.pathname + '?r=' + encodeURIComponent(raw.slug));
        else go();
      },
      onError: function () { if (scanning === g) waiting(false); } });
  }
  function rebuild(n) {   // generic (or another name) → named for n, in place, at once; called from a submit = a user gesture
    var g = ++gen, ac = audio();
    if (ac) SOUND.pop(ac);
    waiting(false);
    apply(values({ name: n }));
    personal(n);
    history.replaceState(history.state, '', location.pathname + '?name=' + encodeURIComponent(n));
    restart();
    take(0, true);   // now, inside the gesture (iOS)
    scanFor(n, g);
  }
  function reset() {
    gen++;
    waiting(false);
    apply(values({ name: GENERIC }));
    generic();
    if (nbInp) nbInp.value = '';
    history.replaceState(history.state, '', location.pathname);
    restart();
    take(0, true);
  }
  function onName(f, err) {   // the bar (inline message) and the end card's form (the browser's bubble) share the submit
    if (!f) return;
    var inp = f.querySelector('input'), say = function (m) { inp.setCustomValidity(m); inp.setAttribute('aria-invalid', m ? 'true' : 'false'); if (err) { err.textContent = m; err.hidden = !m; } };
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var n = inp.value.replace(/\s+/g, ' ').trim();
      if (!NAME_RE.test(n)) { say(BAD); if (err) inp.focus(); else inp.reportValidity(); return; }
      say('');
      inp.blur();
      rebuild(n);
    });
    inp.addEventListener('input', function () { say(''); });
    inp.addEventListener('focus', function () { theater(false); html.setAttribute('data-vo-nb-seen', ''); });   // the keyboard comes up upright
  }
  onName(nbForm, nbErr);
  onName(form, null);
  var edit = function () { if (!nb) return; if (who) { nb.setAttribute('data-edit', ''); nbInp.value = who; } nbInp.focus(); nbInp.select(); };
  if (nb) nb.querySelector('.vo-nb-chg').addEventListener('click', edit);
  if (nb) nb.querySelector('.vo-nb-rst').addEventListener('click', reset);
  if (nbPill) nbPill.addEventListener('click', own(function () { leave(); setTimeout(edit, 60); }));
  ['play', 'pause', 'ended', 'seeked', 'timeupdate', 'loadedmetadata'].forEach(function (ev) { video.addEventListener(ev, sync); });
  sync();
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && full() === 'theater') { theater(false); return; }
    if (e.key !== ' ' || e.target === video || /^(BUTTON|INPUT|TEXTAREA|SELECT|A)$/.test(e.target.tagName)) return;
    e.preventDefault();
    if (video.paused) video.play().catch(function () { /* autoplay policy: needs a click first */ }); else video.pause();
  });
  window.VideoOverlays = api;
})();
