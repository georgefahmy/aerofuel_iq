(function () {
  'use strict';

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

  let currentFbos = [];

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
      tb.innerHTML = '<tr><td colspan="7" style="color:var(--dim);text-align:center;padding:24px;">No matching FBOs found.</td></tr>';
      return;
    }
    tb.innerHTML = currentFbos.map(f => {
      const fuels = Object.values(f.fuels || {}).map(x => `<span class="mono">${esc(x.type)} ${esc(x.service === 'Full-Serve' ? 'FS' : 'SS')} $${Number(x.price).toFixed(2)}</span>`).join('<br>') || '<span style="color:var(--dim);">None</span>';
      const srcPill = `<span class="pill ${f.last_price_source && f.last_price_source.includes('direct') ? 'direct' : ''}">${esc(f.last_price_source || 'feed')}</span>`;
      const optPill = f.opt_out ? ' <span class="pill optout">OPT-OUT</span>' : '';
      const validWebsite = safeHttpUrl(f.website);
      const websiteHtml = validWebsite
        ? `<div>🔗 <a href="${esc(validWebsite)}" target="_blank" rel="noopener noreferrer" style="color:var(--cyan);">Website</a></div>`
        : '';
      const safeId = Number(f.id);
      return `
        <tr>
          <td class="mono" style="font-weight:800;color:var(--cyan);">${esc(f.icao)}</td>
          <td>
            <div style="font-weight:700;color:#fff;">${esc(f.name)}${optPill}</div>
            ${f.brand ? `<div style="font-size:0.74rem;color:var(--dim);">${esc(f.brand)}</div>` : ''}
          </td>
          <td style="font-size:0.78rem;">
            ${f.contact_name ? `<div>👤 ${esc(f.contact_name)}</div>` : ''}
            ${f.email ? `<div>✉️ ${esc(f.email)}</div>` : '<div style="color:var(--dim);">No email</div>'}
            ${f.phone ? `<div>📞 ${esc(f.phone)}</div>` : ''}
            ${websiteHtml}
          </td>
          <td style="font-size:0.78rem;">${fuels}</td>
          <td style="font-size:0.76rem;">
            ${srcPill}
            <div style="color:var(--dim);margin-top:4px;">${esc((f.last_price_updated_iso || '').slice(0, 10) || '—')}</div>
          </td>
          <td style="font-size:0.76rem;">
            <div>Sent: <strong>${Number(f.contact_count || 0)}</strong></div>
            <div style="color:var(--dim);">${esc((f.last_contacted_iso || '').slice(0, 10) || 'Never')}</div>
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
        <div class="field"><label>Website</label><input id="ed-website" value="${esc(f.website)}" placeholder="https://..." /></div>
        <div class="field"><label>Notes</label><textarea id="ed-notes" rows="2">${esc(f.notes)}</textarea></div>
        <label style="display:flex;align-items:center;gap:8px;font-size:0.82rem;margin-bottom:12px;">
          <input type="checkbox" id="ed-optout" ${f.opt_out ? 'checked' : ''} /> Opt out of outreach emails
        </label>
        <div style="display:flex;justify-content:flex-end;gap:8px;">
          <button type="button" data-action="close-modal">Cancel</button>
          <button type="submit" class="btn-primary">Save</button>
        </div>
      </form>
    `;
    document.getElementById('modal-bg').classList.add('open');
    document.getElementById('fbo-edit-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const body = {
        name: document.getElementById('ed-name').value.trim(),
        email: document.getElementById('ed-email').value.trim(),
        phone: document.getElementById('ed-phone').value.trim(),
        contact_name: document.getElementById('ed-contact').value.trim(),
        brand: document.getElementById('ed-brand').value.trim(),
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
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px;">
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
      <label style="display:flex;align-items:center;gap:8px;font-size:0.82rem;margin-bottom:8px;">
        <input type="checkbox" id="out-link" checked /> Include 7-day direct price update link
      </label>
      <label style="display:flex;align-items:center;gap:8px;font-size:0.82rem;margin-bottom:10px;">
        <input type="checkbox" id="out-force" /> Override 14-day cooldown / opt-out
      </label>
      <div style="display:flex;gap:8px;margin-bottom:10px;">
        <button type="button" id="btn-preview-outreach">👁️ Refresh Preview</button>
      </div>
      <div id="outreach-preview-area"><pre class="preview-box">Loading preview...</pre></div>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px;">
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

  document.addEventListener('DOMContentLoaded', () => {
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

    loadFbos();
  });
})();
