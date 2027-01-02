(function () {
  'use strict';

  const FUEL_PROGRAMS = [
    { key: 'avfuel', label: 'Avfuel' },
    { key: 'titan', label: 'Titan' },
    { key: 'phillips66', label: 'Phillips 66' },
    { key: 'worldfuel', label: 'World Fuel' },
    { key: 'aeg', label: 'AEG Fuels' },
    { key: 'shell', label: 'Shell' },
    { key: 'caa', label: 'CAA Preferred' }
  ];

  const FUEL_PROGRAM_LABEL_MAP = FUEL_PROGRAMS.reduce((acc, p) => {
    acc[p.key] = p.label;
    return acc;
  }, {});

  function deriveProgramsFromBrand(brand) {
    const b = String(brand || '').trim().toLowerCase();
    if (!b || b === 'independent') return [];
    const found = [];
    if (b.includes('avfuel')) found.push('avfuel');
    if (b.includes('titan')) found.push('titan');
    if (b.includes('phillips')) found.push('phillips66');
    if (b.includes('world fuel') || b.includes('worldfuel') || b.includes('ascent')) found.push('worldfuel');
    if (b.includes('aeg')) found.push('aeg');
    if (b.includes('shell')) found.push('shell');
    if (/\bcaa\b/.test(b) || b.includes('caa preferred')) found.push('caa');
    return found;
  }

  function normalizeProgramKeys(programs, brand) {
    const set = new Set();
    if (Array.isArray(programs)) {
      programs.forEach((raw) => {
        const k = String(raw || '').trim().toLowerCase();
        if (FUEL_PROGRAM_LABEL_MAP[k]) set.add(k);
      });
    }
    deriveProgramsFromBrand(brand).forEach((k) => set.add(k));
    return FUEL_PROGRAMS.map((p) => p.key).filter((k) => set.has(k));
  }

  function renderProgramPillsHtml(programs, brand) {
    const keys = normalizeProgramKeys(programs, brand);
    if (!keys.length) return '';
    return `<div class="program-pills">${keys.map((k) => (
      `<span class="pill program">${esc(FUEL_PROGRAM_LABEL_MAP[k] || k)}</span>`
    )).join('')}</div>`;
  }

  function adminHeaders(extra) {
    return Object.assign({ 'X-Requested-With': 'XMLHttpRequest' }, extra || {});
  }

  function esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function safeHttpUrl(raw) {
    if (!raw || typeof raw !== 'string') return '';
    const trimmed = raw.trim();
    if (!trimmed) return '';
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        return parsed.href;
      }
    } catch (_e) {
      return '';
    }
    return '';
  }

  function formatTimestamp(isoOrTs) {
    if (!isoOrTs) return '—';
    const str = String(isoOrTs);
    if (str.length >= 16 && str.includes('T')) {
      return str.slice(0, 16).replace('T', ' ') + ' UTC';
    }
    return str;
  }

  function setBanner(msg, ok = true) {
    const el = document.getElementById('status-banner');
    if (!el) return;
    el.className = 'banner ' + (ok ? 'ok' : 'err');
    el.textContent = msg;
  }

  function closeModal() {
    const bg = document.getElementById('modal-bg');
    if (bg) bg.classList.remove('open');
  }

  function closeEditReportModal() {
    const bg = document.getElementById('edit-report-modal');
    if (bg) bg.classList.remove('open');
  }

  let activeTab = 'fbos';
  let currentFbos = [];
  let currentReports = [];
  let currentReportsStatus = 'all';
  let currentFeedback = [];
  let currentFeedbackStatus = 'all';
  let currentSuggestions = [];
  let currentSuggestionsStatus = 'pending';
  let editingReportOrigFbo = '';

  function switchTab(tabName) {
    const valid = ['fbos', 'reports', 'feedback', 'suggestions'];
    const target = valid.includes(tabName) ? tabName : 'fbos';
    activeTab = target;

    document.querySelectorAll('.console-tab[data-tab]').forEach((btn) => {
      const isMatch = btn.getAttribute('data-tab') === target;
      btn.classList.toggle('active', isMatch);
      btn.setAttribute('aria-selected', isMatch ? 'true' : 'false');
    });

    valid.forEach((name) => {
      const panel = document.getElementById('panel-' + name);
      if (panel) panel.classList.toggle('active', name === target);
    });

    if (target === 'fbos') {
      loadFbos();
    } else if (target === 'reports') {
      loadReports();
    } else if (target === 'feedback') {
      loadFeedback();
    } else if (target === 'suggestions') {
      loadSuggestions();
    }
  }

  function updateTabBadge(elId, count, isAlert) {
    const el = document.getElementById(elId);
    if (!el) return;
    const n = Number(count || 0);
    el.textContent = n > 0 ? String(n) : '';
    el.classList.toggle('alert', Boolean(isAlert && n > 0));
  }

  /* ======================================================================
   * 1. FBO Directory Tab
   * ==================================================================== */

  async function loadFbos() {
    const q = (document.getElementById('filter-q')?.value || '').trim();
    const hasEmail = document.getElementById('filter-email')?.value || '';
    const stale = document.getElementById('filter-stale')?.value || '';
    const params = new URLSearchParams({ limit: '100' });
    if (q) params.set('q', q);
    if (hasEmail) params.set('has_email', hasEmail);
    if (stale) params.set('stale_days', stale);

    const res = await fetch('/api/admin/fbos?' + params.toString(), {
      credentials: 'same-origin',
      headers: adminHeaders()
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      setBanner(data.message || 'Failed to load FBOs', false);
      return;
    }
    currentFbos = data.fbos || [];
    if (data.stats) {
      document.getElementById('st-total').textContent = data.stats.total_fbos;
      document.getElementById('st-phone').textContent = data.stats.with_phone;
      document.getElementById('st-email').textContent = data.stats.with_email;
      document.getElementById('st-direct').textContent = data.stats.direct_updated;
      document.getElementById('st-outreach').textContent = data.stats.outreach_30d;
    }
    renderTable();
  }

  function renderTable() {
    const tb = document.getElementById('fbo-tbody');
    if (!tb) return;
    if (!currentFbos.length) {
      tb.innerHTML = '<tr><td colspan="7" class="empty-row">No matching FBOs found.</td></tr>';
      return;
    }
    tb.innerHTML = currentFbos.map(f => {
      const fuels = Object.values(f.fuels || {}).map(x => `<span class="mono">${esc(x.type)} ${esc(x.service === 'Full-Serve' ? 'FS' : 'SS')} $${Number(x.price).toFixed(2)}</span>`).join('<br>') || '<span class="dim-text">None</span>';
      const srcPill = `<span class="pill ${f.last_price_source && f.last_price_source.includes('direct') ? 'direct' : ''}">${esc(f.last_price_source || 'feed')}</span>`;
      const optPill = f.opt_out ? ' <span class="pill optout">OPT-OUT</span>' : '';
      const validWebsite = safeHttpUrl(f.website);
      const websiteHtml = validWebsite
        ? `<div>🔗 <a href="${esc(validWebsite)}" target="_blank" rel="noopener noreferrer" style="color:var(--cyan);">Website</a></div>`
        : '';
      const safeId = Number(f.id);
      const airportHref = `/?airport=${encodeURIComponent(String(f.icao || ''))}`;
      const programPillsHtml = renderProgramPillsHtml(f.programs, f.brand);
      return `
        <tr>
          <td class="mono"><a href="${esc(airportHref)}" class="icao-link">${esc(f.icao)}</a></td>
          <td>
            <div style="font-weight:700;color:#fff;">${esc(f.name)}${optPill}</div>
            ${f.brand ? `<div class="sub-meta">${esc(f.brand)}</div>` : ''}
            ${programPillsHtml}
          </td>
          <td style="font-size:0.78rem;">
            ${f.contact_name ? `<div>👤 ${esc(f.contact_name)}</div>` : ''}
            ${f.email ? `<div>✉️ ${esc(f.email)}</div>` : '<div class="dim-text">No email</div>'}
            ${f.phone ? `<div>📞 ${esc(f.phone)}</div>` : ''}
            ${websiteHtml}
          </td>
          <td style="font-size:0.78rem;">${fuels}</td>
          <td style="font-size:0.76rem;">
            ${srcPill}
            <div class="sub-meta">${esc((f.last_price_updated_iso || '').slice(0, 10) || '—')}</div>
          </td>
          <td style="font-size:0.76rem;">
            <div>Sent: <strong>${Number(f.contact_count || 0)}</strong></div>
            <div class="dim-text">${esc((f.last_contacted_iso || '').slice(0, 10) || 'Never')}</div>
          </td>
          <td>
            <div class="actions">
              <button type="button" data-action="edit" data-id="${esc(safeId)}">Edit</button>
              <button type="button" class="btn-green" data-action="prices" data-id="${esc(safeId)}">Prices</button>
              <button type="button" class="btn-amber" data-action="outreach" data-id="${esc(safeId)}">Outreach</button>
            </div>
          </td>
        </tr>
      `;
    }).join('');
  }

  function openEditModal(fboId) {
    const f = fboId ? (currentFbos.find(x => x.id === fboId) || {}) : {};
    const isNew = !fboId;
    const selectedPrograms = new Set(normalizeProgramKeys(f.programs, f.brand));
    const programCheckboxesHtml = FUEL_PROGRAMS.map((p) => (
      `<label class="program-check-item">` +
        `<input type="checkbox" class="ed-program-cb" value="${esc(p.key)}" ${selectedPrograms.has(p.key) ? 'checked' : ''} />` +
        `<span>${esc(p.label)}</span>` +
      `</label>`
    )).join('');
    const m = document.getElementById('modal-body');
    if (!m) return;
    m.innerHTML = `
      <h2>${isNew ? '+ Add FBO' : `Edit ${esc(f.name)} (${esc(f.icao)})`}</h2>
      <form id="fbo-edit-form">
        ${isNew ? `<div class="row2"><div class="field"><label>Airport ICAO</label><input id="ed-icao" required placeholder="KSQL" /></div><div class="field"><label>FBO Name</label><input id="ed-name" required placeholder="Rabbit Aviation" /></div></div>` : `<div class="field"><label>FBO Name</label><input id="ed-name" value="${esc(f.name)}" required /></div>`}
        <div class="row2">
          <div class="field"><label>Email</label><input id="ed-email" type="email" value="${esc(f.email)}" placeholder="fuel@fbo.com" /></div>
          <div class="field"><label>Phone</label><input id="ed-phone" value="${esc(f.phone)}" placeholder="(650) 555-1234" /></div>
        </div>
        <div class="row2">
          <div class="field"><label>Contact Person</label><input id="ed-contact" value="${esc(f.contact_name)}" /></div>
          <div class="field"><label>Brand / UNICOM</label><input id="ed-brand" value="${esc(f.brand)}" placeholder="Avfuel" /></div>
        </div>
        <div class="field">
          <label>Fuel Programs Accepted</label>
          <div class="program-checkbox-grid" id="ed-programs-grid">
            ${programCheckboxesHtml}
          </div>
        </div>
        <div class="field"><label>Website</label><input id="ed-website" value="${esc(f.website)}" placeholder="https://..." /></div>
        <div class="field"><label>Notes</label><textarea id="ed-notes" rows="2">${esc(f.notes)}</textarea></div>
        <label class="checkbox-row">
          <input type="checkbox" id="ed-optout" ${f.opt_out ? 'checked' : ''} /> Opt out of outreach emails
        </label>
        <div class="modal-actions">
          <button type="button" data-action="close-modal">Cancel</button>
          <button type="submit" class="btn-primary">Save</button>
        </div>
      </form>
    `;
    document.getElementById('modal-bg').classList.add('open');
    document.getElementById('fbo-edit-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const programs = Array.from(document.querySelectorAll('#ed-programs-grid input.ed-program-cb:checked'))
        .map((cb) => cb.value);
      const body = {
        name: document.getElementById('ed-name').value.trim(),
        email: document.getElementById('ed-email').value.trim(),
        phone: document.getElementById('ed-phone').value.trim(),
        contact_name: document.getElementById('ed-contact').value.trim(),
        brand: document.getElementById('ed-brand').value.trim(),
        programs,
        website: document.getElementById('ed-website').value.trim(),
        notes: document.getElementById('ed-notes').value.trim(),
        opt_out: document.getElementById('ed-optout').checked
      };
      let url = `/api/admin/fbos/${encodeURIComponent(fboId)}`;
      let method = 'PATCH';
      if (isNew) {
        body.icao = document.getElementById('ed-icao').value.trim().toUpperCase();
        url = '/api/admin/fbos';
        method = 'POST';
      }
      const res = await fetch(url, {
        method,
        credentials: 'same-origin',
        headers: adminHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(body)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        alert(data.message || 'Save failed');
        return;
      }
      closeModal();
      setBanner(`Saved ${data.fbo.name} (${data.fbo.icao}).`);
      loadFbos();
    });
  }

  function openPriceModal(fboId) {
    const f = currentFbos.find(x => x.id === fboId);
    if (!f) return;
    const existing = Object.values(f.fuels || {});
    const findPrice = (t, s) => {
      const hit = existing.find(x => x.type === t && x.service === s);
      return hit ? Number(hit.price).toFixed(2) : '';
    };
    const m = document.getElementById('modal-body');
    if (!m) return;
    m.innerHTML = `
      <h2>Update Direct Prices — ${esc(f.name)} (${esc(f.icao)})</h2>
      <form id="fbo-price-form">
        <div class="row2">
          <div class="field"><label>100LL Self-Serve ($/gal)</label><input id="pr-100ll-ss" type="number" step="0.01" min="2" max="20" value="${esc(findPrice('100LL', 'Self-Serve'))}" placeholder="e.g. 6.25" /></div>
          <div class="field"><label>100LL Full-Serve ($/gal)</label><input id="pr-100ll-fs" type="number" step="0.01" min="2" max="20" value="${esc(findPrice('100LL', 'Full-Serve'))}" placeholder="e.g. 7.15" /></div>
        </div>
        <div class="row2">
          <div class="field"><label>94UL Self-Serve ($/gal)</label><input id="pr-94ul-ss" type="number" step="0.01" min="2" max="20" value="${esc(findPrice('94UL', 'Self-Serve'))}" /></div>
          <div class="field"><label>Jet-A Full-Serve ($/gal)</label><input id="pr-jeta-fs" type="number" step="0.01" min="2" max="20" value="${esc(findPrice('Jet-A', 'Full-Serve'))}" /></div>
        </div>
        <div class="field"><label>Notes (optional)</label><input id="pr-notes" value="${esc(f.notes)}" placeholder="Verified by phone / email" /></div>
        <div class="modal-actions">
          <button type="button" data-action="close-modal">Cancel</button>
          <button type="submit" class="btn-primary">Publish to Database &amp; Radar</button>
        </div>
      </form>
    `;
    document.getElementById('modal-bg').classList.add('open');
    document.getElementById('fbo-price-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const prices = [];
      const candidates = [
        ['100LL', 'Self-Serve', 'pr-100ll-ss'],
        ['100LL', 'Full-Serve', 'pr-100ll-fs'],
        ['94UL', 'Self-Serve', 'pr-94ul-ss'],
        ['Jet-A', 'Full-Serve', 'pr-jeta-fs']
      ];
      candidates.forEach(([fuel_type, service_type, id]) => {
        const val = document.getElementById(id).value.trim();
        if (val) prices.push({ fuel_type, service_type, price: parseFloat(val) });
      });
      if (!prices.length) {
        alert('Enter at least one fuel price.');
        return;
      }
      const res = await fetch(`/api/admin/fbos/${encodeURIComponent(fboId)}/prices`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: adminHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ prices, notes: document.getElementById('pr-notes').value.trim() })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        alert(data.message || 'Price update failed');
        return;
      }
      closeModal();
      setBanner(`Updated direct fuel prices for ${f.name} (${f.icao}).`);
      loadFbos();
    });
  }

  async function openOutreachModal(fboId) {
    const f = currentFbos.find(x => x.id === fboId);
    if (!f) return;
    const m = document.getElementById('modal-body');
    if (!m) return;
    m.innerHTML = `
      <h2>Outreach Email — ${esc(f.name)} (${esc(f.icao)})</h2>
      <div class="field"><label>Custom Note (optional)</label><input id="out-note" placeholder="Hi! Confirming current 100LL pump pricing before the weekend..." /></div>
      <label class="checkbox-row" style="margin-bottom:6px;">
        <input type="checkbox" id="out-link" checked /> Include 7-day direct price update link
      </label>
      <label class="checkbox-row">
        <input type="checkbox" id="out-force" /> Override 14-day cooldown / opt-out
      </label>
      <div style="display:flex;gap:8px;margin-bottom:10px;">
        <button type="button" id="btn-preview-outreach">👁️ Refresh Preview</button>
      </div>
      <div id="outreach-preview-area"><pre class="preview-box">Loading preview...</pre></div>
      <div class="modal-actions">
        <button type="button" data-action="close-modal">Close</button>
        <button type="button" class="btn-primary" id="btn-send-outreach">✉️ Send Email Now</button>
      </div>
    `;
    document.getElementById('modal-bg').classList.add('open');

    async function runOutreach(sendFlag) {
      const res = await fetch(`/api/admin/fbos/${encodeURIComponent(fboId)}/outreach`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: adminHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          send: sendFlag,
          include_update_link: document.getElementById('out-link').checked,
          custom_note: document.getElementById('out-note').value.trim(),
          force: document.getElementById('out-force').checked,
          base_url: window.location.origin
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        document.getElementById('outreach-preview-area').innerHTML = `<div class="banner err" style="display:block;">${esc(data.message || data.error || 'Outreach error')}</div>`;
        return;
      }
      if (sendFlag) {
        closeModal();
        setBanner(`Sent outreach email to ${data.recipient} for ${f.name} (${f.icao}).`);
        loadFbos();
      } else {
        document.getElementById('outreach-preview-area').innerHTML = `<div style="font-size:0.78rem;margin-bottom:6px;"><strong>To:</strong> ${esc(data.recipient)}<br><strong>Subject:</strong> ${esc(data.subject)}</div><pre class="preview-box">${esc(data.text_body)}</pre>`;
      }
    }

    document.getElementById('btn-preview-outreach').addEventListener('click', () => runOutreach(false));
    document.getElementById('btn-send-outreach').addEventListener('click', () => runOutreach(true));
    runOutreach(false);
  }

  /* ======================================================================
   * 2. Pilot Reports Tab
   * ==================================================================== */

  function updateReportCountPills(counts) {
    if (!counts) return;
    const setCnt = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.textContent = `(${Number(val || 0)})`;
    };
    setCnt('rep-cnt-all', counts.all);
    setCnt('rep-cnt-quarantined', counts.quarantined);
    setCnt('rep-cnt-active', counts.active);
    const pending = Number(counts.quarantined || 0);
    updateTabBadge('tab-count-reports', pending > 0 ? pending : Number(counts.all || 0), pending > 0);
  }

  async function loadReports(quiet = false) {
    const q = (document.getElementById('reports-filter-q')?.value || '').trim();
    const params = new URLSearchParams({ status: currentReportsStatus, limit: '150' });
    if (q) params.set('q', q);

    const res = await fetch('/api/admin/reports?' + params.toString(), {
      credentials: 'same-origin',
      headers: adminHeaders()
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      if (!quiet) setBanner(data.message || 'Failed to load pilot reports', false);
      return;
    }
    currentReports = data.reports || [];
    updateReportCountPills(data.counts);
    renderReportsTable();
  }

  function renderReportsTable() {
    const tb = document.getElementById('reports-tbody');
    if (!tb) return;
    if (!currentReports.length) {
      tb.innerHTML = '<tr><td colspan="9" class="empty-row">No matching pilot fuel reports found.</td></tr>';
      return;
    }

    tb.innerHTML = currentReports.map((r) => {
      const safeId = Number(r.id);
      const airportHref = `/?airport=${encodeURIComponent(String(r.icao || ''))}`;
      const isPending = r.status === 'quarantined';
      const statusBadge = isPending
        ? '<span class="pill pending">⏳ Pending</span>'
        : '<span class="pill active">✓ Active</span>';
      const svcShort = r.service_type === 'Full-Serve' ? 'Full-Serve' : 'Self-Serve';
      const priceUsd = `$${Number(r.price || 0).toFixed(2)}/gal`;
      const isCad = String(r.native_currency || '').toUpperCase() === 'CAD' && String(r.native_unit || '') === 'L';
      const priceSub = isCad && r.native_price != null
        ? `<div class="sub-meta mono">CA$${Number(r.native_price).toFixed(2)}/L</div>`
        : '';
      const reporter = r.reporter_email || r.reported_by_email || '';
      const reporterHtml = reporter ? esc(reporter) : '<span class="dim-text">Anonymous</span>';
      const notesHtml = r.notes ? esc(r.notes) : '<span class="dim-text">—</span>';
      const approveBtn = isPending
        ? `<button type="button" class="btn-green" data-report-action="approve" data-id="${esc(safeId)}">✓ Approve</button>`
        : '';

      return `
        <tr>
          <td class="mono"><a href="${esc(airportHref)}" class="icao-link">${esc(r.icao)}</a></td>
          <td><strong>${esc(r.fbo_name || 'Pilot Reported Pump')}</strong></td>
          <td>
            <div class="mono" style="font-weight:700;">${esc(r.fuel_type)}</div>
            <div class="sub-meta">${esc(svcShort)}</div>
          </td>
          <td class="mono" style="font-weight:700;color:#fff;">
            ${esc(priceUsd)}
            ${priceSub}
          </td>
          <td class="notes-cell">${notesHtml}</td>
          <td style="font-size:0.78rem;">${reporterHtml}</td>
          <td>
            ${statusBadge}
            ${isPending && r.corroboration_count ? `<div class="sub-meta">${Number(r.corroboration_count)} confirm(s)</div>` : ''}
          </td>
          <td class="mono" style="font-size:0.75rem;color:var(--dim);">${esc(formatTimestamp(r.reported_iso))}</td>
          <td>
            <div class="actions">
              ${approveBtn}
              <button type="button" data-report-action="edit" data-id="${esc(safeId)}">✏️ Edit</button>
              <button type="button" class="btn-rose" data-report-action="delete" data-id="${esc(safeId)}">🗑️ Delete</button>
            </div>
          </td>
        </tr>
      `;
    }).join('');
  }

  function openEditReportModal(reportId) {
    const r = currentReports.find((x) => Number(x.id) === Number(reportId));
    if (!r) return;

    const titleEl = document.getElementById('edit-report-modal-title');
    if (titleEl) titleEl.textContent = `✏️ Edit Pilot Report — ${r.icao} (#${r.id})`;

    editingReportOrigFbo = String(r.fbo_name || '').trim();
    document.getElementById('rep-edit-id').value = String(r.id);
    document.getElementById('rep-edit-fbo').value = editingReportOrigFbo;
    document.getElementById('rep-edit-fuel').value = r.fuel_type || '100LL';
    document.getElementById('rep-edit-service').value = r.service_type === 'Full-Serve' ? 'Full-Serve' : 'Self-Serve';

    const isCad = String(r.native_currency || '').toUpperCase() === 'CAD' && String(r.native_unit || '') === 'L';
    const cuSel = document.getElementById('rep-edit-currency-unit');
    const priceInput = document.getElementById('rep-edit-price');
    if (isCad) {
      cuSel.value = 'CAD|L';
      const natVal = r.native_price != null ? Number(r.native_price) : Number(r.price || 0);
      priceInput.value = natVal.toFixed(2);
    } else {
      cuSel.value = 'USD|gal';
      priceInput.value = Number(r.price || 0).toFixed(2);
    }

    document.getElementById('rep-edit-status').value = r.status === 'quarantined' ? 'quarantined' : 'active';
    document.getElementById('rep-edit-notes').value = r.notes || '';
    document.getElementById('rep-edit-save-fbo').checked = false;

    document.getElementById('edit-report-modal').classList.add('open');
  }

  async function approveReport(reportId) {
    const r = currentReports.find((x) => Number(x.id) === Number(reportId));
    const res = await fetch(`/api/admin/reports/${encodeURIComponent(reportId)}`, {
      method: 'PATCH',
      credentials: 'same-origin',
      headers: adminHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ status: 'active' })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      setBanner(data.message || 'Failed to approve report', false);
      return;
    }
    setBanner(`Approved pilot report #${reportId}${r ? ` (${r.icao})` : ''} — now live on radar.`);
    loadReports();
  }

  async function deleteReport(reportId) {
    const r = currentReports.find((x) => Number(x.id) === Number(reportId));
    const label = r ? `${r.icao} ${r.fuel_type} ($${Number(r.price || 0).toFixed(2)})` : `#${reportId}`;
    if (!window.confirm(`Delete pilot report ${label}? This cannot be undone.`)) {
      return;
    }
    const res = await fetch(`/api/admin/reports/${encodeURIComponent(reportId)}`, {
      method: 'DELETE',
      credentials: 'same-origin',
      headers: adminHeaders()
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      setBanner(data.message || 'Failed to delete report', false);
      return;
    }
    setBanner(`Deleted pilot report ${label}.`);
    loadReports();
  }

  /* ======================================================================
   * 3. Pilot Feedback Tab
   * ==================================================================== */

  function updateFeedbackCountPills(counts) {
    if (!counts) return;
    const setCnt = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.textContent = `(${Number(val || 0)})`;
    };
    const total = counts.total != null ? counts.total : counts.all;
    setCnt('fb-cnt-all', total);
    setCnt('fb-cnt-new', counts.new);
    setCnt('fb-cnt-reviewed', counts.reviewed);
    setCnt('fb-cnt-resolved', counts.resolved);
    const unread = Number(counts.new || 0);
    updateTabBadge('tab-count-feedback', unread > 0 ? unread : Number(total || 0), unread > 0);
  }

  async function loadFeedback(quiet = false) {
    const params = new URLSearchParams({ limit: '150' });
    if (currentFeedbackStatus && currentFeedbackStatus !== 'all') {
      params.set('status', currentFeedbackStatus);
    }

    const res = await fetch('/api/admin/feedback?' + params.toString(), {
      credentials: 'same-origin',
      headers: adminHeaders()
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      if (!quiet) setBanner(data.message || 'Failed to load pilot feedback', false);
      return;
    }
    currentFeedback = data.feedback || [];
    updateFeedbackCountPills(data.counts);
    renderFeedbackTable();
  }

  function renderFeedbackTable() {
    const tb = document.getElementById('feedback-tbody');
    if (!tb) return;
    if (!currentFeedback.length) {
      tb.innerHTML = '<tr><td colspan="7" class="empty-row">No matching pilot feedback found.</td></tr>';
      return;
    }

    const statuses = [
      ['new', 'New'],
      ['reviewed', 'Reviewed'],
      ['resolved', 'Resolved'],
      ['dismissed', 'Dismissed']
    ];

    tb.innerHTML = currentFeedback.map((item) => {
      const safeId = Number(item.id);
      const curStatus = String(item.status || 'new').toLowerCase();
      const icao = String(item.airport_icao || '').trim();
      const airportHtml = icao
        ? `<a href="/?airport=${encodeURIComponent(icao)}" class="icao-link mono">${esc(icao)}</a>`
        : '<span class="dim-text">—</span>';
      const senderHtml = item.contact_email
        ? esc(item.contact_email)
        : '<span class="dim-text">Anonymous</span>';
      const optionsHtml = statuses.map(([val, label]) => (
        `<option value="${esc(val)}"${curStatus === val ? ' selected' : ''}>${esc(label)}</option>`
      )).join('');

      return `
        <tr data-feedback-row="${esc(safeId)}">
          <td><span class="pill">${esc(item.category_label || item.category || 'General')}</span></td>
          <td>${airportHtml}</td>
          <td class="msg-cell">${esc(item.message || '')}</td>
          <td style="font-size:0.78rem;">${senderHtml}</td>
          <td class="mono" style="font-size:0.75rem;color:var(--dim);">${esc(item.created_iso || '—')}</td>
          <td>
            <select class="fb-status-select" data-feedback-id="${esc(safeId)}" aria-label="Feedback status">
              ${optionsHtml}
            </select>
          </td>
          <td>
            <div class="actions">
              <button type="button" class="btn-rose" data-feedback-action="delete" data-id="${esc(safeId)}">🗑️ Delete</button>
            </div>
          </td>
        </tr>
      `;
    }).join('');
  }

  async function updateFeedbackStatus(feedbackId, newStatus) {
    const numId = Number(feedbackId);
    const rowEl = document.querySelector(`tr[data-feedback-row="${numId}"]`);
    const selEl = rowEl ? rowEl.querySelector('.fb-status-select') : null;
    if (selEl) selEl.disabled = true;
    const res = await fetch(`/api/admin/feedback/${encodeURIComponent(feedbackId)}`, {
      method: 'PATCH',
      credentials: 'same-origin',
      headers: adminHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ status: newStatus })
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      if (selEl) selEl.disabled = false;
      setBanner(data.message || 'Failed to update feedback status', false);
      loadFeedback(true);
      return;
    }
    if (selEl) selEl.disabled = false;
    if (data.counts) updateFeedbackCountPills(data.counts);
    const target = currentFeedback.find((it) => Number(it.id) === numId);
    if (target) target.status = newStatus;
    if (currentFeedbackStatus && currentFeedbackStatus !== 'all' && currentFeedbackStatus !== newStatus) {
      currentFeedback = currentFeedback.filter((it) => Number(it.id) !== numId);
      if (rowEl) rowEl.remove();
      const tb = document.getElementById('feedback-tbody');
      if (tb && !currentFeedback.length) {
        tb.innerHTML = '<tr><td colspan="7" class="empty-row">No matching pilot feedback found.</td></tr>';
      }
    }
    setBanner(`Updated feedback #${feedbackId} status to "${newStatus}".`);
  }

  async function deleteFeedback(feedbackId) {
    if (!window.confirm(`Delete pilot feedback #${feedbackId}? This cannot be undone.`)) {
      return;
    }
    const numId = Number(feedbackId);
    const res = await fetch(`/api/admin/feedback/${encodeURIComponent(feedbackId)}`, {
      method: 'DELETE',
      credentials: 'same-origin',
      headers: adminHeaders()
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      setBanner(data.message || 'Failed to delete feedback', false);
      return;
    }
    if (data.counts) updateFeedbackCountPills(data.counts);
    currentFeedback = currentFeedback.filter((it) => Number(it.id) !== numId);
    const rowEl = document.querySelector(`tr[data-feedback-row="${numId}"]`);
    if (rowEl) rowEl.remove();
    const tb = document.getElementById('feedback-tbody');
    if (tb && !currentFeedback.length) {
      tb.innerHTML = '<tr><td colspan="7" class="empty-row">No matching pilot feedback found.</td></tr>';
    }
    setBanner(`Deleted pilot feedback #${feedbackId}.`);
  }

  /* ======================================================================
   * 3b. Community FBO Suggestions Tab
   * ==================================================================== */

  function updateSuggestionCountPills(counts) {
    if (!counts) return;
    const setCnt = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.textContent = `(${Number(val || 0)})`;
    };
    const total = counts.total != null ? counts.total : counts.all;
    setCnt('sug-cnt-pending', counts.pending);
    setCnt('sug-cnt-approved', counts.approved);
    setCnt('sug-cnt-rejected', counts.rejected);
    setCnt('sug-cnt-all', total);
    const pending = Number(counts.pending || 0);
    updateTabBadge('tab-count-suggestions', pending > 0 ? pending : Number(total || 0), pending > 0);
  }

  async function loadSuggestions(quiet = false) {
    const params = new URLSearchParams({ limit: '150' });
    if (currentSuggestionsStatus && currentSuggestionsStatus !== 'all') {
      params.set('status', currentSuggestionsStatus);
    } else {
      params.set('status', 'all');
    }

    const res = await fetch('/api/admin/fbo-suggestions?' + params.toString(), {
      credentials: 'same-origin',
      headers: adminHeaders()
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      if (!quiet) setBanner(data.message || 'Failed to load FBO suggestions', false);
      return;
    }
    currentSuggestions = data.suggestions || [];
    updateSuggestionCountPills(data.counts);
    renderSuggestionsTable();
  }

  function renderSuggestionActionsHtml(item) {
    const safeId = Number(item.id);
    const status = String(item.status || 'pending').toLowerCase();
    if (status === 'pending') {
      return `
        <div class="actions">
          <button type="button" class="btn-green" data-suggestion-action="approve" data-id="${esc(safeId)}">✓ Approve</button>
          <button type="button" class="btn-rose" data-suggestion-action="reject" data-id="${esc(safeId)}">✕ Reject</button>
        </div>
      `;
    }
    if (status === 'approved') {
      return `<span class="pill active">✓ Approved</span>`;
    }
    return `<span class="pill rejected">✕ Rejected</span>`;
  }

  function renderSuggestionRowHtml(item) {
    const safeId = Number(item.id);
    const icao = String(item.icao || '').trim().toUpperCase();
    const airportHref = `/?airport=${encodeURIComponent(icao)}`;
    const programPills = renderProgramPillsHtml(item.programs, item.brand);
    const brandHtml = item.brand
      ? `<div style="font-weight:600;color:#e2e8f0;">${esc(item.brand)}</div>`
      : '';
    const brandProgHtml = (brandHtml || programPills)
      ? `${brandHtml}${programPills}`
      : '<span class="dim-text">—</span>';

    const validWebsite = safeHttpUrl(item.website);
    const contactParts = [];
    if (item.phone) contactParts.push(`<div>📞 ${esc(item.phone)}</div>`);
    if (validWebsite) {
      contactParts.push(`<div>🔗 <a href="${esc(validWebsite)}" target="_blank" rel="noopener noreferrer" style="color:var(--cyan);">Website</a></div>`);
    }
    if (item.notes) contactParts.push(`<div class="notes-cell">${esc(item.notes)}</div>`);
    const contactHtml = contactParts.length ? contactParts.join('') : '<span class="dim-text">—</span>';

    const submitter = item.submitter_email
      ? `<div>${esc(item.submitter_email)}</div>`
      : '<div class="dim-text">Pilot</div>';
    const tsHtml = `<div class="sub-meta mono">${esc(formatTimestamp(item.created_iso))}</div>`;

    return `
      <tr data-suggestion-row="${esc(safeId)}">
        <td class="mono"><a href="${esc(airportHref)}" class="icao-link">${esc(icao)}</a></td>
        <td><strong>${esc(item.name || '')}</strong></td>
        <td>${brandProgHtml}</td>
        <td style="font-size:0.78rem;">${contactHtml}</td>
        <td style="font-size:0.78rem;">${submitter}${tsHtml}</td>
        <td class="sug-actions-cell">${renderSuggestionActionsHtml(item)}</td>
      </tr>
    `;
  }

  function renderSuggestionsTable() {
    const tb = document.getElementById('suggestions-tbody');
    if (!tb) return;
    if (!currentSuggestions.length) {
      tb.innerHTML = '<tr><td colspan="6" class="empty-row">No matching FBO suggestions found.</td></tr>';
      return;
    }
    tb.innerHTML = currentSuggestions.map(renderSuggestionRowHtml).join('');
  }

  async function triageSuggestion(suggestionId, action) {
    const numId = Number(suggestionId);
    const rowEl = document.querySelector(`tr[data-suggestion-row="${numId}"]`);
    const btns = rowEl ? Array.from(rowEl.querySelectorAll('button[data-suggestion-action]')) : [];
    btns.forEach((b) => { b.disabled = true; });

    const endpoint = action === 'approve'
      ? `/api/admin/fbo-suggestions/${encodeURIComponent(numId)}/approve`
      : `/api/admin/fbo-suggestions/${encodeURIComponent(numId)}/reject`;

    const res = await fetch(endpoint, {
      method: 'POST',
      credentials: 'same-origin',
      headers: adminHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({})
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.status !== 'ok') {
      btns.forEach((b) => { b.disabled = false; });
      setBanner(data.message || `Failed to ${action} FBO suggestion`, false);
      return;
    }

    if (data.counts) updateSuggestionCountPills(data.counts);

    const newStatus = action === 'approve' ? 'approved' : 'rejected';
    const item = currentSuggestions.find((s) => Number(s.id) === numId);
    if (item) {
      item.status = newStatus;
      if (data.suggestion) Object.assign(item, data.suggestion);
    }

    if (currentSuggestionsStatus && currentSuggestionsStatus !== 'all' && currentSuggestionsStatus !== newStatus) {
      currentSuggestions = currentSuggestions.filter((s) => Number(s.id) !== numId);
      if (rowEl) {
        rowEl.classList.add('is-removing');
        rowEl.remove();
      }
      const tb = document.getElementById('suggestions-tbody');
      if (tb && !currentSuggestions.length) {
        tb.innerHTML = '<tr><td colspan="6" class="empty-row">No matching FBO suggestions found.</td></tr>';
      }
    } else if (rowEl) {
      const cell = rowEl.querySelector('.sug-actions-cell');
      if (cell) {
        cell.innerHTML = renderSuggestionActionsHtml(item || { id: numId, status: newStatus });
      }
    }

    const label = item ? `${item.name} (${item.icao})` : `#${numId}`;
    if (action === 'approve') {
      setBanner(`Approved FBO suggestion ${label} — added to directory & live radar.`);
      loadFbos();
    } else {
      setBanner(`Rejected FBO suggestion ${label}.`);
    }
  }

  /* ======================================================================
   * 4. Initialization & Event Wiring (Strict CSP — Zero Inline Handlers)
   * ==================================================================== */

  document.addEventListener('DOMContentLoaded', () => {
    // Console top tab bar
    document.querySelectorAll('.console-tab[data-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        switchTab(btn.getAttribute('data-tab'));
      });
    });

    // FBO modal backdrop / close
    const modalBg = document.getElementById('modal-bg');
    if (modalBg) {
      modalBg.addEventListener('click', (e) => {
        if (e.target && e.target.id === 'modal-bg') {
          closeModal();
          return;
        }
        const closeBtn = e.target && e.target.closest ? e.target.closest('[data-action="close-modal"]') : null;
        if (closeBtn) {
          closeModal();
        }
      });
    }

    // Edit Pilot Report modal
    const editRepModal = document.getElementById('edit-report-modal');
    if (editRepModal) {
      editRepModal.addEventListener('click', (e) => {
        if (e.target && e.target.id === 'edit-report-modal') {
          closeEditReportModal();
        }
      });
    }
    document.getElementById('btn-cancel-edit-report')?.addEventListener('click', closeEditReportModal);
    document.getElementById('rep-edit-fbo')?.addEventListener('input', (e) => {
      const nextVal = String(e.target.value || '').trim();
      const chk = document.getElementById('rep-edit-save-fbo');
      if (chk && nextVal && nextVal !== editingReportOrigFbo) {
        chk.checked = true;
      }
    });
    document.getElementById('edit-report-form')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const reportId = document.getElementById('rep-edit-id').value;
      const fboName = document.getElementById('rep-edit-fbo').value.trim();
      const fuelType = document.getElementById('rep-edit-fuel').value;
      const serviceType = document.getElementById('rep-edit-service').value;
      const priceVal = parseFloat(document.getElementById('rep-edit-price').value);
      const cuRaw = document.getElementById('rep-edit-currency-unit').value || 'USD|gal';
      const [currency, unit] = cuRaw.split('|');
      const statusVal = document.getElementById('rep-edit-status').value;
      const notesVal = document.getElementById('rep-edit-notes').value.trim();
      const saveFbo = document.getElementById('rep-edit-save-fbo').checked;

      if (!Number.isFinite(priceVal)) {
        setBanner('Enter a valid numeric fuel price.', false);
        return;
      }

      const res = await fetch(`/api/admin/reports/${encodeURIComponent(reportId)}`, {
        method: 'PATCH',
        credentials: 'same-origin',
        headers: adminHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({
          fbo_name: fboName,
          fuel_type: fuelType,
          service_type: serviceType,
          price: priceVal,
          currency,
          unit,
          notes: notesVal,
          status: statusVal,
          save_fbo_to_directory: saveFbo
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        setBanner(data.message || 'Failed to save pilot report changes', false);
        return;
      }
      closeEditReportModal();
      const savedIcao = data.report?.icao || '';
      setBanner(`Saved pilot report #${reportId}${savedIcao ? ` (${savedIcao})` : ''}${saveFbo ? ' and synced FBO to directory' : ''}.`);
      loadReports();
      if (saveFbo) loadFbos();
    });

    // Global Escape closes open modals
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        closeModal();
        closeEditReportModal();
      }
    });

    // FBO Directory table actions & toolbar
    const tbody = document.getElementById('fbo-tbody');
    if (tbody) {
      tbody.addEventListener('click', (e) => {
        const btn = e.target && e.target.closest ? e.target.closest('button[data-action]') : null;
        if (!btn) return;
        const action = btn.getAttribute('data-action');
        const id = Number(btn.getAttribute('data-id'));
        if (!Number.isFinite(id)) return;
        if (action === 'edit') openEditModal(id);
        else if (action === 'prices') openPriceModal(id);
        else if (action === 'outreach') openOutreachModal(id);
      });
    }

    document.getElementById('btn-search')?.addEventListener('click', loadFbos);
    document.getElementById('filter-q')?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') loadFbos();
    });
    document.getElementById('btn-add-fbo')?.addEventListener('click', () => openEditModal(null));
    document.getElementById('btn-backfill')?.addEventListener('click', async () => {
      const res = await fetch('/api/admin/fbos/backfill', {
        method: 'POST',
        credentials: 'same-origin',
        headers: adminHeaders()
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.status === 'ok') {
        setBanner(`Backfill complete: scanned ${data.airports_scanned} airports, synced ${data.fbos_synced} FBOs (${data.total_fbos} active total).`);
        loadFbos();
      } else {
        setBanner(data.message || 'Backfill failed', false);
      }
    });

    // Pilot Reports filters & table actions
    document.getElementById('reports-status-filters')?.addEventListener('click', (e) => {
      const chip = e.target && e.target.closest ? e.target.closest('button[data-report-status]') : null;
      if (!chip) return;
      currentReportsStatus = chip.getAttribute('data-report-status') || 'all';
      document.querySelectorAll('#reports-status-filters .filter-chip').forEach((c) => {
        c.classList.toggle('active', c === chip);
      });
      loadReports();
    });
    document.getElementById('btn-reports-search')?.addEventListener('click', () => loadReports());
    document.getElementById('reports-filter-q')?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') loadReports();
    });
    document.getElementById('reports-tbody')?.addEventListener('click', (e) => {
      const btn = e.target && e.target.closest ? e.target.closest('button[data-report-action]') : null;
      if (!btn) return;
      const action = btn.getAttribute('data-report-action');
      const id = Number(btn.getAttribute('data-id'));
      if (!Number.isFinite(id)) return;
      if (action === 'approve') approveReport(id);
      else if (action === 'edit') openEditReportModal(id);
      else if (action === 'delete') deleteReport(id);
    });

    // Pilot Feedback filters & table actions
    document.getElementById('feedback-status-filters')?.addEventListener('click', (e) => {
      const chip = e.target && e.target.closest ? e.target.closest('button[data-feedback-status]') : null;
      if (!chip) return;
      currentFeedbackStatus = chip.getAttribute('data-feedback-status') || 'all';
      document.querySelectorAll('#feedback-status-filters .filter-chip').forEach((c) => {
        c.classList.toggle('active', c === chip);
      });
      loadFeedback();
    });
    document.getElementById('btn-feedback-refresh')?.addEventListener('click', () => loadFeedback());
    document.getElementById('feedback-tbody')?.addEventListener('change', (e) => {
      const sel = e.target && e.target.closest ? e.target.closest('select.fb-status-select[data-feedback-id]') : null;
      if (!sel) return;
      const id = Number(sel.getAttribute('data-feedback-id'));
      if (!Number.isFinite(id)) return;
      updateFeedbackStatus(id, sel.value);
    });
    document.getElementById('feedback-tbody')?.addEventListener('click', (e) => {
      const btn = e.target && e.target.closest ? e.target.closest('button[data-feedback-action]') : null;
      if (!btn) return;
      const action = btn.getAttribute('data-feedback-action');
      const id = Number(btn.getAttribute('data-id'));
      if (!Number.isFinite(id)) return;
      if (action === 'delete') deleteFeedback(id);
    });

    // Community FBO Suggestions filters & table actions
    document.getElementById('suggestions-status-filters')?.addEventListener('click', (e) => {
      const chip = e.target && e.target.closest ? e.target.closest('button[data-suggestion-status]') : null;
      if (!chip) return;
      currentSuggestionsStatus = chip.getAttribute('data-suggestion-status') || 'pending';
      document.querySelectorAll('#suggestions-status-filters .filter-chip').forEach((c) => {
        c.classList.toggle('active', c === chip);
      });
      loadSuggestions();
    });
    document.getElementById('btn-suggestions-refresh')?.addEventListener('click', () => loadSuggestions());
    document.getElementById('suggestions-tbody')?.addEventListener('click', (e) => {
      const btn = e.target && e.target.closest ? e.target.closest('button[data-suggestion-action]') : null;
      if (!btn) return;
      const action = btn.getAttribute('data-suggestion-action');
      const id = Number(btn.getAttribute('data-id'));
      if (!Number.isFinite(id)) return;
      if (action === 'approve' || action === 'reject') {
        triageSuggestion(id, action);
      }
    });

    // Optional initial tab via ?tab=reports|feedback|suggestions
    const urlParams = new URLSearchParams(window.location.search);
    const initialTab = urlParams.get('tab');
    if (initialTab && ['fbos', 'reports', 'feedback', 'suggestions'].includes(initialTab)) {
      switchTab(initialTab);
      if (initialTab !== 'fbos') loadFbos();
      if (initialTab !== 'reports') loadReports(true);
      if (initialTab !== 'feedback') loadFeedback(true);
      if (initialTab !== 'suggestions') loadSuggestions(true);
    } else {
      loadFbos();
      loadReports(true);
      loadFeedback(true);
      loadSuggestions(true);
    }
  });
})();
