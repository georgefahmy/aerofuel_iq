(function () {
  'use strict';

  function setStatusError(container, message) {
    if (!container) return;
    container.textContent = '';
    const box = document.createElement('div');
    box.className = 'msg err';
    box.textContent = String(message || 'Unable to publish prices');
    container.appendChild(box);
  }

  function renderPublishedCard(card, name, icao) {
    if (!card) return;
    card.textContent = '';

    const h1 = document.createElement('h1');
    h1.textContent = '✅ Prices Published!';

    const p = document.createElement('p');
    p.className = 'sub';
    p.appendChild(document.createTextNode('Thank you — updated fuel prices for '));
    const strong = document.createElement('strong');
    strong.textContent = `${name} (${icao})`;
    p.appendChild(strong);
    p.appendChild(document.createTextNode(' are now live on AeroFuel IQ.'));

    const okMsg = document.createElement('div');
    okMsg.className = 'msg ok';
    okMsg.textContent = 'Published directly to live pilot search & radar.';

    const backLink = document.createElement('a');
    backLink.className = 'back';
    backLink.href = '/';
    backLink.textContent = 'View on AeroFuel IQ Map →';

    card.appendChild(h1);
    card.appendChild(p);
    card.appendChild(okMsg);
    card.appendChild(backLink);
  }

  document.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('fbo-token-form');
    if (!form) return;

    const fallbackIcao = form.getAttribute('data-icao') || '';

    form.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const statusEl = document.getElementById('token-status');
      const prices = [];
      [
        ['100LL', 'Self-Serve', 'p-100ll-ss'],
        ['100LL', 'Full-Serve', 'p-100ll-fs'],
        ['94UL', 'Self-Serve', 'p-94ul-ss'],
        ['Jet-A', 'Full-Serve', 'p-jeta-fs']
      ].forEach(([fuel_type, service_type, id]) => {
        const input = document.getElementById(id);
        const v = input ? input.value.trim() : '';
        if (v) prices.push({ fuel_type, service_type, price: parseFloat(v) });
      });

      if (!prices.length) {
        setStatusError(statusEl, 'Please enter at least one fuel price.');
        return;
      }

      const btn = document.getElementById('btn-submit-prices');
      if (btn) {
        btn.disabled = true;
        btn.textContent = 'Publishing...';
      }

      try {
        const notesInput = document.getElementById('p-notes');
        const res = await fetch(window.location.pathname, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            'X-Requested-With': 'XMLHttpRequest'
          },
          body: JSON.stringify({ prices, notes: notesInput ? notesInput.value.trim() : '' })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setStatusError(statusEl, data.message || 'Unable to publish prices');
          if (btn) {
            btn.disabled = false;
            btn.textContent = 'Publish Updated Fuel Prices';
          }
          return;
        }
        const card = document.querySelector('.card');
        const icao = (data.fbo && data.fbo.icao) || fallbackIcao;
        const name = (data.fbo && data.fbo.name) || 'Your FBO';
        renderPublishedCard(card, name, icao);
      } catch (err) {
        setStatusError(statusEl, err && err.message ? err.message : 'Network error');
        if (btn) {
          btn.disabled = false;
          btn.textContent = 'Publish Updated Fuel Prices';
        }
      }
    });
  });
})();
