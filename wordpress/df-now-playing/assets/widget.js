/* DF Now Playing — aggiorna il widget leggendo /wp-json/dfnp/v1/now */
(function () {
  'use strict';
  var POLL = 45000;

  function render(el, cfg, st) {
    var live = !!st.on_air;
    el.classList.toggle('is-live', live);
    el.classList.toggle('is-off', !live);
    var q = function (s) { return el.querySelector(s); };
    var name = q('.dfnp-station');
    var text = live ? (st.station || '') : (st.reason === 'paused' ? cfg.paused : cfg.offline);
    var link = live && /^https?:\/\//i.test(st.link || '') ? st.link : '';
    name.textContent = '';
    if (link) {
      var a = document.createElement('a');
      a.href = link;
      a.target = '_blank';
      a.rel = 'noopener noreferrer nofollow';
      a.textContent = text;
      name.appendChild(a);
    } else {
      name.textContent = text;
    }
    q('.dfnp-title').textContent = live ? (st.title || '') : '';
    q('.dfnp-meta').textContent = live ? (st.source || '') : '';
    var img = q('.dfnp-logo');
    if (live && st.logo) {
      if (img.getAttribute('src') !== st.logo) img.src = st.logo;
      img.hidden = false;
    } else {
      img.hidden = true;
    }
  }

  function start(el) {
    var cfg;
    try { cfg = JSON.parse(el.getAttribute('data-dfnp')); } catch (e) { return; }
    var img = el.querySelector('.dfnp-logo');
    img.addEventListener('error', function () { img.hidden = true; });
    var timer = null;
    function tick() {
      if (document.visibilityState !== 'visible') return;
      var sep = cfg.endpoint.indexOf('?') >= 0 ? '&' : '?';
      fetch(cfg.endpoint + sep + '_=' + Date.now(), { cache: 'no-store', credentials: 'omit' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (st) { if (st) render(el, cfg, st); })
        .catch(function () {});
    }
    tick();
    timer = setInterval(tick, POLL);
    document.addEventListener('visibilitychange', tick);
  }

  function init() {
    var els = document.querySelectorAll('.dfnp[data-dfnp]');
    for (var i = 0; i < els.length; i++) start(els[i]);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
