// Header menu, site-wide tool search, and the small working tools on the homepage.
(() => {
  const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const mega = $('#ab-mega'), togglers = $$('[data-mega]');
  const setMega = open => { mega.hidden = !open; togglers.forEach(b => b.setAttribute('aria-expanded', open)); };
  if (mega) {
    togglers.forEach(b => b.addEventListener('click', () => setMega(mega.hidden)));
    document.addEventListener('click', e => { if (!mega.hidden && !e.target.closest('.ab-head')) setMega(false); });
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && !mega.hidden) { setMega(false); togglers.find(b => b.offsetParent)?.focus(); } });
  }

  // ---- search
  const index = window.AB_TOOLS || [], icon = n => `<svg class="ab-i" aria-hidden="true"><use href="/assets/img/icons.svg#${n}"/></svg>`;
  const esc = s => s.replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  let dlg, input, list, sel = 0;
  const score = (t, words) => {
    const n = t.n.toLowerCase(), all = `${n} ${t.s.replace(/-/g, ' ')} ${t.c.toLowerCase()} ${t.d.toLowerCase()}`;
    let p = 0;
    for (const w of words) { if (!all.includes(w)) return 0; p += n.startsWith(w) ? 6 : n.includes(' ' + w) ? 4 : n.includes(w) ? 3 : 1; }
    return p;
  };
  function show() {
    const words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
    const hits = words.length ? index.map(t => [score(t, words), t]).filter(x => x[0]).sort((a, b) => b[0] - a[0]).slice(0, 12).map(x => x[1]) : index.filter(t => t.p);
    sel = 0;
    list.innerHTML = hits.length ? hits.map((t, i) => `<a href="/tools/${t.s}.html" role="option" aria-selected="${!i}"><span class="ab-tile" style="--cat:${t.k}">${icon(t.i)}</span><span>${esc(t.n)}<small>${esc(t.d)}</small></span></a>`).join('')
      : `<p>No tool matches “${esc(input.value)}”. Try a simpler word, such as “pdf” or “video”.</p>`;
  }
  function move(d) { const a = $$('a', list); if (!a.length) return; a[sel].setAttribute('aria-selected', false); sel = (sel + d + a.length) % a.length; a[sel].setAttribute('aria-selected', true); a[sel].scrollIntoView({ block: 'nearest' }); }
  function openSearch(q = '') {
    if (!dlg) {
      dlg = document.createElement('dialog'); dlg.className = 'ab-dlg'; dlg.setAttribute('aria-label', 'Search tools');
      dlg.innerHTML = `<label>${icon('search')}<input type="search" id="ab-q" placeholder="What do you need to do?" aria-label="Search tools" autocomplete="off"><button type="button">Close</button></label><div class="ab-res" role="listbox" aria-label="Tools"></div>`;
      document.body.append(dlg); input = $('input', dlg); list = $('.ab-res', dlg);
      input.addEventListener('input', show); $('button', dlg).onclick = () => dlg.close();
      dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); });
      input.addEventListener('keydown', e => {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); move(e.key === 'ArrowDown' ? 1 : -1); }
        if (e.key === 'Enter') { e.preventDefault(); $$('a', list)[sel]?.click(); }
      });
    }
    if (mega) setMega(false);
    input.value = q; show(); if (!dlg.open) dlg.showModal(); input.focus();
  }
  $$('[data-search]').forEach(b => b.addEventListener('click', () => openSearch()));
  document.addEventListener('keydown', e => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable;
    if ((e.key.toLowerCase() === 'k' && (e.ctrlKey || e.metaKey)) || (e.key === '/' && !typing && !e.ctrlKey && !e.metaKey)) { e.preventDefault(); openSearch(); }
  });
  const wanted = new URLSearchParams(location.search).get('search');
  if (wanted && $('.hm-hero')) openSearch(wanted);

  // ---- homepage
  const bench = $('.bench');
  if (!bench) return;
  const chips = $$('.hm-chips a');
  const io = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) chips.forEach(c => { const on = c.hash === '#' + e.target.id; on ? c.setAttribute('aria-current', 'true') : c.removeAttribute('aria-current'); }); }), { rootMargin: '-30% 0px -60%' });
  $$('.hm-cat').forEach(s => io.observe(s));

  const text = $('#b-text'), count = () => { const v = text.value.trim(); $('#b-words').textContent = v ? v.split(/\s+/).length : 0; $('#b-chars').textContent = text.value.length; };
  text.addEventListener('input', count); count();

  const abc = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%&*?', out = $('#b-pass');
  const pass = () => { let s = ''; const b = new Uint32Array(1), lim = Math.floor(2 ** 32 / abc.length) * abc.length; while (s.length < 18) { crypto.getRandomValues(b); if (b[0] < lim) s += abc[b[0] % abc.length]; } out.textContent = s; };
  $('#b-new').onclick = pass; pass();
  const copy = (btn, get) => btn.addEventListener('click', async () => { const l = $('span', btn), was = l.textContent; try { await navigator.clipboard.writeText(get()); l.textContent = 'Copied'; } catch (e) { l.textContent = 'Press Ctrl+C'; getSelection().selectAllChildren(out); } setTimeout(() => l.textContent = was, 1400); });
  copy($('#b-copy'), () => out.textContent);

  const col = $('#b-col'), paint = () => { const h = col.value.toUpperCase(), n = parseInt(h.slice(1), 16); $('#b-hex').textContent = h; $('#b-rgb').textContent = `${n >> 16}, ${n >> 8 & 255}, ${n & 255}`; };
  col.addEventListener('input', paint); paint();

  const url = $('#b-url'), box = $('#b-qr'); let wait;
  const qr = () => { if (!window.QRCode) return; box.innerHTML = ''; new QRCode(box, { text: url.value.trim() || 'https://agentb24.com', width: 316, height: 316, colorDark: '#16133b', colorLight: '#ffffff', correctLevel: QRCode.CorrectLevel.M }); const i = $('img', box); if (i) i.alt = 'QR code for ' + url.value; box.removeAttribute('title'); };
  url.addEventListener('input', () => { clearTimeout(wait); wait = setTimeout(qr, 180); }); qr();
})();
