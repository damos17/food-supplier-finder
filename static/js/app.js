/* Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
 *
 * Food Supplier Finder — frontend state machine.
 * No build step: plain fetch + DOM. All user-provided text is inserted via
 * textContent, never innerHTML, so notes/addresses/names cannot carry XSS.
 */
(() => {
  const NA = () => {
    const s = document.createElement('span');
    s.className = 'na';
    s.textContent = 'не указано';
    return s;
  };

  const ownerTokenKey = 'fsf_owner_token';
  // sessionStorage, not localStorage: the token does not outlive the tab,
  // shrinking the window an XSS bug would have to steal it in.
  const getOwnerToken = () => sessionStorage.getItem(ownerTokenKey) || '';

  function authHeaders() {
    const t = getOwnerToken();
    // Authorization is used, not a custom header: Caddy redacts the
    // Authorization header in its access log, a custom one would leak.
    return t ? { 'Authorization': `Bearer ${t}` } : {};
  }

  // ---------- owner token from the URL fragment ----------
  // The token arrives as /#owner=<token>. The fragment is never sent to the
  // server, so it cannot reach the Caddy access log. We store it and strip
  // the fragment from the address bar right away.

  (function readTokenFromFragment() {
    const hash = window.location.hash || '';
    if (!hash.startsWith('#owner=')) return;
    const token = decodeURIComponent(hash.slice('#owner='.length)).trim();
    if (token) {
      sessionStorage.setItem(ownerTokenKey, token);
    }
    // Strip the fragment so the token does not stay in the address bar,
    // in the history, or in a copy-pasted link.
    history.replaceState(null, '', window.location.pathname + window.location.search);
  })();

  async function getJSON(url, opts = {}) {
    const res = await fetch(url, opts);
    let body = null;
    try { body = await res.json(); } catch (_) { /* no body */ }
    if (!res.ok) {
      const detail = (body && body.detail) || res.statusText;
      const err = new Error(detail);
      err.status = res.status;
      throw err;
    }
    return body;
  }

  // ---------- sources panel ----------

  async function loadSources() {
    const box = document.getElementById('sources');
    try {
      const data = await getJSON('/api/sources');
      box.innerHTML = '';
      for (const s of data.sources) {
        const chip = document.createElement('span');
        chip.className = 'source-chip ' + (s.available ? 'source-chip--ok' : 'source-chip--down');
        const dot = document.createElement('span');
        dot.className = 'source-chip__dot';
        const label = document.createElement('span');
        label.textContent = s.name + ' · ' + (s.available ? 'доступен' : 'источник недоступен');
        chip.append(dot, label);
        box.appendChild(chip);
      }
    } catch (_) {
      box.textContent = 'Статус источников недоступен';
    }
  }

  // ---------- limits / quota chip ----------

  const quotaChip = document.getElementById('quotaChip');
  const quotaText = document.getElementById('quotaText');

  async function refreshLimits() {
    try {
      const d = await getJSON('/api/limits', { headers: authHeaders() });
      quotaChip.classList.remove('quota--warn', 'quota--empty');
      if (d.bypassed) {
        quotaText.textContent = 'owner-обход активен';
      } else {
        quotaText.textContent =
          `живых поисков: ${d.total_used}/${d.total_limit} · с этого IP: ${d.ip_used}/${d.ip_limit}`;
        const exhausted = d.total_used >= d.total_limit || d.ip_used >= d.ip_limit;
        const low = !exhausted && (d.total_limit - d.total_used <= 1 || d.ip_limit - d.ip_used <= 0);
        if (exhausted) quotaChip.classList.add('quota--empty');
        else if (low) quotaChip.classList.add('quota--warn');
      }
    } catch (_) {
      quotaText.textContent = 'лимит недоступен';
    }
  }

  // ---------- cities ----------

  async function loadCities() {
    try {
      const d = await getJSON('/api/cities');
      const list = document.getElementById('cityList');
      list.innerHTML = '';
      for (const c of d.cities) {
        const opt = document.createElement('option');
        opt.value = c.name;
        list.appendChild(opt);
      }
    } catch (_) { /* city autocomplete is a nicety, not required */ }
  }

  // ---------- search ----------

  const form = document.getElementById('searchForm');
  const submitBtn = document.getElementById('searchSubmit');
  const banner = document.getElementById('banner');
  const body = document.getElementById('compareBody');
  const emptyRow = document.getElementById('emptyRow');
  const rowTpl = document.getElementById('rowTemplate');
  const resultsCount = document.getElementById('resultsCount');
  const TOP_N = 5; // rendered immediately; the rest fades in just after

  function setBanner(text, kind) {
    banner.hidden = !text;
    banner.className = 'banner' + (kind ? ` banner--${kind}` : '');
    banner.textContent = text || '';
  }

  function skeletonRows(n) {
    body.innerHTML = '';
    for (let i = 0; i < n; i++) {
      const tr = document.createElement('tr');
      tr.className = 'skeleton-row';
      for (let c = 0; c < 7; c++) {
        const td = document.createElement('td');
        const bar = document.createElement('div');
        bar.className = 'skeleton-bar';
        bar.style.width = (40 + Math.random() * 50) + '%';
        td.appendChild(bar);
        tr.appendChild(td);
      }
      body.appendChild(tr);
    }
  }

  function joinCityAddress(city, address) {
    // Some sources (2ГИС) already prefix the address with the city name —
    // avoid "Москва, Москва, ул. ..." by deduping that case.
    const c = (city || '').trim();
    const a = (address || '').trim();
    if (c && a) return a.startsWith(c) ? a : `${c}, ${a}`;
    return a || c || '';
  }

  function fmtMoney(value, currency) {
    if (value === null || value === undefined) return null;
    const n = Number(value).toLocaleString('ru-RU', { maximumFractionDigits: 2 });
    return currency ? `${n} ${currency}` : n;
  }

  function buildRow(supplier) {
    const node = rowTpl.content.firstElementChild.cloneNode(true);

    node.querySelector('.cell-name__title').textContent = supplier.name || '—';
    node.querySelector('.cell-name__id').textContent = `${supplier.source}:${supplier.source_id || supplier.supplier_id}`;
    node.querySelector('.row-open').addEventListener('click', () => openDrawer(supplier.supplier_id));

    const catCell = node.querySelector('.cell-category');
    catCell.setAttribute('data-label', 'Категория');
    if (supplier.category) catCell.textContent = supplier.category; else catCell.appendChild(NA());

    const addrCell = node.querySelector('.cell-address');
    addrCell.setAttribute('data-label', 'Город / адрес');
    addrCell.textContent = joinCityAddress(supplier.city, supplier.address) || '';
    if (!addrCell.textContent) addrCell.appendChild(NA());

    const priceCell = node.querySelector('.cell-price');
    priceCell.setAttribute('data-label', 'Цена');
    const money = fmtMoney(supplier.price_from, supplier.price_currency);
    if (money) {
      const span = document.createElement('span');
      span.className = 'price-value';
      span.textContent = money;
      priceCell.appendChild(span);
      if (supplier.price_approximate) {
        const badge = document.createElement('span');
        badge.className = 'badge';
        badge.textContent = 'ориентировочно';
        priceCell.appendChild(badge);
      }
    } else {
      priceCell.appendChild(NA());
    }

    const ratingCell = node.querySelector('.cell-rating');
    ratingCell.setAttribute('data-label', 'Рейтинг');
    if (supplier.rating !== null && supplier.rating !== undefined) {
      ratingCell.textContent = Number(supplier.rating).toFixed(1);
    } else {
      ratingCell.appendChild(NA());
    }

    const sourceCell = node.querySelector('.cell-source');
    sourceCell.setAttribute('data-label', 'Источник');
    sourceCell.textContent = supplier.source || '—';

    const contactsCell = node.querySelector('.cell-contacts');
    contactsCell.setAttribute('data-label', 'Контакты');
    if (supplier.phone || supplier.website) {
      const bits = [];
      if (supplier.phone) bits.push(supplier.phone);
      contactsCell.textContent = bits.join(' · ');
      if (supplier.website) {
        if (bits.length) contactsCell.appendChild(document.createTextNode(' · '));
        const a = document.createElement('a');
        a.href = supplier.website;
        a.textContent = 'сайт';
        a.target = '_blank';
        a.rel = 'noopener noreferrer nofollow';
        contactsCell.appendChild(a);
      }
    } else {
      contactsCell.appendChild(NA());
    }

    return node;
  }

  function renderSuppliers(suppliers) {
    body.innerHTML = '';
    resultsCount.textContent = suppliers.length ? `найдено: ${suppliers.length}` : '';
    lastSuppliers = suppliers;
    aiSummaryBtn.hidden = suppliers.length < 2;
    hideAiPanel();
    if (!suppliers.length) {
      const tr = emptyRow.cloneNode(true);
      tr.hidden = false;
      tr.querySelector('td').textContent = 'Ничего не найдено по этому запросу.';
      body.appendChild(tr);
      return;
    }

    const head = suppliers.slice(0, TOP_N);
    const rest = suppliers.slice(TOP_N);
    for (const s of head) {
      const row = buildRow(s);
      row.classList.add('row-enter');
      body.appendChild(row);
    }
    // The API returns the full list in one response; the staggered append
    // below only paces the *rendering* so a long result set doesn't appear
    // all at once — it communicates "more is on the way", it doesn't fetch
    // separately.
    rest.forEach((s, i) => {
      setTimeout(() => {
        const row = buildRow(s);
        row.classList.add('row-enter');
        body.appendChild(row);
      }, 60 * (i + 1));
    });
  }

  // ---------- AI summary (honest states: unavailable / fallback model) ----------

  const MAX_SUMMARY_SUPPLIERS = 20;
  let lastSuppliers = [];

  const aiSummaryBtn = document.getElementById('aiSummaryBtn');
  const aiPanel = document.getElementById('aiPanel');
  const aiPanelBody = document.getElementById('aiPanelBody');

  function hideAiPanel() {
    aiPanel.hidden = true;
    aiPanel.className = 'ai-panel';
    aiPanelBody.innerHTML = '';
  }

  document.getElementById('aiPanelClose').addEventListener('click', hideAiPanel);

  function setAiPanel(kind, nodes) {
    aiPanel.hidden = false;
    aiPanel.className = 'ai-panel' + (kind ? ` ai-panel--${kind}` : '');
    aiPanelBody.innerHTML = '';
    for (const n of nodes) aiPanelBody.appendChild(n);
  }

  function textNode(tag, text, className) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    el.textContent = text;
    return el;
  }

  aiSummaryBtn.addEventListener('click', async () => {
    const ids = lastSuppliers.slice(0, MAX_SUMMARY_SUPPLIERS).map(s => s.supplier_id);
    if (!ids.length) return;

    aiSummaryBtn.disabled = true;
    const spinner = document.createElement('span');
    spinner.className = 'ai-panel__spinner';
    setAiPanel(null, [textNode('p', 'Готовлю сравнение…'), spinner]);

    try {
      const data = await getJSON('/api/summary', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ supplier_ids: ids }),
      });

      const nodes = [textNode('p', data.summary)];
      const telemetry = data.telemetry || {};
      const provider = telemetry.provider || '';

      // Honest, jargon-free notice when something other than the primary
      // assistant answered. We don't know the exact "primary" name from the
      // client, so anything that isn't the mock/default counts as worth a
      // one-line mention rather than silently swapping behaviour on the user.
      if (provider && provider !== 'mock' && provider !== 'minimax') {
        nodes.push(textNode(
          'p',
          'Сравнение подготовил резервный помощник вместо основного — по содержанию оно не хуже, иногда чуть дольше.',
          'ai-panel__note ai-panel__note--fallback',
        ));
      }
      setAiPanel(null, nodes);
    } catch (err) {
      // The backend has no structured "LLM is down" response yet (tracked
      // separately) — any failure here (quota, timeout, upstream error)
      // reaches us as a plain fetch error, so we show one honest message
      // rather than guessing at a cause we can't actually tell apart.
      setAiPanel('down', [
        textNode('p', 'ИИ-сравнение сейчас недоступно. Таблица выше — обычные данные без объяснений от ИИ.'),
      ]);
    } finally {
      aiSummaryBtn.disabled = false;
    }
  });

  function bannerForOutcome(data) {
    if (data.degraded) {
      if (data.reason && data.reason.includes('Лимит')) return [data.reason, 'degraded'];
      if (data.reason && data.reason.toLowerCase().includes('недоступен')) return [data.reason, 'error'];
      return [data.reason || 'Запрос не выполнен', 'error'];
    }
    if (data.from_cache) return [data.reason || 'Отдано из кэша', 'cache'];
    return [null, null];
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const q = document.getElementById('qInput').value.trim();
    const city = document.getElementById('cityInput').value.trim();
    const source = document.getElementById('sourceSelect').value;
    if (q.length < 2) return;

    submitBtn.disabled = true;
    submitBtn.textContent = 'Ищу…';
    setBanner(null);
    skeletonRows(4);

    const params = new URLSearchParams({ q, source, limit: '50' });
    if (city) params.set('city', city);

    try {
      const data = await getJSON(`/api/search?${params.toString()}`, {
        method: 'POST',
        headers: authHeaders(),
      });
      const [text, kind] = bannerForOutcome(data);
      setBanner(text, kind);
      renderSuppliers(data.suppliers || []);
    } catch (err) {
      setBanner(err.message || 'Источник недоступен — попробуйте позже', 'error');
      renderSuppliers([]);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Найти';
      refreshLimits();
    }
  });

  // ---------- drawer ----------

  const scrim = document.getElementById('scrim');
  const drawer = document.getElementById('drawer');
  const drawerName = document.getElementById('drawerName');
  const drawerCategory = document.getElementById('drawerCategory');
  const drawerFacts = document.getElementById('drawerFacts');
  const offersBody = document.getElementById('offersBody');
  const offersEmpty = document.getElementById('offersEmpty');
  const notesList = document.getElementById('notesList');
  const noteForm = document.getElementById('noteForm');
  const noteBody = document.getElementById('noteBody');
  const noteCount = document.getElementById('noteCount');

  let currentSupplierId = null;

  function closeDrawer() {
    drawer.classList.remove('is-open');
    scrim.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
    setTimeout(() => { scrim.hidden = true; }, 200);
    currentSupplierId = null;
  }

  document.getElementById('drawerClose').addEventListener('click', closeDrawer);
  scrim.addEventListener('click', closeDrawer);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && drawer.classList.contains('is-open')) closeDrawer();
  });

  function fact(label, valueNode) {
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.appendChild(valueNode);
    drawerFacts.append(dt, dd);
  }
  function textOrNA(value) {
    if (value === null || value === undefined || value === '') return NA();
    const span = document.createElement('span');
    span.textContent = value;
    return span;
  }

  async function openDrawer(supplierId) {
    currentSupplierId = supplierId;
    scrim.hidden = false;
    requestAnimationFrame(() => {
      scrim.classList.add('is-open');
      drawer.classList.add('is-open');
      drawer.setAttribute('aria-hidden', 'false');
    });

    drawerName.textContent = 'Загрузка…';
    drawerCategory.textContent = '';
    drawerFacts.innerHTML = '';
    offersBody.innerHTML = '';
    notesList.innerHTML = '';
    offersEmpty.hidden = true;

    try {
      const d = await getJSON(`/api/suppliers/${encodeURIComponent(supplierId)}`);
      const s = d.supplier;
      drawerName.textContent = s.name || '—';
      drawerCategory.textContent = s.category || 'без категории';

      fact('Город', textOrNA(s.city));
      fact('Адрес', textOrNA(s.address));
      fact('Телефон', textOrNA(s.phone));

      if (s.website) {
        const a = document.createElement('a');
        a.href = s.website; a.textContent = s.website;
        a.target = '_blank'; a.rel = 'noopener noreferrer nofollow';
        fact('Сайт', a);
      } else {
        fact('Сайт', NA());
      }

      fact('Рейтинг', s.rating !== null && s.rating !== undefined
        ? textOrNA(Number(s.rating).toFixed(1)) : NA());

      const priceWrap = document.createElement('span');
      const money = fmtMoney(s.price_from, s.price_currency);
      if (money) {
        priceWrap.textContent = money;
        if (s.price_approximate) {
          const b = document.createElement('span');
          b.className = 'badge'; b.textContent = 'ориентировочно';
          priceWrap.appendChild(b);
        }
      } else {
        priceWrap.appendChild(NA());
      }
      fact('Цена от', priceWrap);

      const cg = document.createElement('span');
      cg.className = 'na';
      cg.textContent = 'не запрашивается (платное поле 2ГИС)';
      fact('Контакт-группы', cg);

      fact('Источник', textOrNA(s.source ? `${s.source} / ${s.source_id || '—'}` : null));

      // offers
      if (d.offers && d.offers.length) {
        for (const o of d.offers) {
          const tr = document.createElement('tr');
          const tdTitle = document.createElement('td'); tdTitle.textContent = o.title;
          const tdPrice = document.createElement('td'); tdPrice.className = 'num';
          const m = fmtMoney(o.price, o.currency);
          if (m) {
            tdPrice.textContent = m;
            if (o.price_approximate) {
              const b = document.createElement('span'); b.className = 'badge'; b.textContent = 'ориентировочно';
              tdPrice.appendChild(b);
            }
          } else {
            tdPrice.appendChild(NA());
          }
          const tdUnit = document.createElement('td'); tdUnit.textContent = o.unit || '—';
          const tdMin = document.createElement('td'); tdMin.className = 'num';
          tdMin.textContent = (o.min_quantity ?? null) !== null ? o.min_quantity : '—';
          tr.append(tdTitle, tdPrice, tdUnit, tdMin);
          offersBody.appendChild(tr);
        }
      } else {
        offersEmpty.hidden = false;
      }

      // notes
      renderNotes(d.notes || []);
    } catch (err) {
      drawerName.textContent = 'Не удалось загрузить карточку';
      drawerCategory.textContent = err.message || '';
    }
  }

  function renderNotes(notes) {
    notesList.innerHTML = '';
    if (!notes.length) {
      const p = document.createElement('p');
      p.className = 'muted-note';
      p.textContent = 'Заметок пока нет.';
      notesList.appendChild(p);
      return;
    }
    for (const n of notes) {
      const div = document.createElement('div');
      div.className = 'note';
      const meta = document.createElement('div');
      meta.className = 'note__meta';
      meta.textContent = `${n.author || 'аноним'} · ${new Date(n.created_at).toLocaleString('ru-RU')}`;
      const b = document.createElement('div');
      b.className = 'note__body';
      b.textContent = n.body; // textContent: never render notes as HTML
      div.append(meta, b);
      notesList.appendChild(div);
    }
  }

  noteBody.addEventListener('input', () => {
    noteCount.textContent = String(noteBody.value.length);
  });

  noteForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!currentSupplierId) return;
    const text = noteBody.value.trim();
    if (!text) return;
    try {
      await getJSON(`/api/suppliers/${encodeURIComponent(currentSupplierId)}/notes`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ body: text }),
      });
      noteBody.value = '';
      noteCount.textContent = '0';
      await openDrawer(currentSupplierId);
    } catch (err) {
      alert(err.message || 'Не удалось сохранить заметку');
    }
  });

  // ---------- boot ----------

  loadSources();
  loadCities();
  refreshLimits();
})();
