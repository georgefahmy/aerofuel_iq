(function () {
  'use strict';

  const LITRES_PER_US_GAL = 3.785411784;
  const FUEL_FIELDS = [
    ['100LL', 'Self-Serve', 'p-100ll-ss'],
    ['100LL', 'Full-Serve', 'p-100ll-fs'],
    ['94UL', 'Self-Serve', 'p-94ul-ss'],
    ['Jet-A', 'Full-Serve', 'p-jeta-fs']
  ];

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
    p.appendChild(document.createTextNode(' are now live on AvGas Map.'));

    const okMsg = document.createElement('div');
    okMsg.className = 'msg ok';
    okMsg.textContent = 'Published directly to live pilot search & radar.';

    const backLink = document.createElement('a');
    backLink.className = 'back';
    backLink.href = '/';
    backLink.textContent = 'View on AvGas Map →';

    card.appendChild(h1);
    card.appendChild(p);
    card.appendChild(okMsg);
    card.appendChild(backLink);
  }

  document.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('fbo-token-form');
    if (!form) return;

    const fallbackIcao = form.getAttribute('data-icao') || '';
    const airportCountry = (form.getAttribute('data-country') || 'US').toUpperCase();
    const parsedFx = parseFloat(form.getAttribute('data-usd-cad') || '');
    const usdCad = Number.isFinite(parsedFx) && parsedFx > 0 ? parsedFx : 1.38;

    const btnUsd = document.getElementById('btn-unit-usd');
    const btnCad = document.getElementById('btn-unit-cad');
    const taxCheckbox = document.getElementById('p-tax-included');
    const fxRateNote = document.getElementById('fx-rate-note');

    let activeCurrency = airportCountry === 'CA' ? 'CAD' : 'USD';
    let activeUnit = airportCountry === 'CA' ? 'L' : 'gal';
    let userTouchedTax = false;

    if (taxCheckbox) {
      taxCheckbox.addEventListener('change', () => {
        userTouchedTax = true;
      });
    }

    function updatePreview(input) {
      if (!input) return;
      const previewEl = document.getElementById(`preview-${input.id}`);
      if (!previewEl) return;
      const val = parseFloat(input.value.trim());
      if (!Number.isFinite(val) || val <= 0) {
        previewEl.textContent = '';
        return;
      }
      if (activeCurrency === 'CAD' && activeUnit === 'L') {
        const usdGal = (val * LITRES_PER_US_GAL) / usdCad;
        previewEl.textContent = `≈ US$${usdGal.toFixed(2)}/gal`;
      } else if (airportCountry === 'CA') {
        const cadL = (val * usdCad) / LITRES_PER_US_GAL;
        previewEl.textContent = `≈ CA$${cadL.toFixed(2)}/L`;
      } else {
        previewEl.textContent = '';
      }
    }

    function refreshAllPreviews() {
      FUEL_FIELDS.forEach(([, , id]) => {
        updatePreview(document.getElementById(id));
      });
    }

    function setUnitMode(nextCurrency, nextUnit, convertExisting) {
      const prevCurrency = activeCurrency;
      activeCurrency = nextCurrency === 'CAD' ? 'CAD' : 'USD';
      activeUnit = activeCurrency === 'CAD' ? 'L' : 'gal';
      const isCad = activeCurrency === 'CAD';

      if (btnUsd) {
        btnUsd.classList.toggle('active', !isCad);
        btnUsd.setAttribute('aria-pressed', String(!isCad));
      }
      if (btnCad) {
        btnCad.classList.toggle('active', isCad);
        btnCad.setAttribute('aria-pressed', String(isCad));
      }

      form.querySelectorAll('.unit-label').forEach((el) => {
        el.textContent = isCad ? 'CA$/L' : 'US$/gal';
      });

      FUEL_FIELDS.forEach(([, , id]) => {
        const input = document.getElementById(id);
        if (!input) return;
        if (convertExisting && prevCurrency !== activeCurrency) {
          const curVal = parseFloat(input.value.trim());
          if (Number.isFinite(curVal) && curVal > 0) {
            if (isCad) {
              input.value = ((curVal * usdCad) / LITRES_PER_US_GAL).toFixed(2);
            } else {
              input.value = ((curVal * LITRES_PER_US_GAL) / usdCad).toFixed(2);
            }
          }
        }
        input.min = isCad ? '0.50' : '2.00';
        input.max = isCad ? '6.00' : '20.00';
        input.step = isCad ? '0.001' : '0.01';
        const ph = input.getAttribute(isCad ? 'data-placeholder-cad' : 'data-placeholder-usd');
        if (ph) input.placeholder = ph;
      });

      if (taxCheckbox && !userTouchedTax) {
        taxCheckbox.checked = isCad;
      }
      if (fxRateNote) {
        fxRateNote.classList.toggle('hidden', !isCad && airportCountry !== 'CA');
      }

      refreshAllPreviews();
    }

    if (btnUsd) {
      btnUsd.addEventListener('click', () => setUnitMode('USD', 'gal', true));
    }
    if (btnCad) {
      btnCad.addEventListener('click', () => setUnitMode('CAD', 'L', true));
    }

    FUEL_FIELDS.forEach(([, , id]) => {
      const input = document.getElementById(id);
      if (input) {
        input.addEventListener('input', () => updatePreview(input));
      }
    });

    setUnitMode(activeCurrency, activeUnit, false);

    form.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const statusEl = document.getElementById('token-status');
      const isCad = activeCurrency === 'CAD' && activeUnit === 'L';
      const minP = isCad ? 0.50 : 2.00;
      const maxP = isCad ? 6.00 : 20.00;
      const prices = [];

      for (const [fuel_type, service_type, id] of FUEL_FIELDS) {
        const input = document.getElementById(id);
        const v = input ? input.value.trim() : '';
        if (!v) continue;
        const parsed = parseFloat(v);
        if (!Number.isFinite(parsed) || parsed < minP || parsed > maxP) {
          const rangeLabel = isCad ? 'CA$0.50 and CA$6.00/L' : '$2.00 and $20.00/gal';
          setStatusError(statusEl, `${fuel_type} price must be between ${rangeLabel}.`);
          return;
        }
        prices.push({ fuel_type, service_type, price: parsed });
      }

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
        const programs = Array.from(form.querySelectorAll('input.fbo-program-checkbox:checked'))
          .map((cb) => cb.value)
          .filter(Boolean);
        const bodyPayload = {
          prices,
          currency: activeCurrency,
          unit: activeUnit,
          tax_included: Boolean(taxCheckbox && taxCheckbox.checked),
          notes: notesInput ? notesInput.value.trim() : '',
          programs
        };
        const res = await fetch(window.location.pathname, {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            'X-Requested-With': 'XMLHttpRequest'
          },
          body: JSON.stringify(bodyPayload)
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
