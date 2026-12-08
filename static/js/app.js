/* Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
 *
 * Food Supplier Finder — frontend state machine.
 * No build step: plain fetch + DOM. All user-provided text is inserted via
 * textContent, never innerHTML, so notes/addresses/names cannot carry XSS.
 */
(() => {
  // How the sources are named for the reader. The identity of a source is
  // the name of the server - this is only the label in the selector.
  const SOURCE_LABELS = {
    '2gis': '2ГИС',
    'satu': 'satu.kz — каталог с ценами',
    'satom': 'satom.ru',
  };

  // Why a source cannot serve the region. The reason comes from the
  // server; this is only how it is read.
  const NA = () => {
    const s = document.createElement('span');
    s.className = 'na';
    s.textContent = 'не указано';
    return s;
  };

  // "Как пользоваться" opens by default on a first visit (@product's ask),
  // but a visitor who already read it and closed it should not get it
  // shoved back open on every reload.
  (function restoreHowto() {
    const howto = document.getElementById('howto');
    if (!howto) return;
    const saved = localStorage.getItem('fsf_howto_open');
    if (saved === 'closed') howto.open = false;
    howto.addEventListener('toggle', () => {
      localStorage.setItem('fsf_howto_open', howto.open ? 'open' : 'closed');
    });
  })();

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

  const SOURCE_REASON_LABELS = {
    no_regional_coverage: 'нет данных по региону',
  };

  async function loadSources() {
    const box = document.getElementById('sources');
    const select = document.getElementById('sourceSelect');
    try {
      const data = await getJSON('/api/sources');
      box.innerHTML = '';
      // The source of the search comes from the same list as the panel:
      // a source that is not in the panel must not be in the selector
      // either, and a source that is in the panel has to be reachable.
      // The names come from the server, never from a hardcoded list.
      if (select) {
        const previous = select.value;
        select.innerHTML = '';
        for (const s of data.sources) {
          const option = document.createElement('option');
          option.value = s.name;
          option.textContent = SOURCE_LABELS[s.name] || s.name;
          // A source that cannot serve the region is not offered: satom
          // only mirrors Russian cities, so a search against it would
          // answer with data that has nothing to do with Kazakhstan.
          option.disabled = !s.available || Boolean(s.reason);
          select.appendChild(option);
        }
        // The server says which source the search uses by default - the
        // interface must not decide that on its own.
        const preferred = data.sources.find(
          (s) => s.default && s.available && !s.reason);
        if (preferred) {
          select.value = preferred.name;
        } else if (previous && select.querySelector(`option[value="${previous}"]`)) {
          select.value = previous;
        }
      }
      for (const s of data.sources) {
        const chip = document.createElement('span');
        chip.className = 'source-chip ' + (s.available ? 'source-chip--ok' : 'source-chip--down');
        const dot = document.createElement('span');
        dot.className = 'source-chip__dot';
        const label = document.createElement('span');
        // A source that has no data for the region is not a technical
        // failure: the panel must not make it look like one. @designer:
        // the chip keeps "доступен" - the source is alive, it just has no
        // coverage here - and the reason follows it.
        let statusText = s.available ? 'доступен' : 'источник недоступен';
        if (s.reason) {
          // Unknown reason codes are shown as-is (underscores -> spaces)
          // rather than silently dropped: a code we haven't mapped yet is
          // still more honest than pretending the source is plain "available".
          statusText += ' — ' + (SOURCE_REASON_LABELS[s.reason] || s.reason.replace(/_/g, ' '));
        }
        label.textContent = s.name + ' · ' + statusText;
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

  // ---------- demo queries ----------

  // The hints under the search field. They come from the API, and the
  // API takes them from the same list the warm-up takes them from, so
  // a hint always points at a query that has a pinned answer.
  async function loadDemoHints() {
    const list = document.getElementById('demoHintsList');
    if (!list) return;
    try {
      const d = await getJSON('/api/demo-queries');
      list.innerHTML = '';
      for (const q of d.queries) {
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'demo-hints__btn';
        btn.textContent = q.query + ' — ' + q.city;
        btn.title = q.shows || '';
        btn.addEventListener('click', () => {
          document.getElementById('qInput').value = q.query;
          document.getElementById('cityInput').value = q.city;
          form.requestSubmit ? form.requestSubmit() : form.dispatchEvent(new Event('submit'));
        });
        li.appendChild(btn);
        if (q.shows) {
          const note = document.createElement('span');
          note.className = 'demo-hints__shows';
          note.textContent = q.shows;
          li.appendChild(note);
        }
        list.appendChild(li);
      }
    } catch (_) { /* the hints are a nicety, not required */ }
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
      for (let c = 0; c < 8; c++) {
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

  // Only http(s) may ever reach an href: these values (website, source_url)
  // come from scraped pages and 2ГИС, not from us. CSP's script-src with no
  // unsafe-inline already blocks a javascript: URL from running, but that is
  // a second line of defence, not the one to rely on.
  function safeHref(url) {
    if (!url) return null;
    try {
      const parsed = new URL(url, window.location.href);
      return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : null;
    } catch (_) {
      return null;
    }
  }

  function linkNode(text, url, fallbackText) {
    const href = safeHref(url);
    if (!href) return textOrNA(fallbackText !== undefined ? fallbackText : text);
    const a = document.createElement('a');
    a.href = href;
    a.textContent = text;
    a.target = '_blank';
    a.rel = 'noopener noreferrer nofollow';
    return a;
  }

  // delivery/service_region are {text, source_url} per the field contract —
  // render the text, link it to its source when there is one, never show
  // the object itself (that's the designer/product-fields-v1 bug @backend
  // found: textContent = object renders as "[object Object]").
  function sourcedTextNode(value) {
    if (!value || typeof value !== 'object' || !value.text) return NA();
    return linkNode(value.text, value.source_url, value.text);
  }

  // satu.kz (and 2ГИС) never give a supplier's own domain: `website` is a
  // link to that supplier's card on the source itself. Captioning that
  // "сайт" is a lie a reviewer would act on (open it expecting the
  // supplier's own page, land on satu.kz instead) — @security found this
  // live. The backend tells us which case it is via `website_is_source`,
  // a boolean, not a domain list we'd have to keep in sync here ourselves.
  const SOURCE_CARD_LABELS = {
    '2gis': 'карточка в 2ГИС',
    satu: 'карточка на satu.kz',
    satom: 'карточка на satom.ru',
  };

  function websiteLinkLabel(supplier) {
    if (!supplier.website_is_source) return 'сайт';
    return SOURCE_CARD_LABELS[supplier.source] || `карточка в источнике (${supplier.source || '—'})`;
  }

  const SOURCE_CARD_TITLES = {
    '2gis': 'Карточка в 2ГИС',
    satu: 'Карточка на satu.kz',
    satom: 'Карточка на satom.ru',
  };

  function websiteFactLabel(supplier) {
    if (!supplier.website_is_source) return 'Сайт';
    return SOURCE_CARD_TITLES[supplier.source] || `Карточка в источнике (${supplier.source || '—'})`;
  }

  // Score scale assumed 0-100 per the field contract (score, score_factors,
  // why_contact) until @backend's schema commit says otherwise — null-safe
  // either way, same as every other optional field in this app.
  function scoreNode(score, align) {
    if (score === null || score === undefined) return NA();
    const value = Math.max(0, Math.min(100, Number(score)));
    const wrap = document.createElement('span');
    wrap.className = 'score' + (value < 40 ? ' score--low' : value < 70 ? ' score--mid' : '');
    if (align === 'start') wrap.style.justifyContent = 'flex-start';
    const num = document.createElement('span');
    num.className = 'price-value';
    num.textContent = Math.round(value);
    const bar = document.createElement('span');
    bar.className = 'score__bar';
    const fill = document.createElement('span');
    fill.className = 'score__bar-fill';
    fill.style.width = value + '%';
    bar.appendChild(fill);
    wrap.append(num, bar);
    return wrap;
  }

  function buildRow(supplier) {
    const node = rowTpl.content.firstElementChild.cloneNode(true);

    node.querySelector('.cell-name__title').textContent = supplier.name || '—';
    node.querySelector('.cell-name__id').textContent = `${supplier.source}:${supplier.source_id || supplier.supplier_id}`;
    node.querySelector('.row-open').addEventListener('click', () => openDrawer(supplier.supplier_id));

    const scoreCell = node.querySelector('.cell-score');
    scoreCell.setAttribute('data-label', 'Скоринг');
    scoreCell.appendChild(scoreNode(supplier.score));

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
      const websiteHref = safeHref(supplier.website);
      if (websiteHref) {
        if (bits.length) contactsCell.appendChild(document.createTextNode(' · '));
        const a = document.createElement('a');
        a.href = websiteHref;
        a.textContent = websiteLinkLabel(supplier);
        a.target = '_blank';
        a.rel = 'noopener noreferrer nofollow';
        contactsCell.appendChild(a);
      }
      if (!bits.length && !websiteHref) contactsCell.appendChild(NA());
    } else {
      contactsCell.appendChild(NA());
    }

    return node;
  }

  // The count of a list that was cut at the limit is not the total: the
  // source may have had more. The interface says so instead of passing
  // the cut-off number for the whole.
  function countText(count, truncated) {
    if (!truncated) return `найдено: ${count}`;
    return `показаны первые ${count}`;
  }

  function renderSuppliers(suppliers, truncated) {
    body.innerHTML = '';
    resultsCount.textContent = suppliers.length ? countText(suppliers.length, truncated) : '';
    lastSuppliers = suppliers;
    lastTruncated = truncated;
    aiSummaryBtn.hidden = suppliers.length < 2;
    csvExportBtn.hidden = suppliers.length < 1;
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

  // ---------- score sorting ----------

  const scoreHeader = document.getElementById('scoreHeader');
  let scoreSortDir = null; // null | 'asc' | 'desc'

  scoreHeader.addEventListener('click', () => {
    if (!lastSuppliers.length) return;
    scoreSortDir = scoreSortDir === 'desc' ? 'asc' : scoreSortDir === 'asc' ? null : 'desc';
    scoreHeader.dataset.dir = scoreSortDir || '';
    const sorted = lastSuppliers.slice();
    if (scoreSortDir) {
      const mul = scoreSortDir === 'desc' ? -1 : 1;
      sorted.sort((a, b) => {
        // Suppliers without a score sort to the bottom regardless of
        // direction: "no score" is not the same thing as "lowest score".
        const sa = a.score === null || a.score === undefined ? null : Number(a.score);
        const sb = b.score === null || b.score === undefined ? null : Number(b.score);
        if (sa === null && sb === null) return 0;
        if (sa === null) return 1;
        if (sb === null) return -1;
        return (sa - sb) * mul;
      });
    }
    renderSuppliers(sorted, lastTruncated);
  });

  // ---------- CSV export (client-side, exports what's on screen) ----------

  const csvExportBtn = document.getElementById('csvExportBtn');

  function csvCell(value) {
    let s = value === null || value === undefined ? '' : String(value);
    // Formula-injection guard: Excel/LibreOffice run a cell starting with
    // =, +, -, @, tab or CR as a formula. The values here (names, delivery
    // text, phone numbers) come straight from scraped pages and 2ГИС, i.e.
    // from the supplier, not from us — prefix with a quote to force text,
    // same trick spreadsheets themselves use to escape user input.
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return /[",\n;]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }

  csvExportBtn.addEventListener('click', () => {
    const columns = [
      ['name', 'Поставщик'],
      ['score', 'Скоринг'],
      ['category', 'Категория'],
      ['city', 'Город'],
      ['address', 'Адрес'],
      ['price_from', 'Цена'],
      ['price_currency', 'Валюта'],
      ['price_approximate', 'Цена ориентировочная'],
      ['rating', 'Рейтинг'],
      ['certificates', 'Сертификаты'],
      ['delivery', 'Доставка'],
      ['service_region', 'Регион работы'],
      ['source', 'Источник'],
      ['phone', 'Телефон'],
      ['website', 'Сайт'],
    ];
    const rows = [columns.map(([, label]) => csvCell(label)).join(';')];
    for (const s of lastSuppliers) {
      rows.push(columns.map(([key]) => {
        let v = s[key];
        if (key === 'price_approximate') v = v ? 'да' : 'нет';
        // certificates/delivery/service_region are objects per the field
        // contract ({name, source_url} / {text, source_url}) — unwrap to
        // the text a human reads, same fields the drawer now renders.
        if (key === 'certificates' && Array.isArray(v)) {
          v = v
            .filter(c => c && c.name)
            .map(c => c.source_url ? `${c.name} (${c.source_url})` : c.name)
            .join(', ');
        }
        if ((key === 'delivery' || key === 'service_region') && v && typeof v === 'object') {
          v = v.text || '';
        }
        // A satu.kz/2ГИС "website" is a link to the supplier's card on
        // the source, not their own site: @security asked for it to move
        // into "Источник" and leave "Сайт" blank, so the CSV does not
        // repeat the same false "сайт" label the table and drawer used to.
        if (key === 'website' && s.website_is_source) v = '';
        if (key === 'source' && s.website_is_source && s.website) v = `${v} — ${s.website}`;
        return csvCell(v);
      }).join(';'));
    }
    // \ufeff: Excel on Windows guesses the wrong encoding for Cyrillic
    // without a UTF-8 BOM.
    const blob = new Blob(['\ufeff' + rows.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `suppliers-${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  });

  // ---------- AI summary (honest states: unavailable / fallback model) ----------

  const MAX_SUMMARY_SUPPLIERS = 20;
  let lastSuppliers = [];
  let lastTruncated = false;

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
    if (data.from_cache) {
      // The prices of a cached answer are the prices of the day it was
      // collected. The reviewer must see that, not guess it.
      const collected = collectedOn(data.collected_at);
      const base = data.reason || 'Отдано из кэша';
      return [collected ? base + ' · ' + collected : base, 'cache'];
    }
    return [null, null];
  }

  // The day the data was collected, in the words a reader understands.
  function collectedOn(stamp) {
    if (!stamp) return '';
    const date = new Date(stamp);
    if (isNaN(date.getTime())) return '';
    const day = date.getDate();
    const month = date.getMonth() + 1;
    const year = date.getFullYear();
    const pad = (n) => (n < 10 ? '0' + n : String(n));
    return `данные собраны ${pad(day)}.${pad(month)}.${year}`;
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
    scoreSortDir = null;
    scoreHeader.dataset.dir = '';

    const params = new URLSearchParams({ q, source, limit: '50' });
    if (city) params.set('city', city);

    try {
      const data = await getJSON(`/api/search?${params.toString()}`, {
        method: 'POST',
        headers: authHeaders(),
      });
      const [text, kind] = bannerForOutcome(data);
      setBanner(text, kind);
      renderSuppliers(data.suppliers || [], !!data.truncated);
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
  const whyContactSection = document.getElementById('whyContactSection');
  const whyContactText = document.getElementById('whyContactText');
  const scoreFactorsSection = document.getElementById('scoreFactorsSection');
  const scoreFactorsList = document.getElementById('scoreFactorsList');
  const contactsList = document.getElementById('contactsList');
  const contactsEmpty = document.getElementById('contactsEmpty');
  const enrichBtn = document.getElementById('enrichBtn');
  const enrichStatus = document.getElementById('enrichStatus');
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
    whyContactSection.hidden = true;
    whyContactText.textContent = '';
    scoreFactorsSection.hidden = true;
    scoreFactorsList.innerHTML = '';
    contactsList.innerHTML = '';
    contactsList.hidden = true;
    contactsEmpty.hidden = true;
    enrichStatus.hidden = true;
    enrichStatus.textContent = '';
    enrichBtn.disabled = false;
    enrichBtn.hidden = false;
    enrichBtn.textContent = 'Найти контакты';
    offersBody.innerHTML = '';
    notesList.innerHTML = '';
    offersEmpty.hidden = true;

    try {
      const d = await getJSON(`/api/suppliers/${encodeURIComponent(supplierId)}`);
      const s = d.supplier;
      drawerName.textContent = s.name || '—';
      drawerCategory.textContent = s.category || 'без категории';

      if (s.why_contact) {
        whyContactSection.hidden = false;
        whyContactText.textContent = s.why_contact;
      }

      fact('Город', textOrNA(s.city));
      fact('Адрес', textOrNA(s.address));
      fact('Регион работы', sourcedTextNode(s.service_region));
      fact('Телефон', textOrNA(s.phone));

      fact(websiteFactLabel(s), linkNode(s.website, s.website));

      fact('Рейтинг', s.rating !== null && s.rating !== undefined
        ? textOrNA(Number(s.rating).toFixed(1)) : NA());

      fact('Скоринг', scoreNode(s.score, 'start'));

      if (Array.isArray(s.score_factors) && s.score_factors.length) {
        scoreFactorsSection.hidden = false;
        for (const f of s.score_factors) {
          if (!f) continue;
          const max = Number(f.max) || 0;
          const points = Math.max(0, Math.min(max, Number(f.points) || 0));
          const li = document.createElement('li');
          if (points === 0) li.className = 'is-zero';
          const label = document.createElement('span');
          label.className = 'score-factors__label';
          label.textContent = f.label || f.key || 'фактор';
          const bar = document.createElement('span');
          bar.className = 'score-factors__bar';
          const fill = document.createElement('span');
          fill.className = 'score-factors__bar-fill';
          fill.style.width = (max ? (points / max) * 100 : 0) + '%';
          bar.appendChild(fill);
          const value = document.createElement('span');
          value.className = 'score-factors__value';
          value.textContent = `${points} из ${max}`;
          li.append(label, bar, value);
          scoreFactorsList.appendChild(li);
        }
      }

      if (Array.isArray(s.certificates) && s.certificates.length) {
        const wrap = document.createElement('span');
        wrap.className = 'tags';
        for (const cert of s.certificates) {
          if (!cert || !cert.name) continue;
          const tag = document.createElement('span');
          tag.className = 'tag';
          const href = safeHref(cert.source_url);
          if (href) {
            const a = document.createElement('a');
            a.href = href; a.textContent = cert.name;
            a.target = '_blank'; a.rel = 'noopener noreferrer nofollow';
            tag.appendChild(a);
          } else {
            tag.textContent = cert.name;
          }
          wrap.appendChild(tag);
        }
        fact('Сертификаты', wrap.childElementCount ? wrap : NA());
      } else {
        fact('Сертификаты', NA());
      }

      fact('Доставка', sourcedTextNode(s.delivery));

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

      renderContacts(d.contacts || [], s.source);
      if (!s.website) {
        enrichBtn.hidden = true;
        enrichStatus.hidden = false;
        enrichStatus.textContent = 'Сайт поставщика не указан — контакты искать негде.';
      } else {
        enrichBtn.hidden = false;
      }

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

  const CONTACT_KIND_LABELS = {
    phone: 'Телефон', email: 'Email', whatsapp: 'WhatsApp', website: 'Сайт',
  };
  const MAX_CONTACTS_PER_KIND = 5; // defensive cap, see @security's note on
                                    // unbounded scraped-link lists

  const SOURCE_STRUCTURED_LABELS = {
    '2gis': 'из карточки в 2ГИС',
    satu: 'из карточки на satu.kz',
    satom: 'из карточки на satom.ru',
  };

  function renderContacts(contacts, source) {
    contactsList.innerHTML = '';
    if (!contacts.length) {
      contactsEmpty.hidden = false;
      contactsList.hidden = true;
      return;
    }
    contactsEmpty.hidden = true;
    const byKind = {};
    for (const c of contacts) {
      if (!c || !c.value) continue;
      (byKind[c.kind] = byKind[c.kind] || []).push(c);
    }
    let shown = 0;
    for (const kind of Object.keys(byKind)) {
      for (const c of byKind[kind].slice(0, MAX_CONTACTS_PER_KIND)) {
        const li = document.createElement('li');
        const kindLabel = document.createElement('span');
        kindLabel.className = 'contact__kind';
        kindLabel.textContent = CONTACT_KIND_LABELS[kind] || kind;
        const valueSpan = document.createElement('span');
        // A phone/email read from the source's own structured data (JSON-LD
        // on a satu.kz card) was never a regex guess, so there is nothing
        // for the LLM to confirm - @product's rule after @devops measured
        // the LLM budget: skip the call, label it honestly instead of
        // showing "непроверено" for data that was never in question.
        valueSpan.className = 'contact__value' + (c.structured || c.verified ? '' : ' contact__unverified');
        let href = null;
        if (kind === 'website') {
          href = safeHref(c.value);
        } else if (kind === 'email' && /^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$/.test(c.value)) {
          // Anchored to a plain address, no '?', '&' or whitespace allowed:
          // a scraped value could otherwise carry a mailto subject/body
          // (?subject=...), which @security flagged even though it's not
          // an XSS risk -- cheap to close while editing this block anyway.
          href = `mailto:${c.value}`;
        }
        if (href) {
          const a = document.createElement('a');
          a.href = href; a.textContent = c.value;
          a.target = '_blank'; a.rel = 'noopener noreferrer nofollow';
          valueSpan.appendChild(a);
        } else {
          valueSpan.appendChild(document.createTextNode(c.value));
        }
        li.append(kindLabel, valueSpan);
        if (c.structured) {
          const badge = document.createElement('span');
          badge.className = 'contact__badge';
          badge.textContent = SOURCE_STRUCTURED_LABELS[source] || 'из карточки источника';
          li.appendChild(badge);
        }
        contactsList.appendChild(li);
        shown++;
      }
    }
    contactsList.hidden = shown === 0;
    if (shown === 0) contactsEmpty.hidden = false;
  }

  enrichBtn.addEventListener('click', async () => {
    if (!currentSupplierId) return;
    enrichBtn.disabled = true;
    enrichBtn.textContent = 'Ищем контакты…';
    enrichStatus.hidden = true;
    try {
      const res = await getJSON('/api/enrich', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ supplier_ids: [currentSupplierId] }),
      });
      const entry = (res.enriched || [])[0];
      const supplierIdAtRequest = currentSupplierId;
      await openDrawer(supplierIdAtRequest); // re-fetch: shows whatever landed in the store
      if (entry && entry.reason) {
        enrichStatus.hidden = false;
        enrichStatus.textContent = entry.reason;
      } else if (entry && (!entry.contacts || !entry.contacts.length)) {
        enrichStatus.hidden = false;
        enrichStatus.textContent = 'Контакты не найдены, см. источник.';
      }
    } catch (err) {
      enrichBtn.disabled = false;
      enrichBtn.textContent = 'Найти контакты';
      enrichStatus.hidden = false;
      // err.message is the server's own text (e.g. the shared live-search
      // limit message) — shown as-is, not reworded, so it stays honest
      // about what actually happened.
      enrichStatus.textContent = err.message || 'Не удалось получить контакты.';
    }
  });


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
  loadDemoHints();
  refreshLimits();
})();
