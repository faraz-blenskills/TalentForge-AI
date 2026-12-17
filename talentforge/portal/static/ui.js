/* TalentForge UI behaviour: button ripple + loading state, upload drop zone, count-up numbers,
   scroll reveal, dismissible notices. Pure progressive enhancement: every page works without it. */
(function () {
  'use strict';
  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ---- ripple on buttons ---- */
  document.addEventListener('pointerdown', function (e) {
    var b = e.target.closest && e.target.closest('.btn');
    if (!b || reduce || b.classList.contains('is-loading')) return;
    var r = b.getBoundingClientRect(), d = Math.max(r.width, r.height), s = document.createElement('span');
    s.className = 'ripple'; s.style.width = s.style.height = d + 'px';
    s.style.left = (e.clientX - r.left - d / 2) + 'px'; s.style.top = (e.clientY - r.top - d / 2) + 'px';
    b.appendChild(s); setTimeout(function () { s.remove(); }, 650);
  });


  /* ---- confirm dialog for destructive forms: <form data-confirm="Title" data-confirm-text="..." data-confirm-ok="Delete"> ---- */
  var dlg;
  function ensureDialog() {
    if (dlg) return dlg;
    dlg = document.createElement('div'); dlg.className = 'cf-wrap'; dlg.hidden = true;
    dlg.innerHTML = '<div class="cf-box" role="alertdialog" aria-modal="true" aria-labelledby="cfT"><h3 id="cfT"></h3><p class="muted"></p>' +
      '<div class="row" style="justify-content:flex-end;margin-top:18px"><button type="button" class="btn ghost sm cf-no" data-no-busy>Cancel</button><button type="button" class="btn danger sm cf-yes" data-no-busy></button></div></div>';
    document.body.appendChild(dlg); return dlg;
  }
  function ask(form) {
    var d = ensureDialog(), lastFocus = document.activeElement;
    d.querySelector('h3').textContent = form.getAttribute('data-confirm');
    d.querySelector('p').textContent = form.getAttribute('data-confirm-text') || '';
    d.querySelector('.cf-yes').textContent = form.getAttribute('data-confirm-ok') || 'Confirm';
    d.hidden = false; requestAnimationFrame(function () { d.classList.add('open'); });
    var yes = d.querySelector('.cf-yes'), no = d.querySelector('.cf-no'); no.focus();
    function close() { d.classList.remove('open'); setTimeout(function () { d.hidden = true; }, 220); document.removeEventListener('keydown', key);
      yes.onclick = no.onclick = d.onclick = null; if (lastFocus && lastFocus.focus) lastFocus.focus(); }
    function key(e) { if (e.key === 'Escape') close(); }
    document.addEventListener('keydown', key);
    no.onclick = close; d.onclick = function (e) { if (e.target === d) close(); };
    yes.onclick = function () { close(); form.removeAttribute('data-confirm'); form.requestSubmit ? form.requestSubmit() : form.submit(); };
  }
  document.addEventListener('submit', function (e) {
    var f = e.target;
    if (f.getAttribute && f.hasAttribute('data-confirm')) { e.preventDefault(); e.stopImmediatePropagation(); ask(f); }
  }, true);

  /* ---- busy state on submit (stops double clicks, shows progress) ---- */
  document.addEventListener('submit', function (e) {
    if (e.defaultPrevented) return;
    var f = e.target, btn = e.submitter || f.querySelector('button[type=submit], button:not([type])');
    if (!btn || !btn.classList.contains('btn') || btn.hasAttribute('data-no-busy')) return;
    setTimeout(function () { btn.classList.add('is-loading'); btn.setAttribute('aria-busy', 'true'); }, 0);
  });
  window.addEventListener('pageshow', function (e) {            // back button: clear stale busy states
    if (!e.persisted) return;
    document.querySelectorAll('.btn.is-loading').forEach(function (b) { b.classList.remove('is-loading'); b.removeAttribute('aria-busy'); });
  });

  /* ---- upload drop zone ---- */
  function bytes(n) { return n < 1048576 ? Math.max(1, Math.round(n / 1024)) + ' KB' : (n / 1048576).toFixed(1) + ' MB'; }
  document.querySelectorAll('[data-dropzone]').forEach(function (z) {
    var input = z.querySelector('input[type=file]'), chip = z.querySelector('.dz-file'),
        max = parseInt(z.getAttribute('data-max') || '5242880', 10), err = z.parentNode.querySelector('.dz-error');
    var allowed = (input.getAttribute('accept') || '').split(',').map(function (x) { return x.trim().toLowerCase(); }).filter(Boolean);
    function show(msg) { if (err) { err.textContent = msg || ''; err.hidden = !msg; } }
    function reset() { input.value = ''; z.classList.remove('has-file'); chip.hidden = true; show(''); }
    function update() {
      var f = input.files && input.files[0];
      if (!f) return reset();
      var ext = '.' + f.name.split('.').pop().toLowerCase();
      if (allowed.length && allowed.indexOf(ext) < 0) { reset(); return show('That file type is not supported. Use ' + allowed.join(', ').toUpperCase() + '.'); }
      if (f.size > max) { reset(); return show('That file is ' + bytes(f.size) + '. The limit is ' + bytes(max) + '.'); }
      show('');
      chip.querySelector('.dz-ext').textContent = ext.slice(1).toUpperCase().slice(0, 4);
      chip.querySelector('.dz-name').textContent = f.name;
      chip.querySelector('.dz-size').textContent = bytes(f.size) + ' - ready to upload';
      chip.hidden = false; z.classList.add('has-file');
    }
    input.addEventListener('change', update);
    ['dragenter', 'dragover'].forEach(function (t) { z.addEventListener(t, function () { z.classList.add('is-over'); }); });
    ['dragleave', 'drop', 'dragend'].forEach(function (t) { z.addEventListener(t, function () { z.classList.remove('is-over'); }); });
    chip.querySelector('.dz-clear').addEventListener('click', function (e) { e.preventDefault(); reset(); });
    var form = z.closest('form');
    if (form) form.addEventListener('submit', function (e) {
      var pasted = form.querySelector('textarea[name=pasted]');
      if (!input.files.length && !(pasted && pasted.value.trim())) { e.preventDefault(); show('Choose a file to upload, or paste your resume text below.'); z.animate([{ transform: 'translateX(0)' }, { transform: 'translateX(-6px)' }, { transform: 'translateX(6px)' }, { transform: 'translateX(0)' }], { duration: 280 }); }
    });
  });

  /* ---- count-up for the big numbers ---- */
  if (!reduce) document.querySelectorAll('.stat .n').forEach(function (el) {
    var txt = el.textContent.trim();
    if (!/^\d+$/.test(txt) || +txt < 2) return;
    var to = +txt, t0 = null, dur = 900;
    el.textContent = '0';
    function tick(t) {
      if (t0 === null) t0 = t;
      var p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 3);
      el.textContent = String(Math.round(to * e));
      if (p < 1) requestAnimationFrame(tick); else el.textContent = txt;
    }
    requestAnimationFrame(tick);
  });

  /* ---- reveal cards as they scroll into view (only those below the fold) ---- */
  if (!reduce && 'IntersectionObserver' in window) {
    var io = new IntersectionObserver(function (items) {
      items.forEach(function (it) { if (it.isIntersecting) { it.target.classList.add('in'); io.unobserve(it.target); } });
    }, { threshold: .08, rootMargin: '0px 0px -40px 0px' });
    var i = 0;
    document.querySelectorAll('.page .card, .page .sec-card, .page .tpl-card').forEach(function (el) {
      if (el.getBoundingClientRect().top < innerHeight - 40 || el.closest('.rv')) return;
      el.style.setProperty('--rd', (i++ % 4) * 0.07 + 's'); el.classList.add('rv'); io.observe(el);
    });
  }

  /* ---- dismissible notices (auto-close the good-news ones) ---- */
  document.querySelectorAll('.flash').forEach(function (f) {
    var x = document.createElement('button'); x.type = 'button'; x.className = 'flash-x'; x.setAttribute('aria-label', 'Dismiss'); x.innerHTML = '&times;';
    function close() { f.classList.add('gone'); setTimeout(function () { f.remove(); }, 450); }
    x.addEventListener('click', close); f.appendChild(x);
    if (f.classList.contains('ok')) setTimeout(close, 6500);
  });
})();
