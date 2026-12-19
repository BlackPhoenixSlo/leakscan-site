(function () {
  'use strict';
  var me = document.currentScript;
  if (!me) return;
  try { if (sessionStorage.getItem('abolita.noface') === '1') return; } catch (e) {}

  var VIDEO = new URL('../reviews/', me.src);
  var SITE = new URL('../', me.src);
  var ITEMS = [
    { id: 'review-1', label: 'Review 1', webm: 'review-1.webm', mp4: 'review-1.mp4', poster: 'review-1-poster.webp' },
    { id: 'review-2', label: 'Review 2', webm: 'review-2.webm', mp4: 'review-2.mp4', poster: 'review-2-poster.webp' }
  ];
  var SVG = function (d, c) { return '<svg' + (c ? ' class="' + c + '"' : '') + ' viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + d + '</svg>'; };
  var I = {
    play: SVG('<path d="M7 4v16l13-8z"/>'),
    x: SVG('<path d="M18 6 6 18M6 6l12 12"/>'),
    pp: SVG('<path d="M7 4v16l13-8z" fill="currentColor"/>', 'rev-i-play') + SVG('<path d="M8 5v14M16 5v14"/>', 'rev-i-pause'),
    off: SVG('<path d="M11 5 6 9H2v6h4l5 4zM22 9l-6 6M16 9l6 6"/>'),
    on: SVG('<path d="M11 5 6 9H2v6h4l5 4zM15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/>'),
    scan: SVG('<path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/><circle cx="12" cy="12" r="3"/><path d="m16 16-1.9-1.9"/>')
  };

  var dock, modal, card, video, pp, snd, tabs = [], active = -1, opener = null;

  function pauseOthers() {
    document.querySelectorAll('video').forEach(function (v) { if (v !== video && !v.paused) v.pause(); });
    document.querySelectorAll('.pip iframe').forEach(function (f) {
      try {
        var v = f.contentDocument && f.contentDocument.querySelector('video');
        if (v && !v.paused) v.pause();
      } catch (e) {}
    });
  }

  function sync() {
    if (!video) return;
    card.classList.toggle('paused', video.paused);
    card.classList.toggle('muted', video.muted);
    pp.setAttribute('aria-label', video.paused ? 'Play' : 'Pause');
    snd.innerHTML = video.muted ? I.off : I.on;
    snd.setAttribute('aria-label', video.muted ? 'Turn the sound on' : 'Mute');
  }

  function loadAndPlay(idx) {
    var item = ITEMS[idx];
    if (!item) return;
    active = idx;
    tabs.forEach(function (t, i) { t.setAttribute('aria-pressed', i === idx ? 'true' : 'false'); });
    pauseOthers();
    video.pause();
    video.innerHTML = '';
    [['webm', 'video/webm'], ['mp4', 'video/mp4']].forEach(function (pair) {
      var s = document.createElement('source');
      s.src = new URL(item[pair[0]], VIDEO).href;
      s.type = pair[1];
      video.appendChild(s);
    });
    video.poster = new URL(item.poster, VIDEO).href;
    video.muted = false;
    video.load();
    var p = video.play();
    if (p && p.catch) p.catch(function () {
      video.muted = true;
      var p2 = video.play();
      if (p2 && p2.catch) p2.catch(sync);
      sync();
    });
    sync();
  }

  function ensureModal() {
    if (modal) return;
    modal = document.createElement('div');
    modal.className = 'rev-modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-label', 'Client video review');
    modal.setAttribute('inert', '');
    modal.innerHTML =
      '<div class="rev-card">' +
        '<div class="rev-stage">' +
          '<video class="rev-video" playsinline preload="none"></video>' +
          '<button class="rev-x" type="button" aria-label="Close review">' + I.x + '</button>' +
        '</div>' +
        '<div class="rev-bar">' +
          '<button class="rev-ctl rev-pp" type="button" aria-label="Pause">' + I.pp + '</button>' +
          '<button class="rev-ctl rev-snd" type="button" aria-label="Mute">' + I.on + '</button>' +
          '<div class="rev-sw"></div>' +
          '<button class="rev-cta" type="button">' + I.scan + '<span>Get my scan</span></button>' +
        '</div>' +
      '</div>';

    card = modal.querySelector('.rev-card');
    video = modal.querySelector('.rev-video');
    pp = modal.querySelector('.rev-pp');
    snd = modal.querySelector('.rev-snd');
    var sw = modal.querySelector('.rev-sw');

    ITEMS.forEach(function (item, idx) {
      var t = document.createElement('button');
      t.type = 'button';
      t.className = 'rev-tab';
      t.setAttribute('aria-pressed', 'false');
      t.innerHTML = '<img src="' + new URL(item.poster, VIDEO).href + '" alt="" width="24" height="24" loading="lazy" decoding="async"><span>' + item.label + '</span>';
      t.addEventListener('click', function () { if (active !== idx) loadAndPlay(idx); });
      sw.appendChild(t);
      tabs.push(t);
    });

    ['play', 'pause', 'volumechange', 'ended'].forEach(function (ev) { video.addEventListener(ev, sync); });
    video.addEventListener('click', function () {
      if (video.paused) { var p = video.play(); if (p && p.catch) p.catch(sync); }
      else video.pause();
    });
    pp.addEventListener('click', function () {
      if (video.paused) { var p = video.play(); if (p && p.catch) p.catch(sync); }
      else video.pause();
    });
    snd.addEventListener('click', function () {
      video.muted = !video.muted;
      if (!video.muted && video.paused) { var p = video.play(); if (p && p.catch) p.catch(sync); }
      sync();
    });
    modal.querySelector('.rev-x').addEventListener('click', close);
    modal.querySelector('.rev-cta').addEventListener('click', goScan);
    modal.addEventListener('click', function (e) { if (e.target === modal) close(); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && modal && modal.classList.contains('on')) close(); });
    document.body.appendChild(modal);
    void modal.offsetWidth;
  }

  function open(idx, btn) {
    ensureModal();
    opener = btn || document.activeElement;
    modal.classList.add('on');
    modal.removeAttribute('inert');
    loadAndPlay(idx);
    card.querySelector('.rev-x').focus();
  }

  function close() {
    if (!modal || !modal.classList.contains('on')) return;
    video.pause();
    modal.classList.remove('on');
    modal.setAttribute('inert', '');
    if (opener && opener.focus) opener.focus();
  }

  function goScan() {
    close();
    var form = document.getElementById('scan');
    if (form) {
      form.scrollIntoView({ behavior: 'smooth', block: 'center' });
      var inp = form.querySelector('input[name="h"], input[type="text"]');
      if (inp) setTimeout(function () { inp.focus({ preventScroll: true }); }, 250);
    } else {
      location.href = new URL('#scan', SITE).href;
    }
  }

  function mount() {
    dock = document.createElement('div');
    dock.className = 'rev-dock';
    dock.setAttribute('role', 'region');
    dock.setAttribute('aria-label', 'Client video reviews');

    ITEMS.forEach(function (item, idx) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'rev-btn';
      b.setAttribute('aria-label', 'Watch ' + item.label);
      b.innerHTML = '<img src="' + new URL(item.poster, VIDEO).href + '" alt="" width="240" height="240" loading="lazy" decoding="async"><span class="rev-play">' + I.play + '</span>';
      b.addEventListener('click', function () { open(idx, b); });
      dock.appendChild(b);
    });

    document.body.appendChild(dock);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
  else mount();
})();
