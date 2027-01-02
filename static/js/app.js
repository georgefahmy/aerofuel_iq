/**
 * AvGas Map v4.0 — US Aviation Fuel & Optimal Route Planner
 * Viewport-first zoom-adaptive price pills, 60 FPS cached canvas renderer,
 * unified 2-surface cockpit (Left Task Rail + Right Slide-Over Inspector),
 * true round-trip fuel-run economics, and interactive local tankering corridor.
 */

(function () {
  'use strict';

  function escHtml(val) {
    return String(val ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function escapeHtmlAttr(val) {
    return escHtml(val);
  }

  // --- Cloudflare Turnstile Explicit-Render Manager ---
  const TURNSTILE_SITE_KEY = (
    document.querySelector('meta[name="aerofuel-turnstile-sitekey"]')?.content || ''
  ).trim();

  const TURNSTILE_SURFACES = {
    register: { slotId: 'register-turnstile-slot', action: 'register' },
    forgot_password: { slotId: 'forgot-turnstile-slot', action: 'forgot_password' },
    feedback: { slotId: 'feedback-turnstile-slot', action: 'feedback' },
    confirm_price: { slotId: 'confirm-price-turnstile-slot', action: 'confirm_price' }
  };

  const _turnstileState = Object.fromEntries(
    Object.keys(TURNSTILE_SURFACES).map((key) => [
      key,
      {
        widgetId: null,
        token: '',
        container: null,
        retryTimer: null,
        retryCount: 0,
        interactive: false,
        errored: false,
        waiters: [],
        onResolved: null
      }
    ])
  );

  function _resolveTurnstileWaiters(entry, result) {
    if (!entry || !Array.isArray(entry.waiters) || entry.waiters.length === 0) return;
    const pending = entry.waiters.splice(0, entry.waiters.length);
    pending.forEach((resolve) => {
      try {
        resolve(result);
      } catch (_err) {}
    });
  }

  function isTurnstileConfigured() {
    return Boolean(TURNSTILE_SITE_KEY);
  }

  function getTurnstileTheme() {
    const explicit = document.documentElement?.dataset?.theme;
    if (explicit === 'light' || explicit === 'dark') return explicit;
    return 'dark';
  }

  function getTurnstileToken(surfaceKey) {
    const entry = _turnstileState[surfaceKey];
    if (!entry) return '';
    if (entry.token) return entry.token;
    if (
      entry.widgetId !== null &&
      entry.container &&
      entry.container.isConnected &&
      window.turnstile &&
      typeof window.turnstile.getResponse === 'function'
    ) {
      try {
        const resp = window.turnstile.getResponse(entry.widgetId);
        if (typeof resp === 'string' && resp.trim()) {
          entry.token = resp.trim();
          return entry.token;
        }
      } catch (_err) {}
    }
    return '';
  }

  function cleanupTurnstileWidget(surfaceKey) {
    const entry = _turnstileState[surfaceKey];
    if (!entry) return;
    if (entry.retryTimer) {
      clearTimeout(entry.retryTimer);
      entry.retryTimer = null;
    }
    entry.retryCount = 0;
    entry.token = '';
    entry.interactive = false;
    entry.errored = false;
    entry.onResolved = null;
    _resolveTurnstileWaiters(entry, { token: '', needsInteraction: false, errored: true });
    const oldWidgetId = entry.widgetId;
    const oldContainer = entry.container;
    if (oldContainer && oldContainer.classList) {
      oldContainer.classList.remove('turnstile-interactive');
    }
    entry.widgetId = null;
    entry.container = null;
    if (oldWidgetId !== null && window.turnstile && typeof window.turnstile.remove === 'function') {
      try {
        window.turnstile.remove(oldWidgetId);
      } catch (_err) {}
    }
    if (oldContainer && oldContainer.isConnected) {
      oldContainer.innerHTML = '';
    }
  }

  function ensureTurnstileWidget(surfaceKey) {
    if (!isTurnstileConfigured()) return;
    const cfg = TURNSTILE_SURFACES[surfaceKey];
    const entry = _turnstileState[surfaceKey];
    if (!cfg || !entry) return;

    const slotEl = document.getElementById(cfg.slotId);
    if (!slotEl || !slotEl.isConnected) return;

    // Never double-render an already-rendered connected slot
    if (entry.widgetId !== null && entry.container === slotEl && slotEl.isConnected) {
      return;
    }

    // Remove stale widget if the previous container was replaced (e.g. innerHTML re-render)
    if (entry.widgetId !== null || (entry.container && entry.container !== slotEl)) {
      cleanupTurnstileWidget(surfaceKey);
    }

    // Wait/retry cleanly while challenges.cloudflare.com/turnstile/v0/api.js loads asynchronously
    if (!window.turnstile || typeof window.turnstile.render !== 'function') {
      if (entry.retryTimer || entry.retryCount >= 60) return;
      entry.retryCount += 1;
      entry.retryTimer = setTimeout(() => {
        entry.retryTimer = null;
        ensureTurnstileWidget(surfaceKey);
      }, 250);
      return;
    }

    if (entry.retryTimer) {
      clearTimeout(entry.retryTimer);
      entry.retryTimer = null;
    }
    entry.retryCount = 0;
    entry.token = '';
    entry.interactive = false;
    entry.errored = false;
    slotEl.classList.remove('turnstile-interactive');
    slotEl.innerHTML = '';

    try {
      const widgetId = window.turnstile.render(slotEl, {
        sitekey: TURNSTILE_SITE_KEY,
        action: cfg.action,
        appearance: 'interaction-only',
        theme: getTurnstileTheme(),
        callback: (token) => {
          if (entry.container === slotEl) {
            entry.token = typeof token === 'string' ? token.trim() : '';
            entry.interactive = false;
            entry.errored = false;
            slotEl.classList.remove('turnstile-interactive');
            _resolveTurnstileWaiters(entry, {
              token: entry.token,
              needsInteraction: false,
              errored: false
            });
            if (entry.token && typeof entry.onResolved === 'function') {
              const resumeCb = entry.onResolved;
              entry.onResolved = null;
              setTimeout(() => {
                try {
                  resumeCb(entry.token);
                } catch (_err) {}
              }, 0);
            }
          }
        },
        'before-interactive-callback': () => {
          if (entry.container === slotEl) {
            entry.interactive = true;
            entry.errored = false;
            slotEl.classList.add('turnstile-interactive');
            slotEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            _resolveTurnstileWaiters(entry, {
              token: '',
              needsInteraction: true,
              errored: false
            });
          }
        },
        'after-interactive-callback': () => {
          if (entry.container === slotEl) {
            entry.interactive = false;
            slotEl.classList.remove('turnstile-interactive');
          }
        },
        'expired-callback': () => {
          if (entry.container === slotEl) {
            entry.token = '';
            entry.interactive = false;
            slotEl.classList.remove('turnstile-interactive');
          }
        },
        'error-callback': () => {
          if (entry.container === slotEl) {
            entry.token = '';
            entry.interactive = false;
            entry.errored = true;
            slotEl.classList.remove('turnstile-interactive');
            _resolveTurnstileWaiters(entry, {
              token: '',
              needsInteraction: false,
              errored: true
            });
          }
        }
      });
      entry.widgetId = widgetId;
      entry.container = slotEl;
    } catch (_err) {
      entry.widgetId = null;
      entry.container = null;
      entry.token = '';
      entry.interactive = false;
      entry.errored = true;
      _resolveTurnstileWaiters(entry, { token: '', needsInteraction: false, errored: true });
    }
  }

  async function waitForTurnstileToken(surfaceKey, timeoutMs = 4500) {
    if (!isTurnstileConfigured()) {
      return { token: '', needsInteraction: false, errored: false };
    }
    const entry = _turnstileState[surfaceKey];
    if (!entry) {
      return { token: '', needsInteraction: false, errored: true };
    }
    ensureTurnstileWidget(surfaceKey);

    const immediate = getTurnstileToken(surfaceKey);
    if (immediate) {
      return { token: immediate, needsInteraction: false, errored: false };
    }

    if (entry.interactive) {
      if (entry.container && entry.container.isConnected) {
        entry.container.classList.add('turnstile-interactive');
        entry.container.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
      return { token: '', needsInteraction: true, errored: false };
    }

    if (entry.errored) {
      resetTurnstileWidget(surfaceKey);
    }

    return new Promise((resolve) => {
      let settled = false;
      const done = (result) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        const idx = entry.waiters.indexOf(done);
        if (idx >= 0) entry.waiters.splice(idx, 1);
        resolve(result);
      };
      const timer = setTimeout(() => {
        const lateToken = getTurnstileToken(surfaceKey);
        if (lateToken) {
          done({ token: lateToken, needsInteraction: false, errored: false });
        } else if (entry.interactive) {
          if (entry.container && entry.container.isConnected) {
            entry.container.classList.add('turnstile-interactive');
            entry.container.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          }
          done({ token: '', needsInteraction: true, errored: false });
        } else {
          done({ token: '', needsInteraction: false, errored: true });
        }
      }, timeoutMs);
      entry.waiters.push(done);
    });
  }

  function resetTurnstileWidget(surfaceKey) {
    const entry = _turnstileState[surfaceKey];
    if (!entry) return;
    entry.token = '';
    entry.interactive = false;
    entry.errored = false;
    if (entry.container && entry.container.classList) {
      entry.container.classList.remove('turnstile-interactive');
    }
    if (entry.widgetId !== null && entry.container && entry.container.isConnected) {
      if (window.turnstile && typeof window.turnstile.reset === 'function') {
        try {
          window.turnstile.reset(entry.widgetId);
          return;
        } catch (_err) {}
      }
    }
    if (isTurnstileConfigured()) {
      cleanupTurnstileWidget(surfaceKey);
      ensureTurnstileWidget(surfaceKey);
    }
  }

  // --- Storage Keys ---
  const PERSISTED_AIRPORTS_KEY = 'AEROFUEL_PERSISTED_AIRPORTS_V2';
  const ORIGIN_STORAGE_KEY = 'AEROFUEL_ORIGIN_AIRPORT';
  const AIRPLANES_STORAGE_KEY = 'AEROFUEL_AIRPLANES_V1';
  const AIRCRAFT_STORAGE_KEY = 'AEROFUEL_AIRCRAFT_V4';
  const LEGACY_FLIGHT_PARAMS_KEY = 'AEROFUEL_FLIGHT_PARAMS_V1';
  const FAVORITES_STORAGE_KEY = 'AEROFUEL_FAVORITES_V1';
  const MAP_VIEW_STORAGE_KEY = 'AEROFUEL_MAP_VIEW_V1';
  const UNIT_STORAGE_KEY = 'AEROFUEL_UNIT_SYSTEM_V1';
  const PRICE_DISPLAY_STORAGE_KEY = 'AEROFUEL_PRICE_DISPLAY_V1';
  const WHATIF_STORAGE_KEY = 'AEROFUEL_WHATIF_V1';
  const FUEL_DISCOUNTS_STORAGE_KEY = 'AEROFUEL_FUEL_DISCOUNTS_V1';
  const MAX_WHATIF_AIRPORTS = 15;
  const MAX_AIRPORT_DISCOUNTS = 25;
  const NM_TO_MI = 1.15078;
  const LITRES_PER_US_GAL = 3.785411784;
  const STALE_QUOTE_DAYS = 30;
  const MAX_AIRPLANES = 15;

  const FUEL_PROGRAMS = [
    { key: 'avfuel', label: 'Avfuel' },
    { key: 'titan', label: 'Titan' },
    { key: 'phillips66', label: 'Phillips 66' },
    { key: 'worldfuel', label: 'World Fuel' },
    { key: 'aeg', label: 'AEG Fuels' },
    { key: 'shell', label: 'Shell' },
    { key: 'caa', label: 'CAA Preferred' }
  ];
  const FUEL_PROGRAM_KEYS = new Set(FUEL_PROGRAMS.map((p) => p.key));
  const FUEL_PROGRAM_LABEL_MAP = Object.fromEntries(FUEL_PROGRAMS.map((p) => [p.key, p.label]));
  const FUEL_BRAND_PROGRAM_KEYS = new Set(['avfuel', 'titan', 'phillips66', 'worldfuel', 'aeg', 'shell']);

  function normalizeProgramKey(raw) {
    if (!raw || typeof raw !== 'string') return null;
    const s = raw.trim().toLowerCase().replace(/[^a-z0-9\s]/g, ' ').replace(/\s+/g, ' ').trim();
    if (!s || s === 'independent' || s === 'unbranded' || s === 'none') return null;
    if (FUEL_PROGRAM_KEYS.has(s)) return s;
    if (s.includes('avfuel')) return 'avfuel';
    if (s.includes('titan')) return 'titan';
    if (s.includes('phillips')) return 'phillips66';
    if (s.includes('world fuel') || s.includes('worldfuel') || s.includes('ascent')) return 'worldfuel';
    if (s === 'aeg' || s.includes('aeg fuel') || s.startsWith('aeg ')) return 'aeg';
    if (s.includes('shell')) return 'shell';
    if (s === 'caa' || s.includes('caa preferred') || s.startsWith('caa ')) return 'caa';
    return null;
  }

  function deriveProgramsFromBrand(brand) {
    if (!brand || typeof brand !== 'string') return [];
    const found = new Set();
    const parts = brand.split(/[,/|;&]+/);
    for (let i = 0; i < parts.length; i++) {
      const k = normalizeProgramKey(parts[i]);
      if (k) found.add(k);
    }
    if (found.size === 0) {
      const whole = normalizeProgramKey(brand);
      if (whole) found.add(whole);
    }
    return FUEL_PROGRAMS.map((p) => p.key).filter((k) => found.has(k));
  }

  function getFboPrograms(fbo) {
    if (!fbo || typeof fbo !== 'object') return [];
    const found = new Set();
    const rawList = Array.isArray(fbo.programs)
      ? fbo.programs
      : (typeof fbo.programs === 'string' && fbo.programs.trim() ? fbo.programs.split(',') : []);
    for (let i = 0; i < rawList.length; i++) {
      const k = normalizeProgramKey(String(rawList[i] || ''));
      if (k) found.add(k);
    }
    if (typeof fbo.brand === 'string' && fbo.brand.trim()) {
      deriveProgramsFromBrand(fbo.brand).forEach((k) => found.add(k));
    }
    return FUEL_PROGRAMS.map((p) => p.key).filter((k) => found.has(k));
  }

  function getAirportPrograms(apt) {
    if (!apt || typeof apt !== 'object') return [];
    const found = new Set();
    const fbos = Array.isArray(apt.fbos) ? apt.fbos : [];
    for (let i = 0; i < fbos.length; i++) {
      getFboPrograms(fbos[i]).forEach((k) => found.add(k));
    }
    const known = Array.isArray(apt.known_fbos) ? apt.known_fbos : [];
    for (let i = 0; i < known.length; i++) {
      getFboPrograms(known[i]).forEach((k) => found.add(k));
    }
    return FUEL_PROGRAMS.map((p) => p.key).filter((k) => found.has(k));
  }

  const DISCOUNT_FUEL_TYPE_OPTIONS = [
    ['all', 'All Fuels'],
    ['100LL', '100LL'],
    ['Jet-A', 'Jet-A'],
    ['94UL', '94UL'],
    ['100UL', '100UL'],
    ['Mogas', 'Mogas'],
    ['SAF', 'SAF']
  ];

  function normalizeDiscountFuelType(raw) {
    const clean = String(raw || '').trim().toLowerCase();
    if (!clean || clean === 'all') return 'all';
    const mapped = AIRPLANE_FUEL_CANON_MAP[clean];
    return (mapped && VALID_AIRPLANE_FUEL_TYPES.has(mapped)) ? mapped : 'all';
  }

  function discountRuleMatchesFuel(rule, fuelGrade) {
    if (!rule || typeof rule !== 'object') return false;
    const rft = normalizeDiscountFuelType(rule.fuel_type);
    if (rft === 'all') return true;
    const g = String(fuelGrade || '').trim();
    if (!g) return false;
    return g.toLowerCase() === rft.toLowerCase();
  }

  function normalizeDiscountRule(raw) {
    if (raw === null || raw === undefined || raw === '' || raw === 0 || raw === '0') return null;
    let type = 'flat';
    let num = NaN;
    let fuelType = 'all';
    if (typeof raw === 'number' || typeof raw === 'string') {
      num = Number(raw);
    } else if (typeof raw === 'object') {
      const rawType = String(raw.type || 'flat').trim().toLowerCase();
      type = (rawType === 'pct' || rawType === 'percent' || rawType === '%') ? 'pct' : 'flat';
      num = Number(raw.value);
      fuelType = normalizeDiscountFuelType(raw.fuel_type ?? raw.fuelType);
    } else {
      return null;
    }
    if (!Number.isFinite(num) || num <= 0) return null;
    if (type === 'pct') {
      if (num < 0.5 || num > 50) return null;
      const out = { type: 'pct', value: Math.round(num * 10) / 10 };
      if (fuelType !== 'all') out.fuel_type = fuelType;
      return out;
    }
    if (num < 0.01 || num > 5.0) return null;
    const out = { type: 'flat', value: Math.round(num * 100) / 100 };
    if (fuelType !== 'all') out.fuel_type = fuelType;
    return out;
  }

  function normalizeFuelDiscounts(raw) {
    const out = {};
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
    for (const [k, v] of Object.entries(raw)) {
      const canon = normalizeProgramKey(k);
      if (!canon || !FUEL_PROGRAM_KEYS.has(canon)) continue;
      const rule = normalizeDiscountRule(v);
      if (rule) out[canon] = rule;
    }
    return out;
  }

  function normalizeAirportDiscounts(raw) {
    const out = {};
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
    const entries = Object.entries(raw);
    for (let i = 0; i < entries.length; i++) {
      if (Object.keys(out).length >= MAX_AIRPORT_DISCOUNTS) break;
      const code = String(entries[i][0] || '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '');
      if (code.length < 3 || code.length > 5) continue;
      const rule = normalizeDiscountRule(entries[i][1]);
      if (rule) out[code] = rule;
    }
    return out;
  }

  function formatDiscountRuleShort(rule) {
    if (!rule) return '';
    if (rule.type === 'pct') {
      const pctStr = Number.isInteger(rule.value) ? String(rule.value) : rule.value.toFixed(1).replace(/\.0$/, '');
      return `-${pctStr}%`;
    }
    return `-$${Number(rule.value).toFixed(2)}/gal`;
  }

  function formatDiscountLabel(rule, scopeLabel) {
    if (!rule) return '';
    const amount = rule.type === 'pct'
      ? `-${Number.isInteger(rule.value) ? String(rule.value) : rule.value.toFixed(1).replace(/\.0$/, '')}%`
      : `-$${Number(rule.value).toFixed(2)}`;
    return `${amount} ${scopeLabel}`.trim();
  }

  function loadInitialFuelDiscountsState() {
    try {
      const raw = localStorage.getItem(FUEL_DISCOUNTS_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === 'object') {
          return {
            fuelDiscounts: normalizeFuelDiscounts(parsed.fuel_discounts ?? parsed.fuelDiscounts),
            airportDiscounts: normalizeAirportDiscounts(parsed.airport_discounts ?? parsed.airportDiscounts)
          };
        }
      }
    } catch (_e) {}
    return { fuelDiscounts: {}, airportDiscounts: {} };
  }

  const _initialFuelDiscountsState = loadInitialFuelDiscountsState();

  const VALID_AIRPLANE_FUEL_TYPES = new Set(['all', '100LL', '94UL', '100UL', '100R', 'Mogas', 'Jet-A', 'SAF']);
  const AIRPLANE_FUEL_CANON_MAP = {
    all: 'all',
    '100ll': '100LL',
    '94ul': '94UL',
    ul94: '94UL',
    '100ul': '100UL',
    g100ul: '100UL',
    '100r': '100R',
    mogas: 'Mogas',
    'jet-a': 'Jet-A',
    jeta: 'Jet-A',
    saf: 'SAF'
  };

  const AIRCRAFT_PRESETS = {
    // Van's Aircraft RV Series (standard usable tank capacities & ~65% LOP/XC cruise TAS/GPH)
    rv3: { name: 'RV-3 / RV-3B', fuelType: '100LL', tas: 155, gph: 7.5, usableGal: 30, reserveMin: 45, maxLegHrs: null, buyGal: 20, opCostPerHr: 0, pavedOnly: true },
    rv4: { name: 'RV-4', fuelType: '100LL', tas: 155, gph: 8.0, usableGal: 32, reserveMin: 45, maxLegHrs: null, buyGal: 22, opCostPerHr: 0, pavedOnly: true },
    rv6: { name: 'RV-6 / RV-6A', fuelType: '100LL', tas: 155, gph: 8.5, usableGal: 38, reserveMin: 45, maxLegHrs: null, buyGal: 26, opCostPerHr: 0, pavedOnly: true },
    rv7: { name: 'RV-7 / RV-7A', fuelType: '100LL', tas: 162, gph: 8.5, usableGal: 42, reserveMin: 45, maxLegHrs: null, buyGal: 30, opCostPerHr: 0, pavedOnly: true },
    rv8: { name: 'RV-8 / RV-8A', fuelType: '100LL', tas: 168, gph: 9.0, usableGal: 42, reserveMin: 45, maxLegHrs: null, buyGal: 30, opCostPerHr: 0, pavedOnly: true },
    rv9: { name: 'RV-9 / RV-9A', fuelType: '100LL', tas: 150, gph: 7.5, usableGal: 36, reserveMin: 45, maxLegHrs: null, buyGal: 25, opCostPerHr: 0, pavedOnly: true },
    rv10: { name: 'RV-10', fuelType: '100LL', tas: 165, gph: 12.5, usableGal: 60, reserveMin: 45, maxLegHrs: null, buyGal: 40, opCostPerHr: 0, pavedOnly: true },
    rv12: { name: 'RV-12 / RV-12iS', fuelType: 'Mogas', tas: 115, gph: 4.5, usableGal: 20, reserveMin: 45, maxLegHrs: null, buyGal: 14, opCostPerHr: 0, pavedOnly: true },
    rv14: { name: 'RV-14 / RV-14A', fuelType: '100LL', tas: 165, gph: 9.5, usableGal: 50, reserveMin: 45, maxLegHrs: null, buyGal: 35, opCostPerHr: 0, pavedOnly: true },
    rv15: { name: 'RV-15', fuelType: '100LL', tas: 140, gph: 10.5, usableGal: 60, reserveMin: 45, maxLegHrs: null, buyGal: 40, opCostPerHr: 0, pavedOnly: false },
    // General Aviation
    c172s: { name: 'Cessna 172S', fuelType: '100LL', tas: 115, gph: 8.5, usableGal: 53, reserveMin: 45, maxLegHrs: null, buyGal: 35, opCostPerHr: 0, pavedOnly: true },
    c172: { name: 'Cessna 172N/M', fuelType: '100LL', tas: 110, gph: 8.0, usableGal: 40, reserveMin: 45, maxLegHrs: null, buyGal: 25, opCostPerHr: 0, pavedOnly: true },
    c182: { name: 'Cessna 182', fuelType: '100LL', tas: 140, gph: 12.5, usableGal: 87, reserveMin: 45, maxLegHrs: null, buyGal: 45, opCostPerHr: 0, pavedOnly: true },
    sr22: { name: 'Cirrus SR22', fuelType: '100LL', tas: 175, gph: 14.5, usableGal: 92, reserveMin: 45, maxLegHrs: null, buyGal: 50, opCostPerHr: 0, pavedOnly: true },
    pa28: { name: 'Piper Cherokee 180', fuelType: '100LL', tas: 125, gph: 9.5, usableGal: 48, reserveMin: 45, maxLegHrs: null, buyGal: 30, opCostPerHr: 0, pavedOnly: true },
    a36: { name: 'Beech Bonanza A36', fuelType: '100LL', tas: 165, gph: 15.0, usableGal: 74, reserveMin: 45, maxLegHrs: null, buyGal: 45, opCostPerHr: 0, pavedOnly: true },
    m20: { name: 'Mooney M20J', fuelType: '100LL', tas: 160, gph: 10.0, usableGal: 64, reserveMin: 45, maxLegHrs: null, buyGal: 35, opCostPerHr: 0, pavedOnly: true },
    turboprop: { name: 'Turboprop / Jet-A', fuelType: 'Jet-A', tas: 250, gph: 45.0, usableGal: 250, reserveMin: 45, maxLegHrs: null, buyGal: 120, opCostPerHr: 0, pavedOnly: true },
    rotax: { name: 'Rotax / Light Sport', fuelType: 'Mogas', tas: 115, gph: 5.0, usableGal: 26, reserveMin: 45, maxLegHrs: null, buyGal: 18, opCostPerHr: 0, pavedOnly: true }
  };

  const DEFAULT_AIRCRAFT = {
    id: 'plane-default',
    name: 'My Airplane',
    fuelType: 'all',
    tas: 155,
    gph: 9.0,
    usableGal: 42,
    reserveMin: 45,
    maxLegHrs: null,
    cruiseAltFt: null,
    maxCeilingFt: null,
    buyGal: 30,
    opCostPerHr: 0,
    pavedOnly: true
  };

  function normalizeAirplaneFuelType(val) {
    if (!val || typeof val !== 'string') return 'all';
    const key = val.trim().toLowerCase();
    return AIRPLANE_FUEL_CANON_MAP[key] || 'all';
  }

  function normalizeMaxLegHrs(val) {
    if (val === null || val === undefined || val === '' || val === 0 || val === '0') return null;
    const n = Number(val);
    if (!Number.isFinite(n) || n < 0.5) return null;
    return Math.round(Math.min(24, Math.max(0.5, n)) * 100) / 100;
  }

  function formatMaxLegHrsShort(val) {
    const n = normalizeMaxLegHrs(val);
    if (n === null) return '';
    if (Number.isInteger(n)) return `${n}.0`;
    return String(Number(n.toFixed(2)));
  }

  function normalizeCruiseAltFt(val) {
    if (val === null || val === undefined || val === '' || val === 0 || val === '0') return null;
    const n = Number(val);
    if (!Number.isFinite(n) || n < 1000) return null;
    return Math.round(Math.min(45000, Math.max(1000, n)));
  }

  function formatCruiseAltShort(val) {
    const n = normalizeCruiseAltFt(val);
    if (n === null) return '';
    return `${n.toLocaleString()}'`;
  }

  function normalizeMaxCeilingFt(val) {
    if (val === null || val === undefined || val === '' || val === 0 || val === '0') return null;
    const n = Number(val);
    if (!Number.isFinite(n) || n < 2000) return null;
    return Math.round(Math.min(45000, Math.max(2000, n)));
  }

  function formatMaxCeilingShort(val) {
    const n = normalizeMaxCeilingFt(val);
    if (n === null) return '';
    return `${n.toLocaleString()}'`;
  }

  function sanitizeAirplaneId(rawId, fallbackIdx = 1) {
    const cleaned = String(rawId || '').trim().replace(/[^a-zA-Z0-9_-]/g, '').slice(0, 40);
    return cleaned || `plane-${fallbackIdx}`;
  }

  function sanitizeAirplaneName(rawName, fallback = 'My Airplane') {
    const cleaned = String(rawName ?? '')
      .replace(/[\u0000-\u001F\u007F]/g, '')
      .trim()
      .slice(0, 48);
    return cleaned || fallback;
  }

  function normalizeAirplaneProfile(raw, idx = 1) {
    const p = (raw && typeof raw === 'object') ? raw : {};
    const tasVal = Number(p.tas);
    const gphVal = Number(p.gph);
    const usableVal = Number(p.usableGal);
    const resVal = Number(p.reserveMin);
    const buyVal = Number(p.buyGal);
    const opVal = Number(p.opCostPerHr);
    return {
      id: sanitizeAirplaneId(p.id, idx),
      name: sanitizeAirplaneName(p.name, idx === 1 ? 'My Airplane' : `Airplane ${idx}`),
      fuelType: normalizeAirplaneFuelType(p.fuelType ?? p.fuel_type),
      tas: Number.isFinite(tasVal) ? Math.round(Math.max(40, Math.min(650, tasVal))) : DEFAULT_AIRCRAFT.tas,
      gph: Number.isFinite(gphVal) ? Math.round(Math.max(1, gphVal) * 10) / 10 : DEFAULT_AIRCRAFT.gph,
      usableGal: Number.isFinite(usableVal) ? Math.round(Math.max(8, usableVal)) : DEFAULT_AIRCRAFT.usableGal,
      reserveMin: Number.isFinite(resVal) ? Math.round(Math.max(15, Math.min(180, resVal))) : DEFAULT_AIRCRAFT.reserveMin,
      maxLegHrs: normalizeMaxLegHrs(p.maxLegHrs ?? p.max_leg_hrs ?? p.max_leg_hours),
      cruiseAltFt: normalizeCruiseAltFt(p.cruiseAltFt ?? p.cruise_alt_ft),
      maxCeilingFt: normalizeMaxCeilingFt(p.maxCeilingFt ?? p.max_ceiling_ft),
      buyGal: Number.isFinite(buyVal) ? Math.round(Math.max(1, buyVal)) : DEFAULT_AIRCRAFT.buyGal,
      opCostPerHr: Number.isFinite(opVal) ? Math.round(Math.max(0, opVal)) : DEFAULT_AIRCRAFT.opCostPerHr,
      pavedOnly: typeof p.pavedOnly === 'boolean' ? p.pavedOnly : (typeof p.paved_only === 'boolean' ? p.paved_only : DEFAULT_AIRCRAFT.pavedOnly)
    };
  }

  function normalizeAirplanesList(rawList) {
    if (!Array.isArray(rawList)) return [];
    const seen = new Set();
    const out = [];
    for (let i = 0; i < rawList.length && out.length < MAX_AIRPLANES; i++) {
      const plane = normalizeAirplaneProfile(rawList[i], i + 1);
      let uniqueId = plane.id;
      let suffix = 2;
      while (seen.has(uniqueId)) {
        uniqueId = `${plane.id.slice(0, 35)}-${suffix}`;
        suffix += 1;
      }
      plane.id = uniqueId;
      seen.add(uniqueId);
      out.push(plane);
    }
    return out;
  }

  function loadInitialAircraft() {
    const ac = Object.assign({}, DEFAULT_AIRCRAFT);
    try {
      const rawV4 = localStorage.getItem(AIRCRAFT_STORAGE_KEY);
      if (rawV4) {
        const p = JSON.parse(rawV4);
        if (Number.isFinite(Number(p.tas))) ac.tas = Math.max(40, Math.min(650, Number(p.tas)));
        if (Number.isFinite(Number(p.gph))) ac.gph = Math.max(1, Number(p.gph));
        if (Number.isFinite(Number(p.usableGal))) ac.usableGal = Math.max(8, Number(p.usableGal));
        if (Number.isFinite(Number(p.reserveMin))) ac.reserveMin = Math.max(15, Math.min(180, Number(p.reserveMin)));
        if (Number.isFinite(Number(p.buyGal))) ac.buyGal = Math.max(1, Number(p.buyGal));
        if (Number.isFinite(Number(p.opCostPerHr))) ac.opCostPerHr = Math.max(0, Number(p.opCostPerHr));
        if (typeof p.pavedOnly === 'boolean') ac.pavedOnly = p.pavedOnly;
        if (p.fuelType) ac.fuelType = normalizeAirplaneFuelType(p.fuelType);
        if (p.maxLegHrs !== undefined) ac.maxLegHrs = normalizeMaxLegHrs(p.maxLegHrs);
        if (p.cruiseAltFt !== undefined || p.cruise_alt_ft !== undefined) {
          ac.cruiseAltFt = normalizeCruiseAltFt(p.cruiseAltFt ?? p.cruise_alt_ft);
        }
        if (p.maxCeilingFt !== undefined || p.max_ceiling_ft !== undefined) {
          ac.maxCeilingFt = normalizeMaxCeilingFt(p.maxCeilingFt ?? p.max_ceiling_ft);
        }
        if (p.name) ac.name = sanitizeAirplaneName(p.name, 'My Airplane');
        return ac;
      }
      const rawLegacy = localStorage.getItem(LEGACY_FLIGHT_PARAMS_KEY);
      if (rawLegacy) {
        const p = JSON.parse(rawLegacy);
        if (Number.isFinite(Number(p.speed))) ac.tas = Math.max(40, Math.min(650, Number(p.speed)));
        if (Number.isFinite(Number(p.gph))) ac.gph = Math.max(1, Number(p.gph));
        if (Number.isFinite(Number(p.gallons))) ac.buyGal = Math.max(1, Number(p.gallons));
      }
    } catch (_e) {}
    return ac;
  }

  function loadInitialAirplanesState() {
    try {
      const raw = localStorage.getItem(AIRPLANES_STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        const list = normalizeAirplanesList(parsed?.airplanes);
        if (list.length > 0) {
          const defId = list.some(p => p.id === parsed.defaultAirplaneId) ? parsed.defaultAirplaneId : list[0].id;
          const actId = list.some(p => p.id === parsed.activeAirplaneId) ? parsed.activeAirplaneId : defId;
          const activePlane = list.find(p => p.id === actId) || list[0];
          return {
            airplanes: list,
            defaultAirplaneId: defId,
            activeAirplaneId: actId,
            aircraft: activePlane
          };
        }
      }
    } catch (_e) {}
    const migrated = normalizeAirplaneProfile(Object.assign({}, loadInitialAircraft(), {
      id: 'plane-default',
      name: 'My Airplane'
    }), 1);
    return {
      airplanes: [migrated],
      defaultAirplaneId: migrated.id,
      activeAirplaneId: migrated.id,
      aircraft: migrated
    };
  }

  const _initialAirplanesState = loadInitialAirplanesState();

  function loadSavedMapView() {
    try {
      const raw = localStorage.getItem(MAP_VIEW_STORAGE_KEY);
      if (!raw) return null;
      const p = JSON.parse(raw);
      if (!p || typeof p !== 'object') return null;
      const lat = Number(p.lat);
      const lng = Number(p.lng);
      const zoom = Number(p.zoom);
      if (!Number.isFinite(lat) || !Number.isFinite(lng) || lat < -85 || lat > 85 || lng < -180 || lng > 180) {
        return null;
      }
      const cleanZoom = Number.isFinite(zoom) ? Math.max(2, Math.min(20, zoom)) : 9;
      const rLat = Number(p.ringLat);
      const rLng = Number(p.ringLng);
      const ringLat = (Number.isFinite(rLat) && rLat >= -85 && rLat <= 85) ? rLat : lat;
      const ringLng = (Number.isFinite(rLng) && rLng >= -180 && rLng <= 180) ? rLng : lng;
      const ringEnabled = (typeof p.ringEnabled === 'boolean') ? p.ringEnabled : true;
      const rVal = Number(p.radiusValue);
      const radiusValue = (Number.isFinite(rVal) && rVal >= 10 && rVal <= 500) ? Math.round(rVal) : 50;
      return { lat, lng, zoom: cleanZoom, ringLat, ringLng, ringEnabled, radiusValue };
    } catch (_e) {
      return null;
    }
  }

  const _initialSavedMapView = loadSavedMapView();
  let _mapReadyForPersist = false;
  let _saveMapViewTimer = null;

  function saveMapViewState() {
    if (!_mapReadyForPersist || !map) return;
    if (_saveMapViewTimer) clearTimeout(_saveMapViewTimer);
    _saveMapViewTimer = setTimeout(() => {
      _saveMapViewTimer = null;
      try {
        const c = map.getCenter();
        const z = map.getZoom();
        if (!c || !Number.isFinite(c.lat) || !Number.isFinite(c.lng)) return;
        const payload = {
          lat: Number(c.lat.toFixed(5)),
          lng: Number(c.lng.toFixed(5)),
          zoom: Number(Number(z).toFixed(2)),
          ringLat: Number((STATE.circleCenter?.lat ?? c.lat).toFixed(5)),
          ringLng: Number((STATE.circleCenter?.lng ?? c.lng).toFixed(5)),
          ringEnabled: Boolean(STATE.ringEnabled),
          radiusValue: Number(STATE.radiusValue) || 50
        };
        localStorage.setItem(MAP_VIEW_STORAGE_KEY, JSON.stringify(payload));
      } catch (_e) {}
    }, 250);
  }

  // --- What-If Pricing Sandbox Session Loader (Tab-only, Zero Server Mutation) ---
  function loadInitialWhatIfState() {
    try {
      const raw = sessionStorage.getItem(WHATIF_STORAGE_KEY);
      if (!raw) return { enabled: false, prices: {} };
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return { enabled: false, prices: {} };
      const enabled = Boolean(parsed.enabled);
      const prices = {};
      if (parsed.prices && typeof parsed.prices === 'object') {
        const entries = Object.entries(parsed.prices);
        for (let i = 0; i < entries.length && Object.keys(prices).length < MAX_WHATIF_AIRPORTS; i++) {
          const [rawCode, entry] = entries[i];
          const code = String(rawCode || '').toUpperCase().trim();
          const p = Number(entry?.price);
          if (!code || !Number.isFinite(p) || p < 0.50 || p > 30.00) continue;
          prices[code] = {
            price: Math.round(p * 100) / 100,
            fuelType: String(entry?.fuelType || '100LL').trim() || '100LL'
          };
        }
      }
      return { enabled, prices };
    } catch (_e) {
      return { enabled: false, prices: {} };
    }
  }
  let _pendingWhatIfState = loadInitialWhatIfState();

  // --- Application State ---
  const STATE = {
    whatIfMode: false,
    whatIfPrices: {},
    airports: [],
    airportsMap: new Map(),
    privateAirportsMap: new Map(),
    showPrivateFueledOnMap: true,
    privateFueledAirports: [],
    privateFueledLoaded: false,
    privateIndexAirports: [],
    privateIndexLoaded: false,
    privateSpatialGrid: new Map(),
    spatialGrid: new Map(),
    gridBucketSize: 1.0,
    circleCenter: _initialSavedMapView
      ? { lat: _initialSavedMapView.ringLat, lng: _initialSavedMapView.ringLng }
      : { lat: 37.5119, lng: -122.2495 }, // KSQL fallback on first visit
    originAirport: null,
    destinationAirport: null,
    activeRoute: null,
    routePinStops: [],
    routeAvoidStops: [],
    routeViaWaypoints: [],
    routeSelectedIdx: 0,
    routeUsableGalCustom: false,
    routeStartGalCustom: false,
    routeMaxLegHrsCustom: false,
    routeCruiseAltCustom: false,
    routeMaxCeilingCustom: false,
    routeInputsCollapsed: false,
    ringEnabled: _initialSavedMapView ? _initialSavedMapView.ringEnabled : true,
    radiusValue: _initialSavedMapView ? _initialSavedMapView.radiusValue : 50,
    radiusUnit: (function () {
      try {
        const saved = localStorage.getItem(UNIT_STORAGE_KEY);
        return saved === 'mi' ? 'mi' : 'NM';
      } catch (_e) {
        return 'NM';
      }
    })(), // 'NM' (NM/kts) | 'mi' (mi/mph)
    priceDisplay: (function () {
      try {
        const saved = localStorage.getItem(PRICE_DISPLAY_STORAGE_KEY);
        return saved === 'cad_l' ? 'cad_l' : 'usd_gal';
      } catch (_e) {
        return 'usd_gal';
      }
    })(), // 'usd_gal' | 'cad_l'
    fx: {
      usd_cad: 1.38,
      as_of: null,
      source: 'fallback',
      litres_per_us_gal: LITRES_PER_US_GAL
    },
    selectedFuelType: VALID_AIRPLANE_FUEL_TYPES.has(_initialAirplanesState.aircraft?.fuelType)
      ? _initialAirplanesState.aircraft.fuelType
      : 'all',
    priorityFuel: '100LL',
    selectedService: 'any',
    selectedProgram: 'all',
    minRunwayFilter: '0', // '0' | 'paved' | '2500' | '3000' | '4000' | '5000'
    freshOnly: false,
    fuelDiscounts: _initialFuelDiscountsState.fuelDiscounts,
    airportDiscounts: _initialFuelDiscountsState.airportDiscounts,
    selectedPriceTier: 'all', // 'all' | 'cheap' | 'mid' | 'high' | 'stale' | 'no-fuel' | 'unpriced' | 'priced-only'
    nearbySort: 'eff_price', // 'eff_price' | 'net_savings' | 'pump_price' | 'distance'
    showEffPriceOnMap: false,
    activeRailTab: 'nearby', // 'nearby' | 'route'
    railCollapsed: false,
    airplanes: _initialAirplanesState.airplanes,
    defaultAirplaneId: _initialAirplanesState.defaultAirplaneId,
    activeAirplaneId: _initialAirplanesState.activeAirplaneId,
    aircraft: _initialAirplanesState.aircraft,
    selectedAirport: null,
    lowestAirport: null,
    airportsInScope: [],
    airportsInRadius: [],
    markers: new Map(), // icao -> { marker, apt }
    corridorCandidateMap: new Map(), // icao -> candidate obj
    fetchedAirports: new Set(),
    myQuarantinedReports: [],
    customPrices: {},
    favoriteIcaos: (function () {
      try {
        const raw = localStorage.getItem(FAVORITES_STORAGE_KEY);
        const parsed = raw ? JSON.parse(raw) : [];
        return new Set(Array.isArray(parsed) ? parsed.map(s => String(s).toUpperCase().trim()).filter(Boolean) : []);
      } catch (_e) {
        return new Set();
      }
    })(),
    favoritesCollapsed: false,
    p30: 5.45,
    p70: 6.40,
    authUser: null,
    lastUpdated: null,
    dataSource: 'AvGas Map National GA Fuel Network / FAA Public Airfield Directory',
    prevSidebarSignature: '',
    basemapIsLight: false,
    activeBasemapName: 'Aero Midnight (Dark)'
  };

  const UNIT_TO_METERS = { NM: 1852.0, mi: 1609.344 };
  const UNIT_TO_MILES = { NM: 1.15078, mi: 1.0 };

  // --- Private Airpark Registry & Helpers (Phase C v4.5.0) ---
  let _privateFueledPromise = null;
  const _pendingPrivateHydrations = new Map();

  function isPrivateAirport(apt) {
    if (!apt || typeof apt !== 'object') return false;
    return Boolean(
      apt.is_private ||
      apt.facility_type === 'private' ||
      apt.facility_use_code === 'PR'
    );
  }

  function lookupAirportByCode(rawCode) {
    if (!rawCode) return null;
    const clean = String(rawCode).toUpperCase().trim();
    if (!clean) return null;
    const pub = STATE.airportsMap.get(clean)
      || (clean.startsWith('K') && clean.length === 4
        ? STATE.airportsMap.get(clean.slice(1))
        : STATE.airportsMap.get('K' + clean));
    if (pub) return pub;
    return STATE.privateAirportsMap.get(clean)
      || (clean.startsWith('K') && clean.length === 4
        ? STATE.privateAirportsMap.get(clean.slice(1))
        : STATE.privateAirportsMap.get('K' + clean))
      || null;
  }

  function registerPrivateAirport(rawApt) {
    if (!rawApt || typeof rawApt !== 'object' || !rawApt.icao) return rawApt;
    const cleanIcao = String(rawApt.icao).toUpperCase().trim();
    const cleanFaa = String(rawApt.faa || cleanIcao).toUpperCase().trim();
    if (!cleanIcao) return rawApt;

    const existing = STATE.privateAirportsMap.get(cleanIcao) || (cleanFaa ? STATE.privateAirportsMap.get(cleanFaa) : null);
    let canonical = existing;
    if (existing && existing !== rawApt) {
      // Merge incoming fields without clobbering richer already-loaded detail arrays (fbos/runways/frequencies)
      const preserveKeys = new Set(['fbos', 'runways', 'frequencies']);
      const existingHasRich = Boolean(
        (Array.isArray(existing.runways) && existing.runways.length > 0) ||
        (Array.isArray(existing.fbos) && existing.fbos.length > 0)
      );
      for (const [k, v] of Object.entries(rawApt)) {
        if (v === undefined) continue;
        if (preserveKeys.has(k) && !Array.isArray(v)) continue;
        if (k === '_isPrivateStub' && v === true && existingHasRich) continue;
        if (k === 'best_price' && v === null && typeof existing.best_price === 'number') continue;
        existing[k] = v;
      }
      canonical = existing;
    } else if (!existing) {
      canonical = rawApt;
    }

    canonical.icao = cleanIcao;
    canonical.faa = cleanFaa || cleanIcao;
    canonical.is_private = true;
    canonical.facility_type = canonical.facility_type || 'private';

    STATE.privateAirportsMap.set(cleanIcao, canonical);
    if (cleanFaa && cleanFaa !== cleanIcao) {
      STATE.privateAirportsMap.set(cleanFaa, canonical);
    }
    if (cleanIcao.startsWith('K') && cleanIcao.length === 4 && !STATE.privateAirportsMap.has(cleanIcao.slice(1))) {
      STATE.privateAirportsMap.set(cleanIcao.slice(1), canonical);
    }

    const hasFuelSignal = Boolean(
      (Array.isArray(canonical.fbos) && canonical.fbos.length > 0) ||
      (canonical.best_price !== null && canonical.best_price !== undefined) ||
      canonical.fetched_at ||
      canonical.has_pilot_reports
    );
    if (hasFuelSignal) {
      STATE.fetchedAirports.add(cleanIcao);
      if (cleanFaa) STATE.fetchedAirports.add(cleanFaa);
    }

    canonical._ops = extractOperationalMeta(canonical);
    return canonical;
  }

  function syncUpdatedAirportData(apt, updatedData) {
    if (!apt) return apt;
    if (updatedData && typeof updatedData === 'object') {
      Object.assign(apt, updatedData);
    }
    apt._ops = extractOperationalMeta(apt);
    const cleanIcao = String(apt.icao || '').toUpperCase().trim();
    const cleanFaa = String(apt.faa || cleanIcao).toUpperCase().trim();
    if (cleanIcao) STATE.fetchedAirports.add(cleanIcao);
    if (cleanFaa) STATE.fetchedAirports.add(cleanFaa);

    if (isPrivateAirport(apt)) {
      const canonical = registerPrivateAirport(apt);
      const hasFuelNow = Boolean(
        (Array.isArray(canonical.fbos) && canonical.fbos.length > 0) ||
        (typeof canonical.best_price === 'number' && canonical.best_price > 0) ||
        canonical.has_pilot_reports
      );
      if (hasFuelNow && (STATE.privateFueledLoaded || STATE.showPrivateFueledOnMap || STATE.privateFueledAirports.length > 0)) {
        const idx = STATE.privateFueledAirports.findIndex(
          a => (a.icao || '').toUpperCase().trim() === cleanIcao
        );
        if (idx >= 0) STATE.privateFueledAirports[idx] = canonical;
        else STATE.privateFueledAirports.push(canonical);
      }
      return canonical;
    }
    return apt;
  }

  let _privateIndexPromise = null;
  function buildPrivateSpatialGrid() {
    STATE.privateSpatialGrid.clear();
    const step = STATE.gridBucketSize || 1.0;
    for (let i = 0; i < STATE.privateIndexAirports.length; i++) {
      const a = STATE.privateIndexAirports[i];
      if (!a || typeof a.lat !== 'number' || typeof a.lon !== 'number') continue;
      const key = `${Math.floor(a.lat / step)},${Math.floor(a.lon / step)}`;
      let bucket = STATE.privateSpatialGrid.get(key);
      if (!bucket) {
        bucket = [];
        STATE.privateSpatialGrid.set(key, bucket);
      }
      bucket.push(a);
    }
  }

  function queryPrivateSpatialCandidates(lat, lon, radiusMiles) {
    if (!STATE.privateSpatialGrid || STATE.privateSpatialGrid.size === 0) return [];
    const step = STATE.gridBucketSize || 1.0;
    const dLat = radiusMiles / 69.0;
    const dLon = radiusMiles / (69.0 * Math.max(0.2, Math.cos((lat * Math.PI) / 180)));
    const minLatB = Math.floor((lat - dLat) / step);
    const maxLatB = Math.floor((lat + dLat) / step);
    const minLonB = Math.floor((lon - dLon) / step);
    const maxLonB = Math.floor((lon + dLon) / step);
    const out = [];
    for (let lb = minLatB; lb <= maxLatB; lb++) {
      for (let nb = minLonB; nb <= maxLonB; nb++) {
        const bucket = STATE.privateSpatialGrid.get(`${lb},${nb}`);
        if (bucket) {
          for (let k = 0; k < bucket.length; k++) out.push(bucket[k]);
        }
      }
    }
    return out;
  }

  function privateAirportMatchesRunwayFilter(apt) {
    const rwyF = STATE.minRunwayFilter || '0';
    if (rwyF === '0') return true;
    const paved = Boolean(apt._ops?.isPaved ?? apt.paved);
    if (rwyF === 'paved') return paved;
    const minFt = parseInt(rwyF, 10) || 0;
    const longestPaved = Number(
      apt._ops?.maxPavedFt ?? (paved ? (apt._ops?.maxAnyFt ?? apt.longest_runway_ft ?? 0) : 0)
    );
    return paved && longestPaved >= minFt;
  }

  async function ensurePrivateIndexLoaded() {
    if (STATE.privateIndexLoaded) return STATE.privateIndexAirports;
    if (_privateIndexPromise) return _privateIndexPromise;

    _privateIndexPromise = (async () => {
      try {
        const res = await fetch('/api/airports/private-index', { credentials: 'omit' });
        if (!res.ok) return STATE.privateIndexAirports;
        const data = await res.json().catch(() => null);
        const rows = Array.isArray(data?.airports) ? data.airports : [];
        const hydrated = [];
        for (let i = 0; i < rows.length; i++) {
          const row = rows[i];
          if (!Array.isArray(row) || row.length < 7) continue;
          const [icao, faa, name, city, state, lat, lon, bestPrice, longestRwy, pavedInt, country] = row;
          const stub = {
            icao,
            faa: faa || icao,
            name: name || icao,
            city: city || '',
            state: state || '',
            country: country || 'US',
            lat: Number(lat),
            lon: Number(lon),
            is_private: true,
            facility_type: 'private',
            best_price: typeof bestPrice === 'number' ? bestPrice : null,
            longest_runway_ft: Number(longestRwy || 0),
            paved: Boolean(pavedInt),
            _isPrivateStub: true
          };
          const canon = registerPrivateAirport(stub);
          if (!canon._render) {
            canon._render = {
              visible: true,
              tier: 'private',
              color: '#a855f7',
              price: typeof canon.best_price === 'number' ? canon.best_price : null,
              fuelInfo: null,
              isStale: false,
              isNoFuel: false
            };
          }
          hydrated.push(canon);
        }
        STATE.privateIndexAirports = hydrated;
        STATE.privateIndexLoaded = true;
        buildPrivateSpatialGrid();
        const privCntEl = document.getElementById('legend-count-private');
        if (privCntEl) privCntEl.textContent = `(${hydrated.length.toLocaleString()})`;
        redrawAirportCanvas();
        return hydrated;
      } catch (_err) {
        return STATE.privateIndexAirports;
      } finally {
        _privateIndexPromise = null;
      }
    })();

    return _privateIndexPromise;
  }

  async function ensurePrivateFueledAirportsLoaded() {
    if (STATE.privateFueledLoaded) return STATE.privateFueledAirports;
    if (_privateFueledPromise) return _privateFueledPromise;

    _privateFueledPromise = (async () => {
      try {
        const res = await fetch('/api/airports/private-fueled', { credentials: 'omit' });
        if (!res.ok) return STATE.privateFueledAirports;
        const data = await res.json().catch(() => null);
        const list = Array.isArray(data?.private_fueled_airports) ? data.private_fueled_airports : [];
        const dedup = new Map();
        // Preserve any already-reported local fueled private airparks first
        for (const existing of STATE.privateFueledAirports) {
          if (existing && existing.icao) {
            dedup.set(String(existing.icao).toUpperCase().trim(), existing);
          }
        }
        for (const item of list) {
          if (!item || !item.icao) continue;
          const canon = registerPrivateAirport(item);
          dedup.set(canon.icao, canon);
        }
        STATE.privateFueledAirports = Array.from(dedup.values());
        STATE.privateFueledLoaded = true;
        return STATE.privateFueledAirports;
      } catch (_err) {
        return STATE.privateFueledAirports;
      } finally {
        _privateFueledPromise = null;
      }
    })();

    return _privateFueledPromise;
  }

  function hydratePrivateHomeBase(code, { recenterRing = false, panMap = false, fromExplicitSave = false } = {}) {
    const clean = String(code || '').toUpperCase().trim();
    if (!clean) return Promise.resolve(null);
    const existing = resolveAirport(clean);
    if (existing) {
      setOriginAirport(existing, { silent: true, recenterRing, panMap });
      return Promise.resolve(existing);
    }
    if (_pendingPrivateHydrations.has(clean)) return _pendingPrivateHydrations.get(clean);

    const promise = fetch(`/api/airport/${encodeURIComponent(clean)}`, { credentials: 'same-origin' })
      .then(r => (r.ok ? r.json() : null))
      .then(data => {
        if (!data || data.status !== 'ok' || !data.airport) return null;
        const incoming = data.airport;
        const apt = isPrivateAirport(incoming)
          ? registerPrivateAirport(incoming)
          : (lookupAirportByCode(incoming.icao) || incoming);
        if (!apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') return null;
        apt._pendingReports = Array.isArray(data.pending_reports) ? data.pending_reports : [];
        if (data.fbo_comments && typeof data.fbo_comments === 'object') {
          apt._fboComments = data.fbo_comments;
          apt._fboCommentsLoaded = true;
        }
        apt._ops = extractOperationalMeta(apt);
        apt._detailsLoaded = true;
        const curOrigin = (STATE.originAirport?.icao || '').toUpperCase().trim();
        const curOriginFaa = (STATE.originAirport?.faa || '').toUpperCase().trim();
        if (!curOrigin || curOrigin === clean || curOriginFaa === clean || fromExplicitSave) {
          setOriginAirport(apt, { silent: true, recenterRing, panMap });
        }
        return apt;
      })
      .catch(() => null)
      .finally(() => {
        _pendingPrivateHydrations.delete(clean);
      });

    _pendingPrivateHydrations.set(clean, promise);
    return promise;
  }

  // Map & Layer References
  let map = null;
  let stateBordersLayer = null;
  let stateBordersRenderer = null;
  let stateBordersLoaded = false;
  let stateBordersLoading = false;
  let stateBordersStyleKey = '';
  let radiusCircle = null;
  let centerReticleMarker = null;
  let radiusResizeMarker = null;
  let originVectorLine = null;
  let originVectorLabel = null;
  let markersLayerGroup = null;
  let routeLayerGroup = null;
  let routeDragPreviewLayerGroup = null;
  let routeDragLayerGroup = null;
  let suaLayerGroup = null;
  let corridorLayerGroup = null;
  let _preserveMapViewOnNextRouteRender = false;
  const MAX_ROUTE_VIA_WAYPOINTS = 8;
  const ROUTE_SNAP_AIRPORT_NM = 5.0;
  let airportCanvasEl = null;
  let airportCanvasCtx = null;
  let canvasOriginLatLng = null;
  let canvasZoom = null;
  let aeroScaleControl = null;
  let scaleToggleBtn = null;
  let nexradLayer = null;
  let nexradToggleBtn = null;
  let nexradRefreshTimer = null;
  let locateMeBtn = null;
  let gpsLocationMarker = null;
  let isNexradEnabled = false;
  let isHandleDragging = false;
  let isResizeDragging = false;
  let lastHandleDragEndAt = 0;
  let handleDragRaf = null;
  let isMapDragging = false;
  let hoverRafId = null;
  let hoverPendingEvt = null;
  const inFlightFetches = new Map();
  const PRICE_HISTORY_CACHE_TTL_MS = 5 * 60 * 1000;
  const PRICE_HISTORY_CACHE_MAX = 128;
  const priceHistoryInFlight = new Map();
  const priceHistoryCache = new Map();
  let inspectorRenderSeq = 0;

  // --- Spatial Math & Formatters ---
  function haversineMiles(lat1, lon1, lat2, lon2) {
    const R = 3958.8;
    const dLat = (lat2 - lat1) * Math.PI / 180;
    const dLon = (lon2 - lon1) * Math.PI / 180;
    const a =
      Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) *
      Math.sin(dLon / 2) * Math.sin(dLon / 2);
    return R * (2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a)));
  }

  function calculateBearing(lat1, lon1, lat2, lon2) {
    const y = Math.sin((lon2 - lon1) * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180);
    const x = Math.cos(lat1 * Math.PI / 180) * Math.sin(lat2 * Math.PI / 180) -
              Math.sin(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) * Math.cos((lon2 - lon1) * Math.PI / 180);
    return Math.round((Math.atan2(y, x) * 180 / Math.PI + 360) % 360);
  }

  function getCompassDirection(bearing) {
    const dirs = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
    return dirs[Math.round(bearing / 22.5) % 16];
  }

  function formatDistance(distMiles) {
    if (STATE.radiusUnit === 'mi') {
      return `${distMiles.toFixed(1)} mi`;
    }
    return `${(distMiles / 1.15078).toFixed(1)} NM`;
  }

  function formatRelativeTime(isoString) {
    if (!isoString) return '';
    const date = new Date(isoString);
    if (isNaN(date.getTime())) return '';
    const ageMs = Date.now() - date.getTime();
    if (ageMs < 0) return 'Just now';
    const ageSec = Math.floor(ageMs / 1000);
    if (ageSec < 60) return 'Just now';
    const ageMin = Math.floor(ageSec / 60);
    if (ageMin < 60) return `${ageMin}m ago`;
    const ageHrs = Math.floor(ageMin / 60);
    if (ageHrs < 24) return `${ageHrs}h ago`;
    return `${Math.floor(ageHrs / 24)}d ago`;
  }

  function formatDurationHuman(totalSeconds) {
    const secs = Math.max(1, Math.round(Number(totalSeconds) || 0));
    if (secs < 60) return `${secs}s`;
    const mins = Math.ceil(secs / 60);
    if (mins <= 60) return `${mins}m`;
    const hrs = Math.floor(mins / 60);
    const remMins = mins % 60;
    if (hrs < 24) return remMins > 0 ? `${hrs}h ${remMins}m` : `${hrs}h`;
    const days = Math.floor(hrs / 24);
    const remHrs = hrs % 24;
    return remHrs > 0 ? `${days}d ${remHrs}h` : `${days}d`;
  }

  function formatMinutesShort(totalMin) {
    const mins = Math.max(0, Math.round(Number(totalMin) || 0));
    if (mins < 60) return `${mins}m`;
    const hrs = Math.floor(mins / 60);
    const rem = mins % 60;
    return rem > 0 ? `${hrs}h ${rem}m` : `${hrs}h`;
  }

  function isValidQuoteDate(str) {
    if (!str || typeof str !== 'string') return false;
    str = str.trim();
    if (!str) return false;
    const lower = str.toLowerCase();
    if (['jet-a', '100-ll', 'saf', 'avgas', '24/7', '24/7/365'].includes(lower)) return false;

    const mDash = str.match(/^(\d{1,2})-([A-Za-z]{3})(?:-(\d{2,4}))?$/);
    if (mDash) {
      const day = parseInt(mDash[1], 10);
      const months = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
      return day >= 1 && day <= 31 && months.includes(mDash[2].toLowerCase());
    }
    const mSlash = str.match(/^(\d{1,2})\/(\d{1,2})\/(\d{2,4})$/);
    if (mSlash) {
      const month = parseInt(mSlash[1], 10);
      const day = parseInt(mSlash[2], 10);
      const year = parseInt(mSlash[3], 10);
      if (mSlash[3].length === 4 && (year < 1990 || year > 2100)) return false;
      return month >= 1 && month <= 12 && day >= 1 && day <= 31;
    }
    const mIso = str.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (mIso) {
      const year = parseInt(mIso[1], 10);
      const month = parseInt(mIso[2], 10);
      const day = parseInt(mIso[3], 10);
      return year >= 1990 && year <= 2100 && month >= 1 && month <= 12 && day >= 1 && day <= 31;
    }
    return false;
  }

  function cleanFboNotes(notes) {
    if (!notes || typeof notes !== 'string') return '';
    return notes
      .replace(/(?:^|\s*•\s*)Quote:\s*([^\s•]+)/gi, (match, q) => isValidQuoteDate(q) ? match : '')
      .replace(/^\s*•\s*/, '')
      .replace(/\s*•\s*$/, '')
      .replace(/\s*•\s*•\s*/g, ' • ')
      .trim();
  }

  function cleanFboDisplayName(name) {
    if (!name || typeof name !== 'string') return 'Airport Fuel Island';
    return name.trim() || 'Airport Fuel Island';
  }

  function formatShortDate(dateOrIso) {
    if (!dateOrIso || typeof dateOrIso !== 'string') return '';
    const trimmed = dateOrIso.trim();
    if (!trimmed) return '';
    if (/^\d{1,2}-[A-Za-z]{3}(?:-\d{2,4})?$/i.test(trimmed)) return trimmed;
    const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    const nowYear = new Date().getFullYear();
    const mIso = trimmed.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (mIso) {
      const y = parseInt(mIso[1], 10);
      const m = parseInt(mIso[2], 10);
      const d = parseInt(mIso[3], 10);
      if (m >= 1 && m <= 12 && d >= 1 && d <= 31) {
        const dd = String(d).padStart(2, '0');
        return y === nowYear ? `${dd}-${months[m - 1]}` : `${dd}-${months[m - 1]}-${y}`;
      }
    }
    const parsedMs = Date.parse(trimmed);
    if (!isNaN(parsedMs)) {
      const dt = new Date(parsedMs);
      const dd = String(dt.getDate()).padStart(2, '0');
      const mon = months[dt.getMonth()];
      const yr = dt.getFullYear();
      return yr === nowYear ? `${dd}-${mon}` : `${dd}-${mon}-${yr}`;
    }
    return trimmed;
  }

  function _parseQuoteDateAgeDays(quoteDate) {
    if (!quoteDate || typeof quoteDate !== 'string') return null;
    const nowMs = Date.now();
    const mMatch = quoteDate.trim().match(/^(\d{1,2})-([A-Za-z]{3})(?:-(\d{4}))?$/i);
    if (mMatch) {
      const day = parseInt(mMatch[1], 10);
      const months = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
      const monthIdx = months.indexOf(mMatch[2].toLowerCase());
      if (monthIdx !== -1) {
        let year = mMatch[3] ? parseInt(mMatch[3], 10) : new Date().getFullYear();
        let quoteTime = new Date(year, monthIdx, day).getTime();
        if (!mMatch[3] && quoteTime - nowMs > 5 * 86400000) {
          year -= 1;
          quoteTime = new Date(year, monthIdx, day).getTime();
        }
        return Math.max(0, (nowMs - quoteTime) / 86400000);
      }
    }
    const parsed = Date.parse(quoteDate);
    if (!isNaN(parsed)) return Math.max(0, (nowMs - parsed) / 86400000);
    return null;
  }

  function _getFreshestFboQuoteInfo(canonical, fuelInfo = null) {
    if (!canonical) return { quoteDate: null, ageDays: null, isPilotReported: false, reportedAt: null };
    const nowMs = Date.now();
    const quoteDate = (fuelInfo && fuelInfo.quote_date) || null;
    if (quoteDate && isValidQuoteDate(quoteDate)) {
      let fAge = _parseQuoteDateAgeDays(quoteDate);
      if (fuelInfo.reported_at && !isNaN(Date.parse(fuelInfo.reported_at))) {
        fAge = Math.max(0, (nowMs - Date.parse(fuelInfo.reported_at)) / 86400000);
      }
      return {
        quoteDate,
        ageDays: fAge,
        isPilotReported: Boolean(fuelInfo.pilot_reported),
        reportedAt: fuelInfo.reported_at || null
      };
    }

    let best = null;
    const fbos = canonical.fbos || [];
    for (let i = 0; i < fbos.length; i++) {
      const fbo = fbos[i];
      if (!fbo) continue;
      let cand = null;
      if (fbo.quote_date && isValidQuoteDate(fbo.quote_date)) {
        cand = fbo.quote_date;
      } else if (fbo.notes) {
        const m = fbo.notes.match(/Quote:\s*([^\s•]+)/i);
        if (m && isValidQuoteDate(m[1])) cand = m[1];
      }
      let fboReportedAt = null;
      if (fbo.pilot_reported && fbo.fuels) {
        for (const fval of Object.values(fbo.fuels)) {
          if (fval && fval.reported_at && (!fboReportedAt || fval.reported_at > fboReportedAt)) {
            fboReportedAt = fval.reported_at;
          }
        }
      }
      if (!cand && fboReportedAt) cand = fboReportedAt.slice(0, 10);
      if (cand) {
        let qAge = _parseQuoteDateAgeDays(cand);
        if (fboReportedAt && !isNaN(Date.parse(fboReportedAt))) {
          qAge = Math.max(0, (nowMs - Date.parse(fboReportedAt)) / 86400000);
        }
        if (!best || (qAge !== null && (best.ageDays === null || qAge < best.ageDays))) {
          best = { quoteDate: cand, ageDays: qAge, isPilotReported: Boolean(fbo.pilot_reported), reportedAt: fboReportedAt };
        }
      }
    }
    return best || { quoteDate: null, ageDays: null, isPilotReported: false, reportedAt: null };
  }

  function getAirportQuoteAgeDays(apt, fuelInfo = null) {
    if (!apt) return null;
    if (fuelInfo && fuelInfo.isSimulated) return 0;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    const canonical = lookupAirportByCode(cleanIcao) || (cleanFaa ? lookupAirportByCode(cleanFaa) : null) || apt;
    const nowMs = Date.now();

    let confirmAge = null;
    if (canonical.last_confirmed_at) {
      const confMs = Date.parse(canonical.last_confirmed_at);
      if (!isNaN(confMs)) confirmAge = Math.max(0, (nowMs - confMs) / 86400000);
    }

    const fboInfo = _getFreshestFboQuoteInfo(canonical, fuelInfo);
    if (fboInfo.ageDays !== null) {
      return confirmAge !== null ? Math.min(fboInfo.ageDays, confirmAge) : fboInfo.ageDays;
    }

    const fallback = [];
    if (confirmAge !== null) fallback.push(confirmAge);
    const fetchedAt = canonical.fetched_at
      || (STATE.customPrices[cleanIcao] && STATE.customPrices[cleanIcao].fetched_at)
      || (cleanFaa && STATE.customPrices[cleanFaa] && STATE.customPrices[cleanFaa].fetched_at)
      || null;
    if (fetchedAt && !isNaN(Date.parse(fetchedAt))) {
      fallback.push(Math.max(0, (nowMs - Date.parse(fetchedAt)) / 86400000));
    }
    if (canonical.last_updated && !isNaN(Date.parse(canonical.last_updated))) {
      fallback.push(Math.max(0, (nowMs - Date.parse(canonical.last_updated)) / 86400000));
    }
    return fallback.length > 0 ? Math.min(...fallback) : null;
  }

  function isAirportQuoteStale(apt, fuelInfo = null) {
    const ageDays = getAirportQuoteAgeDays(apt, fuelInfo);
    return ageDays !== null && ageDays > STALE_QUOTE_DAYS;
  }

  // Pure read-only helper (ZERO DOM side effects!)
  function getAirportDateInfo(apt, fuelInfo = null) {
    if (!apt) return null;
    if (fuelInfo && fuelInfo.isSimulated) {
      return {
        dateStr: 'Simulated',
        shortAge: 'sim',
        usedConfirmation: false,
        prefix: '🧪 ',
        relStr: 'What-If Sandbox',
        label: 'Simulated',
        isStale: false,
        ageDays: 0,
        isConfirmed: false,
        confirmCount: 0,
        title: 'Simulated What-If Price (local only — never saved to server)'
      };
    }
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    const canonical = lookupAirportByCode(cleanIcao) || (cleanFaa ? lookupAirportByCode(cleanFaa) : null) || apt;

    const fboInfo = _getFreshestFboQuoteInfo(canonical, fuelInfo);
    const fboQuoteDate = fboInfo.quoteDate;
    const fboAgeDays = fboInfo.ageDays;
    const fetchedAt = canonical.fetched_at
      || (STATE.customPrices[cleanIcao] && STATE.customPrices[cleanIcao].fetched_at)
      || (cleanFaa && STATE.customPrices[cleanFaa] && STATE.customPrices[cleanFaa].fetched_at)
      || null;
    const lastUpdated = canonical.last_updated || null;
    const confirmCount = Number(canonical.confirm_count || 0);
    const lastConfirmedAt = canonical.last_confirmed_at || null;
    const confirmAgeDays = lastConfirmedAt && !isNaN(Date.parse(lastConfirmedAt))
      ? Math.max(0, (Date.now() - Date.parse(lastConfirmedAt)) / 86400000)
      : null;
    const isConfirmed = Boolean(confirmCount > 0 && confirmAgeDays !== null && confirmAgeDays <= 14);
    const usedConfirmation = Boolean(
      lastConfirmedAt && confirmAgeDays !== null && (fboAgeDays === null || confirmAgeDays <= fboAgeDays)
    );
    const ageDays = getAirportQuoteAgeDays(canonical, fuelInfo);
    const isStale = ageDays !== null ? ageDays > STALE_QUOTE_DAYS : false;

    let dateStr = '';
    let relStr = '';
    let prefix = 'Updated: ';
    let title = '';

    if (usedConfirmation) {
      dateStr = formatShortDate(lastConfirmedAt) || formatRelativeTime(lastConfirmedAt) || 'Today';
      relStr = formatRelativeTime(lastConfirmedAt);
      prefix = 'Confirmed: ';
      title = `Pilot Confirmed: ${dateStr}${relStr ? ` (${relStr})` : ''}`;
    } else if (fboQuoteDate) {
      dateStr = formatShortDate(fboQuoteDate);
      if (fboInfo.isPilotReported && fboInfo.reportedAt) relStr = formatRelativeTime(fboInfo.reportedAt);
      else if (fetchedAt) relStr = formatRelativeTime(fetchedAt);
      prefix = fboInfo.isPilotReported ? 'Reported: ' : 'Quote: ';
      title = fboInfo.isPilotReported
        ? `Pilot Price Report: ${dateStr}`
        : `FBO Fuel Quote: ${dateStr}`;
    } else if (lastUpdated) {
      dateStr = formatShortDate(lastUpdated) || lastUpdated;
      relStr = fetchedAt ? formatRelativeTime(fetchedAt) : '';
      title = `Last Updated: ${dateStr}`;
    } else if (fetchedAt) {
      relStr = formatRelativeTime(fetchedAt);
      dateStr = relStr || 'Recently';
      title = `Fetched: ${fetchedAt}`;
    }

    if (!dateStr) return null;

    const shortAge = ageDays !== null
      ? (ageDays < 1 ? 'today' : `${Math.floor(ageDays)}d`)
      : dateStr;

    return {
      dateStr,
      shortAge,
      usedConfirmation,
      prefix,
      relStr,
      label: dateStr,
      isStale,
      ageDays,
      isConfirmed,
      confirmCount,
      lastConfirmedAt,
      title
    };
  }

  function formatFboNotesForDisplay(fbo, dateInfo) {
    if (!fbo || !fbo.notes) return '';
    let cleaned = cleanFboNotes(fbo.notes);
    if (!cleaned) return '';
    if (dateInfo && dateInfo.usedConfirmation && !fbo.pilot_reported) {
      cleaned = cleaned.replace(/Quote:\s*([^\s•]+)/gi, (match, oldDate) => {
        const oldAge = _parseQuoteDateAgeDays(oldDate);
        if (oldAge === null || (typeof dateInfo.ageDays === 'number' && oldAge > dateInfo.ageDays)) {
          return `Confirmed: ${dateInfo.dateStr}`;
        }
        return match;
      });
    }
    return cleaned;
  }

  // --- Runway & Operational Metadata Extraction (from /api/airports) ---
  const PAVED_SURFACE_RE = /ASPH|CONC|BIT|PEM|PAVED|TARMAC/i;

  function extractOperationalMeta(apt) {
    const runways = Array.isArray(apt.runways) ? apt.runways : [];
    let maxAnyFt = 0;
    let maxPavedFt = 0;
    let primarySurface = '';
    let isLighted = false;

    for (let i = 0; i < runways.length; i++) {
      const r = runways[i];
      if (!r) continue;
      const len = Number(r.length || 0);
      const surf = String(r.surface || '');
      const paved = PAVED_SURFACE_RE.test(surf);
      if (len > maxAnyFt) {
        maxAnyFt = len;
        primarySurface = surf || (paved ? 'Paved' : '');
      }
      if (paved && len > maxPavedFt) {
        maxPavedFt = len;
      }
      if (r.lighted) isLighted = true;
    }

    if (runways.length === 0) {
      const fallbackLen = Number(apt.longest_runway_ft || 0);
      const fallbackPaved = Boolean(apt.paved);
      if (fallbackLen > 0) {
        maxAnyFt = fallbackLen;
        if (fallbackPaved) {
          maxPavedFt = fallbackLen;
          primarySurface = 'Paved';
        }
      } else if (fallbackPaved) {
        primarySurface = 'Paved';
      }
    }

    const isPaved = maxPavedFt > 0 || (maxAnyFt > 0 && PAVED_SURFACE_RE.test(primarySurface)) || (runways.length === 0 && Boolean(apt.paved));
    const displayLenFt = maxPavedFt > 0 ? maxPavedFt : maxAnyFt;
    const fbos = Array.isArray(apt.fbos) ? apt.fbos : [];
    const fbosWithFuel = fbos.filter(f => f && f.fuels && Object.keys(f.fuels).length > 0);
    let hasSelfServe = false;
    let hasFullServe = false;
    for (let i = 0; i < fbosWithFuel.length; i++) {
      const fuels = fbosWithFuel[i].fuels || {};
      for (const fobj of Object.values(fuels)) {
        if (!fobj || !fobj.price) continue;
        if (fobj.service === 'Self-Serve') hasSelfServe = true;
        if (fobj.service === 'Full-Serve') hasFullServe = true;
      }
    }

    return {
      maxAnyFt,
      maxPavedFt,
      displayLenFt,
      isPaved,
      isLighted,
      surfaceLabel: isPaved ? 'Paved' : (primarySurface ? primarySurface.split('-')[0].slice(0, 6) : 'Unpaved'),
      isTowered: Boolean(apt.tower),
      fboCount: fbosWithFuel.length,
      hasSelfServe,
      hasFullServe
    };
  }

  // --- Priority Fuel Helpers ---
  const VALID_PRIORITY_FUELS = ['100LL', '94UL', '100UL', '100R', 'Mogas', 'Jet-A', 'SAF', 'none'];

  function normalizePriorityFuel(raw) {
    if (!raw || typeof raw !== 'string') return '100LL';
    const trimmed = raw.trim();
    const hit = VALID_PRIORITY_FUELS.find(v => v.toLowerCase() === trimmed.toLowerCase());
    if (hit) return hit;
    const lower = trimmed.toLowerCase();
    if (lower === 'ul94') return '94UL';
    if (lower === 'g100ul') return '100UL';
    if (lower === 'jeta' || lower === 'jet a') return 'Jet-A';
    if (lower === 'any' || lower === 'lowest') return 'none';
    return '100LL';
  }

  function getActivePriorityFuel() {
    const raw = (STATE.authUser && STATE.authUser.priority_fuel) || STATE.priorityFuel || '100LL';
    return normalizePriorityFuel(raw);
  }

  function updateFuelFilterAllOptionLabel() {
    const select = document.getElementById('fuel-type-select');
    if (!select) return;
    const opt = select.querySelector('option[value="all"]');
    if (!opt) return;
    const pf = getActivePriorityFuel();
    if (pf === 'none') opt.textContent = '⛽ All Avgas (Lowest Price)';
    else if (pf === 'Jet-A' || pf === 'SAF') opt.textContent = `⛽ All Fuels (${pf} Priority)`;
    else opt.textContent = `⛽ All Avgas (${pf} Priority)`;
  }

  function applyPriorityFuelSetting(rawFuel, { refreshUI = true } = {}) {
    const nextPf = normalizePriorityFuel(rawFuel);
    const changed = STATE.priorityFuel !== nextPf;
    STATE.priorityFuel = nextPf;
    updateFuelFilterAllOptionLabel();
    if (refreshUI && changed && STATE.airports.length > 0) {
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    }
    return nextPf;
  }

  function applyUserPreferences(prefs, { refreshUI = true, fromExplicitSave = false } = {}) {
    if (!prefs || typeof prefs !== 'object') return;
    let needsRefresh = false;

    // 1. Priority fuel grade
    if (prefs.priority_fuel) {
      const nextPf = normalizePriorityFuel(prefs.priority_fuel);
      if (STATE.priorityFuel !== nextPf) {
        STATE.priorityFuel = nextPf;
        needsRefresh = true;
      }
      updateFuelFilterAllOptionLabel();
    }

    // 2. Default service mode ('any' | 'self' | 'full')
    if (prefs.service_type && ['any', 'self', 'full'].includes(prefs.service_type)) {
      if (STATE.selectedService !== prefs.service_type) {
        STATE.selectedService = prefs.service_type;
        needsRefresh = true;
      }
      const svcSel = document.getElementById('service-type-select');
      if (svcSel) svcSel.value = prefs.service_type;
    }

    // 3. Minimum runway filter
    if (prefs.min_runway !== undefined && ['0', 'paved', '2500', '3000', '4000', '5000'].includes(String(prefs.min_runway))) {
      const rwyVal = String(prefs.min_runway);
      if (STATE.minRunwayFilter !== rwyVal) {
        STATE.minRunwayFilter = rwyVal;
        needsRefresh = true;
      }
      const rwySel = document.getElementById('min-runway-select');
      if (rwySel) rwySel.value = rwyVal;
    }

    // 4. Distance & speed unit ('NM' | 'mi')
    if (prefs.distance_unit && ['NM', 'mi'].includes(prefs.distance_unit)) {
      if (STATE.radiusUnit !== prefs.distance_unit) {
        setUnitSystem(prefs.distance_unit, { persistRemote: false, skipRefresh: true });
        needsRefresh = true;
      } else {
        syncUnitSystemDOM();
      }
    }

    // 4b. Fuel price display currency/unit ('usd_gal' | 'cad_l')
    if (prefs.price_display && ['usd_gal', 'cad_l'].includes(prefs.price_display)) {
      if (STATE.priceDisplay !== prefs.price_display) {
        setPriceDisplay(prefs.price_display, { persistRemote: false, skipRefresh: true });
        needsRefresh = true;
      }
    }

    // 5. Default scan radius (respect per-browser saved map view on boot; always apply on explicit save)
    if (Number.isFinite(Number(prefs.default_radius))) {
      const rVal = Math.max(10, Math.min(500, Math.round(Number(prefs.default_radius))));
      if (fromExplicitSave || !_initialSavedMapView) {
        if (STATE.radiusValue !== rVal) {
          STATE.radiusValue = rVal;
          needsRefresh = true;
        }
        const slider = document.getElementById('radius-slider');
        if (slider) slider.value = String(rVal);
      }
    }

    // 6. Nearby sort order
    if (prefs.nearby_sort && ['eff_price', 'net_savings', 'pump_price', 'distance'].includes(prefs.nearby_sort)) {
      if (STATE.nearbySort !== prefs.nearby_sort) {
        STATE.nearbySort = prefs.nearby_sort;
        needsRefresh = true;
      }
      const sortSel = document.getElementById('nearby-sort-select');
      if (sortSel) sortSel.value = prefs.nearby_sort;
    }

    // 7. Fresh quotes <=30d toggle
    if (typeof prefs.fresh_only === 'boolean') {
      if (STATE.freshOnly !== prefs.fresh_only) {
        STATE.freshOnly = prefs.fresh_only;
        needsRefresh = true;
      }
      const freshBtn = document.getElementById('btn-fresh-toggle');
      if (freshBtn) {
        freshBtn.classList.toggle('active', STATE.freshOnly);
        freshBtn.setAttribute('aria-pressed', String(STATE.freshOnly));
      }
    }

    // 8. Multi-airplane profiles & legacy aircraft performance defaults
    if (Array.isArray(prefs.airplanes) && prefs.airplanes.length > 0) {
      const normalizedList = normalizeAirplanesList(prefs.airplanes);
      if (normalizedList.length > 0) {
        STATE.airplanes = normalizedList;
        const defId = prefs.default_airplane_id || prefs.defaultAirplaneId || '';
        STATE.defaultAirplaneId = STATE.airplanes.some(p => p.id === defId) ? defId : STATE.airplanes[0].id;
        const actId = prefs.active_airplane_id || prefs.activeAirplaneId || STATE.defaultAirplaneId;
        STATE.activeAirplaneId = STATE.airplanes.some(p => p.id === actId) ? actId : STATE.defaultAirplaneId;
        STATE.aircraft = getActiveAirplane();
        STATE.routeStartGalCustom = false;
        STATE.routeMaxLegHrsCustom = false;
        STATE.routeCruiseAltCustom = false;
        STATE.routeMaxCeilingCustom = false;
        if (VALID_AIRPLANE_FUEL_TYPES.has(STATE.aircraft.fuelType)) {
          if (STATE.aircraft.fuelType !== 'all' || fromExplicitSave) {
            if (STATE.selectedFuelType !== STATE.aircraft.fuelType) {
              STATE.selectedFuelType = STATE.aircraft.fuelType;
            }
            const fuelSel = document.getElementById('fuel-type-select');
            if (fuelSel) fuelSel.value = STATE.selectedFuelType;
          }
        }
        saveAirplanesLocal();
        syncAircraftUI();
        needsRefresh = true;
      }
    } else if (prefs.aircraft && typeof prefs.aircraft === 'object') {
      const ac = prefs.aircraft;
      const target = getActiveAirplane();
      let acChanged = false;
      const numericKeys = ['tas', 'gph', 'usableGal', 'reserveMin', 'buyGal', 'opCostPerHr'];
      numericKeys.forEach((k) => {
        if (Number.isFinite(Number(ac[k])) && target[k] !== Number(ac[k])) {
          target[k] = Number(ac[k]);
          acChanged = true;
        }
      });
      if (ac.maxLegHrs !== undefined) {
        const normMax = normalizeMaxLegHrs(ac.maxLegHrs);
        if (target.maxLegHrs !== normMax) {
          target.maxLegHrs = normMax;
          acChanged = true;
        }
      }
      if (ac.cruiseAltFt !== undefined || ac.cruise_alt_ft !== undefined) {
        const normAlt = normalizeCruiseAltFt(ac.cruiseAltFt ?? ac.cruise_alt_ft);
        if (target.cruiseAltFt !== normAlt) {
          target.cruiseAltFt = normAlt;
          acChanged = true;
        }
      }
      if (ac.maxCeilingFt !== undefined || ac.max_ceiling_ft !== undefined) {
        const normCeil = normalizeMaxCeilingFt(ac.maxCeilingFt ?? ac.max_ceiling_ft);
        if (target.maxCeilingFt !== normCeil) {
          target.maxCeilingFt = normCeil;
          acChanged = true;
        }
      }
      if (typeof ac.pavedOnly === 'boolean' && target.pavedOnly !== ac.pavedOnly) {
        target.pavedOnly = ac.pavedOnly;
        acChanged = true;
      }
      if (ac.fuelType) {
        const normFt = normalizeAirplaneFuelType(ac.fuelType);
        if (target.fuelType !== normFt) {
          target.fuelType = normFt;
          acChanged = true;
        }
      }
      if (acChanged) {
        STATE.aircraft = target;
        saveAirplanesLocal();
        syncAircraftUI();
        needsRefresh = true;
      }
    }

    // 9. Home airport (wait until catalog loaded to resolve; hydrate private airparks async)
    if (typeof prefs.home_airport === 'string' && STATE.airports.length > 0) {
      const cleanHome = prefs.home_airport.trim().toUpperCase();
      if (cleanHome) {
        const curHome = (STATE.originAirport?.icao || '').toUpperCase();
        const curHomeFaa = (STATE.originAirport?.faa || '').toUpperCase();
        if (curHome !== cleanHome && curHomeFaa !== cleanHome) {
          const homeApt = resolveAirport(cleanHome);
          if (homeApt) {
            setOriginAirport(homeApt, {
              silent: true,
              recenterRing: fromExplicitSave || !_initialSavedMapView,
              panMap: fromExplicitSave
            });
            needsRefresh = false; // setOriginAirport already refreshed
          } else {
            hydratePrivateHomeBase(cleanHome, {
              recenterRing: fromExplicitSave || !_initialSavedMapView,
              panMap: fromExplicitSave,
              fromExplicitSave
            });
          }
        }
      } else if (fromExplicitSave && STATE.originAirport) {
        clearOriginAirport({ silent: true });
        needsRefresh = false;
      }
    }

    // 10. Show effective $/gal on map pills (requires Home Base)
    if (typeof prefs.show_eff_price_on_map === 'boolean') {
      const wantEff = Boolean(prefs.show_eff_price_on_map && STATE.originAirport);
      if (STATE.showEffPriceOnMap !== wantEff) {
        STATE.showEffPriceOnMap = wantEff;
        needsRefresh = true;
      }
      const effBtn = document.getElementById('btn-map-eff-toggle');
      if (effBtn) {
        effBtn.classList.toggle('active', STATE.showEffPriceOnMap);
        effBtn.setAttribute('aria-pressed', String(STATE.showEffPriceOnMap));
      }
    }

    // 11. Personal Fuel Discounts (Global Program + Per-Airport)
    const rawFuelDiscs = prefs.fuel_discounts !== undefined ? prefs.fuel_discounts : prefs.fuelDiscounts;
    const rawAptDiscs = prefs.airport_discounts !== undefined ? prefs.airport_discounts : prefs.airportDiscounts;
    let discountsChanged = false;
    if (rawFuelDiscs !== undefined) {
      const normProg = normalizeFuelDiscounts(rawFuelDiscs);
      if (JSON.stringify(normProg) !== JSON.stringify(STATE.fuelDiscounts)) {
        STATE.fuelDiscounts = normProg;
        discountsChanged = true;
        needsRefresh = true;
      }
    }
    if (rawAptDiscs !== undefined) {
      const normApt = normalizeAirportDiscounts(rawAptDiscs);
      if (JSON.stringify(normApt) !== JSON.stringify(STATE.airportDiscounts)) {
        STATE.airportDiscounts = normApt;
        discountsChanged = true;
        needsRefresh = true;
      }
    }
    if (discountsChanged) {
      saveFuelDiscountsLocal();
    }

    updateMobileFilterBadge();

    if (refreshUI && needsRefresh && STATE.airports.length > 0) {
      updateRingVisuals();
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    }
  }

  function syncPriorityFuelFromAuthUser(refreshUI = true) {
    if (STATE.authUser && STATE.authUser.preferences) {
      applyUserPreferences(STATE.authUser.preferences, { refreshUI, fromExplicitSave: false });
      return STATE.priorityFuel;
    }
    const targetPf = (STATE.authUser && STATE.authUser.priority_fuel) ? STATE.authUser.priority_fuel : '100LL';
    return applyPriorityFuelSetting(targetPf, { refreshUI });
  }

  // --- What-If Pricing Sandbox Helpers (Phase E v4.8.0 — Registered Accounts Only, Zero DB / Server Mutation) ---
  function isAuthenticatedPilot() {
    return Boolean(STATE.authUser && STATE.authUser.email);
  }

  function getActiveWhatIfFuelLabel() {
    if (STATE.selectedFuelType && STATE.selectedFuelType !== 'all') {
      return STATE.selectedFuelType;
    }
    const pf = getActivePriorityFuel();
    return (pf && pf !== 'none') ? pf : '100LL';
  }

  function saveWhatIfSessionState() {
    try {
      if (!isAuthenticatedPilot() || (!STATE.whatIfMode && Object.keys(STATE.whatIfPrices).length === 0)) {
        sessionStorage.removeItem(WHATIF_STORAGE_KEY);
      } else {
        sessionStorage.setItem(WHATIF_STORAGE_KEY, JSON.stringify({
          enabled: Boolean(STATE.whatIfMode),
          prices: STATE.whatIfPrices
        }));
      }
    } catch (_e) {}
  }

  function getWhatIfPriceEntry(apt) {
    if (!isAuthenticatedPilot() || !STATE.whatIfMode || !apt) return null;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    if (cleanIcao && STATE.whatIfPrices[cleanIcao]) return STATE.whatIfPrices[cleanIcao];
    if (cleanFaa && STATE.whatIfPrices[cleanFaa]) return STATE.whatIfPrices[cleanFaa];
    return null;
  }

  function syncWhatIfBannerUI() {
    const authed = isAuthenticatedPilot();
    const active = authed && STATE.whatIfMode;
    const banner = document.getElementById('whatif-banner');
    if (banner) {
      banner.style.display = active ? 'flex' : 'none';
    }
    const count = active ? Object.keys(STATE.whatIfPrices).length : 0;
    const summaryEl = document.getElementById('whatif-banner-summary');
    if (summaryEl) {
      summaryEl.textContent = count === 1 ? '1 simulated price' : `${count} simulated prices`;
    }
    const buyEl = document.getElementById('whatif-buy-gal');
    if (buyEl && document.activeElement !== buyEl) {
      buyEl.value = String(Math.round(Number(STATE.aircraft?.buyGal) || 30));
    }
    const opEl = document.getElementById('whatif-op-cost');
    if (opEl && document.activeElement !== opEl) {
      opEl.value = String(Math.round(Number(STATE.aircraft?.opCostPerHr) || 0));
    }
    const resetBtn = document.getElementById('btn-whatif-reset');
    if (resetBtn) {
      resetBtn.disabled = count === 0;
    }
    const dsToggleBtn = document.getElementById('btn-ds-whatif-toggle');
    if (dsToggleBtn) {
      if (!authed) {
        dsToggleBtn.textContent = '🔒 Sign In to Use';
        dsToggleBtn.classList.add('btn-hud-primary');
        dsToggleBtn.classList.remove('btn-hud-danger');
      } else {
        dsToggleBtn.textContent = active ? 'Exit What-If Mode' : 'Enable What-If Mode';
        dsToggleBtn.classList.toggle('btn-hud-primary', !active);
        dsToggleBtn.classList.toggle('btn-hud-danger', active);
      }
    }
  }

  function setWhatIfAirportPrice(apt, price, opts = {}) {
    if (!apt) return false;
    if (!isAuthenticatedPilot()) {
      if (!opts.silent) {
        openAuthModal({
          reason: 'Sign in or create a free verified pilot account to use the What-If Pricing Sandbox.'
        });
      }
      return false;
    }
    const icao = (apt.icao || apt.faa || '').toUpperCase().trim();
    if (!icao) return false;
    const num = Number(price);
    if (!Number.isFinite(num) || num < 0.50 || num > 30.00) {
      if (!opts.silent) showToast('⚠️ Simulated price must be between $0.50 and $30.00/gal.');
      return false;
    }
    const rounded = Math.round(num * 100) / 100;
    const exists = Object.prototype.hasOwnProperty.call(STATE.whatIfPrices, icao);
    if (!exists && Object.keys(STATE.whatIfPrices).length >= MAX_WHATIF_AIRPORTS) {
      showToast(`⚠️ What-If limit reached (${MAX_WHATIF_AIRPORTS} airports max). Reset or restore one first.`);
      return false;
    }
    if (!STATE.whatIfMode) {
      STATE.whatIfMode = true;
    }
    STATE.whatIfPrices[icao] = {
      price: rounded,
      fuelType: getActiveWhatIfFuelLabel()
    };
    saveWhatIfSessionState();
    syncWhatIfBannerUI();
    updateMobileMenuUI();
    refreshAllViews();
    if (STATE.selectedAirport) {
      if (opts.skipInspectorRerender) {
        updateInspectorWhatIfLiveUI(STATE.selectedAirport);
      } else {
        renderInspector(STATE.selectedAirport, false);
      }
    }
    return true;
  }

  function clearWhatIfAirportPrice(icao) {
    const code = String(icao || '').toUpperCase().trim();
    if (!code) return;
    if (Object.prototype.hasOwnProperty.call(STATE.whatIfPrices, code)) {
      delete STATE.whatIfPrices[code];
    }
    saveWhatIfSessionState();
    syncWhatIfBannerUI();
    updateMobileMenuUI();
    refreshAllViews();
    if (STATE.selectedAirport) {
      renderInspector(STATE.selectedAirport, false);
    }
  }

  function resetAllWhatIfPrices() {
    const hadOverrides = Object.keys(STATE.whatIfPrices).length > 0;
    STATE.whatIfPrices = {};
    saveWhatIfSessionState();
    syncWhatIfBannerUI();
    updateMobileMenuUI();
    refreshAllViews();
    if (STATE.selectedAirport) {
      renderInspector(STATE.selectedAirport, false);
    }
    if (hadOverrides && STATE.activeRoute && STATE.originAirport && STATE.destinationAirport) {
      planFuelRoute(STATE.routeSelectedIdx || 0);
    }
    if (hadOverrides) {
      showToast('↺ Cleared all What-If simulated prices');
    }
  }

  function setWhatIfMode(enabled, { announce = true } = {}) {
    const next = Boolean(enabled);
    if (next && !isAuthenticatedPilot()) {
      openAuthModal({
        reason: 'Sign in or create a free verified pilot account to use the What-If Pricing Sandbox.',
        onSuccess: () => {
          setWhatIfMode(true, { announce: true });
        }
      });
      return false;
    }
    const hadOverrides = Object.keys(STATE.whatIfPrices).length > 0;
    const hadRouteWithWhatIf = Boolean(STATE.activeRoute && (STATE.activeRoute.what_if_active || hadOverrides));
    STATE.whatIfMode = next;
    if (!next) {
      STATE.whatIfPrices = {};
      try { sessionStorage.removeItem(WHATIF_STORAGE_KEY); } catch (_e) {}
    } else {
      saveWhatIfSessionState();
    }
    syncWhatIfBannerUI();
    updateMobileMenuUI();
    refreshAllViews();
    if (STATE.selectedAirport) {
      renderInspector(STATE.selectedAirport, false);
    }
    if (!next && hadRouteWithWhatIf && STATE.originAirport && STATE.destinationAirport) {
      planFuelRoute(STATE.routeSelectedIdx || 0);
    }
    if (announce) {
      showToast(next
        ? '🧪 What-If Sandbox ON — click any airport to simulate prices (local only)'
        : '✓ Exited What-If Sandbox — restored real fuel prices');
    }
    return true;
  }

  // --- Personal Fuel Discount Engine (Phase H3 v4.15.0) ---
  let _persistDiscountsTimer = null;

  function saveFuelDiscountsLocal() {
    try {
      localStorage.setItem(FUEL_DISCOUNTS_STORAGE_KEY, JSON.stringify({
        fuel_discounts: STATE.fuelDiscounts || {},
        airport_discounts: STATE.airportDiscounts || {}
      }));
    } catch (_e) {}
  }

  async function persistFuelDiscountsRemote({ immediate = false } = {}) {
    if (!isAuthenticatedPilot()) return;
    const sendNow = async () => {
      try {
        const res = await fetch('/api/account/preferences', {
          method: 'PATCH',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({
            fuel_discounts: STATE.fuelDiscounts || {},
            airport_discounts: STATE.airportDiscounts || {}
          })
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.status === 'ok' && data.user) {
          STATE.authUser = data.user;
        }
      } catch (_e) {}
    };
    if (_persistDiscountsTimer) {
      clearTimeout(_persistDiscountsTimer);
      _persistDiscountsTimer = null;
    }
    if (immediate) {
      await sendNow();
    } else {
      _persistDiscountsTimer = setTimeout(() => {
        _persistDiscountsTimer = null;
        sendNow();
      }, 300);
    }
  }

  function getAirportDiscountRule(apt) {
    if (!apt || !STATE.airportDiscounts) return null;
    const icao = (apt.icao || '').toUpperCase().trim();
    const faa = (apt.faa || '').toUpperCase().trim();
    if (icao && STATE.airportDiscounts[icao]) {
      return { code: icao, rule: STATE.airportDiscounts[icao] };
    }
    if (faa && STATE.airportDiscounts[faa]) {
      return { code: faa, rule: STATE.airportDiscounts[faa] };
    }
    if (icao.startsWith('K') && icao.length === 4 && STATE.airportDiscounts[icao.slice(1)]) {
      return { code: icao.slice(1), rule: STATE.airportDiscounts[icao.slice(1)] };
    }
    if (faa && faa.length === 3 && STATE.airportDiscounts['K' + faa]) {
      return { code: 'K' + faa, rule: STATE.airportDiscounts['K' + faa] };
    }
    return null;
  }

  function _evalDiscountRule(retailPrice, rule) {
    const rawSavings = rule.type === 'pct'
      ? (retailPrice * rule.value / 100)
      : rule.value;
    const netPrice = Math.max(0.50, Math.round((retailPrice - rawSavings) * 100) / 100);
    const savings = Math.round(Math.max(0, retailPrice - netPrice) * 100) / 100;
    return { netPrice, savings };
  }

  function computePersonalDiscountForFbo(apt, fbo, retailPrice, fuelGrade = '') {
    const basePrice = Number(retailPrice);
    if (!Number.isFinite(basePrice) || basePrice <= 0) return null;

    // 1. Per-Airport discount (beats global program, never stacked)
    const aptMatch = getAirportDiscountRule(apt);
    if (aptMatch && aptMatch.rule && discountRuleMatchesFuel(aptMatch.rule, fuelGrade)) {
      const { netPrice, savings } = _evalDiscountRule(basePrice, aptMatch.rule);
      if (savings > 0) {
        return {
          netPrice,
          retailPrice: basePrice,
          savings,
          scope: 'airport',
          programKey: null,
          rule: aptMatch.rule,
          label: formatDiscountLabel(aptMatch.rule, 'Airport')
        };
      }
    }

    // 2. Best single matching Global Program discount (largest dollar savings)
    const progRules = STATE.fuelDiscounts || {};
    if (Object.keys(progRules).length === 0) return null;
    const programs = getFboPrograms(fbo);
    if (programs.length === 0) return null;

    let best = null;
    for (let i = 0; i < programs.length; i++) {
      const progKey = programs[i];
      const rule = progRules[progKey];
      if (!rule || !discountRuleMatchesFuel(rule, fuelGrade)) continue;
      const { netPrice, savings } = _evalDiscountRule(basePrice, rule);
      if (savings > 0 && (!best || savings > best.savings)) {
        best = {
          netPrice,
          retailPrice: basePrice,
          savings,
          scope: 'program',
          programKey: progKey,
          rule,
          label: formatDiscountLabel(rule, FUEL_PROGRAM_LABEL_MAP[progKey] || progKey)
        };
      }
    }
    return best;
  }

  function renderFboProgramChipsHtml(fbo) {
    if (!fbo || typeof fbo !== 'object') return '';
    const programs = getFboPrograms(fbo);
    if (programs.length > 0) {
      return `<div class="fbo-program-chips" aria-label="Fuel brand and programs">${programs.map((k) => {
        const lbl = FUEL_PROGRAM_LABEL_MAP[k] || k;
        return `<span class="fbo-program-chip is-prog-${escHtml(k)}" data-program="${escHtml(k)}">${escHtml(lbl)}</span>`;
      }).join('')}</div>`;
    }
    const rawBrand = typeof fbo.brand === 'string' ? fbo.brand.trim() : '';
    if (rawBrand && rawBrand.toLowerCase() !== 'independent' && rawBrand.toLowerCase() !== 'unbranded') {
      return `<div class="fbo-program-chips"><span class="fbo-program-chip is-brand">${escHtml(rawBrand)}</span></div>`;
    }
    return '';
  }

  function renderFuelDiscountsEditorHtml(prefix, fuelDiscounts, airportDiscounts) {
    const progMap = normalizeFuelDiscounts(fuelDiscounts);
    const aptMap = normalizeAirportDiscounts(airportDiscounts);
    const homeCode = (STATE.originAirport?.faa || STATE.originAirport?.icao || '').toUpperCase().trim();
    const progRowsHtml = FUEL_PROGRAMS.map((prog) => {
      const rule = progMap[prog.key] || null;
      const valStr = rule ? String(rule.value) : '';
      const typeVal = rule ? rule.type : 'flat';
      const fuelVal = normalizeDiscountFuelType(rule?.fuel_type);
      const fuelOptsHtml = DISCOUNT_FUEL_TYPE_OPTIONS.map(([fv, fl]) =>
        `<option value="${escHtml(fv)}"${fuelVal === fv ? ' selected' : ''}>${escHtml(fl)}</option>`
      ).join('');
      return `
        <div class="prefs-discount-prog-row" data-discount-prog="${escHtml(prog.key)}">
          <label class="prefs-discount-prog-label" for="${escHtml(prefix)}-prog-val-${escHtml(prog.key)}">${escHtml(prog.label)}</label>
          <div class="prefs-discount-inputs">
            <input type="number" id="${escHtml(prefix)}-prog-val-${escHtml(prog.key)}" class="hud-number-input prefs-discount-val" data-prog-val="${escHtml(prog.key)}" min="0" max="${typeVal === 'pct' ? '50' : '5'}" step="${typeVal === 'pct' ? '0.5' : '0.01'}" placeholder="0.00" value="${escHtml(valStr)}" aria-label="${escHtml(prog.label)} discount value" />
            <select id="${escHtml(prefix)}-prog-type-${escHtml(prog.key)}" class="hud-select compact-select prefs-discount-type" data-prog-type="${escHtml(prog.key)}" aria-label="${escHtml(prog.label)} discount unit">
              <option value="flat"${typeVal === 'flat' ? ' selected' : ''}>$/gal</option>
              <option value="pct"${typeVal === 'pct' ? ' selected' : ''}>%</option>
            </select>
            <select id="${escHtml(prefix)}-prog-fuel-${escHtml(prog.key)}" class="hud-select compact-select prefs-discount-fuel" data-prog-fuel="${escHtml(prog.key)}" aria-label="${escHtml(prog.label)} fuel type">
              ${fuelOptsHtml}
            </select>
          </div>
        </div>
      `;
    }).join('');

    const aptEntries = Object.entries(aptMap).sort((a, b) => a[0].localeCompare(b[0]));
    const aptChipsHtml = aptEntries.length > 0
      ? aptEntries.map(([code, rule]) => `
          <span class="prefs-airport-discount-chip" data-apt-disc-code="${escHtml(code)}">
            <span><strong>${escHtml(code)}</strong> · ${escHtml(formatDiscountRuleShort(rule))}</span>
            <button type="button" class="prefs-apt-disc-remove" data-remove-apt-disc="${escHtml(code)}" aria-label="Remove discount for ${escHtml(code)}" title="Remove ${escHtml(code)} discount">&times;</button>
          </span>
        `).join('')
      : '<div class="prefs-airport-discount-empty">No per-airport overrides yet.</div>';

    return `
      <div class="prefs-discounts-section" id="${escHtml(prefix)}-discounts-section">
        <div class="prefs-discounts-header">
          <div>
            <div class="prefs-discounts-title">💳 Fuel Discounts ($/gal or % off)</div>
            <div class="prefs-discounts-sub">Personal only — applied on map, nearby deals, inspector &amp; optimal routes. Per-airport overrides program discounts.</div>
          </div>
          <button type="button" class="btn-hud btn-hud-subtle btn-discounts-clear-all" id="${escHtml(prefix)}-discounts-clear-all" title="Clear all program and airport discounts">Clear All</button>
        </div>

        <div class="prefs-discounts-subhead">Global by Brand / Program</div>
        <div class="prefs-discounts-grid">
          ${progRowsHtml}
        </div>

        <div class="prefs-discounts-subhead-row">
          <span class="prefs-discounts-subhead">Per-Airport Discounts <span class="prefs-discounts-count" id="${escHtml(prefix)}-apt-disc-count">(${aptEntries.length}/${MAX_AIRPORT_DISCOUNTS})</span></span>
          ${homeCode ? `<button type="button" class="btn-inline-chip" id="${escHtml(prefix)}-apt-disc-home-btn" title="Use Home Base ${escHtml(homeCode)}">+ Home Base (${escHtml(homeCode)})</button>` : ''}
        </div>
        <div class="prefs-airport-discount-list" id="${escHtml(prefix)}-apt-disc-list">
          ${aptChipsHtml}
        </div>
        <div class="prefs-airport-discount-add-row">
          <input type="text" id="${escHtml(prefix)}-apt-disc-icao" class="hud-text-input prefs-apt-disc-icao" maxlength="5" spellcheck="false" autocomplete="off" placeholder="e.g. KSQL, E16" aria-label="Airport ICAO code" />
          <input type="number" id="${escHtml(prefix)}-apt-disc-val" class="hud-number-input prefs-apt-disc-val" min="0.01" max="5" step="0.01" placeholder="0.35" aria-label="Airport discount value" />
          <select id="${escHtml(prefix)}-apt-disc-type" class="hud-select compact-select prefs-discount-type" aria-label="Airport discount unit">
            <option value="flat">$/gal</option>
            <option value="pct">%</option>
          </select>
          <button type="button" class="btn-hud btn-hud-primary prefs-apt-disc-add-btn" id="${escHtml(prefix)}-apt-disc-add">+ Add</button>
        </div>
        <div class="prefs-discounts-error" id="${escHtml(prefix)}-discounts-err" style="display:none;" role="status"></div>
      </div>
    `;
  }

  function bindFuelDiscountsEditor(container, prefix, initialFuelDiscounts, initialAirportDiscounts, onChange) {
    const section = container?.querySelector(`#${prefix}-discounts-section`);
    const working = {
      fuel_discounts: normalizeFuelDiscounts(initialFuelDiscounts),
      airport_discounts: normalizeAirportDiscounts(initialAirportDiscounts)
    };

    const setErr = (msg) => {
      const errEl = section?.querySelector(`#${prefix}-discounts-err`);
      if (!errEl) return;
      errEl.textContent = msg || '';
      errEl.style.display = msg ? 'block' : 'none';
    };

    const syncProgramInputsFromWorking = () => {
      if (!section) return;
      FUEL_PROGRAMS.forEach((prog) => {
        const valEl = section.querySelector(`[data-prog-val="${prog.key}"]`);
        const typeEl = section.querySelector(`[data-prog-type="${prog.key}"]`);
        const fuelEl = section.querySelector(`[data-prog-fuel="${prog.key}"]`);
        const rule = working.fuel_discounts[prog.key] || null;
        if (typeEl) typeEl.value = rule ? rule.type : 'flat';
        if (fuelEl) fuelEl.value = normalizeDiscountFuelType(rule?.fuel_type);
        if (valEl) {
          valEl.value = rule ? String(rule.value) : '';
          valEl.max = (rule && rule.type === 'pct') ? '50' : '5';
          valEl.step = (rule && rule.type === 'pct') ? '0.5' : '0.01';
        }
      });
    };

    const renderAirportChips = () => {
      if (!section) return;
      const listEl = section.querySelector(`#${prefix}-apt-disc-list`);
      const countEl = section.querySelector(`#${prefix}-apt-disc-count`);
      const entries = Object.entries(working.airport_discounts).sort((a, b) => a[0].localeCompare(b[0]));
      if (countEl) countEl.textContent = `(${entries.length}/${MAX_AIRPORT_DISCOUNTS})`;
      if (!listEl) return;
      if (entries.length === 0) {
        listEl.innerHTML = '<div class="prefs-airport-discount-empty">No per-airport overrides yet.</div>';
        return;
      }
      listEl.innerHTML = entries.map(([code, rule]) => `
        <span class="prefs-airport-discount-chip" data-apt-disc-code="${escHtml(code)}">
          <span><strong>${escHtml(code)}</strong> · ${escHtml(formatDiscountRuleShort(rule))}</span>
          <button type="button" class="prefs-apt-disc-remove" data-remove-apt-disc="${escHtml(code)}" aria-label="Remove discount for ${escHtml(code)}" title="Remove ${escHtml(code)} discount">&times;</button>
        </span>
      `).join('');
      listEl.querySelectorAll('[data-remove-apt-disc]').forEach((btn) => {
        btn.addEventListener('click', () => {
          const code = (btn.getAttribute('data-remove-apt-disc') || '').toUpperCase().trim();
          if (code && working.airport_discounts[code]) {
            delete working.airport_discounts[code];
            setErr('');
            renderAirportChips();
            if (typeof onChange === 'function') onChange(getValues());
          }
        });
      });
    };

    const readProgramFromDom = (progKey) => {
      const valEl = section?.querySelector(`[data-prog-val="${progKey}"]`);
      const typeEl = section?.querySelector(`[data-prog-type="${progKey}"]`);
      const fuelEl = section?.querySelector(`[data-prog-fuel="${progKey}"]`);
      if (!valEl || !typeEl) return;
      const typeVal = typeEl.value === 'pct' ? 'pct' : 'flat';
      const fuelVal = normalizeDiscountFuelType(fuelEl?.value);
      valEl.max = typeVal === 'pct' ? '50' : '5';
      valEl.step = typeVal === 'pct' ? '0.5' : '0.01';
      const rawStr = (valEl.value || '').trim();
      if (!rawStr || Number(rawStr) === 0) {
        delete working.fuel_discounts[progKey];
        setErr('');
        return;
      }
      const rule = normalizeDiscountRule({ type: typeVal, value: Number(rawStr), fuel_type: fuelVal });
      if (!rule) {
        setErr(typeVal === 'pct'
          ? `${FUEL_PROGRAM_LABEL_MAP[progKey] || progKey}: enter 0.5% to 50%.`
          : `${FUEL_PROGRAM_LABEL_MAP[progKey] || progKey}: enter $0.01 to $5.00/gal.`);
        delete working.fuel_discounts[progKey];
      } else {
        setErr('');
        working.fuel_discounts[progKey] = rule;
      }
    };

    const getValues = () => ({
      fuel_discounts: normalizeFuelDiscounts(working.fuel_discounts),
      airport_discounts: normalizeAirportDiscounts(working.airport_discounts)
    });

    const setValues = (nextFuel, nextApt) => {
      working.fuel_discounts = normalizeFuelDiscounts(nextFuel);
      working.airport_discounts = normalizeAirportDiscounts(nextApt);
      setErr('');
      syncProgramInputsFromWorking();
      renderAirportChips();
    };

    if (section) {
      FUEL_PROGRAMS.forEach((prog) => {
        const valEl = section.querySelector(`[data-prog-val="${prog.key}"]`);
        const typeEl = section.querySelector(`[data-prog-type="${prog.key}"]`);
        const fuelEl = section.querySelector(`[data-prog-fuel="${prog.key}"]`);
        valEl?.addEventListener('input', () => {
          readProgramFromDom(prog.key);
          if (typeof onChange === 'function') onChange(getValues());
        });
        typeEl?.addEventListener('change', () => {
          readProgramFromDom(prog.key);
          if (typeof onChange === 'function') onChange(getValues());
        });
        fuelEl?.addEventListener('change', () => {
          readProgramFromDom(prog.key);
          if (typeof onChange === 'function') onChange(getValues());
        });
      });

      const aptTypeEl = section.querySelector(`#${prefix}-apt-disc-type`);
      const aptValEl = section.querySelector(`#${prefix}-apt-disc-val`);
      const aptIcaoEl = section.querySelector(`#${prefix}-apt-disc-icao`);
      aptTypeEl?.addEventListener('change', () => {
        if (!aptValEl) return;
        const isPct = aptTypeEl.value === 'pct';
        aptValEl.min = isPct ? '0.5' : '0.01';
        aptValEl.max = isPct ? '50' : '5';
        aptValEl.step = isPct ? '0.5' : '0.01';
        aptValEl.placeholder = isPct ? '5' : '0.35';
      });

      const addAirportRule = () => {
        const rawCode = (aptIcaoEl?.value || '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '');
        const resolved = rawCode ? resolveAirport(rawCode) : null;
        const code = (resolved?.icao || rawCode).toUpperCase().trim();
        if (code.length < 3 || code.length > 5) {
          setErr('Enter a valid 3–5 character airport code (e.g. KSQL or E16).');
          aptIcaoEl?.focus();
          return;
        }
        const typeVal = aptTypeEl?.value === 'pct' ? 'pct' : 'flat';
        const numVal = Number(aptValEl?.value);
        const rule = normalizeDiscountRule({ type: typeVal, value: numVal });
        if (!rule) {
          setErr(typeVal === 'pct'
            ? 'Enter a percentage discount between 0.5% and 50%.'
            : 'Enter a flat discount between $0.01 and $5.00/gal.');
          aptValEl?.focus();
          return;
        }
        if (!working.airport_discounts[code] && Object.keys(working.airport_discounts).length >= MAX_AIRPORT_DISCOUNTS) {
          setErr(`Maximum ${MAX_AIRPORT_DISCOUNTS} per-airport discounts allowed.`);
          return;
        }
        working.airport_discounts[code] = rule;
        setErr('');
        if (aptIcaoEl) aptIcaoEl.value = '';
        if (aptValEl) aptValEl.value = '';
        renderAirportChips();
        if (typeof onChange === 'function') onChange(getValues());
      };

      section.querySelector(`#${prefix}-apt-disc-add`)?.addEventListener('click', addAirportRule);
      aptValEl?.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          addAirportRule();
        }
      });
      aptIcaoEl?.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          if (aptValEl && !aptValEl.value.trim()) aptValEl.focus();
          else addAirportRule();
        }
      });

      section.querySelector(`#${prefix}-apt-disc-home-btn`)?.addEventListener('click', () => {
        const homeCode = (STATE.originAirport?.icao || STATE.originAirport?.faa || '').toUpperCase().trim();
        if (!homeCode || !aptIcaoEl) return;
        aptIcaoEl.value = homeCode;
        if (aptValEl && aptValEl.value.trim()) {
          addAirportRule();
        } else {
          aptValEl?.focus();
        }
      });

      section.querySelector(`#${prefix}-discounts-clear-all`)?.addEventListener('click', () => {
        if (Object.keys(working.fuel_discounts).length === 0 && Object.keys(working.airport_discounts).length === 0) return;
        working.fuel_discounts = {};
        working.airport_discounts = {};
        setErr('');
        syncProgramInputsFromWorking();
        renderAirportChips();
        if (typeof onChange === 'function') onChange(getValues());
      });

      renderAirportChips();
    }

    return { getValues, setValues };
  }

  // --- Fuel Extraction & True Round-Trip Trip Economics ---
  function hasFetchedPrice(airport) {
    if (!airport) return false;
    if (getWhatIfPriceEntry(airport)) return true;
    const cleanIcao = (airport.icao || '').toUpperCase().trim();
    const cleanFaa = (airport.faa || '').toUpperCase().trim();
    if (cleanIcao && STATE.fetchedAirports.has(cleanIcao)) return true;
    if (cleanFaa && STATE.fetchedAirports.has(cleanFaa)) return true;
    if (cleanIcao && STATE.customPrices[cleanIcao] && Object.keys(STATE.customPrices[cleanIcao]).length > 0) return true;
    if (cleanFaa && STATE.customPrices[cleanFaa] && Object.keys(STATE.customPrices[cleanFaa]).length > 0) return true;
    if (airport.fbos && airport.fbos.length > 0) return true;
    if (airport.no_fuel_reported) return true;
    if (airport.fetched_at || (airport.best_price !== null && airport.best_price !== undefined)) return true;
    return false;
  }

  function getAnyFuelSummary(airport) {
    if (!airport) return { hasAnyFuel: false, grades: [], summaryText: '' };
    const cleanIcao = (airport.icao || '').toUpperCase().trim();
    const cleanFaa = (airport.faa || '').toUpperCase().trim();
    const canonical = lookupAirportByCode(cleanIcao) || (cleanFaa ? lookupAirportByCode(cleanFaa) : null) || airport;
    const lowestByGrade = new Map();
    const fbos = Array.isArray(canonical.fbos) ? canonical.fbos : [];
    for (let i = 0; i < fbos.length; i++) {
      const fbo = fbos[i];
      if (!fbo || fbo.quarantined) continue;
      const fuels = fbo.fuels || {};
      for (const fuelObj of Object.values(fuels)) {
        if (!fuelObj || fuelObj.quarantined) continue;
        const p = Number(fuelObj.price);
        if (!isFinite(p) || p <= 0) continue;
        const g = String(fuelObj.type || 'Fuel').trim();
        const prev = lowestByGrade.get(g);
        if (prev === undefined || p < prev) lowestByGrade.set(g, p);
      }
    }
    if (lowestByGrade.size === 0 && typeof canonical.best_price === 'number' && canonical.best_price > 0) {
      lowestByGrade.set(String(canonical.primary_fuel || '100LL'), canonical.best_price);
    }
    if (lowestByGrade.size === 0 && Array.isArray(canonical.fuels_available) && canonical.fuels_available.length > 0 && !canonical.no_fuel_reported) {
      canonical.fuels_available.forEach(g => {
        if (g) lowestByGrade.set(String(g), null);
      });
    }
    const grades = Array.from(lowestByGrade.keys());
    const summaryText = grades
      .map(g => {
        const p = lowestByGrade.get(g);
        return (typeof p === 'number' && isFinite(p)) ? `${g} ($${p.toFixed(2)})` : g;
      })
      .join(', ');
    return { hasAnyFuel: grades.length > 0, grades, summaryText };
  }

  function getEffectiveFuelInfo(airport, opts = {}) {
    if (!airport) return null;
    const cleanIcao = (airport.icao || '').toUpperCase().trim();
    const cleanFaa = (airport.faa || '').toUpperCase().trim();
    const canonical = lookupAirportByCode(cleanIcao) || (cleanFaa ? lookupAirportByCode(cleanFaa) : null) || airport;
    if (!opts.ignoreWhatIf && STATE.whatIfMode) {
      const wiEntry = getWhatIfPriceEntry(canonical);
      if (wiEntry && typeof wiEntry.price === 'number' && Number.isFinite(wiEntry.price)) {
        const activeFuelLabel = getActiveWhatIfFuelLabel();
        return {
          price: wiEntry.price,
          type: activeFuelLabel,
          service: 'What-If',
          label: `${activeFuelLabel} (What-If)`,
          fboName: '🧪 Simulated What-If',
          phone: '',
          quote_date: null,
          lastUpdated: 'Simulated',
          isSimulated: true
        };
      }
    }
    if (!hasFetchedPrice(canonical)) return null;

    if (!canonical.fbos || canonical.fbos.length === 0) {
      if (canonical.best_price && typeof canonical.best_price === 'number' && canonical.best_price > 0) {
        if (STATE.selectedService !== 'any') return null;
        if (STATE.selectedProgram && STATE.selectedProgram !== 'all') {
          if (!getAirportPrograms(canonical).includes(STATE.selectedProgram)) return null;
        }
        const pFuel = canonical.primary_fuel || '100LL';
        if (STATE.selectedFuelType !== 'all' && STATE.selectedFuelType !== pFuel) return null;
        const disc = opts.ignoreDiscounts ? null : computePersonalDiscountForFbo(canonical, null, canonical.best_price, pFuel);
        return {
          price: disc ? disc.netPrice : canonical.best_price,
          retailPrice: disc ? disc.retailPrice : null,
          discountSavings: disc ? disc.savings : 0,
          discountScope: disc ? disc.scope : null,
          discountProgramKey: disc ? disc.programKey : null,
          discountLabel: disc ? disc.label : null,
          discount: disc || null,
          type: pFuel,
          service: 'Self-Serve',
          label: pFuel,
          fboName: 'Local FBO',
          phone: '',
          quote_date: null
        };
      }
      return null;
    }

    const custom = STATE.customPrices[cleanIcao] || (cleanFaa ? STATE.customPrices[cleanFaa] : null) || null;
    const priorityFuel = getActivePriorityFuel();
    const progFilter = STATE.selectedProgram || 'all';
    const eligible = [];

    for (let i = 0; i < canonical.fbos.length; i++) {
      const fbo = canonical.fbos[i];
      const fboPrograms = getFboPrograms(fbo);
      if (progFilter !== 'all' && !fboPrograms.includes(progFilter)) continue;
      const fuels = fbo.fuels || {};
      for (const [fuelKey, fuelObj] of Object.entries(fuels)) {
        if (!fuelObj || fuelObj.price === undefined) continue;
        if (fuelObj.type === 'Jet-A' || fuelObj.type === 'SAF') {
          const explicit = STATE.selectedFuelType === fuelObj.type;
          const prio = STATE.selectedFuelType === 'all' && priorityFuel === fuelObj.type;
          if (!explicit && !prio) continue;
        }
        if (STATE.selectedFuelType !== 'all' && fuelObj.type !== STATE.selectedFuelType) continue;
        if (STATE.selectedService === 'self' && fuelObj.service !== 'Self-Serve') continue;
        if (STATE.selectedService === 'full' && fuelObj.service !== 'Full-Serve') continue;

        let retailPrice = fuelObj.price;
        if (custom && typeof custom[fuelKey] === 'number') retailPrice = custom[fuelKey];
        if (typeof retailPrice === 'number' && retailPrice > 0) {
          const disc = opts.ignoreDiscounts ? null : computePersonalDiscountForFbo(canonical, fbo, retailPrice, fuelObj.type || '');
          const effectivePrice = disc ? disc.netPrice : retailPrice;
          let nativePriceVal = typeof fuelObj.native_price === 'number' ? fuelObj.native_price : null;
          if (disc && nativePriceVal !== null && retailPrice > 0) {
            nativePriceVal = Math.round(nativePriceVal * (effectivePrice / retailPrice) * 100) / 100;
          }
          eligible.push({
            price: effectivePrice,
            retailPrice: disc ? disc.retailPrice : null,
            discountSavings: disc ? disc.savings : 0,
            discountScope: disc ? disc.scope : null,
            discountProgramKey: disc ? disc.programKey : null,
            discountLabel: disc ? disc.label : null,
            discount: disc || null,
            fboPrograms,
            type: fuelObj.type,
            service: fuelObj.service || 'Self-Serve',
            label: fuelObj.label || `${fuelObj.type} (${fuelObj.service || 'Self-Serve'})`,
            fboName: fbo.name || 'Local FBO',
            phone: fbo.phone || '',
            quote_date: fbo.quote_date || null,
            fbo,
            pilot_reported: Boolean(fbo.pilot_reported || fuelObj.pilot_reported),
            reported_at: fuelObj.reported_at || null,
            native_price: nativePriceVal,
            native_currency: fuelObj.native_currency || null,
            native_unit: fuelObj.native_unit || null,
            fx_usd_cad: typeof fuelObj.fx_usd_cad === 'number' ? fuelObj.fx_usd_cad : null,
            tax_included: Boolean(fuelObj.tax_included || fbo.tax_included),
            source: fuelObj.source || fbo.source || canonical.source || null,
            source_url: fuelObj.source_url || fbo.source_url || canonical.source_url || null
          });
        }
      }
    }

    if (eligible.length === 0) return null;
    let pool = eligible;
    if (STATE.selectedFuelType === 'all' && priorityFuel !== 'none') {
      const prioPool = eligible.filter(p => p.type === priorityFuel);
      if (prioPool.length > 0) pool = prioPool;
    }
    pool.sort((a, b) => a.price - b.price);
    return pool[0];
  }

  function getHomeBaseFuelPrice() {
    if (!STATE.originAirport) return null;
    const clean = (STATE.originAirport.icao || '').toUpperCase().trim();
    const homeApt = lookupAirportByCode(clean) || STATE.originAirport;
    const info = getEffectiveFuelInfo(homeApt);
    return (info && typeof info.price === 'number') ? info.price : null;
  }

  function isAirportCurrentOrigin(apt) {
    if (!STATE.originAirport || !apt) return false;
    const cIcao = (apt.icao || '').toUpperCase().trim();
    const cFaa = (apt.faa || '').toUpperCase().trim();
    const oIcao = (STATE.originAirport.icao || '').toUpperCase().trim();
    const oFaa = (STATE.originAirport.faa || '').toUpperCase().trim();
    return Boolean((oIcao && cIcao === oIcao) || (oFaa && cFaa && cFaa === oFaa));
  }

  function getOriginDistanceInfo(apt) {
    if (!STATE.originAirport || !apt || isAirportCurrentOrigin(apt)) return null;
    const distMiles = haversineMiles(STATE.originAirport.lat, STATE.originAirport.lon, apt.lat, apt.lon);
    const bearing = calculateBearing(STATE.originAirport.lat, STATE.originAirport.lon, apt.lat, apt.lon);
    return {
      distMiles,
      distNm: distMiles / 1.15078,
      distFormatted: formatDistance(distMiles),
      bearing,
      direction: getCompassDirection(bearing),
      originIdent: STATE.originAirport.faa || STATE.originAirport.icao
    };
  }

  /**
   * True round-trip fuel-run economics:
   * - Round-trip flight time: (2 * distNm) / TAS
   * - Round-trip fuel burn: taxiClimbGal + rtTimeHr * GPH
   * - Optional aircraft operating cost: rtTimeHr * opCostPerHr
   * - Effective $/gal = totalCost / buyGal
   * - Net savings vs Home Base = (buyGal * homePrice) - totalCost
   */
  function calculateTripFuelCost(apt, fuelPrice, cachedHomePrice = undefined) {
    if (!STATE.originAirport || !apt || typeof fuelPrice !== 'number' || isNaN(fuelPrice)) return null;
    const isOriginItself = isAirportCurrentOrigin(apt);
    const distMiles = isOriginItself ? 0 : haversineMiles(STATE.originAirport.lat, STATE.originAirport.lon, apt.lat, apt.lon);
    const distNm = distMiles / 1.15078;

    const ac = STATE.aircraft;
    const gallons = Math.max(1, Number(ac.buyGal) || 30);
    const gph = Math.max(2, Number(ac.gph) || 9.0);
    const tas = Math.max(40, Number(ac.tas) || 155);
    const opCostHr = Math.max(0, Number(ac.opCostPerHr) || 0);
    const taxiClimbGal = Math.max(1.5, Number((0.2 * gph).toFixed(1)));

    const rtTimeHr = (!isOriginItself && distNm > 0.1) ? ((2.0 * distNm) / tas) : 0;
    const rtMinutes = Math.round(rtTimeHr * 60);
    const rtBurnGal = (!isOriginItself && distNm > 0.1) ? (taxiClimbGal + rtTimeHr * gph) : 0;
    const opCostUsd = rtTimeHr * opCostHr;

    const fuelCost = gallons * fuelPrice;
    const burnCostUsd = rtBurnGal * fuelPrice;
    const totalCost = fuelCost + burnCostUsd + opCostUsd;
    const effPricePerGal = totalCost / gallons;

    const homePrice = cachedHomePrice !== undefined ? cachedHomePrice : getHomeBaseFuelPrice();
    const homeBaseTotal = homePrice !== null ? (gallons * homePrice) : null;
    const netSavings = (homeBaseTotal !== null && !isOriginItself) ? (homeBaseTotal - totalCost) : null;

    return {
      isOriginItself,
      distNm,
      distMiles,
      gallons,
      gph,
      tas,
      rtMinutes,
      rtBurnGal,
      usedToReturnGal: rtBurnGal,
      opCostUsd,
      fuelCost,
      totalCost,
      effPricePerGal,
      homePrice,
      netSavings
    };
  }

  // --- Exact Break-Even Target Price & FBO Catchment Sensitivity (Phase E v4.8.0) ---
  function computeHomeBaseBreakEvenPrice(apt) {
    if (!STATE.originAirport || !apt || isAirportCurrentOrigin(apt)) return null;
    const homePrice = getHomeBaseFuelPrice();
    if (typeof homePrice !== 'number' || !Number.isFinite(homePrice) || homePrice <= 0) return null;

    const ac = STATE.aircraft || DEFAULT_AIRCRAFT;
    const gallons = Math.max(1, Number(ac.buyGal) || 30);
    const gph = Math.max(2, Number(ac.gph) || 9.0);
    const tas = Math.max(40, Number(ac.tas) || 155);
    const opCostHr = Math.max(0, Number(ac.opCostPerHr) || 0);

    const distNm = haversineMiles(STATE.originAirport.lat, STATE.originAirport.lon, apt.lat, apt.lon) / 1.15078;
    const rtTimeHr = (2.0 * distNm) / tas;
    const taxiClimbGal = Math.max(1.5, Number((0.2 * gph).toFixed(1)));
    const rtBurnGal = (distNm > 0.1) ? (taxiClimbGal + rtTimeHr * gph) : 0;
    const opCostUsd = rtTimeHr * opCostHr;
    const breakevenPrice = (gallons * homePrice - opCostUsd) / (gallons + rtBurnGal);
    const homeCode = (STATE.originAirport.faa || STATE.originAirport.icao || 'HOME').toUpperCase();

    return {
      viable: breakevenPrice > 0.01,
      breakevenPrice: Math.max(0, breakevenPrice),
      homePrice,
      homeCode,
      gallons,
      opCostHr,
      distNm
    };
  }

  function _computeLocalRunTotalCost(lat1, lon1, lat2, lon2, destPrice, gallons, gph, tas, opCostHr, taxiClimbGal) {
    const distNm = haversineMiles(lat1, lon1, lat2, lon2) / 1.15078;
    if (distNm <= 0.1) return gallons * destPrice;
    const rtTimeHr = (2.0 * distNm) / tas;
    const rtBurnGal = taxiClimbGal + rtTimeHr * gph;
    const opCostUsd = rtTimeHr * opCostHr;
    return (gallons + rtBurnGal) * destPrice + opCostUsd;
  }

  function computeAirportCatchmentStats(apt, simPrice) {
    const radiusNm = 50;
    if (!apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') {
      return { beatsHomeCount: 0, winsTopSpotCount: 0, evaluatedCount: 0, radiusNm };
    }
    const targetPrice = Number(simPrice);
    if (!Number.isFinite(targetPrice) || targetPrice <= 0) {
      return { beatsHomeCount: 0, winsTopSpotCount: 0, evaluatedCount: 0, radiusNm };
    }

    const ac = STATE.aircraft || DEFAULT_AIRCRAFT;
    const gallons = Math.max(1, Number(ac.buyGal) || 30);
    const gph = Math.max(2, Number(ac.gph) || 9.0);
    const tas = Math.max(40, Number(ac.tas) || 155);
    const opCostHr = Math.max(0, Number(ac.opCostPerHr) || 0);
    const taxiClimbGal = Math.max(1.5, Number((0.2 * gph).toFixed(1)));
    const aptIcao = (apt.icao || '').toUpperCase().trim();

    const priceFor = (a) => {
      if (!a || isPrivateAirport(a)) return null;
      const p = (a._render && a._render.fuelInfo && typeof a._render.fuelInfo.price === 'number')
        ? a._render.fuelInfo.price
        : getEffectiveFuelInfo(a)?.price;
      return (typeof p === 'number' && Number.isFinite(p) && p > 0) ? p : null;
    };

    const rawNeighbors = querySpatialCandidates(apt.lat, apt.lon, 57.5);
    let beatsHomeCount = 0;
    let winsTopSpotCount = 0;
    let evaluatedCount = 0;

    for (let i = 0; i < rawNeighbors.length; i++) {
      const b = rawNeighbors[i];
      if (!b || isPrivateAirport(b)) continue;
      const bIcao = (b.icao || '').toUpperCase().trim();
      if (!bIcao || bIcao === aptIcao) continue;
      const dAptBNm = haversineMiles(apt.lat, apt.lon, b.lat, b.lon) / 1.15078;
      if (dAptBNm > radiusNm) continue;

      const bPrice = priceFor(b);
      if (bPrice === null) continue;
      evaluatedCount++;

      const homeCost = gallons * bPrice;
      const costToApt = _computeLocalRunTotalCost(b.lat, b.lon, apt.lat, apt.lon, targetPrice, gallons, gph, tas, opCostHr, taxiClimbGal);
      if (costToApt < homeCost - 0.01) {
        beatsHomeCount++;
        let isTopSpot = true;
        const bCompetitors = querySpatialCandidates(b.lat, b.lon, 57.5);
        for (let j = 0; j < bCompetitors.length; j++) {
          const c = bCompetitors[j];
          if (!c || isPrivateAirport(c)) continue;
          const cIcao = (c.icao || '').toUpperCase().trim();
          if (!cIcao || cIcao === bIcao || cIcao === aptIcao) continue;
          const dBCNm = haversineMiles(b.lat, b.lon, c.lat, c.lon) / 1.15078;
          if (dBCNm > radiusNm) continue;
          const cPrice = priceFor(c);
          if (cPrice === null) continue;
          const costToC = _computeLocalRunTotalCost(b.lat, b.lon, c.lat, c.lon, cPrice, gallons, gph, tas, opCostHr, taxiClimbGal);
          if (costToC < costToApt - 0.01) {
            isTopSpot = false;
            break;
          }
        }
        if (isTopSpot) winsTopSpotCount++;
      }
    }

    return { beatsHomeCount, winsTopSpotCount, evaluatedCount, radiusNm };
  }

  function computeFuelSafeLegNm(acObj = STATE.aircraft) {
    const ac = acObj || STATE.aircraft;
    const gph = Math.max(2, Number(ac.gph) || 9.0);
    const tas = Math.max(40, Number(ac.tas) || 155);
    const usable = Math.max(8, Number(ac.usableGal) || 42);
    const resMin = Math.max(15, Number(ac.reserveMin) || 45);
    const reserveGal = (resMin / 60) * gph;
    const taxiClimb = Math.max(1.0, 0.2 * gph);
    const usableTripGal = Math.max(1, usable - reserveGal - taxiClimb);
    return Math.max(40, Math.floor((usableTripGal / gph) * tas));
  }

  function computeSafeLegNm(acObj = STATE.aircraft) {
    const ac = acObj || STATE.aircraft;
    const fuelNm = computeFuelSafeLegNm(ac);
    const maxHrs = normalizeMaxLegHrs(ac.maxLegHrs);
    if (maxHrs !== null) {
      const tas = Math.max(40, Number(ac.tas) || 155);
      const endNm = Math.max(40, Math.floor(maxHrs * tas));
      return Math.min(fuelNm, endNm);
    }
    return fuelNm;
  }

  function isStatuteUnits() {
    return STATE.radiusUnit === 'mi';
  }

  function getDistUnitLabel() {
    return isStatuteUnits() ? 'mi' : 'NM';
  }

  function getSpeedUnitShort() {
    return isStatuteUnits() ? 'mph' : 'kt';
  }

  function getSpeedUnitLong() {
    return isStatuteUnits() ? 'mph' : 'kts';
  }

  function knotsToDisplaySpeed(kts) {
    const val = Number(kts) || 0;
    return isStatuteUnits() ? Math.round(val * NM_TO_MI) : Math.round(val);
  }

  function displaySpeedToKnots(displayVal) {
    const val = Number(displayVal);
    if (!Number.isFinite(val)) return NaN;
    return isStatuteUnits() ? Math.round(val / NM_TO_MI) : Math.round(val);
  }

  function nmToDisplayDist(nm) {
    const val = Number(nm) || 0;
    return isStatuteUnits() ? Math.round(val * NM_TO_MI) : Math.round(val);
  }

  function formatNmDist(nm) {
    return `${nmToDisplayDist(nm)} ${getDistUnitLabel()}`;
  }

  function formatSpeedShort(kts) {
    return `${knotsToDisplaySpeed(kts)}${getSpeedUnitShort()}`;
  }

  function syncUnitSystemDOM() {
    const stat = isStatuteUnits();
    const tasTag = document.getElementById('ac-tas-unit-tag');
    if (tasTag) tasTag.textContent = getSpeedUnitLong();
    const tasInput = document.getElementById('ac-tas');
    if (tasInput) {
      tasInput.min = stat ? '46' : '40';
      tasInput.max = stat ? '748' : '650';
    }
    const hwTag = document.getElementById('route-headwind-unit-tag');
    if (hwTag) hwTag.textContent = getSpeedUnitShort();
    const hwInput = document.getElementById('route-headwind-kts');
    if (hwInput) {
      hwInput.min = stat ? '-115' : '-100';
      hwInput.max = stat ? '115' : '100';
    }
    document.querySelectorAll('.unit-btn').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-unit') === STATE.radiusUnit);
    });
  }

  let _remoteUnitSyncTimer = null;
  function syncRemoteUnitDebounced() {
    if (!STATE.authUser) return;
    if (_remoteUnitSyncTimer) clearTimeout(_remoteUnitSyncTimer);
    _remoteUnitSyncTimer = setTimeout(async () => {
      _remoteUnitSyncTimer = null;
      if (!STATE.authUser) return;
      try {
        await fetch('/api/account/preferences', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({ distance_unit: STATE.radiusUnit })
        });
      } catch (_e) {}
    }, 350);
  }

  function setUnitSystem(nextUnit, opts = {}) {
    const normalized = nextUnit === 'mi' ? 'mi' : 'NM';
    const prevUnit = STATE.radiusUnit;
    const hwEl = document.getElementById('route-headwind-kts');
    const prevHwKts = hwEl && hwEl.value !== ''
      ? (prevUnit === 'mi' ? Math.round((Number(hwEl.value) || 0) / NM_TO_MI) : Math.round(Number(hwEl.value) || 0))
      : null;

    STATE.radiusUnit = normalized;
    try { localStorage.setItem(UNIT_STORAGE_KEY, normalized); } catch (_e) {}
    syncUnitSystemDOM();

    if (hwEl && prevHwKts !== null && prevUnit !== normalized) {
      hwEl.value = String(knotsToDisplaySpeed(prevHwKts));
    }

    const dlg = document.getElementById('airplane-editor-dialog');
    if (dlg && dlg.open) {
      const editingPlane = getAirplaneById(_editingAirplaneId);
      if (editingPlane) populateAirplaneEditorForm(editingPlane);
    }

    syncAircraftUI();
    if (!opts.skipRefresh) {
      if (map) {
        updateRingVisuals();
        STATE.prevSidebarSignature = '';
        updateNearbyScopeAndList();
        updateVisiblePillMarkers();
      }
      if (STATE.activeRoute) {
        renderRouteItinerary(STATE.activeRoute);
      }
      if (STATE.selectedAirport) {
        renderInspector(STATE.selectedAirport, false);
      }
      if (document.getElementById('profile-airplanes-list')) {
        renderAccountAirplanesList();
      }
    }

    if (opts.persistRemote !== false) {
      syncRemoteUnitDebounced();
    }
    if (opts.announce) {
      showToast(normalized === 'mi' ? '📏 Units switched to Statute (mi / mph)' : '📏 Units switched to Nautical (NM / kts)');
    }
  }

  // --- FX & Dual-Currency Fuel Price Display Helpers (Phase F1 v4.9.0) ---
  function isCadLitreDisplay() {
    return STATE.priceDisplay === 'cad_l';
  }

  function getUsdCadRate() {
    const r = Number(STATE.fx?.usd_cad);
    return (Number.isFinite(r) && r >= 0.8 && r <= 2.5) ? r : 1.38;
  }

  function usdGalToCadLitre(usdGal) {
    const val = Number(usdGal);
    if (!Number.isFinite(val)) return NaN;
    return (val * getUsdCadRate()) / LITRES_PER_US_GAL;
  }

  function cadLitreToUsdGal(cadL) {
    const val = Number(cadL);
    if (!Number.isFinite(val)) return NaN;
    return (val * LITRES_PER_US_GAL) / getUsdCadRate();
  }

  function getNativeCadLitrePrice(fuelInfo) {
    if (!fuelInfo || typeof fuelInfo !== 'object') return null;
    if (
      String(fuelInfo.native_currency || '').toUpperCase() === 'CAD' &&
      String(fuelInfo.native_unit || '').toUpperCase() === 'L' &&
      Number.isFinite(Number(fuelInfo.native_price)) &&
      Number(fuelInfo.native_price) > 0
    ) {
      return Number(fuelInfo.native_price);
    }
    return null;
  }

  function formatPumpPrice(usdGal, opts = {}) {
    const usdNum = Number(usdGal);
    if (!Number.isFinite(usdNum)) return '--';
    const withUnit = Boolean(opts.withUnit);
    const compact = Boolean(opts.compact);
    if (isCadLitreDisplay()) {
      const nativeCad = getNativeCadLitrePrice(opts.fuelInfo || opts);
      const cadVal = nativeCad !== null ? nativeCad : usdGalToCadLitre(usdNum);
      if (!Number.isFinite(cadVal)) return '--';
      if (withUnit) return `CA$${cadVal.toFixed(2)}/L`;
      if (compact) return `C$${cadVal.toFixed(2)}`;
      return `$${cadVal.toFixed(2)}/L`;
    }
    if (withUnit) return `$${usdNum.toFixed(2)}/gal`;
    return `$${usdNum.toFixed(2)}`;
  }

  function formatSecondaryPriceHint(usdGal, apt, fuelInfo = null) {
    const usdNum = Number(usdGal);
    if (!Number.isFinite(usdNum) || usdNum <= 0) return '';
    if (isCadLitreDisplay()) {
      return `US$${usdNum.toFixed(2)}/gal`;
    }
    if (apt && apt.country === 'CA') {
      const fi = fuelInfo || apt._render?.fuelInfo || null;
      const nativeCad = getNativeCadLitrePrice(fi);
      const cadVal = nativeCad !== null ? nativeCad : usdGalToCadLitre(usdNum);
      if (Number.isFinite(cadVal) && cadVal > 0) {
        return `CA$${cadVal.toFixed(2)}/L`;
      }
    }
    return '';
  }

  function formatFxRateCaption() {
    const rate = getUsdCadRate();
    const asOf = STATE.fx?.as_of ? ` (${STATE.fx.as_of})` : '';
    const srcRaw = String(STATE.fx?.source || '').toLowerCase();
    const srcLabel = (srcRaw && srcRaw !== 'fallback')
      ? `Bank of Canada${asOf}`
      : `Bank of Canada${asOf}`;
    return `${srcLabel}: 1 USD = ${rate.toFixed(2)} CAD · 1 US gal = 3.785 L`;
  }

  function applyFxSnapshot(fxObj, { refreshIfChanged = false } = {}) {
    if (!fxObj || typeof fxObj !== 'object') return false;
    const nextRate = Number(fxObj.usd_cad);
    if (!Number.isFinite(nextRate) || nextRate < 0.8 || nextRate > 2.5) return false;
    const prevRate = getUsdCadRate();
    STATE.fx = {
      usd_cad: nextRate,
      as_of: fxObj.as_of || STATE.fx?.as_of || null,
      source: fxObj.source || STATE.fx?.source || 'fallback',
      litres_per_us_gal: Number(fxObj.litres_per_us_gal) || LITRES_PER_US_GAL
    };
    const captionEl = document.getElementById('ds-fx-caption');
    if (captionEl) captionEl.textContent = formatFxRateCaption();
    const changed = Math.abs(prevRate - nextRate) > 0.00005;
    if (changed && refreshIfChanged && isCadLitreDisplay() && STATE.airports.length > 0) {
      STATE.prevSidebarSignature = '';
      refreshAllViews();
      if (STATE.activeRoute) renderRouteItinerary(STATE.activeRoute);
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    }
    return changed;
  }

  function fetchLiveFxRate() {
    fetch('/api/fx', { credentials: 'omit' })
      .then((res) => (res && res.ok ? res.json() : null))
      .then((data) => {
        if (data && typeof data.usd_cad === 'number') {
          applyFxSnapshot(data, { refreshIfChanged: true });
        }
      })
      .catch(() => {});
  }

  let _remotePriceDisplaySyncTimer = null;
  function syncRemotePriceDisplayDebounced() {
    if (!STATE.authUser) return;
    if (_remotePriceDisplaySyncTimer) clearTimeout(_remotePriceDisplaySyncTimer);
    _remotePriceDisplaySyncTimer = setTimeout(async () => {
      _remotePriceDisplaySyncTimer = null;
      if (!STATE.authUser) return;
      try {
        await fetch('/api/account/preferences', {
          method: 'PATCH',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify({ price_display: STATE.priceDisplay })
        });
      } catch (_e) {}
    }, 350);
  }

  function setPriceDisplay(mode, opts = {}) {
    const normalized = mode === 'cad_l' ? 'cad_l' : 'usd_gal';
    STATE.priceDisplay = normalized;
    try { localStorage.setItem(PRICE_DISPLAY_STORAGE_KEY, normalized); } catch (_e) {}

    const dsUsdBtn = document.getElementById('btn-ds-price-usd');
    const dsCadBtn = document.getElementById('btn-ds-price-cad');
    if (dsUsdBtn) dsUsdBtn.classList.toggle('btn-hud-primary', normalized === 'usd_gal');
    if (dsCadBtn) dsCadBtn.classList.toggle('btn-hud-primary', normalized === 'cad_l');

    updateMobileMenuUI();
    updateOriginInputsUI();

    if (!opts.skipRefresh) {
      STATE.prevSidebarSignature = '';
      if (STATE.airports.length > 0) {
        refreshAllViews();
      } else {
        updateLegendUI(0, {});
      }
      if (STATE.activeRoute) {
        renderRouteItinerary(STATE.activeRoute);
      }
      if (STATE.selectedAirport) {
        renderInspector(STATE.selectedAirport, false);
      }
    }

    if (opts.persistRemote !== false) {
      syncRemotePriceDisplayDebounced();
    }
    if (opts.announce) {
      showToast(normalized === 'cad_l'
        ? '💵 Fuel prices switched to CA$ / L (Canadian Dollars per Litre)'
        : '💵 Fuel prices switched to US$ / gal (US Dollars per Gallon)');
    }
  }

  function formatDerivedRangeBadge(acObj = STATE.aircraft) {
    const ac = acObj || STATE.aircraft;
    const fuelNm = computeFuelSafeLegNm(ac);
    const maxHrs = normalizeMaxLegHrs(ac.maxLegHrs);
    if (maxHrs !== null) {
      const tas = Math.max(40, Number(ac.tas) || 155);
      const endNm = Math.max(40, Math.floor(maxHrs * tas));
      if (endNm < fuelNm) {
        return `~${formatNmDist(endNm)} (${formatMaxLegHrsShort(maxHrs)}h cap)`;
      }
    }
    return `~${formatNmDist(fuelNm)} safe leg`;
  }

  // --- 3-Tier Avionics Color Metadata ---
  function getFuelTierInfo(price) {
    if (price === null || price === undefined || isNaN(price)) {
      return { tier: 'unpriced', tierClass: 'tier-ident', label: 'Unknown', color: '#94a3b8' };
    }
    const p30 = STATE.p30 ?? 5.45;
    const p70 = STATE.p70 ?? 6.40;
    if (price <= p30) {
      return { tier: 'cheap', tierClass: 'tier-cheap', label: 'Cheap (0–30%)', color: '#10b981' };
    }
    if (price <= p70) {
      return { tier: 'mid', tierClass: 'tier-mid', label: 'Average (30–70%)', color: '#f59e0b' };
    }
    return { tier: 'high', tierClass: 'tier-high', label: 'Expensive (70–100%)', color: '#ef4444' };
  }

  function calculatePercentile(sortedArr, q) {
    if (!sortedArr || sortedArr.length === 0) return 0;
    if (sortedArr.length === 1) return sortedArr[0];
    const pos = q * (sortedArr.length - 1);
    const base = Math.floor(pos);
    const rest = pos - base;
    return base + 1 < sortedArr.length
      ? sortedArr[base] + rest * (sortedArr[base + 1] - sortedArr[base])
      : sortedArr[base];
  }

  function matchesFilters(r) {
    // 1. Min Runway / Paved filter
    const rwyVal = STATE.minRunwayFilter || '0';
    if (rwyVal === 'paved') {
      if (!r.isPaved) return false;
    } else if (rwyVal !== '0') {
      const minFt = parseInt(rwyVal, 10) || 0;
      if (minFt > 0 && (!r.isPaved || r.maxPavedFt < minFt)) return false;
    }

    // 2. Fresh <= 30d toggle
    if (STATE.freshOnly) {
      if (!r.fuelInfo || r.isStale) return false;
    }

    // 2b. Fuel Brand / Program filter
    const progFilter = STATE.selectedProgram || 'all';
    if (progFilter !== 'all') {
      if (!Array.isArray(r.programs) || !r.programs.includes(progFilter)) return false;
    }

    // 3. Price Tier / Legend filter
    const tierFilter = STATE.selectedPriceTier || 'all';
    if (tierFilter === 'all') return true;
    if (tierFilter === 'priced-only') return Boolean(r.fuelInfo);
    if (tierFilter === 'stale') return Boolean(r.fuelInfo && r.isStale);
    if (tierFilter === 'no-fuel') return Boolean(r.isNoFuel);
    if (tierFilter === 'unpriced') return !r.fuelInfo && !r.isNoFuel && !r.hasOtherFuelOnly;
    return Boolean(r.fuelInfo && !r.isStale && r.tier === tierFilter);
  }

  /**
   * Pre-computes _render metadata for all ~5,300 airports once per filter/data update.
   * Keeps redrawAirportCanvas() under 1.5ms during pan/drag/zoom!
   */
  function rebuildRenderCache() {
    const freshPrices = [];
    const allPrices = [];
    const homePrice = getHomeBaseFuelPrice();

    // Pass 1: Extract fuel, operational meta, and collect fresh prices for 3-tier percentiles
    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      if (!apt._ops) {
        apt._ops = extractOperationalMeta(apt);
      }
      const isFetched = hasFetchedPrice(apt);
      const anyFuel = getAnyFuelSummary(apt);
      const fuelInfo = isFetched ? getEffectiveFuelInfo(apt) : null;
      const ageDays = fuelInfo ? getAirportQuoteAgeDays(apt, fuelInfo) : null;
      const isStale = Boolean(fuelInfo && ageDays !== null && ageDays > STALE_QUOTE_DAYS);

      apt._tmpFuel = fuelInfo;
      apt._tmpAnyFuel = anyFuel;
      apt._tmpFetched = isFetched;
      apt._tmpAgeDays = ageDays;
      apt._tmpStale = isStale;

      if (fuelInfo && typeof fuelInfo.price === 'number' && !fuelInfo.isSimulated) {
        allPrices.push(fuelInfo.price);
        if (!isStale) freshPrices.push(fuelInfo.price);
      }
    }

    const pool = (freshPrices.length >= 20 ? freshPrices : allPrices).slice().sort((a, b) => a - b);
    if (pool.length >= 2) {
      STATE.p30 = calculatePercentile(pool, 0.30);
      STATE.p70 = calculatePercentile(pool, 0.70);
    } else if (pool.length === 1) {
      STATE.p30 = pool[0];
      STATE.p70 = pool[0];
    } else {
      STATE.p30 = 5.45;
      STATE.p70 = 6.40;
    }

    // Pass 2: Populate final _render cache + tier counts for Legend UI
    let totalFuelReported = 0;
    const counts = { cheap: 0, mid: 0, high: 0, stale: 0, 'no-fuel': 0, unpriced: 0 };

    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      const ops = apt._ops;
      const fuelInfo = apt._tmpFuel;
      const anyFuel = apt._tmpAnyFuel || { hasAnyFuel: false, grades: [], summaryText: '' };
      const isFetched = apt._tmpFetched;
      const ageDays = apt._tmpAgeDays;
      const isStale = apt._tmpStale;
      const hasOtherFuelOnly = Boolean(anyFuel.hasAnyFuel && !fuelInfo);
      const isNoFuel = Boolean((isFetched || apt.no_fuel_reported) && !fuelInfo && !anyFuel.hasAnyFuel);

      let tier = 'unpriced';
      let tierClass = 'tier-ident';
      let color = '#64748b';

      if (fuelInfo) {
        totalFuelReported++;
        if (isStale) {
          tier = 'stale';
          tierClass = 'tier-stale';
          color = '#94a3b8';
          counts.stale++;
        } else {
          const ti = getFuelTierInfo(fuelInfo.price);
          tier = ti.tier;
          tierClass = ti.tierClass;
          color = ti.color;
          if (counts[tier] !== undefined) counts[tier]++;
        }
      } else if (isNoFuel) {
        tier = 'no-fuel';
        tierClass = 'tier-unreported';
        color = '#475569';
        counts['no-fuel']++;
      } else if (hasOtherFuelOnly) {
        tier = 'other-fuel';
        tierClass = 'tier-ident';
        color = '#64748b';
      } else {
        counts.unpriced++;
      }

      const confirmCount = Number(apt.confirm_count || 0);
      const lastConfMs = apt.last_confirmed_at ? Date.parse(apt.last_confirmed_at) : NaN;
      const isConfirmed = Boolean(confirmCount > 0 && !isNaN(lastConfMs) && (Date.now() - lastConfMs) <= 14 * 86400000);
      const tripEcon = fuelInfo ? calculateTripFuelCost(apt, fuelInfo.price, homePrice) : null;

      const r = {
        fuelInfo,
        isFetched,
        price: fuelInfo ? fuelInfo.price : null,
        effPrice: tripEcon ? tripEcon.effPricePerGal : null,
        netSavings: tripEcon ? tripEcon.netSavings : null,
        tripEcon,
        ageDays,
        isStale,
        isNoFuel,
        hasOtherFuelOnly,
        otherFuelGrades: anyFuel.grades,
        otherFuelSummary: anyFuel.summaryText,
        isConfirmed,
        confirmCount,
        isSelfServe: fuelInfo ? (fuelInfo.service === 'Self-Serve') : ops.hasSelfServe,
        fboCount: ops.fboCount,
        programs: getAirportPrograms(apt),
        maxRwyFt: ops.displayLenFt,
        maxPavedFt: ops.maxPavedFt,
        isPaved: ops.isPaved,
        isLighted: ops.isLighted,
        surfaceLabel: ops.surfaceLabel,
        isTowered: ops.isTowered,
        tier,
        tierClass,
        color,
        visible: true
      };
      r.visible = matchesFilters(r);
      apt._render = r;
    }

    // Pass 3: Compute _render metadata for cached private airparks (without skewing public legend/percentiles)
    const seenPrivate = new Set();
    for (const pApt of STATE.privateAirportsMap.values()) {
      if (!pApt || !pApt.icao || seenPrivate.has(pApt.icao)) continue;
      seenPrivate.add(pApt.icao);
      computePrivateAirportRender(pApt, homePrice);
    }

    updateLegendUI(totalFuelReported, counts);
  }

  function computePrivateAirportRender(apt, homePriceOverride = undefined) {
    if (!apt) return null;
    if (!apt._ops) {
      apt._ops = extractOperationalMeta(apt);
    }
    const homePrice = homePriceOverride !== undefined ? homePriceOverride : getHomeBaseFuelPrice();
    const ops = apt._ops;
    const isFetched = hasFetchedPrice(apt);
    const anyFuel = getAnyFuelSummary(apt);
    const fuelInfo = isFetched ? getEffectiveFuelInfo(apt) : null;
    const ageDays = fuelInfo ? getAirportQuoteAgeDays(apt, fuelInfo) : null;
    const isStale = Boolean(fuelInfo && ageDays !== null && ageDays > STALE_QUOTE_DAYS);
    const hasOtherFuelOnly = Boolean(anyFuel.hasAnyFuel && !fuelInfo);
    const isNoFuel = Boolean((isFetched || apt.no_fuel_reported) && !fuelInfo && !anyFuel.hasAnyFuel);

    let tier = 'unpriced';
    let tierClass = 'tier-ident';
    let color = '#64748b';
    if (fuelInfo) {
      if (isStale) {
        tier = 'stale';
        tierClass = 'tier-stale';
        color = '#94a3b8';
      } else {
        const ti = getFuelTierInfo(fuelInfo.price);
        tier = ti.tier;
        tierClass = ti.tierClass;
        color = ti.color;
      }
    } else if (isNoFuel) {
      tier = 'no-fuel';
      tierClass = 'tier-unreported';
      color = '#475569';
    } else if (hasOtherFuelOnly) {
      tier = 'other-fuel';
      tierClass = 'tier-ident';
      color = '#64748b';
    }

    const confirmCount = Number(apt.confirm_count || 0);
    const lastConfMs = apt.last_confirmed_at ? Date.parse(apt.last_confirmed_at) : NaN;
    const isConfirmed = Boolean(confirmCount > 0 && !isNaN(lastConfMs) && (Date.now() - lastConfMs) <= 14 * 86400000);
    const tripEcon = fuelInfo ? calculateTripFuelCost(apt, fuelInfo.price, homePrice) : null;

    const r = {
      fuelInfo,
      isFetched,
      price: fuelInfo ? fuelInfo.price : null,
      effPrice: tripEcon ? tripEcon.effPricePerGal : null,
      netSavings: tripEcon ? tripEcon.netSavings : null,
      tripEcon,
      ageDays,
      isStale,
      isNoFuel,
      hasOtherFuelOnly,
      otherFuelGrades: anyFuel.grades,
      otherFuelSummary: anyFuel.summaryText,
      isConfirmed,
      confirmCount,
      isSelfServe: fuelInfo ? (fuelInfo.service === 'Self-Serve') : ops.hasSelfServe,
      fboCount: ops.fboCount,
      programs: getAirportPrograms(apt),
      maxRwyFt: ops.displayLenFt,
      maxPavedFt: ops.maxPavedFt,
      isPaved: ops.isPaved,
      isLighted: ops.isLighted,
      surfaceLabel: ops.surfaceLabel,
      isTowered: ops.isTowered,
      tier,
      tierClass,
      color,
      visible: true
    };
    r.visible = matchesFilters(r);
    apt._render = r;
    return r;
  }

  // --- Spatial Grid Indexing ---
  function buildSpatialGridIndex() {
    STATE.spatialGrid.clear();
    const size = STATE.gridBucketSize;
    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      const key = `${Math.floor(apt.lat / size)},${Math.floor(apt.lon / size)}`;
      let bucket = STATE.spatialGrid.get(key);
      if (!bucket) {
        bucket = [];
        STATE.spatialGrid.set(key, bucket);
      }
      bucket.push(apt);
    }
  }

  function querySpatialCandidates(centerLat, centerLon, radiusMiles) {
    const latDelta = radiusMiles / 68.7;
    const minLat = Math.max(-89.9, centerLat - latDelta);
    const maxLat = Math.min(89.9, centerLat + latDelta);
    const cosLat = Math.max(0.01, Math.cos(Math.max(Math.abs(minLat), Math.abs(maxLat)) * Math.PI / 180));
    const lonDelta = Math.min(180.0, radiusMiles / (68.7 * cosLat));
    const minLon = centerLon - lonDelta;
    const maxLon = centerLon + lonDelta;

    const size = STATE.gridBucketSize;
    const minLatB = Math.floor(minLat / size);
    const maxLatB = Math.floor(maxLat / size);
    const minLonB = Math.floor(minLon / size);
    const maxLonB = Math.floor(maxLon / size);

    const out = [];
    for (let latB = minLatB; latB <= maxLatB; latB++) {
      for (let lonB = minLonB; lonB <= maxLonB; lonB++) {
        const bucket = STATE.spatialGrid.get(`${latB},${lonB}`);
        if (!bucket) continue;
        for (let k = 0; k < bucket.length; k++) {
          const a = bucket[k];
          if (a.lat >= minLat && a.lat <= maxLat && a.lon >= minLon && a.lon <= maxLon) {
            out.push(a);
          }
        }
      }
    }
    return out;
  }

  // --- Tri-Unit Aviation Map Scale Control ---
  function getNiceScaleNumber(maxUnits) {
    if (maxUnits <= 0) return 1;
    const pow10 = Math.pow(10, Math.floor(Math.log10(maxUnits)));
    const d = maxUnits / pow10;
    const factor = d >= 5 ? 5 : (d >= 2 ? 2 : 1);
    const val = factor * pow10;
    return val >= 1 ? Math.round(val) : parseFloat(val.toPrecision(2));
  }

  const AeroScaleControl = L.Control.extend({
    options: { position: 'bottomright', maxWidth: 105 },
    onAdd: function (mapInstance) {
      this._map = mapInstance;
      const container = L.DomUtil.create('div', 'leaflet-control-aero-scale');
      this._container = container;
      this._container.innerHTML = `
        <div class="aero-scale-hud">
          <div class="aero-scale-header">
            <div class="aero-scale-header-left">
              <span class="aero-scale-title">SCALE</span>
              <span class="aero-scale-lat-indicator" id="aero-scale-lat-ind">--°</span>
            </div>
            <button type="button" class="aero-scale-close-btn" id="aero-scale-close-btn" title="Hide Scale" aria-label="Hide Scale">&times;</button>
          </div>
          <div class="aero-scale-row">
            <span class="aero-scale-unit-label">NM</span>
            <div class="aero-scale-bar-wrapper"><div class="aero-scale-bar" id="aero-scale-bar-nm"></div></div>
            <span class="aero-scale-val" id="aero-scale-val-nm">-- NM</span>
          </div>
          <div class="aero-scale-row">
            <span class="aero-scale-unit-label">mi</span>
            <div class="aero-scale-bar-wrapper"><div class="aero-scale-bar" id="aero-scale-bar-mi"></div></div>
            <span class="aero-scale-val" id="aero-scale-val-mi">-- mi</span>
          </div>
        </div>
      `;
      this._latInd = container.querySelector('#aero-scale-lat-ind');
      this._barNm = container.querySelector('#aero-scale-bar-nm');
      this._valNm = container.querySelector('#aero-scale-val-nm');
      this._barMi = container.querySelector('#aero-scale-bar-mi');
      this._valMi = container.querySelector('#aero-scale-val-mi');

      const closeBtn = container.querySelector('#aero-scale-close-btn');
      if (closeBtn) {
        L.DomEvent.on(closeBtn, 'click', (e) => {
          L.DomEvent.preventDefault(e);
          L.DomEvent.stopPropagation(e);
          this.collapse();
        });
      }

      this._map.on('moveend zoomend resize viewreset', this._update, this);
      this._map.whenReady(this._update, this);
      return container;
    },
    onRemove: function () {
      if (this._map) this._map.off('moveend zoomend resize viewreset', this._update, this);
    },
    collapse: function () {
      this._container?.classList.add('scale-collapsed');
      scaleToggleBtn?.classList.remove('active');
    },
    expand: function () {
      this._container?.classList.remove('scale-collapsed');
      scaleToggleBtn?.classList.add('active');
      this._update();
    },
    toggle: function () {
      if (this._container?.classList.contains('scale-collapsed')) this.expand();
      else this.collapse();
    },
    _update: function () {
      if (!this._map) return;
      const center = this._map.getCenter();
      const lat = center.lat;
      const zoom = this._map.getZoom();
      const maxWidth = this.options.maxWidth || 105;
      const mpp = (40075016.68557849 * Math.cos(lat * Math.PI / 180)) / (256 * Math.pow(2, zoom));
      const maxMeters = maxWidth * mpp;
      if (isNaN(maxMeters) || maxMeters <= 0) return;
      if (this._latInd) this._latInd.textContent = `${Math.abs(lat).toFixed(1)}°${lat >= 0 ? 'N' : 'S'}`;
      this._setBar(maxMeters, 1852.0, 'NM', this._barNm, this._valNm, mpp, maxWidth);
      this._setBar(maxMeters, 1609.344, 'mi', this._barMi, this._valMi, mpp, maxWidth);
    },
    _setBar: function (maxMeters, unitMeters, label, barEl, valEl, mpp, maxWidth) {
      const nice = getNiceScaleNumber(maxMeters / unitMeters);
      const px = Math.max(4, Math.min(maxWidth, Math.round((nice * unitMeters) / mpp)));
      if (barEl) barEl.style.width = px + 'px';
      if (valEl) valEl.textContent = `${nice} ${label}`;
    }
  });

  // --- Smooth Continuous Wheel Zoom ---
  if (typeof L !== 'undefined' && L.Map) {
    L.Map.mergeOptions({ smoothWheelZoom: true, smoothSensitivity: 1 });
    L.Map.SmoothWheelZoom = L.Handler.extend({
      addHooks: function () {
        L.DomEvent.on(this._map._container, 'wheel', this._onWheelScroll, this);
      },
      removeHooks: function () {
        L.DomEvent.off(this._map._container, 'wheel', this._onWheelScroll, this);
        if (this._zoomAnimationId) cancelAnimationFrame(this._zoomAnimationId);
        clearTimeout(this._timeoutId);
        this._zoomAnimationId = null;
        this._isWheeling = false;
        this._moved = false;
        this._zooming = false;
      },
      _onWheelScroll: function (e) {
        if (!this._isWheeling) this._onWheelStart(e);
        this._onWheeling(e);
      },
      _onWheelStart: function (e) {
        const m = this._map;
        this._isWheeling = true;
        this._wheelMousePosition = m.mouseEventToContainerPoint(e);
        this._centerPoint = m.getSize()._divideBy(2);
        this._startLatLng = m.containerPointToLatLng(this._centerPoint);
        this._wheelMouseLatLng = m.containerPointToLatLng(this._wheelMousePosition);
        this._moved = false;
        this._zooming = true;
        this._lastWheelTime = performance.now();
        m._stop();
        if (m._panAnim) m._panAnim.stop();
        this._goalZoom = m.getZoom();
        this._prevCenter = m.getCenter();
        this._prevZoom = m.getZoom();
        cancelAnimationFrame(this._zoomAnimationId);
        this._zoomAnimationId = requestAnimationFrame(this._updateWheelZoom.bind(this));
      },
      _onWheeling: function (e) {
        const m = this._map;
        const now = performance.now();
        const dt = Math.max(8, now - (this._lastWheelTime || now));
        this._lastWheelTime = now;
        let deltaPx = e.deltaY;
        if (!deltaPx) return;
        if (e.deltaMode === 1) deltaPx *= 28;
        else if (e.deltaMode === 2) deltaPx *= 200;
        const velocity = Math.abs(deltaPx) / dt;
        const speedMult = velocity > 0.3 ? (1.0 + Math.min(3.0, Math.pow((velocity - 0.3) * 1.5, 1.15))) : 1.0;
        const zoomChange = (deltaPx > 0 ? -1 : 1) * Math.min(Math.abs(deltaPx) * 0.0016, 1.2) * speedMult;
        this._goalZoom = Math.max(m.getMinZoom(), Math.min(m.getMaxZoom(), this._goalZoom + zoomChange));
        this._wheelMousePosition = m.mouseEventToContainerPoint(e);
        this._wheelMouseLatLng = m.containerPointToLatLng(this._wheelMousePosition);
        clearTimeout(this._timeoutId);
        this._timeoutId = setTimeout(() => { this._isWheeling = false; }, 220);
        if (!this._zoomAnimationId) this._zoomAnimationId = requestAnimationFrame(this._updateWheelZoom.bind(this));
        L.DomEvent.preventDefault(e);
        L.DomEvent.stopPropagation(e);
      },
      _computeCenterForZoom: function (zoom) {
        const m = this._map;
        const delta = this._wheelMousePosition && this._centerPoint
          ? this._wheelMousePosition.subtract(this._centerPoint)
          : L.point(0, 0);
        if (delta.x === 0 && delta.y === 0) return this._startLatLng || m.getCenter();
        return m.unproject(m.project(this._wheelMouseLatLng, zoom).subtract(delta), zoom);
      },
      _updateWheelZoom: function () {
        const m = this._map;
        this._zoomAnimationId = null;
        if (!this._prevCenter) {
          this._prevCenter = m.getCenter();
          this._prevZoom = m.getZoom();
        }
        if (!m.getCenter().equals(this._prevCenter, 1e-5) || Math.abs(m.getZoom() - this._prevZoom) > 1e-4) {
          this._isWheeling = false;
          this._zooming = false;
          if (this._moved) {
            this._moved = false;
            m._moveEnd(true);
          }
          return;
        }
        const curZ = m.getZoom();
        const diff = this._goalZoom - curZ;
        if (!this._isWheeling && Math.abs(diff) < 0.005) {
          if (this._moved) {
            m._move(this._computeCenterForZoom(this._goalZoom), this._goalZoom);
            m._moveEnd(true);
            this._moved = false;
          }
          this._zooming = false;
          return;
        }
        let nextZ = Math.abs(diff) < 0.005 ? this._goalZoom : (curZ + diff * 0.22);
        nextZ = Math.round(nextZ * 1000) / 1000;
        if (nextZ === curZ && Math.abs(diff) >= 0.0005) nextZ = this._goalZoom;
        if (nextZ !== curZ) {
          const nextC = this._computeCenterForZoom(nextZ);
          if (!this._moved) {
            m._moveStart(true, false);
            this._moved = true;
          }
          m._move(nextC, nextZ);
          this._prevCenter = m.getCenter();
          this._prevZoom = m.getZoom();
        }
        this._zoomAnimationId = requestAnimationFrame(this._updateWheelZoom.bind(this));
      }
    });
    L.Map.addInitHook('addHandler', 'smoothWheelZoom', L.Map.SmoothWheelZoom);
  }

  // --- Map Initialization ---
  function getRadiusInMeters() {
    return STATE.radiusValue * (UNIT_TO_METERS[STATE.radiusUnit] || 1852.0);
  }

  function getRadiusInMiles() {
    return STATE.radiusValue * (UNIT_TO_MILES[STATE.radiusUnit] || 1.15078);
  }

  function computeEastEdgeLatLng(lat, lng, radiusMeters) {
    const cosLat = Math.max(0.15, Math.cos((lat * Math.PI) / 180));
    return [lat, lng + radiusMeters / (111320 * cosLat)];
  }

  function initMap() {
    const commonOpts = {
      minZoom: 2,
      maxZoom: 20,
      maxNativeZoom: 19,
      keepBuffer: 10,
      updateWhenZooming: true,
      updateWhenIdle: false,
      updateInterval: 35
    };

    const cartoMidnight = L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?key=cb1_272f_1_6642cd2a2abfdf826cc7fc9c', {
      ...commonOpts,
      attribution: '&copy; CARTO &copy; OpenStreetMap'
    });
    const cartoLight = L.tileLayer('https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png?key=cb1_272f_1_6642cd2a2abfdf826cc7fc9c', {
      ...commonOpts,
      attribution: '&copy; CARTO &copy; OpenStreetMap'
    });
    const osm = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      ...commonOpts,
      attribution: '&copy; OpenStreetMap contributors'
    });
    const satellite = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
      ...commonOpts,
      maxNativeZoom: 18,
      attribution: '&copy; Esri, Maxar, Earthstar Geographics'
    });
    const terrainTopo = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}', {
      ...commonOpts,
      maxNativeZoom: 18,
      attribution: '&copy; Esri, USGS, NOAA'
    });
    const terrainHillshadeLayer = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Elevation/World_Hillshade/MapServer/tile/{z}/{y}/{x}', {
      minZoom: 2,
      maxZoom: 20,
      maxNativeZoom: 15,
      opacity: 0.38,
      zIndex: 250,
      attribution: 'Terrain &copy; Esri, USGS, Airbus DS'
    });
    const faaVfrSectional = L.tileLayer('https://tiles.arcgis.com/tiles/ssFJjBXIUyZDrSYZ/arcgis/rest/services/VFR_Sectional/MapServer/tile/{z}/{y}/{x}', {
      minZoom: 3,
      maxZoom: 20,
      maxNativeZoom: 12,
      keepBuffer: 4,
      updateWhenIdle: false,
      updateWhenZooming: true,
      crossOrigin: true,
      attribution: 'FAA Aeronautical Information Services | Esri'
    });

    function createNexradUrl(bucket) {
      return `https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png?t=${bucket}`;
    }

    nexradLayer = L.tileLayer(createNexradUrl(Math.floor(Date.now() / 300000)), {
      minZoom: 2,
      maxZoom: 20,
      maxNativeZoom: 12,
      opacity: 0.52,
      transparent: true,
      zIndex: 350,
      crossOrigin: true,
      attribution: 'NEXRAD &copy; Iowa Environmental Mesonet (IEM)'
    });

    map = L.map('map', {
      center: _initialSavedMapView
        ? [_initialSavedMapView.lat, _initialSavedMapView.lng]
        : [STATE.circleCenter.lat, STATE.circleCenter.lng],
      zoom: _initialSavedMapView ? _initialSavedMapView.zoom : 9,
      minZoom: 2,
      maxZoom: 20,
      layers: [cartoMidnight],
      zoomControl: false,
      preferCanvas: false,
      scrollWheelZoom: false,
      smoothWheelZoom: true,
      smoothSensitivity: 1,
      zoomSnap: 0,
      zoomDelta: 0.5,
      zoomAnimation: true,
      zoomAnimationThreshold: 8
    });

    // Zoom + / - Control
    const CustomZoom = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function (m) {
        const c = L.DomUtil.create('div', 'leaflet-control-zoom leaflet-bar leaflet-control');
        const zin = L.DomUtil.create('a', 'leaflet-control-zoom-in', c);
        zin.href = '#'; zin.title = 'Zoom in'; zin.innerHTML = '+';
        const zout = L.DomUtil.create('a', 'leaflet-control-zoom-out', c);
        zout.href = '#'; zout.title = 'Zoom out'; zout.innerHTML = '&#x2212;';
        L.DomEvent.disableClickPropagation(c);
        L.DomEvent.disableScrollPropagation(c);
        L.DomEvent.on(zin, 'click', (e) => { L.DomEvent.preventDefault(e); m.zoomIn(0.75, { animate: true }); });
        L.DomEvent.on(zout, 'click', (e) => { L.DomEvent.preventDefault(e); m.zoomOut(0.75, { animate: true }); });
        return c;
      }
    });
    new CustomZoom().addTo(map);

    // Dedicated pane for zoomed-out US interior state outlines (above base tiles, below NEXRAD/dots/pills)
    const stateBordersPane = map.createPane('stateBordersPane');
    stateBordersPane.style.zIndex = '260';
    stateBordersPane.style.pointerEvents = 'none';
    stateBordersRenderer = L.svg({ pane: 'stateBordersPane', padding: 0.5 });

    const baseMaps = {
      'Aero Midnight (Dark)': cartoMidnight,
      'FAA VFR Sectional': faaVfrSectional,
      '⛰️ Terrain & Topo': terrainTopo,
      'Aviation VFR (Light)': cartoLight,
      'OpenStreetMap': osm,
      'Satellite Imagery': satellite
    };
    const lightBasemaps = new Set(['FAA VFR Sectional', '⛰️ Terrain & Topo', 'Aviation VFR (Light)', 'OpenStreetMap']);

    L.control.layers(
      baseMaps,
      {
        '⛰️ Terrain Relief': terrainHillshadeLayer,
        '🌧️ NEXRAD Weather Radar': nexradLayer
      },
      { position: 'topright' }
    ).addTo(map);

    map.on('baselayerchange', (e) => {
      STATE.activeBasemapName = (e && e.name) ? e.name : 'Aero Midnight (Dark)';
      STATE.basemapIsLight = Boolean(e && lightBasemaps.has(e.name));
      document.body.classList.toggle('basemap-light', STATE.basemapIsLight);
      redrawAirportCanvas();
      syncStateBordersOverlay();
    });

    // Scale Control & Toggle
    aeroScaleControl = new AeroScaleControl({ position: 'bottomright', maxWidth: 105 }).addTo(map);
    const ScaleToggle = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function () {
        const c = L.DomUtil.create('div', 'leaflet-control-scale-toggle leaflet-bar leaflet-control');
        const btn = L.DomUtil.create('a', 'leaflet-control-scale-btn', c);
        btn.href = '#'; btn.title = 'Toggle Scale (M)'; btn.innerHTML = '📏';
        scaleToggleBtn = btn;
        L.DomEvent.disableClickPropagation(c);
        L.DomEvent.on(btn, 'click', (e) => { L.DomEvent.preventDefault(e); aeroScaleControl.toggle(); });
        return c;
      }
    });
    new ScaleToggle().addTo(map);
    if (window.innerWidth <= 860) aeroScaleControl.collapse();
    else scaleToggleBtn?.classList.add('active');

    // NEXRAD Quick Toggle
    function syncNexrad(active, toast = false) {
      isNexradEnabled = Boolean(active);
      nexradToggleBtn?.classList.toggle('active', isNexradEnabled);
      if (nexradRefreshTimer) { clearInterval(nexradRefreshTimer); nexradRefreshTimer = null; }
      if (isNexradEnabled) {
        nexradRefreshTimer = setInterval(() => {
          if (nexradLayer && map && map.hasLayer(nexradLayer)) {
            nexradLayer.setUrl(createNexradUrl(Math.floor(Date.now() / 300000)));
          }
        }, 300000);
        if (toast) showToast('🌧️ Live NEXRAD Weather Radar enabled');
      } else if (toast) {
        showToast('🌤️ NEXRAD Weather Radar hidden');
      }
    }

    map.on('overlayadd', (e) => { if (e.layer === nexradLayer) { nexradLayer.setUrl(createNexradUrl(Math.floor(Date.now() / 300000))); syncNexrad(true, true); } });
    map.on('overlayremove', (e) => { if (e.layer === nexradLayer) syncNexrad(false, true); });

    const NexradToggle = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function (m) {
        const c = L.DomUtil.create('div', 'leaflet-control-nexrad-toggle leaflet-bar leaflet-control');
        const btn = L.DomUtil.create('a', 'leaflet-control-nexrad-btn', c);
        btn.href = '#'; btn.id = 'btn-nexrad-toggle'; btn.title = 'Toggle NEXRAD Radar (W)'; btn.innerHTML = '🌧️';
        nexradToggleBtn = btn;
        L.DomEvent.disableClickPropagation(c);
        L.DomEvent.on(btn, 'click', (e) => {
          L.DomEvent.preventDefault(e);
          if (m.hasLayer(nexradLayer)) m.removeLayer(nexradLayer);
          else { nexradLayer.setUrl(createNexradUrl(Math.floor(Date.now() / 300000))); m.addLayer(nexradLayer); }
        });
        return c;
      }
    });
    new NexradToggle().addTo(map);

    const LocateMeControl = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function (m) {
        const c = L.DomUtil.create('div', 'leaflet-control-locate-toggle leaflet-bar leaflet-control');
        const btn = L.DomUtil.create('a', 'leaflet-control-locate-btn', c);
        btn.href = '#';
        btn.id = 'btn-locate-me';
        btn.setAttribute('role', 'button');
        btn.setAttribute('aria-label', 'Locate Me — center on GPS and nearest airport');
        btn.title = 'Locate Me — Center on GPS & Nearest Airport';
        btn.innerHTML = '📍';
        locateMeBtn = btn;
        L.DomEvent.disableClickPropagation(c);
        L.DomEvent.disableScrollPropagation(c);
        L.DomEvent.on(btn, 'click', (e) => {
          L.DomEvent.stop(e);
          locateUserOnMap(m);
        });
        return c;
      }
    });
    new LocateMeControl().addTo(map);

    corridorLayerGroup = L.layerGroup().addTo(map);
    suaLayerGroup = L.layerGroup().addTo(map);
    routeLayerGroup = L.layerGroup().addTo(map);
    routeDragPreviewLayerGroup = L.layerGroup().addTo(map);
    routeDragLayerGroup = L.layerGroup().addTo(map);
    markersLayerGroup = L.layerGroup().addTo(map);

    // Optional Range / Scan Ring Circle + Draggable Center & Resize Handle
    radiusCircle = L.circle([STATE.circleCenter.lat, STATE.circleCenter.lng], {
      radius: getRadiusInMeters(),
      color: '#38bdf8',
      weight: 2,
      opacity: 0.78,
      dashArray: '6, 6',
      fillColor: '#0284c7',
      fillOpacity: 0.08,
      interactive: false
    }).addTo(map);

    const reticleIcon = L.divIcon({
      className: 'center-reticle',
      html: `<div class="radar-center-handle" title="Drag crosshair to move Scan Ring">
        <div style="position:absolute;top:50%;left:-5px;width:32px;height:1.5px;background:#38bdf8;transform:translateY(-50%);pointer-events:none;"></div>
        <div style="position:absolute;left:50%;top:-5px;height:32px;width:1.5px;background:#38bdf8;transform:translateX(-50%);pointer-events:none;"></div>
        <div style="position:absolute;top:50%;left:50%;width:5px;height:5px;background:#fff;border-radius:50%;transform:translate(-50%,-50%);pointer-events:none;"></div>
      </div>`,
      iconSize: [0, 0]
    });

    centerReticleMarker = L.marker([STATE.circleCenter.lat, STATE.circleCenter.lng], {
      icon: reticleIcon,
      interactive: true,
      draggable: true,
      zIndexOffset: 9200
    }).addTo(map);

    centerReticleMarker.on('dragstart', () => { isHandleDragging = true; hideHoverTooltip(); });
    centerReticleMarker.on('drag', (e) => {
      const ll = e.target.getLatLng();
      STATE.circleCenter = { lat: ll.lat, lng: ll.lng };
      radiusCircle.setLatLng([ll.lat, ll.lng]);
      updateRadiusResizeHandle();
      updateOriginVectorLine();
      if (!handleDragRaf) {
        handleDragRaf = requestAnimationFrame(() => {
          handleDragRaf = null;
          updateNearbyScopeAndList();
          updateVisiblePillMarkers();
        });
      }
    });
    centerReticleMarker.on('dragend', (e) => {
      const ll = e.target.getLatLng();
      isHandleDragging = false;
      lastHandleDragEndAt = Date.now();
      STATE.circleCenter = { lat: ll.lat, lng: ll.lng };
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
    });

    const resizeIcon = L.divIcon({
      className: 'radar-resize-div-icon',
      html: `<div class="radar-resize-handle" title="Drag to resize Scan Ring">↔ ${STATE.radiusValue} ${STATE.radiusUnit}</div>`,
      iconSize: [0, 0]
    });

    radiusResizeMarker = L.marker(
      computeEastEdgeLatLng(STATE.circleCenter.lat, STATE.circleCenter.lng, getRadiusInMeters()),
      { icon: resizeIcon, interactive: true, draggable: true, zIndexOffset: 9200 }
    ).addTo(map);

    radiusResizeMarker.on('dragstart', () => { isHandleDragging = true; isResizeDragging = true; hideHoverTooltip(); });
    radiusResizeMarker.on('drag', (e) => {
      const ll = e.target.getLatLng();
      const distMi = haversineMiles(STATE.circleCenter.lat, STATE.circleCenter.lng, ll.lat, ll.lng);
      const raw = distMi / (UNIT_TO_MILES[STATE.radiusUnit] || 1.15078);
      const clamped = Math.max(10, Math.min(500, Math.round(raw / 5) * 5));
      STATE.radiusValue = clamped;
      radiusCircle.setRadius(getRadiusInMeters());
      const sliderEl = document.getElementById('radius-slider');
      if (sliderEl) sliderEl.value = clamped;
      const numEl = document.getElementById('radius-display-num');
      if (numEl) numEl.textContent = clamped;
      const hEl = document.querySelector('.radar-resize-handle');
      if (hEl) hEl.textContent = `↔ ${clamped} ${STATE.radiusUnit}`;
      if (!handleDragRaf) {
        handleDragRaf = requestAnimationFrame(() => {
          handleDragRaf = null;
          updateNearbyScopeAndList();
          updateVisiblePillMarkers();
        });
      }
    });
    radiusResizeMarker.on('dragend', () => {
      isHandleDragging = false;
      isResizeDragging = false;
      lastHandleDragEndAt = Date.now();
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
    });

    // Origin Vector Line (subtle dashed course when Ring is moved off Home Base)
    originVectorLine = L.polyline([], {
      color: '#818cf8',
      weight: 2,
      opacity: 0.85,
      dashArray: '5, 6',
      interactive: false
    }).addTo(map);

    originVectorLabel = L.marker([0, 0], {
      icon: L.divIcon({ className: 'custom-vector-label-div-icon', html: '', iconSize: [0, 0] }),
      interactive: false,
      zIndexOffset: 8500
    }).addTo(map);

    initAirportCanvas();
    setupMapEvents();
    updateRingVisuals();
    syncStateBordersOverlay();
    _mapReadyForPersist = true;
  }

  // --- Seamless Zoomed-Out US State Borders Overlay ---
  // CARTO Dark Matter & Voyager omit interior US state borders at tile zoom <= 6 and draw dashed
  // borders starting at zoom 7+. This renders a lightweight local GeoJSON (interior borders only,
  // zero duplicate edges) below NEXRAD/dots/pills and hands off cleanly at the zoom 6/7 boundary.
  function getStateBordersConfig() {
    if (!map) return { visible: false, key: 'hidden' };
    const tileZoom = Math.round(map.getZoom());
    const bm = STATE.activeBasemapName || 'Aero Midnight (Dark)';
    if (bm === 'Aero Midnight (Dark)') {
      if (tileZoom > 6) return { visible: false, key: 'hidden' };
      const weight = tileZoom <= 4 ? 0.9 : 1.1;
      const opacity = tileZoom <= 4 ? 0.48 : 0.58;
      return {
        visible: true,
        key: `dark:${weight}:${opacity}`,
        style: { color: '#64748b', weight, opacity, dashArray: '4 4', lineCap: 'butt', lineJoin: 'round', fill: false }
      };
    }
    if (bm === 'Satellite Imagery') {
      if (tileZoom > 7) return { visible: false, key: 'hidden' };
      const weight = tileZoom <= 4 ? 0.9 : 1.1;
      const opacity = tileZoom <= 4 ? 0.42 : 0.5;
      return {
        visible: true,
        key: `sat:${weight}:${opacity}`,
        style: { color: '#cbd5e1', weight, opacity, dashArray: '4 4', lineCap: 'butt', lineJoin: 'round', fill: false }
      };
    }
    if (bm === 'Aviation VFR (Light)') {
      if (tileZoom > 6) return { visible: false, key: 'hidden' };
      const weight = tileZoom <= 4 ? 0.85 : 1.0;
      const opacity = tileZoom <= 4 ? 0.32 : 0.4;
      return {
        visible: true,
        key: `light:${weight}:${opacity}`,
        style: { color: '#475569', weight, opacity, dashArray: '4 4', lineCap: 'butt', lineJoin: 'round', fill: false }
      };
    }
    return { visible: false, key: 'hidden' };
  }

  function ensureStateBordersLoaded() {
    if (stateBordersLoaded || stateBordersLoading) return;
    stateBordersLoading = true;
    Promise.all([
      fetch('/static/data/us-state-borders.json?v=4.15.0', { credentials: 'omit' }).then((res) => (res.ok ? res.json() : null)).catch(() => null),
      fetch('/static/data/ca-province-borders.json?v=4.15.0', { credentials: 'omit' }).then((res) => (res.ok ? res.json() : null)).catch(() => null)
    ])
      .then(([usGeo, caGeo]) => {
        stateBordersLoading = false;
        const features = [];
        if (usGeo) features.push(usGeo);
        if (caGeo) features.push(caGeo);
        if (features.length === 0 || !map) return;
        const combined = { type: 'FeatureCollection', features };
        const cfg = getStateBordersConfig();
        stateBordersLayer = L.geoJSON(combined, {
          pane: 'stateBordersPane',
          renderer: stateBordersRenderer,
          interactive: false,
          style: () => (cfg.style || { color: '#64748b', weight: 1.1, opacity: 0.55, dashArray: '4 4', fill: false })
        });
        stateBordersLoaded = true;
        stateBordersStyleKey = '';
        syncStateBordersOverlay();
      })
      .catch(() => {
        stateBordersLoading = false;
      });
  }

  function syncStateBordersOverlay() {
    if (!map) return;
    const cfg = getStateBordersConfig();
    if (!cfg.visible) {
      if (stateBordersLayer && map.hasLayer(stateBordersLayer)) {
        map.removeLayer(stateBordersLayer);
      }
      stateBordersStyleKey = 'hidden';
      return;
    }
    if (!stateBordersLoaded) {
      ensureStateBordersLoaded();
      return;
    }
    if (!stateBordersLayer) return;
    if (!map.hasLayer(stateBordersLayer)) {
      stateBordersLayer.addTo(map);
    }
    if (stateBordersStyleKey !== cfg.key) {
      stateBordersLayer.setStyle(cfg.style);
      stateBordersStyleKey = cfg.key;
    }
  }

  // --- 60 FPS Cached Airport Dots Canvas ---
  function initAirportCanvas() {
    if (airportCanvasEl) return;
    airportCanvasEl = L.DomUtil.create('canvas', 'airport-dots-canvas leaflet-zoom-animated');
    airportCanvasEl.style.position = 'absolute';
    airportCanvasEl.style.pointerEvents = 'none';
    airportCanvasEl.style.zIndex = '450';
    map.getPanes().overlayPane.appendChild(airportCanvasEl);
    airportCanvasCtx = airportCanvasEl.getContext('2d');

    // Draw synchronously on 'move' (when not in a CSS zoomanim) so the canvas stays locked
    // to the exact same paint frame as map tiles during SmoothWheelZoom and drag panning.
    map.on('move', () => {
      if (!map._animatingZoom) redrawAirportCanvas();
    });
    map.on('zoomanim', (e) => {
      if (!airportCanvasEl || !canvasOriginLatLng || canvasZoom === null || !e) return;
      const scale = map.getZoomScale(e.zoom, canvasZoom);
      const offset = map._latLngToNewLayerPoint(canvasOriginLatLng, e.zoom, e.center);
      L.DomUtil.setTransform(airportCanvasEl, offset, scale);
    });
    map.on('zoom', () => {
      if (!map._animatingZoom) syncStateBordersOverlay();
    });
    map.on('moveend zoomend', () => {
      if (radiusCircle && radiusCircle._renderer && !map._animatingZoom) {
        if (typeof radiusCircle._renderer._reset === 'function') radiusCircle._renderer._reset();
        else if (typeof radiusCircle._renderer._update === 'function') radiusCircle._renderer._update();
      }
      syncStateBordersOverlay();
      if (!STATE.ringEnabled) updateNearbyScopeAndList();
      updateVisiblePillMarkers();
    });
    map.on('resize viewreset', () => {
      updateVisiblePillMarkers();
    });
  }

  function redrawAirportCanvas() {
    if (!airportCanvasCtx || !map || map._animatingZoom || STATE.airports.length === 0) return;
    const size = map.getSize();
    const dpr = window.devicePixelRatio || 1;
    const bounds = map.getBounds();
    const topLeft = map.containerPointToLayerPoint([0, 0]);
    canvasOriginLatLng = map.layerPointToLatLng(topLeft);
    canvasZoom = map.getZoom();

    L.DomUtil.setTransform(airportCanvasEl, topLeft, 1);

    const w = Math.round(size.x * dpr);
    const h = Math.round(size.y * dpr);
    if (airportCanvasEl.width !== w || airportCanvasEl.height !== h) {
      airportCanvasEl.width = w;
      airportCanvasEl.height = h;
      airportCanvasEl.style.width = size.x + 'px';
      airportCanvasEl.style.height = size.y + 'px';
    }

    const ctx = airportCanvasCtx;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, size.x, size.y);

    const padLat = (bounds.getNorth() - bounds.getSouth()) * 0.12;
    const padLon = (bounds.getEast() - bounds.getWest()) * 0.12;
    const minLat = bounds.getSouth() - padLat;
    const maxLat = bounds.getNorth() + padLat;
    const minLon = bounds.getWest() - padLon;
    const maxLon = bounds.getEast() + padLon;

    const zoom = map.getZoom();
    const baseR = Math.max(1.8, Math.min(4.8, 0.42 * zoom));
    const haloStroke = STATE.basemapIsLight ? '#090d16' : 'rgba(9, 13, 22, 0.92)';
    const onlyPrivateTier = STATE.selectedPriceTier === 'private';

    if (!onlyPrivateTier) {
      for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      if (apt.lat < minLat || apt.lat > maxLat || apt.lon < minLon || apt.lon > maxLon) continue;
      if (STATE.markers.has(apt.icao)) continue;

      const r = apt._render;
      if (!r || !r.visible) continue;

      const pt = map.latLngToLayerPoint([apt.lat, apt.lon]);
      const x = pt.x - topLeft.x;
      const y = pt.y - topLeft.y;
      if (x < -12 || x > size.x + 12 || y < -12 || y > size.y + 12) continue;

      if (r.fuelInfo && !r.isStale) {
        // High-contrast 1.5px dark halo so dots stay sharp over VFR Sectionals & NEXRAD
        ctx.beginPath();
        ctx.arc(x, y, baseR + 1.5, 0, Math.PI * 2);
        ctx.fillStyle = haloStroke;
        ctx.globalAlpha = 0.88;
        ctx.fill();

        ctx.beginPath();
        ctx.arc(x, y, baseR, 0, Math.PI * 2);
        ctx.fillStyle = r.color;
        ctx.globalAlpha = 0.96;
        ctx.fill();
      } else if (r.fuelInfo && r.isStale) {
        ctx.beginPath();
        ctx.arc(x, y, baseR + 1.2, 0, Math.PI * 2);
        ctx.fillStyle = '#0f172a';
        ctx.globalAlpha = 0.88;
        ctx.fill();

        ctx.beginPath();
        ctx.arc(x, y, baseR + 0.6, 0, Math.PI * 2);
        ctx.strokeStyle = '#94a3b8';
        ctx.lineWidth = 1.5;
        ctx.globalAlpha = 0.9;
        ctx.stroke();
      } else if (r.isNoFuel) {
        const explicitNoFuel = STATE.selectedPriceTier === 'no-fuel';
        if (!explicitNoFuel && zoom < 7) continue;
        const dotR = explicitNoFuel ? Math.max(2.6, baseR) : Math.max(1.8, baseR - 0.4);
        if (explicitNoFuel) {
          ctx.beginPath();
          ctx.arc(x, y, dotR + 1.4, 0, Math.PI * 2);
          ctx.fillStyle = haloStroke;
          ctx.globalAlpha = 0.85;
          ctx.fill();
        }
        ctx.beginPath();
        ctx.arc(x, y, dotR, 0, Math.PI * 2);
        ctx.fillStyle = explicitNoFuel ? '#334155' : '#475569';
        ctx.globalAlpha = explicitNoFuel ? 0.94 : (zoom >= 10 ? 0.85 : 0.55);
        ctx.fill();
        ctx.strokeStyle = '#fb7185';
        ctx.lineWidth = explicitNoFuel ? 1.5 : 1.1;
        ctx.stroke();
      } else {
        // Unknown fuel status airport: clearly legible at all zoom levels (especially across Canada)
        const explicitUnpriced = STATE.selectedPriceTier === 'unpriced';
        const isCanadaUnpriced = apt.country === 'CA';
        const dotR = explicitUnpriced
          ? Math.max(2.8, baseR + 0.2)
          : (isCanadaUnpriced ? Math.max(2.1, baseR - 0.2) : Math.max(1.8, baseR - 0.4));
        if (explicitUnpriced || (isCanadaUnpriced && zoom >= 4)) {
          ctx.beginPath();
          ctx.arc(x, y, dotR + (explicitUnpriced ? 1.4 : 1.0), 0, Math.PI * 2);
          ctx.fillStyle = haloStroke;
          ctx.globalAlpha = explicitUnpriced ? 0.85 : 0.72;
          ctx.fill();
        }
        ctx.beginPath();
        ctx.arc(x, y, dotR, 0, Math.PI * 2);
        ctx.fillStyle = (explicitUnpriced || isCanadaUnpriced)
          ? (STATE.basemapIsLight ? '#334155' : '#cbd5e1')
          : (STATE.basemapIsLight ? '#334155' : '#94a3b8');
        ctx.globalAlpha = explicitUnpriced
          ? 0.94
          : (isCanadaUnpriced ? (zoom >= 8 ? 0.86 : 0.74) : (zoom >= 10 ? 0.72 : 0.48));
        ctx.fill();
      }
    }
    }

    // Purple dots for Private-use airports & airparks:
    // - Fueled private airparks appear at ALL zoom levels when Private toggle is ON
    // - Unpriced private airparks appear at regional zoom >= 8 (or all zooms when Private tier is filtered)
    const showAnyPrivateDots = onlyPrivateTier || STATE.showPrivateFueledOnMap;
    if (showAnyPrivateDots && STATE.privateIndexAirports.length > 0) {
      const privR = onlyPrivateTier ? Math.max(2.6, baseR) : Math.max(2.1, baseR - 0.35);
      for (let i = 0; i < STATE.privateIndexAirports.length; i++) {
        const apt = STATE.privateIndexAirports[i];
        if (!apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') continue;
        if (apt.lat < minLat || apt.lat > maxLat || apt.lon < minLon || apt.lon > maxLon) continue;
        if (STATE.markers.has(apt.icao)) continue;

        const hasFuel = Boolean(
          (typeof apt.best_price === 'number' && apt.best_price > 0) ||
          (apt._render && apt._render.fuelInfo)
        );
        if (!onlyPrivateTier && !hasFuel && zoom < 8) continue;
        if (!onlyPrivateTier && !privateAirportMatchesRunwayFilter(apt)) continue;

        const pt = map.latLngToLayerPoint([apt.lat, apt.lon]);
        const x = pt.x - topLeft.x;
        const y = pt.y - topLeft.y;
        if (x < -12 || x > size.x + 12 || y < -12 || y > size.y + 12) continue;

        ctx.beginPath();
        ctx.arc(x, y, privR + (hasFuel ? 1.6 : 1.1), 0, Math.PI * 2);
        ctx.fillStyle = hasFuel ? '#e9d5ff' : haloStroke;
        ctx.globalAlpha = hasFuel ? 0.92 : 0.80;
        ctx.fill();

        ctx.beginPath();
        ctx.arc(x, y, privR, 0, Math.PI * 2);
        ctx.fillStyle = '#a855f7';
        ctx.globalAlpha = (onlyPrivateTier || hasFuel) ? 0.95 : (zoom >= 10 ? 0.90 : 0.72);
        ctx.fill();
      }
    }

    // Optional overlay: Private-use airparks with reported fuel (fallback if index not yet loaded)
    if (STATE.showPrivateFueledOnMap && STATE.privateFueledAirports.length > 0 && !STATE.privateIndexLoaded) {
      for (let i = 0; i < STATE.privateFueledAirports.length; i++) {
        const apt = STATE.privateFueledAirports[i];
        if (!apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') continue;
        if (apt.lat < minLat || apt.lat > maxLat || apt.lon < minLon || apt.lon > maxLon) continue;
        if (STATE.markers.has(apt.icao)) continue;

        const r = apt._render;
        if (!r || !r.visible || !r.fuelInfo) continue;

        const pt = map.latLngToLayerPoint([apt.lat, apt.lon]);
        const x = pt.x - topLeft.x;
        const y = pt.y - topLeft.y;
        if (x < -12 || x > size.x + 12 || y < -12 || y > size.y + 12) continue;

        ctx.beginPath();
        ctx.arc(x, y, baseR + 1.8, 0, Math.PI * 2);
        ctx.fillStyle = '#f59e0b';
        ctx.globalAlpha = 0.85;
        ctx.fill();

        ctx.beginPath();
        ctx.arc(x, y, baseR, 0, Math.PI * 2);
        ctx.fillStyle = r.isStale ? '#94a3b8' : r.color;
        ctx.globalAlpha = 0.96;
        ctx.fill();
      }
    }
    ctx.globalAlpha = 1.0;
  }

  // --- Viewport-First Zoom-Adaptive Pills with 2D Rectangular AABB Collision ---
  function getRouteStopMap() {
    const m = new Map();
    if (!STATE.activeRoute || !Array.isArray(STATE.activeRoute.stops)) return m;
    const stops = STATE.activeRoute.stops;
    for (let i = 0; i < stops.length; i++) {
      const s = stops[i];
      const code = (s.airport_code || '').toUpperCase().trim();
      if (!code) continue;
      const isFirst = i === 0;
      const isLast = i === stops.length - 1;
      const info = {
        index: i,
        isFirst,
        isLast,
        label: isFirst ? '🛫 START' : (isLast ? '🛬 END' : `⛽ STOP ${i}`),
        stop: s
      };
      m.set(code, info);
      if (code.startsWith('K') && code.length === 4) m.set(code.slice(1), info);
      else if (code.length === 3) m.set('K' + code, info);
    }
    return m;
  }

  function estimatePillBox(screenPt, mode, textLen, hasRibbon, extraPad = 0) {
    const charW = mode === 'compact' ? 6.4 : 6.8;
    const w = Math.max(46, Math.round(textLen * charW + 18));
    const h = (mode === 'compact' ? 21 : 25) + (hasRibbon ? 18 : 0);
    return {
      x1: screenPt.x - w / 2 - 4 - extraPad,
      x2: screenPt.x + w / 2 + 4 + extraPad,
      y1: screenPt.y - h - 6 - extraPad,
      y2: screenPt.y + 4 + extraPad
    };
  }

  function boxesOverlap(a, b) {
    return a.x1 < b.x2 && a.x2 > b.x1 && a.y1 < b.y2 && a.y2 > b.y1;
  }

  function buildPillMarkerHtml(apt, opts) {
    const { mode, routeInfo, corridorAlt, isOrigin, isLowest, isSelected } = opts;
    const r = apt._render || {};
    const ident = apt.faa || apt.icao;
    const escIdent = escHtml(ident);
    const isPrivate = isPrivateAirport(apt);
    const privTag = isPrivate ? '<span class="pill-private-tag" title="Private-use airport (PPR)">P</span>' : '';
    const isSimulated = Boolean(
      r.fuelInfo?.isSimulated ||
      (routeInfo && routeInfo.stop && routeInfo.stop.price_simulated) ||
      (corridorAlt && corridorAlt.price_simulated)
    );
    const whatIfIcon = isSimulated ? '<span class="badge-whatif-icon" title="Simulated What-If price">🧪</span>' : '';

    let ribbonHtml = '';
    if (routeInfo) {
      ribbonHtml = `<div class="marker-ribbon is-route">${escHtml(routeInfo.label)}</div>`;
    } else if (isOrigin) {
      ribbonHtml = `<div class="marker-ribbon is-origin">🛫 HOME</div>`;
    } else if (isLowest) {
      ribbonHtml = `<div class="marker-ribbon is-best">🏆 BEST</div>`;
    }

    let badgeInner = '';
    let pillSizeClass = mode === 'compact' ? 'pill-compact' : (mode === 'full' ? 'pill-full' : '');

    if (corridorAlt && !routeInfo) {
      const pVal = typeof corridorAlt.price_num === 'number' ? formatPumpPrice(corridorAlt.price_num, { compact: true }) : '';
      const dCost = typeof corridorAlt.delta_cost_usd === 'number' ? corridorAlt.delta_cost_usd : null;
      const dStr = dCost !== null
        ? (dCost < -0.5 ? `-$${Math.abs(dCost).toFixed(0)}` : `+$${Math.abs(dCost).toFixed(0)}`)
        : '';
      const dCls = dCost !== null && dCost < -0.5 ? 'is-save' : 'is-more';
      badgeInner = `
        ${privTag}
        ${whatIfIcon}
        <span class="badge-code">${escIdent}</span>
        ${pVal ? `<span class="badge-price">${escHtml(pVal)}</span>` : ''}
        ${dStr ? `<span class="corridor-delta-tag ${dCls}">${escHtml(dStr)}</span>` : ''}
      `;
    } else if (r.fuelInfo) {
      const useEff = Boolean(STATE.showEffPriceOnMap && STATE.originAirport && typeof r.effPrice === 'number');
      const displayPrice = useEff ? r.effPrice : r.price;
      const priceText = formatPumpPrice(displayPrice, { compact: true, fuelInfo: useEff ? null : r.fuelInfo });
      const staleIcon = r.isStale ? '<span class="badge-stale-icon" title="Quote >30 days old">🕒</span>' : '';
      const confTick = (!r.isStale && !isSimulated && r.isConfirmed) ? '<span class="badge-confirm-tick" title="Pilot confirmed">✓</span>' : '';
      const discDot = (!isSimulated && r.fuelInfo.discountLabel)
        ? `<span class="badge-discount-dot" title="Personal discount applied: ${escHtml(r.fuelInfo.discountLabel)}">🏷️</span>`
        : '';
      const svcPip = isSimulated
        ? ''
        : (r.isSelfServe
          ? '<span class="badge-svc-pip is-ss" title="Self-Serve">S</span>'
          : '<span class="badge-svc-pip" title="Full-Serve">F</span>');

      if (mode === 'compact') {
        badgeInner = `${privTag}${whatIfIcon}${discDot}<span class="badge-price">${escHtml(priceText)}</span>${staleIcon}`;
      } else if (mode === 'code-price') {
        badgeInner = `${privTag}${whatIfIcon}${discDot}<span class="badge-code">${escIdent}</span><span class="badge-price">${escHtml(priceText)}</span>${useEff ? '<span class="badge-eff-tag">eff</span>' : ''}${staleIcon}`;
      } else if (mode === 'standard') {
        badgeInner = `${privTag}${whatIfIcon}${discDot}<span class="badge-code">${escIdent}</span><span class="badge-price">${escHtml(priceText)}</span>${useEff ? '<span class="badge-eff-tag">eff</span>' : ''}${svcPip}${confTick}${staleIcon}`;
      } else {
        const svcFull = isSimulated ? '' : `<span class="badge-svc-pip ${r.isSelfServe ? 'is-ss' : ''}">${r.isSelfServe ? 'SS' : 'FS'}</span>`;
        badgeInner = `${privTag}${whatIfIcon}${discDot}<span class="badge-code">${escIdent}</span><span class="badge-price">${escHtml(priceText)}</span>${useEff ? '<span class="badge-eff-tag">eff</span>' : ''}${svcFull}${confTick}${staleIcon}`;
      }
    } else if (routeInfo && routeInfo.stop && typeof routeInfo.stop.price_num === 'number') {
      badgeInner = `${privTag}${whatIfIcon}<span class="badge-code">${escIdent}</span><span class="badge-price">${escHtml(formatPumpPrice(routeInfo.stop.price_num, { compact: true }))}</span>`;
    } else if (r.isNoFuel) {
      badgeInner = `${privTag}<span class="badge-code">${escIdent}</span>`;
    } else {
      badgeInner = `${privTag}<span class="badge-code">${escIdent}</span>`;
    }

    const classes = [
      'airport-marker-container',
      r.tierClass || 'tier-ident',
      isPrivate ? 'is-private-pill' : '',
      isSimulated ? 'is-whatif-pill' : '',
      (!isSimulated && r.fuelInfo?.discountLabel) ? 'is-discounted-pill' : '',
      isOrigin ? 'is-origin' : '',
      isLowest ? 'is-lowest' : '',
      isSelected ? 'is-selected' : '',
      routeInfo ? 'is-route-waypoint' : '',
      (corridorAlt && !routeInfo) ? 'is-corridor-alt' : ''
    ].filter(Boolean).join(' ');

    return `
      <div class="${classes}" id="marker-${escHtml(apt.icao)}">
        ${ribbonHtml}
        <div class="fuel-price-badge ${pillSizeClass}">${badgeInner}</div>
        <div class="marker-dot"></div>
      </div>
    `;
  }

  function updateVisiblePillMarkers() {
    if (!map || !markersLayerGroup) return;

    const zoom = map.getZoom();
    const bounds = map.getBounds().pad(0.08);
    const routeStopMap = getRouteStopMap();
    const selIcao = STATE.selectedAirport ? (STATE.selectedAirport.icao || '').toUpperCase().trim() : null;
    const lowestIcao = STATE.lowestAirport ? (STATE.lowestAirport.icao || '').toUpperCase().trim() : null;
    const originIcao = STATE.originAirport ? (STATE.originAirport.icao || '').toUpperCase().trim() : null;
    const destIcao = STATE.destinationAirport ? (STATE.destinationAirport.icao || '').toUpperCase().trim() : null;

    // Determine zoom-adaptive pill mode, budget, and world-anchored geographic region cells
    // Fixed lat/lon cells guarantee an even regional spread at low/mid zoom without pan-flicker
    let mode = 'standard';
    let budget = 72;
    let cellLat = 0;
    let cellLon = 0;
    let extraPad = 0;
    if (zoom <= 5.2) {
      mode = 'compact';
      budget = 80;
      cellLat = 3.0;
      cellLon = 4.2;
      extraPad = 14;
    } else if (zoom <= 7.2) {
      mode = 'code-price';
      budget = 70;
      cellLat = 1.8;
      cellLon = 2.4;
      extraPad = 10;
    } else if (zoom <= 9.2) {
      mode = 'standard';
      budget = 76;
      cellLat = 0.65;
      cellLon = 0.85;
      extraPad = 4;
    } else {
      mode = 'full';
      budget = 95;
    }

    const placedBoxes = [];
    const accepted = new Map(); // icao -> { apt, opts, zIndex }

    function tryPlace(apt, opts, force = false, padOverride = null) {
      if (!apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') return false;
      const key = apt.icao;
      if (accepted.has(key)) return false;

      const screenPt = map.latLngToContainerPoint([apt.lat, apt.lon]);
      const hasRibbon = Boolean(opts.routeInfo || opts.isOrigin || opts.isLowest);
      const identLen = (apt.faa || apt.icao || '').length;
      const textLen = opts.mode === 'compact' ? 6 : (opts.mode === 'code-price' ? identLen + 7 : identLen + 11);
      const pad = padOverride !== null ? padOverride : (force ? 0 : extraPad);
      const box = estimatePillBox(screenPt, opts.mode, textLen, hasRibbon, pad);

      if (!force) {
        for (let i = 0; i < placedBoxes.length; i++) {
          if (boxesOverlap(box, placedBoxes[i])) return false;
        }
      }
      placedBoxes.push(box);
      accepted.set(key, { apt, opts });
      return true;
    }

    // Priority 0: Always-pinned anchors (Route Stops, Selected, Origin, Destination, Best Deal)
    if (STATE.activeRoute && Array.isArray(STATE.activeRoute.stops)) {
      for (const s of STATE.activeRoute.stops) {
        const code = (s.airport_code || '').toUpperCase().trim();
        const apt = lookupAirportByCode(code);
        if (apt) {
          const ri = routeStopMap.get(code);
          tryPlace(apt, {
            mode: 'standard',
            routeInfo: ri,
            corridorAlt: null,
            isOrigin: code === originIcao,
            isLowest: false,
            isSelected: apt.icao === selIcao,
            zIndex: 12000
          }, true);
        }
      }
    }

    if (selIcao) {
      const selApt = lookupAirportByCode(selIcao) || STATE.selectedAirport;
      if (selApt && typeof selApt.lat === 'number' && typeof selApt.lon === 'number' && bounds.contains([selApt.lat, selApt.lon])) {
        tryPlace(selApt, {
          mode: 'full',
          routeInfo: routeStopMap.get(selIcao) || null,
          corridorAlt: STATE.corridorCandidateMap.get(selIcao) || null,
          isOrigin: selIcao === originIcao,
          isLowest: selIcao === lowestIcao,
          isSelected: true,
          zIndex: 13000
        }, true);
      }
    }

    if (originIcao) {
      const oApt = lookupAirportByCode(originIcao) || STATE.originAirport;
      if (oApt && typeof oApt.lat === 'number' && typeof oApt.lon === 'number' && bounds.contains([oApt.lat, oApt.lon])) {
        tryPlace(oApt, {
          mode: 'standard',
          routeInfo: routeStopMap.get(originIcao) || null,
          corridorAlt: null,
          isOrigin: true,
          isLowest: originIcao === lowestIcao,
          isSelected: originIcao === selIcao,
          zIndex: 11500
        }, true);
      }
    }

    if (destIcao) {
      const dApt = lookupAirportByCode(destIcao) || STATE.destinationAirport;
      if (dApt && typeof dApt.lat === 'number' && typeof dApt.lon === 'number' && bounds.contains([dApt.lat, dApt.lon])) {
        tryPlace(dApt, {
          mode: 'standard',
          routeInfo: routeStopMap.get(destIcao) || null,
          corridorAlt: null,
          isOrigin: false,
          isLowest: false,
          isSelected: destIcao === selIcao,
          zIndex: 11200
        }, true);
      }
    }

    if (lowestIcao) {
      const lApt = lookupAirportByCode(lowestIcao);
      if (lApt && bounds.contains([lApt.lat, lApt.lon])) {
        tryPlace(lApt, {
          mode: 'standard',
          routeInfo: null,
          corridorAlt: null,
          isOrigin: lowestIcao === originIcao,
          isLowest: true,
          isSelected: lowestIcao === selIcao,
          zIndex: 11000
        }, true);
      }
    }

    // Priority 0b: Always display simulated What-If airports within viewport
    if (STATE.whatIfMode) {
      const wiCodes = Object.keys(STATE.whatIfPrices);
      for (let i = 0; i < wiCodes.length; i++) {
        const wiApt = lookupAirportByCode(wiCodes[i]);
        if (wiApt && typeof wiApt.lat === 'number' && typeof wiApt.lon === 'number' && bounds.contains([wiApt.lat, wiApt.lon])) {
          const wiIcao = (wiApt.icao || '').toUpperCase().trim();
          tryPlace(wiApt, {
            mode: 'standard',
            routeInfo: routeStopMap.get(wiIcao) || null,
            corridorAlt: STATE.corridorCandidateMap.get(wiIcao) || null,
            isOrigin: wiIcao === originIcao,
            isLowest: wiIcao === lowestIcao,
            isSelected: wiIcao === selIcao,
            zIndex: 11800
          }, true);
        }
      }
    }

    // Priority 1: Corridor Alternate Candidates (when route active)
    if (STATE.activeRoute && STATE.corridorCandidateMap.size > 0) {
      for (const [cIcao, cand] of STATE.corridorCandidateMap.entries()) {
        if (accepted.size >= budget + 15) break;
        const cApt = lookupAirportByCode(cIcao);
        if (!cApt || !bounds.contains([cApt.lat, cApt.lon])) continue;
        tryPlace(cApt, {
          mode: 'code-price',
          routeInfo: null,
          corridorAlt: cand,
          isOrigin: false,
          isLowest: false,
          isSelected: cApt.icao === selIcao,
          zIndex: 9500
        }, false);
      }
    }

    // Priority 2: Viewport-first priced airports (fresh first, sorted cheapest first)
    const freshCands = [];
    const staleCands = [];
    const unfetchedCands = [];

    const explicitUnfetchedTier = STATE.selectedPriceTier === 'no-fuel' || STATE.selectedPriceTier === 'unpriced';
    const explicitStaleTier = STATE.selectedPriceTier === 'stale';

    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      if (!bounds.contains([apt.lat, apt.lon])) continue;
      if (accepted.has(apt.icao)) continue;
      const r = apt._render;
      if (!r || !r.visible) continue;

      if (r.fuelInfo && !r.isStale) {
        freshCands.push(apt);
      } else if (r.fuelInfo && r.isStale) {
        if (explicitStaleTier || zoom >= 7.5) staleCands.push(apt);
      } else if (explicitUnfetchedTier || zoom >= 10.2 || (apt.country === 'CA' && !r.isNoFuel)) {
        unfetchedCands.push(apt);
      }
    }

    // Private-use airparks with reported fuel show normal price pills (with P badge)
    if ((STATE.showPrivateFueledOnMap || STATE.selectedPriceTier === 'private') && STATE.privateFueledAirports.length > 0) {
      const onlyPrivTier = STATE.selectedPriceTier === 'private';
      for (let i = 0; i < STATE.privateFueledAirports.length; i++) {
        const apt = STATE.privateFueledAirports[i];
        if (!apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') continue;
        if (!bounds.contains([apt.lat, apt.lon])) continue;
        if (accepted.has(apt.icao)) continue;
        const r = apt._render || computePrivateAirportRender(apt);
        if (!r || !r.fuelInfo) continue;
        if (!onlyPrivTier && !r.visible) continue;

        if (!r.isStale) {
          freshCands.push(apt);
        } else if (onlyPrivTier || explicitStaleTier || zoom >= 7.5) {
          staleCands.push(apt);
        }
      }
    }

    const sortMetricVal = (apt) => {
      const r = apt._render;
      const useEff = STATE.showEffPriceOnMap && STATE.originAirport;
      return (useEff && typeof r.effPrice === 'number') ? r.effPrice : (r.price ?? Infinity);
    };

    const sortMetric = (a, b) => {
      const diff = sortMetricVal(a) - sortMetricVal(b);
      if (Math.abs(diff) > 0.001) return diff;
      // Tie-breaker: prefer pilot-confirmed quotes, then deterministic ICAO order
      const ca = a._render?.isConfirmed ? 0 : 1;
      const cb = b._render?.isConfirmed ? 0 : 1;
      if (ca !== cb) return ca - cb;
      return (a.icao || '').localeCompare(b.icao || '');
    };

    freshCands.sort(sortMetric);
    staleCands.sort(sortMetric);

    function pickBestPerGeoCell(candidates, dLat, dLon) {
      const cellBest = new Map();
      const leftovers = [];
      for (let i = 0; i < candidates.length; i++) {
        const apt = candidates[i];
        const ck = `${Math.floor(apt.lat / dLat)},${Math.floor(apt.lon / dLon)}`;
        if (!cellBest.has(ck)) {
          cellBest.set(ck, apt); // candidates are already sorted best-first
        } else {
          leftovers.push(apt);
        }
      }
      return { champions: Array.from(cellBest.values()), leftovers };
    }

    if (cellLat > 0 && cellLon > 0) {
      // Stage 1: Regional Champions — 1 cheapest fresh airport per geographic cell
      // Ensures balanced coverage across every visible region (West, Mountain, Midwest, South, East)
      const stage1 = pickBestPerGeoCell(freshCands, cellLat, cellLon);
      for (let i = 0; i < stage1.champions.length && accepted.size < budget; i++) {
        tryPlace(stage1.champions[i], {
          mode,
          routeInfo: null,
          corridorAlt: null,
          isOrigin: false,
          isLowest: false,
          isSelected: false,
          zIndex: 850
        }, false);
      }

      // Stage 2: At mid/basin zoom (> 5.2), evenly backfill open gaps via half-size sub-cells
      if (zoom > 5.2 && accepted.size < budget && stage1.leftovers.length > 0) {
        const stage2 = pickBestPerGeoCell(stage1.leftovers, cellLat * 0.5, cellLon * 0.5);
        for (let i = 0; i < stage2.champions.length && accepted.size < budget; i++) {
          tryPlace(stage2.champions[i], {
            mode,
            routeInfo: null,
            corridorAlt: null,
            isOrigin: false,
            isLowest: false,
            isSelected: false,
            zIndex: 800
          }, false);
        }
        if (zoom > 7.2 && accepted.size < budget) {
          for (let i = 0; i < stage2.leftovers.length && accepted.size < budget; i++) {
            tryPlace(stage2.leftovers[i], {
              mode,
              routeInfo: null,
              corridorAlt: null,
              isOrigin: false,
              isLowest: false,
              isSelected: false,
              zIndex: 760
            }, false);
          }
        }
      }
    } else {
      // Zoom > 9.2 (local/terminal): fill all non-overlapping fresh airports cheapest-first
      for (let i = 0; i < freshCands.length && accepted.size < budget; i++) {
        tryPlace(freshCands[i], {
          mode,
          routeInfo: null,
          corridorAlt: null,
          isOrigin: false,
          isLowest: false,
          isSelected: false,
          zIndex: 800
        }, false);
      }
    }

    for (let i = 0; i < staleCands.length && accepted.size < budget; i++) {
      const apt = staleCands[i];
      tryPlace(apt, {
        mode,
        routeInfo: null,
        corridorAlt: null,
        isOrigin: false,
        isLowest: false,
        isSelected: false,
        zIndex: 500
      }, false);
    }

    // Priority 3: Unknown / No-Fuel ident chips (including Canadian airports at all zooms, spread evenly by runway length)
    if (unfetchedCands.length > 0) {
      unfetchedCands.sort((a, b) => {
        const ra = Number(a._render?.maxRwyFt || 0);
        const rb = Number(b._render?.maxRwyFt || 0);
        if (rb !== ra) return rb - ra;
        return (a.icao || '').localeCompare(b.icao || '');
      });
      const unfetchedBudget = explicitUnfetchedTier ? budget : (budget + 28);
      if (cellLat > 0 && cellLon > 0) {
        const uStage1 = pickBestPerGeoCell(unfetchedCands, cellLat, cellLon);
        for (let i = 0; i < uStage1.champions.length && accepted.size < unfetchedBudget; i++) {
          tryPlace(uStage1.champions[i], {
            mode: 'compact',
            routeInfo: null,
            corridorAlt: null,
            isOrigin: false,
            isLowest: false,
            isSelected: false,
            zIndex: explicitUnfetchedTier ? 450 : 320
          }, false);
        }
        if (accepted.size < unfetchedBudget && uStage1.leftovers.length > 0) {
          for (let i = 0; i < uStage1.leftovers.length && accepted.size < unfetchedBudget; i++) {
            tryPlace(uStage1.leftovers[i], {
              mode: 'compact',
              routeInfo: null,
              corridorAlt: null,
              isOrigin: false,
              isLowest: false,
              isSelected: false,
              zIndex: explicitUnfetchedTier ? 420 : 280
            }, false);
          }
        }
      } else {
        for (let i = 0; i < unfetchedCands.length && accepted.size < unfetchedBudget; i++) {
          tryPlace(unfetchedCands[i], {
            mode: 'compact',
            routeInfo: null,
            corridorAlt: null,
            isOrigin: false,
            isLowest: false,
            isSelected: false,
            zIndex: explicitUnfetchedTier ? 450 : 280
          }, false);
        }
      }
    }

    // Diff DOM markers cleanly
    for (const [icao, entry] of Array.from(STATE.markers.entries())) {
      if (!accepted.has(icao)) {
        markersLayerGroup.removeLayer(entry.marker);
        STATE.markers.delete(icao);
      }
    }

    let lastPillInspect = { icao: null, at: 0 };
    function triggerPillInspect(apt) {
      if (!apt) return;
      const now = Date.now();
      if (lastPillInspect.icao === apt.icao && (now - lastPillInspect.at) < 150) return;
      lastPillInspect = { icao: apt.icao, at: now };
      inspectAirport(apt);
    }

    function bindPillMarkerDomEvents(marker) {
      const el = marker && typeof marker.getElement === 'function' ? marker.getElement() : null;
      if (!el) return;
      el.setAttribute('tabindex', '-1');
      if (el._aerofuelPillBound) return;
      el._aerofuelPillBound = true;

      if (typeof L !== 'undefined' && L.DomEvent) {
        L.DomEvent.disableClickPropagation(el);
      }

      const stopDown = (e) => {
        if (e.stopPropagation) e.stopPropagation();
        if (typeof L !== 'undefined' && L.DomEvent && L.DomEvent.stopPropagation) {
          L.DomEvent.stopPropagation(e);
        }
      };
      el.addEventListener('mousedown', stopDown);
      el.addEventListener('pointerdown', stopDown);
      el.addEventListener('touchstart', stopDown, { passive: true });
      el.addEventListener('click', (e) => {
        if (e.preventDefault) e.preventDefault();
        if (e.stopPropagation) e.stopPropagation();
        if (typeof L !== 'undefined' && L.DomEvent) {
          L.DomEvent.stopPropagation(e);
        }
        triggerPillInspect(marker._aerofuelApt);
      });
      el.addEventListener('mouseenter', () => showHoverTooltipForAirport(marker._aerofuelApt));
      el.addEventListener('mouseleave', () => hideHoverTooltip());
    }

    for (const [icao, item] of accepted.entries()) {
      const html = buildPillMarkerHtml(item.apt, item.opts);
      const zIndex = item.opts.zIndex || 500;
      const existing = STATE.markers.get(icao);

      if (!existing) {
        const icon = L.divIcon({ className: 'custom-airport-div-icon', html, iconSize: [0, 0] });
        const marker = L.marker([item.apt.lat, item.apt.lon], {
          icon,
          zIndexOffset: zIndex,
          keyboard: false
        });
        marker._aerofuelApt = item.apt;
        marker.on('click', (e) => {
          if (e) {
            L.DomEvent.stopPropagation(e);
            if (e.originalEvent && e.originalEvent.preventDefault) e.originalEvent.preventDefault();
          }
          triggerPillInspect(marker._aerofuelApt);
        });
        marker.on('add', () => bindPillMarkerDomEvents(marker));
        marker.on('mouseover', () => showHoverTooltipForAirport(marker._aerofuelApt));
        marker.on('mouseout', () => hideHoverTooltip());
        marker.addTo(markersLayerGroup);
        bindPillMarkerDomEvents(marker);
        STATE.markers.set(icao, { marker, apt: item.apt, html, zIndex });
      } else {
        existing.marker._aerofuelApt = item.apt;
        if (existing.html !== html) {
          existing.marker.setIcon(L.divIcon({ className: 'custom-airport-div-icon', html, iconSize: [0, 0] }));
          existing.html = html;
          bindPillMarkerDomEvents(existing.marker);
        }
        if (existing.zIndex !== zIndex) {
          existing.marker.setZIndexOffset(zIndex);
          existing.zIndex = zIndex;
        }
        existing.apt = item.apt;
      }
    }

    redrawAirportCanvas();
  }

  // --- Lightweight 1-Line Desktop Hover Tooltip (Never Hijacks Panels) ---
  function showHoverTooltipForAirport(apt) {
    if (!apt || !map || isTouchDevice() || isMapDragging || isHandleDragging) return;
    const tip = document.getElementById('map-hover-tooltip');
    if (!tip) return;
    const r = apt._render || {};
    const pt = map.latLngToContainerPoint([apt.lat, apt.lon]);

    const ident = apt.faa || apt.icao;
    const caFlag = apt.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
    const privChip = isPrivateAirport(apt) ? '<span class="search-private-badge">PRIVATE</span>' : '';
    const pricePart = r.fuelInfo
      ? `<span class="tt-price">${escHtml(formatPumpPrice(r.price, { withUnit: isCadLitreDisplay(), compact: !isCadLitreDisplay(), fuelInfo: r.fuelInfo }))} ${escHtml(r.fuelInfo.type)} ${r.isSelfServe ? 'SS' : 'FS'}</span>`
      : (r.hasOtherFuelOnly
        ? `<span>${escHtml((r.otherFuelGrades || []).join('/') || 'Other Fuel')} only</span>`
        : (r.isNoFuel ? '<span>No Fuel</span>' : (isPrivateAirport(apt) ? '<span>PPR</span>' : '<span>Unknown</span>')));
    const rwyPart = r.maxRwyFt ? `${r.maxRwyFt.toLocaleString()}' ${escHtml(r.surfaceLabel)}` : '';
    const ctlPart = r.isTowered ? 'TWR' : 'CTAF';

    tip.innerHTML = `
      <span class="tt-code">${escHtml(ident)}</span>${caFlag}
      ${privChip}
      <span class="tt-sep">•</span>
      <span>${escHtml(apt.name || apt.city || '')}</span>
      <span class="tt-sep">•</span>
      ${pricePart}
      ${rwyPart ? `<span class="tt-sep">•</span><span>${rwyPart}</span>` : ''}
      <span class="tt-sep">•</span>
      <span>${ctlPart}</span>
    `;
    const leftPx = Math.max(110, Math.min(map.getSize().x - 110, pt.x));
    const topPx = Math.max(42, pt.y - 34);
    tip.style.left = `${leftPx}px`;
    tip.style.top = `${topPx}px`;
    tip.classList.add('visible');
    tip.setAttribute('aria-hidden', 'false');
  }

  function hideHoverTooltip() {
    const tip = document.getElementById('map-hover-tooltip');
    if (tip) {
      tip.classList.remove('visible');
      tip.setAttribute('aria-hidden', 'true');
    }
  }

  function isTouchDevice() {
    return window.innerWidth <= 860 || ('ontouchstart' in window && navigator.maxTouchPoints > 0);
  }

  function findAirportNearLatLng(latlng, maxPx = 18) {
    if (!map || !latlng || STATE.airports.length === 0) return null;
    const clickPt = map.latLngToContainerPoint(latlng);
    const tol = isTouchDevice() ? Math.max(maxPx, 30) : maxPx;

    let searchMi = 35;
    try {
      const p2 = map.containerPointToLatLng([clickPt.x + tol + 24, clickPt.y]);
      searchMi = Math.max(20, haversineMiles(latlng.lat, latlng.lng, p2.lat, p2.lng) * 1.6);
    } catch (_e) {}

    const onlyPrivateTier = STATE.selectedPriceTier === 'private';
    const cands = onlyPrivateTier ? [] : querySpatialCandidates(latlng.lat, latlng.lng, searchMi);
    const curZoom = map.getZoom();
    if ((onlyPrivateTier || STATE.showPrivateFueledOnMap) && STATE.privateIndexAirports.length > 0) {
      const pCands = queryPrivateSpatialCandidates(latlng.lat, latlng.lng, searchMi);
      for (let i = 0; i < pCands.length; i++) {
        const pApt = pCands[i];
        if (!pApt) continue;
        const hasFuel = Boolean(
          (typeof pApt.best_price === 'number' && pApt.best_price > 0) ||
          (pApt._render && pApt._render.fuelInfo)
        );
        if (!onlyPrivateTier && !hasFuel && curZoom < 8) continue;
        if (!onlyPrivateTier && !privateAirportMatchesRunwayFilter(pApt)) continue;
        if (!pApt._render) {
          pApt._render = { visible: true, tier: 'private', color: '#a855f7', price: pApt.best_price ?? null, fuelInfo: null };
        }
        pApt._render.visible = true;
        cands.push(pApt);
      }
    } else if (STATE.showPrivateFueledOnMap && STATE.privateFueledAirports.length > 0) {
      for (let i = 0; i < STATE.privateFueledAirports.length; i++) {
        const pApt = STATE.privateFueledAirports[i];
        if (pApt && pApt._render && pApt._render.visible && pApt._render.fuelInfo) {
          cands.push(pApt);
        }
      }
    }
    let best = null;
    let bestDist = Infinity;
    for (let i = 0; i < cands.length; i++) {
      const apt = cands[i];
      if (!apt._render || !apt._render.visible) continue;
      const pt = map.latLngToContainerPoint([apt.lat, apt.lon]);
      const dx = clickPt.x - pt.x;
      const dy = clickPt.y - pt.y;
      const dotDist = Math.hypot(dx, dy);
      const hasPill = STATE.markers.has(apt.icao);
      const inPillBox = hasPill && Math.abs(dx) <= 54 && dy >= -38 && dy <= 10;
      if (dotDist <= tol || inPillBox) {
        const effDist = inPillBox ? Math.min(dotDist, Math.hypot(dx, dy + 16)) : dotDist;
        if (effDist < bestDist) {
          bestDist = effDist;
          best = apt;
        }
      }
    }
    return best;
  }

  function setupMapEvents() {
    const container = map.getContainer();

    map.on('dragstart movestart zoomstart', () => {
      isMapDragging = true;
      hideHoverTooltip();
    });
    map.on('dragend moveend zoomend', () => {
      isMapDragging = false;
      saveMapViewState();
    });

    // Lightweight hover hit-test over canvas dots on desktop
    container.addEventListener('mousemove', (e) => {
      if (isTouchDevice() || isMapDragging || isHandleDragging || (e.buttons && e.buttons > 0)) return;
      hoverPendingEvt = e;
      if (!hoverRafId) {
        hoverRafId = requestAnimationFrame(() => {
          hoverRafId = null;
          if (!hoverPendingEvt || isMapDragging || isHandleDragging) return;
          const target = hoverPendingEvt.target;
          if (target && target.closest && target.closest('.airport-marker-container')) return;
          const ll = map.mouseEventToLatLng(hoverPendingEvt);
          const near = findAirportNearLatLng(ll, 14);
          if (near) showHoverTooltipForAirport(near);
          else hideHoverTooltip();
        });
      }
    });
    container.addEventListener('mouseleave', hideHoverTooltip);

    // Click map: inspect clicked airport dot (NEVER teleports scan ring!)
    map.on('click', (e) => {
      if (Date.now() - lastHandleDragEndAt < 180) return;
      const clickedApt = findAirportNearLatLng(e.latlng, isTouchDevice() ? 30 : 18);
      if (clickedApt) {
        inspectAirport(clickedApt);
        return;
      }
      if (window.innerWidth <= 860 && typeof window.closeAllMobileDrawers === 'function') {
        window.closeAllMobileDrawers();
      }
    });
  }

  // --- Ring & Origin Vector Visuals ---
  function updateRingVisuals() {
    const on = Boolean(STATE.ringEnabled);
    if (radiusCircle) {
      radiusCircle.setLatLng([STATE.circleCenter.lat, STATE.circleCenter.lng]);
      radiusCircle.setRadius(getRadiusInMeters());
      radiusCircle.setStyle({ opacity: on ? 0.78 : 0, fillOpacity: on ? 0.08 : 0 });
    }
    if (centerReticleMarker) {
      centerReticleMarker.setLatLng([STATE.circleCenter.lat, STATE.circleCenter.lng]);
      centerReticleMarker.setOpacity(on ? 1 : 0);
      const el = centerReticleMarker.getElement ? centerReticleMarker.getElement() : null;
      if (el) el.style.pointerEvents = on ? 'auto' : 'none';
      if (centerReticleMarker.dragging) {
        if (on) centerReticleMarker.dragging.enable();
        else centerReticleMarker.dragging.disable();
      }
    }
    updateRadiusResizeHandle();
    updateOriginVectorLine();
    updateRingControlsUI();
    saveMapViewState();
  }

  function updateRadiusResizeHandle() {
    if (!radiusResizeMarker) return;
    const on = Boolean(STATE.ringEnabled);
    if (!isResizeDragging) {
      radiusResizeMarker.setLatLng(computeEastEdgeLatLng(STATE.circleCenter.lat, STATE.circleCenter.lng, getRadiusInMeters()));
    }
    radiusResizeMarker.setOpacity(on ? 1 : 0);
    const el = radiusResizeMarker.getElement ? radiusResizeMarker.getElement() : null;
    if (el) {
      el.style.pointerEvents = on ? 'auto' : 'none';
      const pill = el.querySelector('.radar-resize-handle');
      if (pill) pill.textContent = `↔ ${STATE.radiusValue} ${STATE.radiusUnit}`;
    }
    if (radiusResizeMarker.dragging) {
      if (on) radiusResizeMarker.dragging.enable();
      else radiusResizeMarker.dragging.disable();
    }
  }

  function updateOriginVectorLine() {
    const readoutEl = document.getElementById('origin-vector-readout');
    if (!originVectorLine) return;

    if (!STATE.originAirport || !STATE.ringEnabled) {
      originVectorLine.setLatLngs([]);
      originVectorLabel?.setOpacity(0);
      if (readoutEl) readoutEl.style.display = 'none';
      return;
    }

    const distMi = haversineMiles(STATE.circleCenter.lat, STATE.circleCenter.lng, STATE.originAirport.lat, STATE.originAirport.lon);
    const homeIdent = STATE.originAirport.faa || STATE.originAirport.icao;

    if (distMi < 0.8) {
      originVectorLine.setLatLngs([]);
      originVectorLabel?.setOpacity(0);
      if (readoutEl) {
        readoutEl.style.display = 'flex';
        readoutEl.innerHTML = `<span>🎯 Scan Ring centered on <strong>${escHtml(homeIdent)}</strong></span>`;
      }
      return;
    }

    originVectorLine.setLatLngs([
      [STATE.circleCenter.lat, STATE.circleCenter.lng],
      [STATE.originAirport.lat, STATE.originAirport.lon]
    ]);
    const brg = calculateBearing(STATE.circleCenter.lat, STATE.circleCenter.lng, STATE.originAirport.lat, STATE.originAirport.lon);
    const dir = getCompassDirection(brg);
    const distStr = formatDistance(distMi);
    const midLat = (STATE.circleCenter.lat + STATE.originAirport.lat) / 2;
    const midLon = (STATE.circleCenter.lng + STATE.originAirport.lon) / 2;

    if (originVectorLabel) {
      originVectorLabel.setLatLng([midLat, midLon]);
      originVectorLabel.setOpacity(1);
      originVectorLabel.setIcon(L.divIcon({
        className: 'custom-vector-label-div-icon',
        html: `<div class="origin-vector-badge">🧭 ${String(brg).padStart(3, '0')}° ${escHtml(dir)} • ${escHtml(distStr)} to ${escHtml(homeIdent)}</div>`,
        iconSize: [0, 0]
      }));
    }

    if (readoutEl) {
      readoutEl.style.display = 'flex';
      readoutEl.innerHTML = `<span>🧭 Ring to ${escHtml(homeIdent)}:</span><strong>${String(brg).padStart(3, '0')}° ${escHtml(dir)} • ${escHtml(distStr)}</strong>`;
    }
  }

  function updateRingControlsUI() {
    const sec = document.getElementById('ring-controls-section');
    const btn = document.getElementById('btn-ring-toggle');
    const mobBtn = document.getElementById('mobile-btn-ring');
    const slider = document.getElementById('radius-slider');
    const numEl = document.getElementById('radius-display-num');
    const unitEl = document.getElementById('radius-display-unit');
    const snapBtn = document.getElementById('btn-snap-origin');
    const scopeLbl = document.getElementById('stat-scope-label');

    sec?.classList.toggle('ring-off', !STATE.ringEnabled);
    if (btn) {
      btn.classList.toggle('active', STATE.ringEnabled);
      btn.setAttribute('aria-pressed', String(STATE.ringEnabled));
    }
    if (mobBtn) {
      mobBtn.classList.toggle('active', STATE.ringEnabled);
      mobBtn.classList.toggle('off', !STATE.ringEnabled);
    }
    if (slider) slider.value = STATE.radiusValue;
    if (numEl) numEl.textContent = STATE.radiusValue;
    if (unitEl) unitEl.textContent = STATE.radiusUnit;
    if (scopeLbl) scopeLbl.textContent = STATE.ringEnabled ? 'In Ring' : 'In View';

    document.querySelectorAll('.unit-btn').forEach(b => {
      b.classList.toggle('active', b.getAttribute('data-unit') === STATE.radiusUnit);
    });
    document.querySelectorAll('.chip-btn').forEach(b => {
      b.classList.toggle('active', parseInt(b.getAttribute('data-val'), 10) === STATE.radiusValue);
    });

    if (snapBtn) {
      let showSnap = false;
      if (STATE.originAirport && STATE.ringEnabled) {
        const d = haversineMiles(STATE.circleCenter.lat, STATE.circleCenter.lng, STATE.originAirport.lat, STATE.originAirport.lon);
        showSnap = d >= 1.0;
      }
      snapBtn.style.display = showSnap ? 'inline-flex' : 'none';
    }
    updateMobileMenuUI();
  }

  // --- Nearby Scope Calculation & Ranked List Rendering ---
  function updateNearbyScopeAndList() {
    const scopeList = [];
    const refLat = STATE.originAirport ? STATE.originAirport.lat : STATE.circleCenter.lat;
    const refLon = STATE.originAirport ? STATE.originAirport.lon : STATE.circleCenter.lng;

    if (STATE.ringEnabled) {
      const limitMi = getRadiusInMiles();
      const cands = querySpatialCandidates(STATE.circleCenter.lat, STATE.circleCenter.lng, limitMi);
      for (let i = 0; i < cands.length; i++) {
        const apt = cands[i];
        const r = apt._render;
        if (!r || !r.visible) continue;
        const dRing = haversineMiles(STATE.circleCenter.lat, STATE.circleCenter.lng, apt.lat, apt.lon);
        if (dRing <= limitMi) {
          const dRef = haversineMiles(refLat, refLon, apt.lat, apt.lon);
          scopeList.push({ apt, r, distRingMi: dRing, distRefMi: dRef });
        }
      }
    } else if (map) {
      const bounds = map.getBounds();
      for (let i = 0; i < STATE.airports.length; i++) {
        const apt = STATE.airports[i];
        if (!bounds.contains([apt.lat, apt.lon])) continue;
        const r = apt._render;
        if (!r || !r.visible) continue;
        const dRef = haversineMiles(refLat, refLon, apt.lat, apt.lon);
        scopeList.push({ apt, r, distRingMi: dRef, distRefMi: dRef });
      }
    }

    const sortMode = STATE.nearbySort || 'eff_price';
    const hasHome = Boolean(STATE.originAirport);

    scopeList.sort((a, b) => {
      const aHas = Boolean(a.r.fuelInfo);
      const bHas = Boolean(b.r.fuelInfo);
      if (aHas !== bHas) return aHas ? -1 : 1;
      if (!aHas && !bHas) return a.distRefMi - b.distRefMi;

      // Fresh quotes ahead of stale quotes unless sorting purely by distance
      if (sortMode !== 'distance' && a.r.isStale !== b.r.isStale) {
        return a.r.isStale ? 1 : -1;
      }

      if (sortMode === 'eff_price' && hasHome) {
        const ea = a.r.effPrice ?? a.r.price;
        const eb = b.r.effPrice ?? b.r.price;
        if (Math.abs(ea - eb) > 0.005) return ea - eb;
      } else if (sortMode === 'net_savings' && hasHome) {
        const sa = a.r.netSavings ?? -Infinity;
        const sb = b.r.netSavings ?? -Infinity;
        if (Math.abs(sa - sb) > 0.05) return sb - sa;
      } else if (sortMode === 'distance') {
        return a.distRefMi - b.distRefMi;
      }
      if (a.r.price !== b.r.price) return a.r.price - b.r.price;
      return a.distRefMi - b.distRefMi;
    });

    STATE.airportsInScope = scopeList;
    STATE.airportsInRadius = scopeList.map(item => ({
      ...item.apt,
      distanceMiles: item.distRingMi,
      effectiveFuel: item.r.fuelInfo,
      hasFuel: Boolean(item.r.fuelInfo)
    }));

    const bestFresh = scopeList.find(item => item.r.fuelInfo && !item.r.isStale);
    const bestAny = scopeList.find(item => item.r.fuelInfo);
    STATE.lowestAirport = (bestFresh || bestAny)?.apt || null;

    renderNearbyList(scopeList);
  }

  function renderNearbyList(scopeList) {
    const priced = scopeList.filter(i => i.r.fuelInfo);
    const unfetched = scopeList.filter(i => !i.r.isFetched && !i.r.hasOtherFuelOnly);
    const noFuel = scopeList.filter(i => i.r.isNoFuel);

    const countEl = document.getElementById('stat-airports-count');
    const minEl = document.getElementById('stat-min-price');
    const avgEl = document.getElementById('stat-avg-price');
    const tabBadge = document.getElementById('rail-nearby-count');
    const mobBadge = document.getElementById('mobile-airports-badge');

    if (countEl) countEl.textContent = priced.length;
    if (tabBadge) tabBadge.textContent = priced.length;
    if (mobBadge) mobBadge.textContent = priced.length;

    if (priced.length > 0) {
      const prices = priced.map(i => i.r.price);
      const minP = Math.min(...prices);
      const avgP = prices.reduce((a, b) => a + b, 0) / prices.length;
      if (minEl) minEl.textContent = formatPumpPrice(minP, { compact: true });
      if (avgEl) avgEl.textContent = formatPumpPrice(avgP, { compact: true });
    } else {
      if (minEl) minEl.textContent = '--';
      if (avgEl) avgEl.textContent = '--';
    }

    const listEl = document.getElementById('radar-airports-list');
    if (!listEl) return;

    const selIcao = STATE.selectedAirport ? STATE.selectedAirport.icao : '';
    const lowestIcao = STATE.lowestAirport ? STATE.lowestAirport.icao : '';
    const sig = `${STATE.ringEnabled}:${STATE.nearbySort}:${STATE.radiusUnit}:${STATE.priceDisplay}:${STATE.selectedProgram}:${getUsdCadRate().toFixed(4)}:${STATE.whatIfMode ? 1 : 0}:${selIcao}:${lowestIcao}:${STATE.originAirport?.icao || ''}:${STATE.aircraft.tas}:${STATE.aircraft.gph}:${STATE.aircraft.buyGal}:${STATE.aircraft.opCostPerHr}:` +
      priced.slice(0, 80).map(i => `${i.apt.icao}:${i.r.price.toFixed(2)}:${i.r.fuelInfo?.discountLabel || ''}:${i.r.fuelInfo?.isSimulated ? 1 : 0}:${i.r.isConfirmed ? 1 : 0}:${isFavoriteAirport(i.apt.icao) ? 1 : 0}`).join('|') +
      `:u${unfetched.length}:n${noFuel.length}`;
    if (STATE.prevSidebarSignature === sig) return;
    STATE.prevSidebarSignature = sig;

    if (scopeList.length === 0) {
      listEl.innerHTML = `
        <div class="route-empty-state">
          <div class="route-empty-icon">📡</div>
          <div class="route-empty-title">No Matching Airports</div>
          <p class="route-empty-copy">${STATE.ringEnabled ? `Expand the ${STATE.radiusValue} ${STATE.radiusUnit} Scan Ring, pan the map, or loosen active filters.` : 'Pan/zoom the map or loosen active filters.'}</p>
        </div>
      `;
      return;
    }

    let html = '';
    const maxPricedShow = 120;
    const shownPriced = priced.slice(0, maxPricedShow);

    shownPriced.forEach((item, idx) => {
      const { apt, r, distRefMi } = item;
      const isLowest = apt.icao === lowestIcao;
      const isSelected = apt.icao === selIcao;
      const isFav = isFavoriteAirport(apt.icao);
      const rankLabel = isLowest ? '🏆' : `#${idx + 1}`;
      const ident = apt.faa || apt.icao;
      const escIcao = escHtml(apt.icao);

      const rwyChip = r.maxRwyFt
        ? `<span class="ops-chip ${r.isPaved ? '' : 'is-turf'}" title="Longest runway">${r.maxRwyFt.toLocaleString()}' ${escHtml(r.surfaceLabel)}</span>`
        : '';
      const ctlChip = `<span class="ops-chip ${r.isTowered ? 'is-twr' : ''}">${r.isTowered ? 'TWR' : 'CTAF'}</span>`;
      const svcChip = `<span class="ops-chip ${r.isSelfServe ? 'is-ss' : ''}">${r.isSelfServe ? 'SS' : 'FS'}${r.fboCount > 1 ? ` · ${r.fboCount} FBOs` : ''}</span>`;
      const ageLabel = r.ageDays !== null ? (r.ageDays < 1 ? 'today' : `${Math.floor(r.ageDays)}d`) : '';
      const freshChip = ageLabel
        ? `<span class="ops-chip ${r.isStale ? 'is-stale' : 'is-fresh'}">${r.isStale ? '🕒 ' : ''}${escHtml(ageLabel)}${r.isConfirmed ? ' ✓' : ''}</span>`
        : '';
      const discChip = (!r.fuelInfo?.isSimulated && r.fuelInfo?.discountLabel)
        ? `<span class="discount-applied-badge is-compact" title="Personal fuel discount">${escHtml(r.fuelInfo.discountLabel)}</span>`
        : '';

      let econHtml = '';
      if (r.tripEcon) {
        const te = r.tripEcon;
        if (te.isOriginItself) {
          econHtml = `
            <div class="card-econ-row">
              <span class="econ-net-badge is-home">🛫 Home Base</span>
              <span class="econ-rt-time">${te.gallons} gal = $${te.fuelCost.toFixed(0)}</span>
            </div>
          `;
        } else {
          let netBadge = '';
          if (typeof te.netSavings === 'number') {
            if (te.netSavings >= 1) {
              netBadge = `<span class="econ-net-badge is-save">Save $${te.netSavings.toFixed(0)} net</span>`;
            } else if (te.netSavings <= -1) {
              netBadge = `<span class="econ-net-badge is-worse">+$${Math.abs(te.netSavings).toFixed(0)} worse</span>`;
            } else {
              netBadge = `<span class="econ-net-badge is-home">Break-even</span>`;
            }
          }
          econHtml = `
            <div class="card-econ-row" title="True round-trip effective cost (${te.gallons} gal + ${te.rtBurnGal.toFixed(1)} gal RT burn)">
              <span class="econ-eff-price">${escHtml(formatPumpPrice(te.effPricePerGal, { withUnit: true }))} eff</span>
              ${netBadge}
              <span class="econ-rt-time">+${formatMinutesShort(te.rtMinutes)} RT</span>
            </div>
          `;
        }
      }

      const cardClasses = [
        'radar-airport-card',
        r.tierClass,
        isLowest ? 'is-lowest-card' : '',
        isSelected ? 'is-selected-card' : ''
      ].filter(Boolean).join(' ');
      const caBadge = apt.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
      const cardPriceText = formatPumpPrice(r.price, { compact: false, withUnit: false, fuelInfo: r.fuelInfo });

      html += `
        <div class="${cardClasses}" data-icao="${escIcao}">
          <div class="card-top-row">
            <div class="card-rank">${rankLabel}</div>
            <div class="card-main">
              <div class="card-title-row">
                <span class="card-icao">${escHtml(ident)}</span>
                <span class="card-name" title="${escHtml(apt.name)}">${escHtml(apt.name)}</span>
                <button type="button" class="card-fav-btn ${isFav ? 'is-fav' : ''}" data-fav-icao="${escIcao}" title="${isFav ? 'Remove from Watchlist' : 'Star Airport'}">${isFav ? '★' : '☆'}</button>
              </div>
              <div class="card-sub-row">
                <span class="card-city">${escHtml(apt.city || '')}${apt.state ? ', ' + escHtml(apt.state) : ''}${caBadge}</span>
                <span>•</span>
                <span class="card-dist-val">${escHtml(formatDistance(distRefMi))}</span>
              </div>
              <div class="card-ops-row">
                ${rwyChip}${ctlChip}${svcChip}${freshChip}${discChip}
              </div>
            </div>
            <div class="card-price-section">
              <div class="card-price">${r.fuelInfo?.isSimulated ? '<span class="badge-whatif-icon" title="Simulated What-If price">🧪</span> ' : ''}${escHtml(cardPriceText)}</div>
              <div class="card-fuel-label">${escHtml(r.fuelInfo.type)}</div>
            </div>
          </div>
          ${econHtml}
        </div>
      `;
    });

    if (unfetched.length > 0 && STATE.ringEnabled) {
      html += `<div class="sidebar-section-divider">Unknown Fuel Status In Ring (${unfetched.length})</div>`;
      unfetched.slice(0, 25).forEach(({ apt, distRefMi }) => {
        const escIcao = escHtml(apt.icao);
        const caBadge = apt.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
        html += `
          <div class="radar-airport-card" data-icao="${escIcao}">
            <div class="card-top-row">
              <div class="card-rank">?</div>
              <div class="card-main">
                <div class="card-title-row">
                  <span class="card-icao">${escHtml(apt.faa || apt.icao)}</span>
                  <span class="card-name">${escHtml(apt.name)}</span>
                </div>
                <div class="card-sub-row">
                  <span class="card-city">${escHtml(apt.city || '')}${apt.state ? ', ' + escHtml(apt.state) : ''}${caBadge}</span>
                  <span>•</span>
                  <span class="card-dist-val">${escHtml(formatDistance(distRefMi))}</span>
                </div>
              </div>
              <div class="card-price-section"><span class="card-price-unreported">Unknown</span></div>
            </div>
          </div>
        `;
      });
    }

    if (noFuel.length > 0 && STATE.ringEnabled) {
      html += `<div class="sidebar-section-divider">No Retail Fuel Reported (${noFuel.length})</div>`;
      noFuel.slice(0, 15).forEach(({ apt, distRefMi }) => {
        const escIcao = escHtml(apt.icao);
        const caBadge = apt.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
        html += `
          <div class="radar-airport-card" data-icao="${escIcao}" style="opacity:0.75;">
            <div class="card-top-row">
              <div class="card-rank">—</div>
              <div class="card-main">
                <div class="card-title-row">
                  <span class="card-icao">${escHtml(apt.faa || apt.icao)}</span>
                  <span class="card-name">${escHtml(apt.name)}</span>
                </div>
                <div class="card-sub-row">
                  <span class="card-city">${escHtml(apt.city || '')}${apt.state ? ', ' + escHtml(apt.state) : ''}${caBadge}</span>
                  <span>•</span>
                  <span class="card-dist-val">${escHtml(formatDistance(distRefMi))}</span>
                </div>
              </div>
              <div class="card-price-section"><span class="card-price-unreported">No Fuel</span></div>
            </div>
          </div>
        `;
      });
    }

    listEl.innerHTML = html;

    listEl.querySelectorAll('.card-fav-btn').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const apt = lookupAirportByCode(btn.getAttribute('data-fav-icao'));
        if (apt) toggleFavoriteAirport(apt);
      });
    });

    listEl.querySelectorAll('.radar-airport-card').forEach(card => {
      card.addEventListener('click', () => {
        const apt = lookupAirportByCode(card.getAttribute('data-icao'));
        if (!apt) return;
        if (window.innerWidth <= 860 && typeof window.closeAllMobileDrawers === 'function') {
          window.closeAllMobileDrawers();
        }
        if (map) {
          map.flyTo([apt.lat, apt.lon], Math.max(map.getZoom(), 9.5), { duration: 0.7 });
        }
        inspectAirport(apt);
      });
    });
  }

  // --- SURFACE 2: Single Right Slide-Over Airport Inspector ---
  function closeInspector() {
    cleanupTurnstileWidget('confirm_price');
    const panel = document.getElementById('airport-inspector');
    if (panel) {
      panel.classList.remove('open');
      panel.setAttribute('aria-hidden', 'true');
    }
    document.body.classList.remove('inspector-open');
    STATE.selectedAirport = null;
    updateVisiblePillMarkers();
    updateNearbyScopeAndList();
  }

  async function inspectAirport(apt, forceRefresh = false) {
    if (!apt) return;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    let canonical = lookupAirportByCode(cleanIcao) || (cleanFaa ? lookupAirportByCode(cleanFaa) : null) || apt;
    if (isPrivateAirport(canonical)) {
      canonical = registerPrivateAirport(canonical);
      if (!canonical._render) computePrivateAirportRender(canonical);
    }

    STATE.selectedAirport = canonical;
    hideHoverTooltip();

    if (window.innerWidth <= 860 && typeof window.closeAllMobileDrawers === 'function') {
      window.closeAllMobileDrawers();
    }

    const panel = document.getElementById('airport-inspector');
    if (panel) {
      panel.classList.add('open');
      panel.setAttribute('aria-hidden', 'false');
    }
    document.body.classList.add('inspector-open');

    // Snapshot fuel state before live detail fetch so fresher pilot reports/prices
    // immediately update the map pill & nearby list even for public airports.
    const prevBestPrice = canonical.best_price ?? null;
    const prevFboCount = Array.isArray(canonical.fbos) ? canonical.fbos.length : 0;
    const prevPilotCount = Number(canonical.pilot_report_count || 0);
    const prevHasPilot = Boolean(canonical.has_pilot_reports);
    const prevConfirmCount = Number(canonical.confirm_count || 0);
    const prevNoFuel = Boolean(canonical.no_fuel_reported);

    // Start loading full local details (frequencies, runways, pending reports, FBO comments)
    // before the initial renderInspector call so _detailsPromise is active and renderInspector
    // skips a redundant /fbo-comments fetch while /api/airport/<ICAO> is already in flight.
    const detailsPromise = ensureAirportDetails(canonical, { forceFresh: true });

    // Public clicks serve local cached data; signed-in admins can trigger a manual live refresh.
    const allowAdminLiveRefresh = Boolean(forceRefresh && STATE.authUser && STATE.authUser.is_admin);
    renderInspector(canonical, allowAdminLiveRefresh);
    updateVisiblePillMarkers();
    updateNearbyScopeAndList();

    detailsPromise.then((updated) => {
      const fuelChanged =
        (updated.best_price ?? null) !== prevBestPrice ||
        (Array.isArray(updated.fbos) ? updated.fbos.length : 0) !== prevFboCount ||
        Number(updated.pilot_report_count || 0) !== prevPilotCount ||
        Boolean(updated.has_pilot_reports) !== prevHasPilot ||
        Number(updated.confirm_count || 0) !== prevConfirmCount ||
        Boolean(updated.no_fuel_reported) !== prevNoFuel;
      if (isPrivateAirport(updated)) {
        computePrivateAirportRender(updated);
        updateOriginInputsUI();
        updateVisiblePillMarkers();
      } else if (fuelChanged) {
        if (updated.icao) STATE.fetchedAirports.add(String(updated.icao).toUpperCase().trim());
        if (updated.faa) STATE.fetchedAirports.add(String(updated.faa).toUpperCase().trim());
        refreshAllViews();
      }
      if (STATE.selectedAirport && STATE.selectedAirport.icao === updated.icao) {
        renderInspector(updated, false);
      }
    });

    if (allowAdminLiveRefresh) {
      await fetchLiveFuelForAirport(canonical, true);
    }
  }

  async function fetchLiveFuelForAirport(targetApt, forceRefresh = false) {
    const cleanIcao = (targetApt.icao || '').toUpperCase().trim();
    const key = `${cleanIcao}:${forceRefresh ? '1' : '0'}`;
    if (inFlightFetches.has(key)) return inFlightFetches.get(key);

    const promise = (async () => {
      try {
        const url = `/api/admin/airports/${encodeURIComponent(cleanIcao)}/refresh`;
        const res = await fetch(url, {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
        });
        const data = await res.json().catch(() => null);

        if (res.ok && data && data.status === 'ok') {
          const list = Array.isArray(data.airports) && data.airports.length > 0 ? data.airports.slice() : (data.data ? [data.data] : []);
          if (data.target && data.target.icao && !list.some(a => (a.icao || '').toUpperCase() === data.target.icao.toUpperCase())) {
            list.unshift(data.target);
          }
          const ts = data.fetched_at || (data.data && data.data.fetched_at) || new Date().toISOString();
          const touched = [];

          for (const d of list) {
            if (!d || !d.icao) continue;
            const dIcao = d.icao.toUpperCase().trim();
            const dFaa = (d.faa || dIcao).toUpperCase().trim();
            const existing = lookupAirportByCode(dIcao) || lookupAirportByCode(dFaa);
            if (!existing) continue;

            if (Array.isArray(d.fbos)) existing.fbos = d.fbos;
            if (d.best_price !== undefined) existing.best_price = d.best_price;
            if (d.primary_fuel) existing.primary_fuel = d.primary_fuel;
            if (Array.isArray(d.fuels_available)) existing.fuels_available = d.fuels_available;
            if (d.last_updated) existing.last_updated = d.last_updated;
            existing.fetched_at = d.fetched_at || ts;
            existing.no_fuel_reported = Boolean(d.no_fuel_reported || (!existing.fbos || existing.fbos.length === 0));
            existing._ops = extractOperationalMeta(existing);

            STATE.fetchedAirports.add(dIcao);
            if (dFaa) STATE.fetchedAirports.add(dFaa);
            touched.push(existing);
          }

          if (touched.length > 0) {
            for (const tApt of touched) invalidatePriceHistoryCache(tApt.icao);
            savePersistedAirportsBatch(touched);
            rebuildRenderCache();
            updateNearbyScopeAndList();
            updateVisiblePillMarkers();
            renderFavoritesWatchlist();
          }

          if (data.cooldown_active && data.message) {
            showToast(`⏱️ ${data.message}`);
          } else if (forceRefresh) {
            showToast(`🔄 Refreshed live fuel rates for ${cleanIcao}`);
          }
        } else if (data && data.message) {
          showToast(`${res.status === 429 ? '⏱️' : '⚠️'} ${data.message}`);
        }
      } catch (err) {
        showToast(`⚠️ Live fuel lookup failed (${err.message})`);
      } finally {
        inFlightFetches.delete(key);
        if (STATE.selectedAirport && STATE.selectedAirport.icao === targetApt.icao) {
          renderInspector(targetApt, false);
        }
      }
    })();

    inFlightFetches.set(key, promise);
    return promise;
  }

  function buildCompactFrequenciesHtml(apt) {
    const rawList = [];
    if (Array.isArray(apt.frequencies) && apt.frequencies.length > 0) {
      for (const f of apt.frequencies) {
        if (!f) continue;
        rawList.push({
          type: String(f.type || 'RADIO').toUpperCase().trim(),
          mhz: parseFloat(f.frequency_mhz),
          description: String(f.description || '').trim()
        });
      }
    } else {
      const push = (type, mhz) => {
        const n = parseFloat(mhz);
        if (!isNaN(n)) rawList.push({ type, mhz: n, description: '' });
      };
      if (apt.weather_freq) push((apt.weather_type || 'AWOS').toUpperCase(), apt.weather_freq);
      if (apt.clearance_freq) push('CLNC', apt.clearance_freq);
      if (apt.ground_freq) push('GND', apt.ground_freq);
      if (apt.tower_freq) push('TWR', apt.tower_freq);
      if (apt.ctaf_freq) push('CTAF', apt.ctaf_freq);
      if (apt.unicom_freq) push('UNICOM', apt.unicom_freq);
      if (apt.approach_freq) push('APP', apt.approach_freq);
      if (apt.departure_freq) push('DEP', apt.departure_freq);
    }

    const byMhz = new Map();
    for (const item of rawList) {
      if (isNaN(item.mhz) || item.mhz < 108 || item.mhz > 137) continue;
      const k = item.mhz.toFixed(3);
      let t = item.type === 'UNIC' ? 'UNICOM' : (item.type === 'CLD' ? 'CLNC' : item.type);
      if (!byMhz.has(k)) byMhz.set(k, { mhz: item.mhz, types: [t] });
      else if (!byMhz.get(k).types.includes(t)) byMhz.get(k).types.push(t);
    }
    if (byMhz.size === 0) return '';

    const rank = (ts) => {
      const s = ts.join('/');
      if (/ATIS|AWOS|ASOS|WX/.test(s)) return 1;
      if (/GND|CLNC/.test(s)) return 2;
      if (/TWR|CTAF/.test(s)) return 3;
      if (/UNICOM/.test(s)) return 4;
      return 5;
    };
    const entries = Array.from(byMhz.values()).sort((a, b) => rank(a.types) - rank(b.types) || a.mhz - b.mhz);

    return `
      <div>
        <div class="section-heading">📻 Frequencies (MHz)</div>
        <div class="freq-chips-bar">
          ${entries.map(e => `
            <div class="freq-chip">
              <span class="freq-type">${escHtml(e.types.join('/'))}</span>
              <span class="freq-mhz">${e.mhz.toFixed(2)}</span>
            </div>
          `).join('')}
        </div>
      </div>
    `;
  }

  // --- Airport Inspector Break-Even & What-If Panel Helpers (Phase E v4.8.0) ---
  function buildInspectorEconStripHtml(tripEcon) {
    if (!tripEcon || tripEcon.isOriginItself) return '';
    let netVal = '--';
    let netCls = '';
    if (typeof tripEcon.netSavings === 'number') {
      if (tripEcon.netSavings >= 1) { netVal = `+$${tripEcon.netSavings.toFixed(0)} saved`; netCls = 'is-save'; }
      else if (tripEcon.netSavings <= -1) { netVal = `-$${Math.abs(tripEcon.netSavings).toFixed(0)} worse`; netCls = 'is-worse'; }
      else { netVal = 'Break-even'; }
    }
    return `
      <div class="inspector-econ-strip" title="True round-trip calculation from Home Base (${tripEcon.gallons} gal buy + ${tripEcon.rtBurnGal.toFixed(1)} gal RT burn)">
        <div class="econ-cell">
          <div class="econ-cell-k">Effective ${isCadLitreDisplay() ? 'CA$/L' : '$/gal'}</div>
          <div class="econ-cell-v">${escHtml(formatPumpPrice(tripEcon.effPricePerGal, { compact: true }))}</div>
        </div>
        <div class="econ-cell">
          <div class="econ-cell-k">Net vs Home</div>
          <div class="econ-cell-v ${netCls}">${escHtml(netVal)}</div>
        </div>
        <div class="econ-cell">
          <div class="econ-cell-k">RT Burn / Time</div>
          <div class="econ-cell-v">${tripEcon.rtBurnGal.toFixed(1)}g · ${formatMinutesShort(tripEcon.rtMinutes)}</div>
        </div>
      </div>
    `;
  }

  function buildBreakEvenCardHtml(apt, fuelInfo, corridorAlt) {
    const homeBreakEven = computeHomeBaseBreakEvenPrice(apt);
    const routeBreakEven = (
      STATE.activeRoute &&
      corridorAlt &&
      typeof corridorAlt.breakeven_price === 'number' &&
      Number.isFinite(corridorAlt.breakeven_price) &&
      corridorAlt.breakeven_price > 0
    ) ? corridorAlt.breakeven_price : null;

    if (!homeBreakEven && routeBreakEven === null) return '';

    let homeHtml = '';
    if (homeBreakEven) {
      if (!homeBreakEven.viable) {
        homeHtml = `
          <div class="breakeven-row">
            <span class="breakeven-label">🎯 Break-even vs ${escHtml(homeBreakEven.homeCode)}:</span>
            <span class="breakeven-val">N/A</span>
          </div>
          <div class="breakeven-delta is-needed">Not viable at $${Math.round(homeBreakEven.opCostHr)}/hr operating cost</div>
        `;
      } else {
        const beFormatted = formatPumpPrice(homeBreakEven.breakevenPrice, { withUnit: true });
        const homeFormatted = formatPumpPrice(homeBreakEven.homePrice, { withUnit: true });
        let deltaHtml = `<div class="breakeven-delta">Price below ${escHtml(beFormatted)} beats ${escHtml(homeBreakEven.homeCode)} (${escHtml(homeFormatted)} · ${homeBreakEven.gallons}g)</div>`;
        if (fuelInfo && typeof fuelInfo.price === 'number' && Number.isFinite(fuelInfo.price)) {
          const diff = fuelInfo.price - homeBreakEven.breakevenPrice;
          const diffDisplay = isCadLitreDisplay()
            ? `CA$${Math.abs(usdGalToCadLitre(diff)).toFixed(2)}/L`
            : `$${Math.abs(diff).toFixed(2)}/gal`;
          if (diff > 0.005) {
            deltaHtml = `<div class="breakeven-delta is-needed">needs -${escHtml(diffDisplay)} to beat ${escHtml(homeBreakEven.homeCode)}</div>`;
          } else if (diff < -0.005) {
            deltaHtml = `<div class="breakeven-delta is-beating">saves ${escHtml(diffDisplay)} below break-even</div>`;
          } else {
            deltaHtml = `<div class="breakeven-delta is-beating">at break-even vs ${escHtml(homeBreakEven.homeCode)}</div>`;
          }
        }
        homeHtml = `
          <div class="breakeven-row">
            <span class="breakeven-label">🎯 Break-even vs ${escHtml(homeBreakEven.homeCode)}:</span>
            <span class="breakeven-val">${escHtml(beFormatted)}</span>
          </div>
          ${deltaHtml}
        `;
      }
    }

    const routeHtml = routeBreakEven !== null
      ? `
        <div class="breakeven-row${homeBreakEven ? ' breakeven-route-row' : ''}">
          <span class="breakeven-label">✈️ Route stop break-even:</span>
          <span class="breakeven-val">≤ ${escHtml(formatPumpPrice(routeBreakEven, { withUnit: true }))}</span>
        </div>
      `
      : '';

    return `<div class="breakeven-card">${homeHtml}${routeHtml}</div>`;
  }

  function buildWhatIfCatchmentHtml(apt, simPrice) {
    const stats = computeAirportCatchmentStats(apt, simPrice);
    const pStr = `$${Number(simPrice).toFixed(2)}/gal`;
    const beatsWord = stats.beatsHomeCount === 1 ? 'airport' : 'airports';
    const winsWord = stats.winsTopSpotCount === 1 ? 'airport' : 'airports';
    return `
      <div>At <strong>${escHtml(pStr)}</strong>: cheaper than home pump for <strong>${stats.beatsHomeCount}</strong> nearby ${beatsWord} · <strong>#1 best run</strong> for <strong>${stats.winsTopSpotCount}</strong> ${winsWord} (within ${stats.radiusNm} NM)</div>
      <div class="whatif-catchment-stats">
        <div class="whatif-catchment-metric">
          <span>Beats Home Pump</span>
          <strong>${stats.beatsHomeCount} / ${stats.evaluatedCount}</strong>
        </div>
        <div class="whatif-catchment-metric">
          <span>#1 Best Run (${stats.radiusNm} NM)</span>
          <strong>${stats.winsTopSpotCount}</strong>
        </div>
      </div>
    `;
  }

  function buildWhatIfPanelHtml(apt, homeBreakEven) {
    if (!isAuthenticatedPilot() || !STATE.whatIfMode || !apt) return '';
    const realFuelInfo = getEffectiveFuelInfo(apt, { ignoreWhatIf: true });
    const wiEntry = getWhatIfPriceEntry(apt);
    const fallbackMid = (Number.isFinite(STATE.p30) && Number.isFinite(STATE.p70))
      ? Math.round(((STATE.p30 + STATE.p70) / 2) * 100) / 100
      : 6.00;
    const basePrice = (realFuelInfo && typeof realFuelInfo.price === 'number') ? realFuelInfo.price : fallbackMid;
    const activePrice = wiEntry ? wiEntry.price : basePrice;
    const sliderMin = Math.max(1.00, Math.round((Math.min(basePrice, activePrice) - 2.50) * 20) / 20);
    const sliderMax = Math.min(15.00, Math.round((Math.max(basePrice, activePrice) + 2.50) * 20) / 20);
    const sliderVal = Math.max(sliderMin, Math.min(sliderMax, activePrice));
    const subText = realFuelInfo
      ? (wiEntry ? `Real $${realFuelInfo.price.toFixed(2)} → Sim $${wiEntry.price.toFixed(2)}` : `Real: $${realFuelInfo.price.toFixed(2)}/gal`)
      : (wiEntry ? `Real: None → Sim $${wiEntry.price.toFixed(2)}` : 'Real: No quote');
    const canBreakEven = Boolean(homeBreakEven && homeBreakEven.viable);
    const beTitle = canBreakEven
      ? `Set simulated price to $${homeBreakEven.breakevenPrice.toFixed(2)}/gal break-even vs ${homeBreakEven.homeCode}`
      : 'Set a priced Home Base (different from this airport) to use Break-Even';

    return `
      <div class="whatif-panel" id="inspector-whatif-panel">
        <div class="whatif-panel-header">
          <span>🧪 What-If Price Sandbox</span>
          <span class="whatif-panel-sub" id="whatif-panel-sub">${escHtml(subText)}</span>
        </div>
        <div class="whatif-controls-row">
          <input type="number" id="whatif-price-input" class="whatif-price-input" min="0.50" max="30.00" step="0.01" value="${activePrice.toFixed(2)}" aria-label="Simulated fuel price per gallon" />
          <input type="range" id="whatif-price-slider" class="whatif-slider" min="${sliderMin.toFixed(2)}" max="${sliderMax.toFixed(2)}" step="0.05" value="${sliderVal.toFixed(2)}" aria-label="Adjust simulated fuel price" />
        </div>
        <div class="whatif-panel-actions">
          <button type="button" id="btn-whatif-set-breakeven" class="btn-hud btn-whatif-action"${canBreakEven ? '' : ' disabled'} title="${escHtml(beTitle)}">🎯 Set Break-Even</button>
          <button type="button" id="btn-whatif-clear-apt" class="btn-hud btn-hud-subtle"${wiEntry ? '' : ' style="display:none;"'} title="Restore real pump price for this airport">↺ Restore Real</button>
          ${STATE.activeRoute ? '<button type="button" id="btn-whatif-replan-route" class="btn-hud btn-hud-primary" title="Re-plan active route using current What-If prices">✈️ Re-plan Route w/ What-If</button>' : ''}
        </div>
        <div class="whatif-catchment-box" id="whatif-catchment-box">
          ${buildWhatIfCatchmentHtml(apt, activePrice)}
        </div>
      </div>
    `;
  }

  function updateInspectorWhatIfLiveUI(apt) {
    if (!apt) return;
    const r = apt._render || {};
    const fuelInfo = r.fuelInfo || getEffectiveFuelInfo(apt);
    const realFuelInfo = getEffectiveFuelInfo(apt, { ignoreWhatIf: true });
    const wiEntry = getWhatIfPriceEntry(apt);
    const corridorAlt = STATE.corridorCandidateMap.get(apt.icao) || STATE.corridorCandidateMap.get(apt.faa);
    const tripEcon = fuelInfo ? calculateTripFuelCost(apt, fuelInfo.price) : null;

    const heroBox = document.getElementById('inspector-price-hero');
    if (heroBox) {
      heroBox.className = `inspector-price-hero ${r.tierClass || ''}`.trim();
    }
    const heroValEl = document.getElementById('inspector-hero-price-val');
    if (heroValEl && fuelInfo) {
      heroValEl.style.fontSize = '';
      heroValEl.style.color = '';
      const simTag = fuelInfo.isSimulated ? '<span class="badge-whatif-icon" title="Simulated What-If price">🧪</span> ' : '';
      const primaryHtml = isCadLitreDisplay()
        ? (() => {
            const nativeCad = getNativeCadLitrePrice(fuelInfo);
            const cadVal = nativeCad !== null ? nativeCad : usdGalToCadLitre(fuelInfo.price);
            return `CA$${cadVal.toFixed(2)}<span style="font-size:0.78rem;font-weight:700;color:var(--text-muted);">/L</span>`;
          })()
        : `$${fuelInfo.price.toFixed(2)}<span style="font-size:0.78rem;font-weight:700;color:var(--text-muted);">/gal</span>`;
      heroValEl.innerHTML = `${simTag}${primaryHtml}`;
    }
    const heroDualEl = document.getElementById('inspector-hero-dual-hint');
    if (heroDualEl && fuelInfo) {
      const secHint = formatSecondaryPriceHint(fuelInfo.price, apt, fuelInfo);
      heroDualEl.innerHTML = secHint ? `<span class="price-dual-hint">≈ ${escHtml(secHint)}</span>` : '';
    }
    const heroMetaEl = document.getElementById('inspector-hero-price-meta');
    if (heroMetaEl && fuelInfo && fuelInfo.isSimulated) {
      heroMetaEl.style.color = '';
      heroMetaEl.innerHTML = `${escHtml(fuelInfo.type)} • <span class="badge-whatif-icon">🧪 Simulated What-If</span>`;
    }
    const heroDateEl = document.getElementById('inspector-hero-date-meta');
    if (heroDateEl && fuelInfo && fuelInfo.isSimulated) {
      heroDateEl.textContent = 'Local sandbox simulation — never saved to server';
    }
    const confirmBtn = document.getElementById('btn-confirm-price');
    if (confirmBtn && fuelInfo && fuelInfo.isSimulated) {
      confirmBtn.style.display = 'none';
    }

    const econWrap = document.getElementById('inspector-econ-wrap');
    if (econWrap) {
      econWrap.innerHTML = buildInspectorEconStripHtml(tripEcon);
    }

    const beWrap = document.getElementById('inspector-breakeven-wrap');
    if (beWrap) {
      beWrap.innerHTML = buildBreakEvenCardHtml(apt, fuelInfo, corridorAlt);
    }

    const homeBreakEven = computeHomeBaseBreakEvenPrice(apt);
    const beBtn = document.getElementById('btn-whatif-set-breakeven');
    if (beBtn) {
      const canBE = Boolean(homeBreakEven && homeBreakEven.viable);
      beBtn.disabled = !canBE;
      beBtn.title = canBE
        ? `Set simulated price to $${homeBreakEven.breakevenPrice.toFixed(2)}/gal break-even vs ${homeBreakEven.homeCode}`
        : 'Set a priced Home Base (different from this airport) to use Break-Even';
    }

    const subEl = document.getElementById('whatif-panel-sub');
    if (subEl) {
      subEl.textContent = realFuelInfo
        ? (wiEntry ? `Real $${realFuelInfo.price.toFixed(2)} → Sim $${wiEntry.price.toFixed(2)}` : `Real: $${realFuelInfo.price.toFixed(2)}/gal`)
        : (wiEntry ? `Real: None → Sim $${wiEntry.price.toFixed(2)}` : 'Real: No quote');
    }
    const clearBtn = document.getElementById('btn-whatif-clear-apt');
    if (clearBtn) {
      clearBtn.style.display = wiEntry ? 'inline-flex' : 'none';
    }

    const catchBox = document.getElementById('whatif-catchment-box');
    const wiInputEl = document.getElementById('whatif-price-input');
    const parsedInputPrice = wiInputEl ? Number(wiInputEl.value) : NaN;
    const simPrice = wiEntry
      ? wiEntry.price
      : (fuelInfo ? fuelInfo.price : (Number.isFinite(parsedInputPrice) && parsedInputPrice > 0 ? parsedInputPrice : null));
    if (catchBox && typeof simPrice === 'number' && Number.isFinite(simPrice)) {
      catchBox.innerHTML = buildWhatIfCatchmentHtml(apt, simPrice);
    }
  }

  function renderInspector(apt, isLoading = false) {
    const host = document.getElementById('inspector-content');
    if (!host || !apt) return;

    const r = apt._render || {};
    const fuelInfo = r.fuelInfo || getEffectiveFuelInfo(apt);
    const dateInfo = getAirportDateInfo(apt, fuelInfo);
    const isFav = isFavoriteAirport(apt.icao);
    const isOrigin = isAirportCurrentOrigin(apt);
    const originDist = getOriginDistanceInfo(apt);
    const tripEcon = fuelInfo ? calculateTripFuelCost(apt, fuelInfo.price) : null;
    const corridorAlt = STATE.corridorCandidateMap.get(apt.icao) || STATE.corridorCandidateMap.get(apt.faa);
    const routeStopInfo = getRouteStopMap().get(apt.icao);
    const homeBreakEven = computeHomeBaseBreakEvenPrice(apt);

    const identParts = [apt.icao];
    if (apt.faa && apt.faa !== apt.icao) identParts.push(`/ ${apt.faa}`);
    const identHeader = identParts.join(' ');
    const elevStr = (apt.elevation_ft !== undefined && apt.elevation_ft !== null) ? `${Number(apt.elevation_ft).toLocaleString()} ft MSL` : 'Elev N/A';

    const isPrivate = isPrivateAirport(apt);
    const privateBadgeHtml = isPrivate
      ? '<span class="inspector-private-badge" title="Private-use airfield — Prior Permission Required">🔒 PRIVATE / PPR</span>'
      : '';
    const privateNoticeHtml = isPrivate
      ? `<div class="inspector-private-notice" role="note">
          <span class="inspector-private-notice-icon" aria-hidden="true">🔒</span>
          <span>Private-use airport — Prior Permission Required (PPR). Fuel availability may be limited to residents or club members.</span>
        </div>`
      : '';
    const facilityBadge = apt.facility_type === 'military'
      ? '<span class="facility-badge is-military">🎖️ Military</span>'
      : (apt.facility_type === 'seaplane' ? '<span class="facility-badge is-seaplane">🌊 Seaplane</span>' : '');

    // Published FAA fuel grades & Known FBO fuel facilities (US & Canada airports without active priced fuel)
    const faaFuelTypes = Array.isArray(apt.faa_fuel_types)
      ? apt.faa_fuel_types.map((ft) => String(ft || '').trim()).filter(Boolean)
      : [];
    const faaFuelRemarks = Array.isArray(apt.faa_fuel_remarks)
      ? apt.faa_fuel_remarks.map((rmk) => String(rmk || '').trim()).filter(Boolean)
      : [];
    const knownFbos = (!isLoading && !fuelInfo && Array.isArray(apt.known_fbos))
      ? apt.known_fbos.filter((kf) => kf && typeof kf === 'object' && (kf.name || (Array.isArray(kf.fuel_types) && kf.fuel_types.length > 0)))
      : [];
    const knownFuelGradesSummary = (() => {
      if (isLoading || fuelInfo) return '';
      const seen = new Set();
      const ordered = [];
      knownFbos.forEach((kf) => {
        const kfGrades = (Array.isArray(kf.fuel_types) && kf.fuel_types.length > 0)
          ? kf.fuel_types
          : faaFuelTypes;
        kfGrades.forEach((ft) => {
          const clean = String(ft || '').trim();
          if (clean && !seen.has(clean)) {
            seen.add(clean);
            ordered.push(clean);
          }
        });
      });
      if (ordered.length === 0 && faaFuelTypes.length > 0) {
        faaFuelTypes.forEach((ft) => {
          if (ft && !seen.has(ft)) {
            seen.add(ft);
            ordered.push(ft);
          }
        });
      }
      return ordered.join(', ');
    })();

    // Price Hero
    let heroPriceHtml = '';
    if (isLoading) {
      heroPriceHtml = `
        <div>
          <div class="hero-price-val"><span class="badge-loading-spinner">⏳</span> Loading...</div>
          <div class="hero-price-meta">Fetching latest retail FBO fuel rates</div>
        </div>
      `;
    } else if (fuelInfo) {
      const isSimulatedHero = Boolean(fuelInfo.isSimulated);
      const isPersonalPending = !isSimulatedHero && Boolean(fuelInfo.fbo?.quarantined || apt.has_personal_quarantined);
      const confBadge = isSimulatedHero
        ? '<span class="badge-whatif-icon" title="Simulated What-If price">🧪 Simulated</span>'
        : (isPersonalPending
          ? '<span class="quarantine-badge" title="Showing your reported price — awaiting peer confirmation or feed update">⏳ Your Pending Report</span>'
          : ((dateInfo && dateInfo.isConfirmed)
            ? `<span class="confirm-badge">✓ Verified${dateInfo.confirmCount > 1 ? ' ×' + dateInfo.confirmCount : ''}</span>`
            : ''));
      const dateMeta = isSimulatedHero
        ? 'Local sandbox simulation — never saved to server'
        : (isPersonalPending
          ? 'Visible to you while awaiting 1 peer confirmation or feed update'
          : (dateInfo
            ? `${dateInfo.prefix}${dateInfo.dateStr}${dateInfo.isStale ? ' (Stale >30d)' : ''}`
            : 'Retail Fuel Quote'));
      const simHeroTag = isSimulatedHero ? '<span class="badge-whatif-icon" title="Simulated What-If price">🧪</span> ' : '';
      const heroPrimaryVal = isCadLitreDisplay()
        ? (() => {
            const nativeCad = getNativeCadLitrePrice(fuelInfo);
            const cadVal = nativeCad !== null ? nativeCad : usdGalToCadLitre(fuelInfo.price);
            return `CA$${cadVal.toFixed(2)}<span style="font-size:0.78rem;font-weight:700;color:var(--text-muted);">/L</span>`;
          })()
        : `$${fuelInfo.price.toFixed(2)}<span style="font-size:0.78rem;font-weight:700;color:var(--text-muted);">/gal</span>`;
      const heroSecondaryHint = formatSecondaryPriceHint(fuelInfo.price, apt, fuelInfo);
      const heroSecondaryHtml = `<div id="inspector-hero-dual-hint">${heroSecondaryHint ? `<span class="price-dual-hint">≈ ${escHtml(heroSecondaryHint)}</span>` : ''}</div>`;
      const isCaTaxInclHero = Boolean(apt.country === 'CA' && !isSimulatedHero && fuelInfo.tax_included);
      const heroTaxTagHtml = isCaTaxInclHero
        ? ' <span class="ca-tax-tag" title="Quoted rate includes applicable Canadian local taxes">incl. tax</span>'
        : '';
      const hasHeroDiscount = Boolean(!isSimulatedHero && fuelInfo.discountLabel && typeof fuelInfo.retailPrice === 'number' && fuelInfo.retailPrice > fuelInfo.price);
      const heroStrikeHtml = hasHeroDiscount
        ? `<span class="retail-strike-price" title="Retail pump price before personal discount">${escHtml(formatPumpPrice(fuelInfo.retailPrice, { withUnit: false }))}</span>`
        : '';
      const heroDiscountBadgeHtml = hasHeroDiscount
        ? `<span class="discount-applied-badge" title="Personal discount applied (local &amp; synced to your account only)">🏷️ ${escHtml(fuelInfo.discountLabel)}</span>`
        : '';
      heroPriceHtml = `
        <div>
          <div class="hero-price-val" id="inspector-hero-price-val">${simHeroTag}${heroPrimaryVal}${heroStrikeHtml}</div>
          ${heroDiscountBadgeHtml ? `<div class="hero-discount-row">${heroDiscountBadgeHtml}</div>` : ''}
          ${heroSecondaryHtml}
          <div class="hero-price-meta" id="inspector-hero-price-meta">${escHtml(fuelInfo.type)} • ${escHtml(fuelInfo.service)}${heroTaxTagHtml} ${confBadge}</div>
          <div class="hero-price-meta" id="inspector-hero-date-meta" style="color:var(--text-muted);">${escHtml(dateMeta)}</div>
        </div>
        <div class="hero-quick-btns">
          ${(isPersonalPending || isSimulatedHero) ? '' : '<button type="button" class="btn-hud btn-confirm-price" id="btn-confirm-price">✓ Confirm</button>'}
          <button type="button" class="btn-hud" id="btn-toggle-report-price">📝 Report</button>
        </div>
      `;
    } else if (r.hasOtherFuelOnly) {
      const missingHeading = STATE.selectedFuelType !== 'all'
        ? `No ${STATE.selectedFuelType} Reported`
        : (STATE.selectedService === 'self'
          ? 'No Self-Serve Fuel'
          : (STATE.selectedService === 'full' ? 'No Full-Serve Fuel' : 'No Avgas Reported'));
      heroPriceHtml = `
        <div>
          <div class="hero-price-val" id="inspector-hero-price-val" style="font-size:1.15rem;color:var(--text-muted);">${escHtml(missingHeading)}</div>
          <div class="hero-price-meta" id="inspector-hero-price-meta" style="color:var(--accent-cyan);">${r.otherFuelSummary ? `Available: ${escHtml(r.otherFuelSummary)}` : ''}</div>
          <div class="hero-price-meta" id="inspector-hero-date-meta" style="color:var(--text-muted);"></div>
        </div>
        <div class="hero-quick-btns">
          <button type="button" class="btn-hud" id="btn-toggle-report-price">📝 Report</button>
        </div>
      `;
    } else {
      const knownHeroMeta = knownFuelGradesSummary
        ? `Available: ${escHtml(knownFuelGradesSummary)} • Price Unknown`
        : '';
      const unpricedHeroHeading = (knownFuelGradesSummary || knownFbos.length > 0)
        ? 'No Quote Yet'
        : (r.isNoFuel ? 'No Fuel Reported' : (isPrivate ? 'No Fuel Price Reported' : 'No Quote Yet'));
      heroPriceHtml = `
        <div>
          <div class="hero-price-val" id="inspector-hero-price-val" style="font-size:1.15rem;color:var(--text-muted);">${escHtml(unpricedHeroHeading)}</div>
          <div class="hero-price-meta" id="inspector-hero-price-meta"${knownHeroMeta ? ' style="color:var(--accent-cyan);"' : ''}>${knownHeroMeta}</div>
          <div class="hero-price-meta" id="inspector-hero-date-meta" style="color:var(--text-muted);"></div>
        </div>
        <div class="hero-quick-btns">
          <button type="button" class="btn-hud" id="btn-toggle-report-price">📝 Report Price</button>
        </div>
      `;
    }

    // Pending / Quarantined Community Reports Banner (peer confirmation or personal notice)
    const isAdminUser = Boolean(STATE.authUser?.is_admin);
    const inspectorAdminReportsById = new Map();
    const pendingReports = Array.isArray(apt._pendingReports) ? apt._pendingReports : [];
    let pendingReportsHtml = '';
    if (pendingReports.length > 0) {
      const itemsHtml = pendingReports.map(rep => {
        const repId = Number(rep.id || 0);
        const ageTxt = formatRelativeTime(rep.reported_iso || rep.created_iso);
        const priceTxt = formatPumpPrice(Number(rep.price), { withUnit: true, fuelInfo: rep });
        if (isAdminUser && repId > 0) {
          inspectorAdminReportsById.set(repId, {
            id: repId,
            icao: rep.icao || apt.icao,
            fbo_name: rep.fbo_name || '',
            fuel_type: rep.fuel_type || '100LL',
            service_type: rep.service_type || 'Self-Serve',
            price: Number(rep.price),
            native_price: rep.native_price,
            native_currency: rep.native_currency,
            native_unit: rep.native_unit,
            notes: rep.notes || '',
            status: rep.status || 'quarantined'
          });
        }
        const adminBtnsHtml = (isAdminUser && repId > 0)
          ? `<div class="admin-report-actions">
              <button type="button" class="btn-hud btn-admin-mini" data-admin-edit-report="${repId}" title="Admin: Edit pilot report">✏️ Edit</button>
              <button type="button" class="btn-hud btn-hud-danger btn-admin-mini" data-admin-del-report="${repId}" title="Admin: Delete pilot report">🗑️ Delete</button>
            </div>`
          : '';
        const editSlotHtml = (isAdminUser && repId > 0)
          ? `<div class="admin-report-edit-slot" data-admin-edit-slot="pending-${repId}"></div>`
          : '';
        if (rep.is_mine) {
          return `
            <div class="pending-report-row is-mine">
              <div class="pending-report-row-top">
                <div class="pending-report-info">
                  <div class="pending-report-title">⏳ Your report: <strong>${escHtml(priceTxt)}</strong> (${escHtml(rep.fuel_type)} ${escHtml(rep.service_type)})</div>
                  <div class="pending-report-sub">Shown for you now • Quarantined for others until another pilot confirms or feed updates (${escHtml(ageTxt)})</div>
                </div>
                ${adminBtnsHtml ? `<div class="pending-report-cta">${adminBtnsHtml}</div>` : ''}
              </div>
              ${editSlotHtml}
            </div>
          `;
        }
        const btnHtml = rep.already_confirmed
          ? '<span class="pending-confirmed-tag">✓ You confirmed</span>'
          : `<button type="button" class="btn-hud btn-hud-primary btn-confirm-quarantined" data-report-id="${repId}" data-report-price="${Number(rep.price).toFixed(2)}">✓ Confirm ${escHtml(priceTxt)}</button>`;
        return `
          <div class="pending-report-row">
            <div class="pending-report-row-top">
              <div class="pending-report-info">
                <div class="pending-report-title">⏳ Pending pilot report: <strong>${escHtml(priceTxt)}</strong> (${escHtml(rep.fuel_type)} ${escHtml(rep.service_type)})</div>
                <div class="pending-report-sub">${escHtml(rep.fbo_name || 'Pump')} • Reported ${escHtml(ageTxt)}${rep.notes ? ' • ' + escHtml(rep.notes) : ''}</div>
              </div>
              <div class="pending-report-cta">${btnHtml}${adminBtnsHtml}</div>
            </div>
            ${editSlotHtml}
          </div>
        `;
      }).join('');
      pendingReportsHtml = `<div class="pending-reports-box">${itemsHtml}</div>`;
    }

    // Trip Economics Strip (when Home Base configured)
    const econStripHtml = buildInspectorEconStripHtml(tripEcon);
    const breakEvenCardHtml = buildBreakEvenCardHtml(apt, fuelInfo, corridorAlt);
    const whatIfPanelHtml = buildWhatIfPanelHtml(apt, homeBreakEven);

    // Interactive Corridor Swap / Avoid Callout when Route is active
    let corridorCalloutHtml = '';
    if (STATE.activeRoute) {
      const code = (apt.icao || '').toUpperCase().trim();
      const isPinned = STATE.routePinStops.includes(code);
      const isAvoided = STATE.routeAvoidStops.includes(code);
      const isEndpoint = routeStopInfo && (routeStopInfo.isFirst || routeStopInfo.isLast);

      if (!isEndpoint) {
        const deltaInfo = corridorAlt
          ? `Corridor alt: ${corridorAlt.detour_nm >= 0 ? '+' + Math.round(corridorAlt.detour_nm) + ' NM' : ''} ${typeof corridorAlt.delta_cost_usd === 'number' ? (corridorAlt.delta_cost_usd < 0 ? '• Save $' + Math.abs(corridorAlt.delta_cost_usd).toFixed(0) : '• +$' + corridorAlt.delta_cost_usd.toFixed(0)) : ''}`
          : (routeStopInfo ? `Active Route Stop #${routeStopInfo.index}` : 'Modify active route with this airport');
        corridorCalloutHtml = `
          <div class="inspector-corridor-callout">
            <span>${escHtml(deltaInfo)}</span>
            <div style="display:flex;gap:5px;flex-shrink:0;">
              <button type="button" class="btn-hud btn-hud-primary" id="btn-inspector-pin-stop" style="height:26px;font-size:0.70rem;padding:0 8px;">
                ${isPinned ? 'Unpin Stop' : '📌 Use as Stop'}
              </button>
              <button type="button" class="btn-hud btn-hud-danger" id="btn-inspector-avoid-stop" style="height:26px;font-size:0.70rem;padding:0 8px;" title="Exclude this airport from route planning and replan">
                ${isAvoided ? 'Allow Stop' : '✕ Skip Stop'}
              </button>
            </div>
          </div>
        `;
      }
    }

    // Runways summary
    const runwaysHtml = (apt.runways && apt.runways.length > 0)
      ? apt.runways.map(rw => `<strong>${escHtml(rw.id)}</strong> ${Number(rw.length || 0).toLocaleString()}' (${escHtml(rw.surface || 'Unknown')}${rw.lighted ? ', Lgt' : ''})`).join(' • ')
      : 'Not listed';

    // Known FBO Fuel Facilities / Published FAA Fuel Grades (when current price is unknown / quarantined)
    let knownFbosHtml = '';
    if (!isLoading && !fuelInfo && knownFbos.length > 0) {
      const knownCardsHtml = knownFbos.map((kf) => {
        const fboName = cleanFboDisplayName(kf.name || 'Local Fuel');
        const serviceTag = (typeof kf.service === 'string' && kf.service.trim())
          ? `<span class="ops-chip">${escHtml(kf.service.trim())}</span>`
          : '';
        const rawPhone = typeof kf.phone === 'string' ? kf.phone.trim() : '';
        const sanitizedTel = rawPhone.replace(/[^0-9+\-()]/g, '');
        const digitCount = rawPhone.replace(/\D/g, '').length;
        const phoneHtml = (rawPhone && digitCount >= 7)
          ? `<a href="tel:${escHtml(sanitizedTel)}" class="ca-known-fbo-phone">📞 ${escHtml(rawPhone)}</a>`
          : (rawPhone ? `<span class="ca-known-fbo-phone">📞 ${escHtml(rawPhone)}</span>` : '');
        const kfGrades = Array.isArray(kf.fuel_types)
          ? kf.fuel_types.map((ft) => String(ft || '').trim()).filter(Boolean)
          : [];
        const fuelTypes = kfGrades.length > 0 ? kfGrades : faaFuelTypes;
        const fuelRowsHtml = fuelTypes.length > 0
          ? fuelTypes.map((ft) => `
              <div class="ca-known-fuel-row">
                <span class="ca-known-fuel-grade">${escHtml(ft)}</span>
                <span class="ca-known-fuel-unknown">Price Unknown</span>
              </div>
            `).join('')
          : `
              <div class="ca-known-fuel-row">
                <span class="ca-known-fuel-grade">Retail Fuel</span>
                <span class="ca-known-fuel-unknown">Price Unknown</span>
              </div>
            `;
        const kfNotes = (typeof kf.notes === 'string' && kf.notes.trim())
          ? cleanFboNotes(kf.notes)
          : '';
        const headMetaHtml = (serviceTag || phoneHtml)
          ? `<div class="ca-known-fbo-head-meta">${serviceTag}${phoneHtml}</div>`
          : '';
        const kfProgramChipsHtml = renderFboProgramChipsHtml(kf);
        return `
          <div class="ca-known-fbo-card">
            <div class="ca-known-fbo-head">
              <span class="fbo-name">🏢 ${escHtml(fboName)}</span>
              ${headMetaHtml}
            </div>
            ${kfProgramChipsHtml}
            ${kfNotes ? `<p class="fbo-notes-line">${escHtml(kfNotes)}</p>` : ''}
            <div class="ca-known-fuel-rows">${fuelRowsHtml}</div>
          </div>
        `;
      }).join('');
      knownFbosHtml = `
        <div class="ca-known-fbo-list" aria-label="Known FBO Fuel Facilities">
          <div class="section-heading" style="margin-bottom:4px;">⛽ Known Fuel Facilities</div>
          ${knownCardsHtml}
        </div>
      `;
    } else if (!isLoading && !fuelInfo && !r.hasOtherFuelOnly && faaFuelTypes.length > 0) {
      const gradeRowsHtml = faaFuelTypes.map((ft) => `
        <div class="ca-known-fuel-row">
          <span class="ca-known-fuel-grade">${escHtml(ft)}</span>
          <span class="ca-known-fuel-unknown">Price Unknown</span>
        </div>
      `).join('');
      knownFbosHtml = `
        <div class="ca-known-fbo-list" aria-label="Available Fuel Grades">
          <div class="ca-known-fbo-card">
            <div class="ca-known-fbo-head">
              <span class="fbo-name">⛽ Available Fuel Grades (Price Unknown)</span>
            </div>
            <div class="ca-known-fuel-rows">${gradeRowsHtml}</div>
          </div>
        </div>
      `;
    }

    // Quarantined Historical Reference (>365 days) for Canadian airports without active fuel pricing
    const historicalNote = (typeof apt.historical_fuel_note === 'string') ? apt.historical_fuel_note.trim() : '';
    let historicalRefHtml = '';
    if (!isLoading && apt.country === 'CA' && !r.fuelInfo && !fuelInfo && historicalNote) {
      historicalRefHtml = `
        <div class="ca-historical-ref-card" role="note">
          <div class="ca-historical-ref-text">📜 Historical reference (&gt;1 yr old): <strong>${escHtml(historicalNote)}</strong> — excluded from route pricing.</div>
          <button type="button" class="btn-hud btn-hud-primary ca-historical-report-btn" id="btn-report-from-historical">⛽ Report Current Price (CA$/L)</button>
        </div>
      `;
    }

    // FBO Table
    const fbosWithFuels = (apt.fbos || []).filter(f => f && f.fuels && Object.keys(f.fuels).length > 0);
    const fboCommentsMap = (apt._fboComments && typeof apt._fboComments === 'object') ? apt._fboComments : {};
    let fbosHtml = '';
    if (fbosWithFuels.length > 0) {
      fbosWithFuels.forEach((fbo, fboIdx) => {
        let fboHasAdminEditableReport = false;
        const rows = Object.entries(fbo.fuels || {}).map(([k, f]) => {
          const retailVal = Number(f.price);
          const rowDisc = (!STATE.whatIfMode && Number.isFinite(retailVal) && retailVal > 0)
            ? computePersonalDiscountForFbo(apt, fbo, retailVal, f.type || '')
            : null;
          const displayVal = rowDisc ? rowDisc.netPrice : retailVal;
          const rowFuelInfo = rowDisc
            ? Object.assign({}, f, {
                native_price: (typeof f.native_price === 'number' && retailVal > 0)
                  ? Math.round(f.native_price * (displayVal / retailVal) * 100) / 100
                  : f.native_price
              })
            : f;
          const rowPrimary = formatPumpPrice(displayVal, {
            withUnit: isCadLitreDisplay(),
            compact: !isCadLitreDisplay(),
            fuelInfo: rowFuelInfo
          });
          const rowStrikeHtml = rowDisc
            ? `<span class="retail-strike-price is-table">${escHtml(formatPumpPrice(retailVal, { withUnit: false, compact: !isCadLitreDisplay(), fuelInfo: f }))}</span>`
            : '';
          const rowDiscBadgeHtml = rowDisc
            ? `<span class="discount-applied-badge is-compact">${escHtml(rowDisc.label)}</span>`
            : '';
          const rowSecondary = formatSecondaryPriceHint(displayVal, apt, rowFuelInfo);
          const rowSecondaryHtml = rowSecondary
            ? `<span class="price-dual-hint">${escHtml(rowSecondary)}</span>`
            : '';
          const rowTaxTagHtml = (apt.country === 'CA' && (f.tax_included || fbo.tax_included))
            ? `<span class="ca-tax-tag" title="Includes local taxes">incl. tax</span>`
            : '';
          const fReportId = Number(f.report_id || 0);
          let adminCellActionsHtml = '';
          if (isAdminUser && f.pilot_reported && fReportId > 0) {
            fboHasAdminEditableReport = true;
            if (!inspectorAdminReportsById.has(fReportId)) {
              inspectorAdminReportsById.set(fReportId, {
                id: fReportId,
                icao: apt.icao,
                fbo_name: fbo.name || '',
                fuel_type: f.type || k,
                service_type: f.service || 'Self-Serve',
                price: Number(f.price),
                native_price: f.native_price,
                native_currency: f.native_currency,
                native_unit: f.native_unit,
                notes: typeof f.notes === 'string' ? f.notes : '',
                status: (f.quarantined || fbo.quarantined) ? 'quarantined' : 'active'
              });
            }
            adminCellActionsHtml = `
              <div class="admin-report-actions is-inline-table">
                <button type="button" class="btn-hud btn-admin-mini" data-admin-edit-report="${fReportId}" title="Admin: Edit pilot report">✏️ Edit</button>
                <button type="button" class="btn-hud btn-hud-danger btn-admin-mini" data-admin-del-report="${fReportId}" title="Admin: Delete pilot report">🗑️ Delete</button>
              </div>
            `;
          }
          return `
          <tr>
            <td><strong>${escHtml(f.type || k)}</strong></td>
            <td class="service-cell">${escHtml(f.service || 'Self-Serve')}</td>
            <td class="price-cell"><div class="price-cell-main">${escHtml(rowPrimary)}${rowStrikeHtml}${rowDiscBadgeHtml}${rowSecondaryHtml}${rowTaxTagHtml}</div>${adminCellActionsHtml}</td>
          </tr>
        `;
        }).join('');
        const fboNoteParts = [];
        const primaryNotes = formatFboNotesForDisplay(fbo, dateInfo);
        if (primaryNotes) fboNoteParts.push(primaryNotes);
        Object.values(fbo.fuels || {}).forEach((f) => {
          if (f && typeof f.notes === 'string' && f.notes.trim()) {
            const fn = cleanFboNotes(f.notes);
            if (fn && !fboNoteParts.some((p) => p.toLowerCase().includes(fn.toLowerCase()))) {
              fboNoteParts.push(fn);
            }
          }
        });
        const notes = fboNoteParts.join(' • ');
        const badgeHtml = fbo.quarantined
          ? '<span class="quarantine-badge">⏳ Pending (Your View)</span>'
          : (fbo.pilot_reported ? '<span class="pilot-reported-badge">Pilot Report</span>' : '');
        const fboProgramChipsHtml = renderFboProgramChipsHtml(fbo);
        const displayFboName = cleanFboDisplayName(fbo.name);
        const rawKey = normalizeFboCommentKey(fbo.name);
        const cleanKey = normalizeFboCommentKey(displayFboName);
        const fboCommentsList = fboCommentsMap[rawKey] || (cleanKey !== rawKey ? fboCommentsMap[cleanKey] : null) || [];
        const canCommentHere = !fbo.quarantined;
        const commentsBlockHtml = canCommentHere
          ? renderFboCommentsBlockHtml(displayFboName, rawKey, fboIdx, fboCommentsList)
          : '';
        fbosHtml += `
          <div class="fbo-card${fbo.quarantined ? ' is-quarantined' : (fbo.pilot_reported ? ' is-pilot-reported' : '')}">
            <div class="fbo-header">
              <span class="fbo-name">🏢 ${escHtml(displayFboName)}${badgeHtml}</span>
              ${fbo.phone ? `<span class="fbo-phone">📞 ${escHtml(fbo.phone)}</span>` : ''}
            </div>
            ${fboProgramChipsHtml}
            ${notes ? `<p class="fbo-notes-line">${escHtml(notes)}</p>` : ''}
            <table class="fuels-table">
              <thead><tr><th>Grade</th><th>Service</th><th>Price</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
            ${fboHasAdminEditableReport ? `<div class="admin-report-edit-slot" data-admin-edit-slot="fbo-${fboIdx}"></div>` : ''}
            ${commentsBlockHtml}
          </div>
        `;
      });
    } else if (!isLoading) {
      fbosHtml = apt.country === 'CA'
        ? (knownFbos.length > 0
          ? `<div class="fbo-unreported-notice">Fuel facilities listed above have no current (&lt;1 yr) pump price on file. Submit today's rate in <strong>CA$/L</strong> or <strong>US$/gal</strong> using <strong>Report Price</strong> above.</div>`
          : (historicalNote
            ? `<div class="fbo-unreported-notice">No current (&lt;1 yr) fuel prices reported for this Canadian airfield. Pilots can submit today's pump rate in <strong>CA$/L</strong> or <strong>US$/gal</strong> using <strong>Report Price</strong> above.</div>`
            : `<div class="fbo-unreported-notice">No fuel prices reported yet for this Canadian airfield. Pilots can crowdsource local pump prices in <strong>CA$/L</strong> or <strong>US$/gal</strong> using <strong>Report Price</strong> above.</div>`))
        : (isPrivate
          ? `<div class="fbo-unreported-notice">No fuel prices reported yet for this private airpark. Residents or pilots with PPR can crowdsource current fuel rates using <strong>Report Price</strong> above.</div>`
          : ((knownFbos.length > 0 || faaFuelTypes.length > 0)
            ? `<div class="fbo-unreported-notice">Published fuel is available on field, but no current retail price is on file. Submit today's pump rate using <strong>Report Price</strong> above.</div>`
            : `<div class="fbo-unreported-notice">No active commercial FBO fuel pricing reported for this airfield.</div>`));
    }
    const faaFuelRemarksHtml = faaFuelRemarks.length > 0
      ? `<div class="faa-fuel-remarks-note" role="note"><span class="faa-fuel-remarks-label">📋 FAA Fuel Notes:</span> ${escHtml(faaFuelRemarks.join(' • '))}</div>`
      : '';

    const canConfirmPrice = Boolean(!isLoading && fuelInfo && !fuelInfo.isSimulated && !(fuelInfo.fbo?.quarantined || apt.has_personal_quarantined));
    const GENERIC_REPORT_FBO_NAMES = new Set([
      'local fuel',
      'pilot reported pump',
      'self-serve island',
      'local fuel / self-serve',
      'airport fuel facility',
      'airport fuel island'
    ]);
    const quickPickFboNames = (() => {
      const seen = new Set();
      const out = [];
      const addFboCandidate = (rawName) => {
        if (typeof rawName !== 'string') return;
        const clean = rawName.trim();
        if (!clean) return;
        const lower = clean.toLowerCase();
        if (GENERIC_REPORT_FBO_NAMES.has(lower) || seen.has(lower)) return;
        seen.add(lower);
        out.push(clean);
      };
      (Array.isArray(apt.fbos) ? apt.fbos : []).forEach((f) => {
        if (f && typeof f === 'object') addFboCandidate(f.name);
      });
      (Array.isArray(apt.known_fbos) ? apt.known_fbos : []).forEach((kf) => {
        if (kf && typeof kf === 'object') addFboCandidate(kf.name);
      });
      return out;
    })();
    const preferredKnownFbo = (Array.isArray(apt.known_fbos) ? apt.known_fbos : [])
      .map((kf) => (kf && typeof kf.name === 'string' ? kf.name.trim() : ''))
      .find((nm) => nm && !GENERIC_REPORT_FBO_NAMES.has(nm.toLowerCase())) || '';
    const defaultReportFbo = ((apt.fbos || []).find((f) => f && !f.pilot_reported && typeof f.name === 'string' && f.name.trim() && !GENERIC_REPORT_FBO_NAMES.has(f.name.trim().toLowerCase())) || {}).name?.trim()
      || preferredKnownFbo
      || '';
    const reportFboQuickPicksHtml = quickPickFboNames.length > 0
      ? `<div class="report-fbo-quickpicks" role="group" aria-label="Quick-pick FBO">${quickPickFboNames.map((name) => {
          const isMatch = Boolean(defaultReportFbo && defaultReportFbo.toLowerCase() === name.toLowerCase());
          return `<button type="button" class="report-fbo-chip${isMatch ? ' active' : ''}" data-pick-fbo="${escHtml(name)}" aria-pressed="${isMatch ? 'true' : 'false'}">⛽ ${escHtml(name)}</button>`;
        }).join('')}</div>`
      : '';
    const reportFboPlaceholder = apt.country === 'CA'
      ? 'Local Fuel / Self-Serve'
      : (isPrivate ? 'Airpark Co-Op / Self-Serve' : 'Self-Serve Island');
    const defaultReportUnit = (apt.country === 'CA' || isCadLitreDisplay()) ? 'CAD_L' : 'USD_GAL';
    const caHeaderBadge = apt.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
    const aoe = (apt && apt.customs_aoe && typeof apt.customs_aoe === 'object') ? apt.customs_aoe : null;
    const aoeLabel = aoe ? String(aoe.label || aoe.aoe_label || 'Customs AOE').trim() : '';
    const customsAoeBadgeHtml = (() => {
      if (!aoe || !aoeLabel) return '';
      const mods = [];
      if (aoe.canpass_only) mods.push('is-canpass');
      if (aoe.user_fee) mods.push('is-user-fee');
      const tip = aoe.canpass_only
        ? 'CANPASS Air membership required for customs clearance'
        : (aoe.user_fee
          ? 'US CBP User Fee Airport of Entry — processing fees may apply'
          : (String(aoe.agency || '').toUpperCase() === 'CBSA'
            ? 'CBSA Designated Airport of Entry'
            : 'Designated Customs Airport of Entry'));
      return `<span class="customs-aoe-badge${mods.length ? ' ' + mods.join(' ') : ''}" title="${escHtml(tip)}">🛂 ${escHtml(aoeLabel)}</span>`;
    })();
    const customsAoeCardHtml = (() => {
      if (!aoe || !aoeLabel) return '';
      const agencyCode = String(aoe.agency || '').toUpperCase().trim();
      const agencyName = agencyCode === 'CBSA' ? 'CBSA (Canada)' : (agencyCode === 'CBP' ? 'US CBP' : (agencyCode || 'Customs'));
      const cardMods = [];
      if (aoe.canpass_only) cardMods.push('is-canpass');
      if (aoe.user_fee) cardMods.push('is-user-fee');
      const tagChips = [];
      if (aoe.canpass_only) tagChips.push('<span class="customs-aoe-pill is-canpass">🪪 CANPASS Air Only</span>');
      if (aoe.user_fee) tagChips.push('<span class="customs-aoe-pill is-user-fee">💵 User Fee AOE</span>');
      if (aoe.seaplane_only) tagChips.push('<span class="customs-aoe-pill">🌊 Seaplane Only</span>');
      if (aoe.usda_preclear_eligible) tagChips.push('<span class="customs-aoe-pill is-usda">🌱 USDA Pre-Clear Eligible</span>');
      const rawPhone = typeof aoe.phone === 'string' ? aoe.phone.trim() : '';
      const cleanTel = rawPhone.replace(/[^+\d]/g, '');
      const phoneHtml = rawPhone
        ? `<div class="customs-aoe-row"><span class="customs-aoe-k">${agencyCode === 'CBSA' ? 'CBSA TRC' : 'Phone'}:</span> ${cleanTel.length >= 7 ? `<a href="tel:${escHtml(cleanTel)}" class="customs-aoe-link">${escHtml(rawPhone)}</a>` : `<span>${escHtml(rawPhone)}</span>`}</div>`
        : '';
      const hoursSummary = typeof aoe.hours_summary === 'string' ? aoe.hours_summary.trim() : '';
      const hoursHtml = hoursSummary
        ? `<div class="customs-aoe-row"><span class="customs-aoe-k">Hours:</span> <span>${escHtml(hoursSummary)}</span></div>`
        : '';
      let safeFactSheetUrl = '';
      if (typeof aoe.fact_sheet_url === 'string') {
        const candidateUrl = aoe.fact_sheet_url.trim();
        if (candidateUrl.startsWith('https://www.cbp.gov/')) {
          try {
            const parsedUrl = new URL(candidateUrl);
            if (parsedUrl.protocol === 'https:' && parsedUrl.hostname === 'www.cbp.gov') {
              safeFactSheetUrl = parsedUrl.href;
            }
          } catch (_e) {}
        }
      }
      const factSheetHtml = safeFactSheetUrl
        ? `<div class="customs-aoe-row"><a href="${escHtml(safeFactSheetUrl)}" target="_blank" rel="noopener noreferrer" class="customs-aoe-link">📄 US CBP GA Airport Fact Sheet ↗</a></div>`
        : '';
      return `
        <div>
          <div class="section-heading">🛂 Customs &amp; Border Clearance</div>
          <div class="customs-aoe-card${cardMods.length ? ' ' + cardMods.join(' ') : ''}">
            <div class="customs-aoe-card-head">
              <span class="customs-aoe-agency">${escHtml(agencyName)}</span>
              <span class="customs-aoe-type">${escHtml(aoeLabel)}</span>
            </div>
            ${tagChips.length ? `<div class="customs-aoe-pills">${tagChips.join('')}</div>` : ''}
            ${hoursHtml}
            ${phoneHtml}
            ${factSheetHtml}
            <div class="customs-aoe-note">Verify customs hours &amp; permission-to-land (eAPIS / CBSA TRC) before flight.</div>
          </div>
        </div>
      `;
    })();
    const encodedIcaoUrl = encodeURIComponent(apt.icao || '');
    const safeLat = Number(apt.lat);
    const safeLon = Number(apt.lon);
    const curAptDiscMatch = getAirportDiscountRule(apt);
    const curAptDiscRule = curAptDiscMatch?.rule || null;
    const myDiscountBtnLabel = curAptDiscRule
      ? `🏷️ My Discount (${formatDiscountRuleShort(curAptDiscRule)})`
      : '🏷️ My Discount';
    const isProminentSuggestFbo = Boolean(!isLoading && fbosWithFuels.length === 0 && (faaFuelTypes.length > 0 || knownFbos.length > 0 || !r.isNoFuel));
    const suggestFboProgramChipsHtml = FUEL_PROGRAMS.map((p) => (
      `<button type="button" class="suggest-fbo-prog-chip" data-suggest-prog="${escHtml(p.key)}" aria-pressed="false">${escHtml(p.label)}</button>`
    )).join('');

    host.innerHTML = `
      <div class="inspector-header">
        <div class="inspector-title-block">
          <div class="inspector-ident-row">
            <span class="inspector-ident">${escHtml(identHeader)}</span>
            ${privateBadgeHtml}
            ${facilityBadge}
            ${customsAoeBadgeHtml}
            <span class="ops-chip ${apt.tower ? 'is-twr' : ''}">${apt.tower ? '🗼 Towered' : '📻 Non-Towered'}</span>
          </div>
          <div class="inspector-name">${escHtml(apt.name || apt.icao)}</div>
          <div class="inspector-sub">📍 ${escHtml(apt.city || '')}${apt.state ? ', ' + escHtml(apt.state) : ''}${caHeaderBadge} • ${escHtml(elevStr)}${originDist ? ` • 🛫 ${escHtml(originDist.distFormatted)} (${originDist.bearing}° ${escHtml(originDist.direction)})` : ''}</div>
        </div>
        <div class="inspector-header-actions">
          <button type="button" class="btn-fav-star ${isFav ? 'is-fav' : ''}" id="btn-inspector-fav" title="${isFav ? 'Remove from Watchlist' : 'Star to Watchlist'}">${isFav ? '★' : '☆'}</button>
          <button type="button" class="modal-close-btn" id="btn-inspector-close" aria-label="Close Inspector">&times;</button>
        </div>
      </div>

      <div class="inspector-body">
        ${privateNoticeHtml}
        <div id="inspector-price-hero" class="inspector-price-hero ${r.tierClass || ''}">
          ${heroPriceHtml}
        </div>
        <div class="inspector-discount-bar">
          <button type="button" class="btn-hud inspector-discount-toggle${curAptDiscRule ? ' is-active' : ''}" id="btn-toggle-my-discount" aria-expanded="false" title="Set a personal per-airport fuel discount for ${escHtml(apt.faa || apt.icao)}">${escHtml(myDiscountBtnLabel)}</button>
          ${curAptDiscRule ? '<span class="inspector-discount-hint">Personal override active</span>' : '<span class="inspector-discount-hint">Overrides program discounts for this airport</span>'}
        </div>
        <div id="inspector-discount-editor" class="inspector-discount-editor" style="display: none;">
          <input type="number" id="inspector-discount-val" class="hud-number-input inspector-discount-val" min="${curAptDiscRule?.type === 'pct' ? '0.5' : '0.01'}" max="${curAptDiscRule?.type === 'pct' ? '50' : '5'}" step="${curAptDiscRule?.type === 'pct' ? '0.5' : '0.01'}" placeholder="${curAptDiscRule?.type === 'pct' ? '5' : '0.25'}" value="${curAptDiscRule ? escHtml(String(curAptDiscRule.value)) : ''}" aria-label="Per-airport discount amount" />
          <select id="inspector-discount-type" class="hud-select compact-select inspector-discount-type" aria-label="Discount type">
            <option value="flat"${(!curAptDiscRule || curAptDiscRule.type === 'flat') ? ' selected' : ''}>$/gal</option>
            <option value="pct"${curAptDiscRule?.type === 'pct' ? ' selected' : ''}>%</option>
          </select>
          <button type="button" class="btn-hud btn-hud-primary btn-inspector-disc-action" id="btn-save-my-discount">Save</button>
          <button type="button" class="btn-hud btn-hud-danger btn-inspector-disc-action" id="btn-clear-my-discount"${curAptDiscRule ? '' : ' disabled'}>Clear</button>
          <button type="button" class="btn-hud btn-hud-subtle btn-inspector-disc-action" id="btn-cancel-my-discount">Cancel</button>
        </div>
        ${canConfirmPrice ? '<div id="confirm-price-turnstile-slot" class="turnstile-slot turnstile-slot-inspector"></div>' : ''}

        <div id="inspector-econ-wrap">${econStripHtml}</div>
        <div id="inspector-breakeven-wrap">${breakEvenCardHtml}</div>
        ${whatIfPanelHtml}
        ${pendingReportsHtml}
        ${corridorCalloutHtml}
        ${knownFbosHtml}
        ${historicalRefHtml}

        <!-- Inline Pilot Report Form (hidden until toggled) -->
        <form id="pilot-report-form" class="pilot-report-panel" style="display: none;">
          <div id="pilot-report-auth-hint" class="pilot-report-auth-hint">
            ${STATE.authUser ? `🧑‍✈️ Submitting as <strong>${escHtml(STATE.authUser.email)}</strong>` : '🔒 Sign in with a verified email to submit price updates.'}
          </div>
          <div class="pilot-report-grid">
            <div>
              <label class="pilot-report-label" for="pilot-report-fuel">Fuel Grade</label>
              <select id="pilot-report-fuel" class="hud-select compact-select">
                ${['100LL', '94UL', '100UL', '100R', 'Mogas', 'Jet-A', 'SAF'].map(g => {
                  const pf = getActivePriorityFuel();
                  return `<option value="${g}"${pf === g ? ' selected' : ''}>${g}</option>`;
                }).join('')}
              </select>
            </div>
            <div>
              <label class="pilot-report-label" for="pilot-report-service">Service</label>
              <select id="pilot-report-service" class="hud-select compact-select">
                <option value="Self-Serve">Self-Serve</option>
                <option value="Full-Serve">Full-Serve</option>
              </select>
            </div>
            <div class="pilot-report-field-wide">
              <label class="pilot-report-label" id="pilot-report-price-label" for="pilot-report-price">${defaultReportUnit === 'CAD_L' ? 'Price (CA$/L)' : 'Price (US$/gal)'}</label>
              <div class="price-unit-row">
                <input type="number" id="pilot-report-price" class="hud-number-input" min="${defaultReportUnit === 'CAD_L' ? '0.50' : '2.00'}" max="${defaultReportUnit === 'CAD_L' ? '6.00' : '20.00'}" step="0.01" placeholder="${defaultReportUnit === 'CAD_L' ? '2.45' : '6.25'}" required />
                <select id="pilot-report-unit" class="hud-select compact-select" aria-label="Fuel price currency and unit">
                  <option value="USD_GAL"${defaultReportUnit === 'USD_GAL' ? ' selected' : ''}>USD/gal</option>
                  <option value="CAD_L"${defaultReportUnit === 'CAD_L' ? ' selected' : ''}>CAD/L</option>
                </select>
              </div>
            </div>
            <div class="pilot-report-field-wide">
              <label class="pilot-report-label" for="pilot-report-fbo">FBO / Pump</label>
              ${reportFboQuickPicksHtml}
              <input type="text" id="pilot-report-fbo" class="hud-number-input" maxlength="80" placeholder="${escHtml(reportFboPlaceholder)}" value="${escHtml(defaultReportFbo)}" />
            </div>
          </div>
          <div id="pilot-report-fx-preview" class="pilot-report-fx-preview"></div>
          <div class="pilot-report-notes-row">
            <input type="text" id="pilot-report-notes" class="hud-number-input" maxlength="160" placeholder="Optional note (e.g. cash discount)" />
            <input type="text" id="pilot-report-website" name="website" autocomplete="off" tabindex="-1" style="position:absolute;left:-9999px;width:1px;height:1px;" aria-hidden="true" />
          </div>
          <div id="pilot-report-status" class="pilot-report-status" style="display: none;" role="status" aria-live="polite"></div>
          <div class="pilot-report-actions">
            <button type="button" id="btn-cancel-report-price" class="btn-hud btn-hud-subtle">Cancel</button>
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-submit-pilot-report">✅ Submit Price Report</button>
          </div>
        </form>

        <!-- Runways & Quick Ops -->
        <div>
          <div class="section-heading">🛫 Runways</div>
          <div class="spec-item" style="font-size:0.76rem;line-height:1.45;">${runwaysHtml}</div>
        </div>

        ${buildCompactFrequenciesHtml(apt)}

        ${customsAoeCardHtml}

        <!-- FBO Directory & Rates -->
        <div>
          <div class="fbo-section-header-row">
            <div class="section-heading" style="margin-bottom:0;">⛽ FBO Fuel Rates</div>
            <button type="button" class="btn-hud btn-suggest-fbo${isProminentSuggestFbo ? ' btn-hud-primary is-prominent' : ''}" id="btn-toggle-suggest-fbo" aria-expanded="false" title="Suggest an FBO or self-serve fuel operator for ${escHtml(apt.faa || apt.icao)}">+ Suggest FBO</button>
          </div>
          <form id="suggest-fbo-form" class="suggest-fbo-panel" style="display: none;">
            <div class="suggest-fbo-title">🏢 Suggest FBO / Fuel Operator for ${escHtml(apt.faa || apt.icao)}</div>
            <div class="suggest-fbo-grid">
              <div class="suggest-fbo-field-wide">
                <label class="pilot-report-label" for="suggest-fbo-name">FBO / Operator Name *</label>
                <input type="text" id="suggest-fbo-name" class="hud-text-input" maxlength="90" required placeholder="e.g. Summit Aviation / City Self-Serve" autocomplete="off" />
              </div>
              <div class="suggest-fbo-field-wide">
                <span class="pilot-report-label">Brand / Fuel Programs (Optional)</span>
                <div class="suggest-fbo-program-chips" id="suggest-fbo-program-chips" role="group" aria-label="Fuel brand and programs">
                  ${suggestFboProgramChipsHtml}
                </div>
              </div>
              <div>
                <label class="pilot-report-label" for="suggest-fbo-phone">Phone (Optional)</label>
                <input type="tel" id="suggest-fbo-phone" class="hud-text-input" maxlength="40" placeholder="e.g. 555-234-5678" autocomplete="off" />
              </div>
              <div>
                <label class="pilot-report-label" for="suggest-fbo-website">Website (Optional)</label>
                <input type="url" id="suggest-fbo-website" class="hud-text-input" maxlength="160" placeholder="https://..." autocomplete="off" />
              </div>
              <div class="suggest-fbo-field-wide">
                <label class="pilot-report-label" for="suggest-fbo-notes">Notes (Optional)</label>
                <input type="text" id="suggest-fbo-notes" class="hud-text-input" maxlength="200" placeholder="e.g. 24/7 cardlock, crew car, tie-downs" autocomplete="off" />
              </div>
            </div>
            <div id="suggest-fbo-status" class="pilot-report-status" style="display: none;" role="status" aria-live="polite"></div>
            <div class="pilot-report-actions">
              <button type="button" id="btn-cancel-suggest-fbo" class="btn-hud btn-hud-subtle">Cancel</button>
              <button type="submit" id="btn-submit-suggest-fbo" class="btn-hud btn-hud-primary">✅ Submit</button>
            </div>
          </form>
          ${fbosHtml}
          ${faaFuelRemarksHtml}
        </div>

        <!-- 90-Day Price History Sparkline -->
        <div id="modal-price-history-section" class="price-history-card">
          <div class="price-history-header">
            <div class="section-heading" style="margin-bottom:0;">📈 90-Day Price Trend</div>
            <span class="trend-pill is-flat">Loading...</span>
          </div>
        </div>

        <!-- External Aviation Links -->
        <div class="external-links">
          <a href="https://www.airnav.com/airport/${encodedIcaoUrl}" target="_blank" rel="noopener noreferrer" class="link-pill">🌐 AirNav</a>
          <a href="https://skyvector.com/?ll=${safeLat},${safeLon}&chart=301&zoom=2" target="_blank" rel="noopener noreferrer" class="link-pill">🗺️ SkyVector</a>
          <a href="https://flightaware.com/live/airport/${encodedIcaoUrl}" target="_blank" rel="noopener noreferrer" class="link-pill">📡 FlightAware</a>
        </div>

        <div class="price-disclaimer-note">
          ⓘ Fuel prices are feed- &amp; pilot-sourced and may change without notice. Always verify current rates and availability directly with the FBO before flight.
        </div>
      </div>

      <div class="inspector-footer">
        <button type="button" class="btn-hud ${isOrigin ? 'is-origin-active' : ''}" id="btn-inspector-home" title="Set or clear as Home Base">
          <span>${isOrigin ? '✓ Home' : '🛫 Home'}</span>
        </button>
        <button type="button" class="btn-hud" id="btn-inspector-route-to" title="Set as Route Destination and switch to Route tab">
          <span>✈️ Route To</span>
        </button>
        <button type="button" class="btn-hud" id="btn-inspector-scan-here" title="Center Scan Ring on this airport">
          <span>📡 Scan</span>
        </button>
        ${STATE.authUser?.is_admin ? `<button type="button" class="btn-hud btn-hud-primary" id="btn-inspector-refresh" ${isLoading ? 'disabled' : ''} title="Admin: Refresh live feed quote"><span>🔄 Refresh</span></button>` : ''}
      </div>
    `;

    // Bind Inspector Listeners (keep confirm_price Turnstile lazy on click so browsing never pops up a challenge)
    cleanupTurnstileWidget('confirm_price');
    document.getElementById('btn-inspector-close')?.addEventListener('click', closeInspector);
    document.getElementById('btn-inspector-fav')?.addEventListener('click', () => toggleFavoriteAirport(apt));
    document.getElementById('btn-confirm-price')?.addEventListener('click', function () {
      confirmAirportPrice(apt, fuelInfo, this);
    });
    document.getElementById('btn-inspector-home')?.addEventListener('click', () => {
      if (isAirportCurrentOrigin(apt)) clearOriginAirport();
      else setOriginAirport(apt);
      renderInspector(apt, false);
    });
    document.getElementById('btn-inspector-route-to')?.addEventListener('click', () => {
      setDestinationAirport(apt);
      setActiveRailTab('route');
      if (STATE.originAirport) planFuelRoute(0);
    });
    document.getElementById('btn-inspector-scan-here')?.addEventListener('click', () => {
      STATE.ringEnabled = true;
      STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
      setActiveRailTab('nearby');
      panMapToAirport(apt);
      showToast(`📡 Scan Ring centered on ${apt.faa || apt.icao}`);
    });
    document.getElementById('btn-inspector-refresh')?.addEventListener('click', () => {
      inspectAirport(apt, true);
    });

    // Bind Per-FBO Comment Controls
    bindFboCommentListeners(host, apt);

    // Bind Per-Airport Quick Discount Editor (`🏷️ My Discount`)
    const btnMyDisc = document.getElementById('btn-toggle-my-discount');
    const myDiscEditor = document.getElementById('inspector-discount-editor');
    const myDiscValEl = document.getElementById('inspector-discount-val');
    const myDiscTypeEl = document.getElementById('inspector-discount-type');
    if (btnMyDisc && myDiscEditor) {
      const collapseMyDiscEditor = () => {
        myDiscEditor.style.display = 'none';
        btnMyDisc.setAttribute('aria-expanded', 'false');
      };
      btnMyDisc.addEventListener('click', () => {
        const opening = myDiscEditor.style.display === 'none';
        myDiscEditor.style.display = opening ? 'flex' : 'none';
        btnMyDisc.setAttribute('aria-expanded', opening ? 'true' : 'false');
        if (opening) myDiscValEl?.focus();
      });
      myDiscTypeEl?.addEventListener('change', () => {
        if (!myDiscValEl) return;
        const isPct = myDiscTypeEl.value === 'pct';
        myDiscValEl.min = isPct ? '0.5' : '0.01';
        myDiscValEl.max = isPct ? '50' : '5';
        myDiscValEl.step = isPct ? '0.5' : '0.01';
        myDiscValEl.placeholder = isPct ? '5' : '0.25';
      });
      document.getElementById('btn-cancel-my-discount')?.addEventListener('click', collapseMyDiscEditor);
      myDiscEditor.addEventListener('keydown', (ev) => {
        if (ev.key === 'Escape') {
          ev.preventDefault();
          ev.stopPropagation();
          collapseMyDiscEditor();
        } else if (ev.key === 'Enter') {
          ev.preventDefault();
          document.getElementById('btn-save-my-discount')?.click();
        }
      });
      document.getElementById('btn-save-my-discount')?.addEventListener('click', () => {
        const typeVal = myDiscTypeEl?.value === 'pct' ? 'pct' : 'flat';
        const numVal = Number(myDiscValEl?.value);
        const rule = normalizeDiscountRule({ type: typeVal, value: numVal });
        if (!rule) {
          showToast(typeVal === 'pct'
            ? '⚠️ Enter a percentage discount between 0.5% and 50%'
            : '⚠️ Enter a flat discount between $0.01 and $5.00/gal');
          myDiscValEl?.focus();
          return;
        }
        const targetCode = (apt.icao || apt.faa || '').toUpperCase().trim();
        const existingMatch = getAirportDiscountRule(apt);
        if (!existingMatch && Object.keys(STATE.airportDiscounts).length >= MAX_AIRPORT_DISCOUNTS) {
          showToast(`⚠️ Maximum ${MAX_AIRPORT_DISCOUNTS} per-airport discounts allowed`);
          return;
        }
        if (existingMatch && existingMatch.code !== targetCode) {
          delete STATE.airportDiscounts[existingMatch.code];
        }
        STATE.airportDiscounts[targetCode] = rule;
        saveFuelDiscountsLocal();
        persistFuelDiscountsRemote();
        refreshAllViews();
        renderInspector(apt, false);
        showToast(`🏷️ Saved ${formatDiscountRuleShort(rule)} discount for ${apt.faa || apt.icao}`);
      });
      document.getElementById('btn-clear-my-discount')?.addEventListener('click', () => {
        const existingMatch = getAirportDiscountRule(apt);
        if (!existingMatch) {
          collapseMyDiscEditor();
          return;
        }
        delete STATE.airportDiscounts[existingMatch.code];
        saveFuelDiscountsLocal();
        persistFuelDiscountsRemote();
        refreshAllViews();
        renderInspector(apt, false);
        showToast(`Cleared personal discount for ${apt.faa || apt.icao}`);
      });
    }

    // Bind Inline `+ Suggest FBO` Form
    const btnSuggestFbo = document.getElementById('btn-toggle-suggest-fbo');
    const suggestFboForm = document.getElementById('suggest-fbo-form');
    if (btnSuggestFbo && suggestFboForm) {
      const suggestStatusEl = document.getElementById('suggest-fbo-status');
      const setSuggestStatus = (msg, kind = 'error') => {
        if (!suggestStatusEl) return;
        suggestStatusEl.textContent = msg || '';
        suggestStatusEl.className = `pilot-report-status${kind === 'success' ? ' is-success' : ' is-error'}`;
        suggestStatusEl.style.display = msg ? 'block' : 'none';
      };
      const collapseSuggestForm = () => {
        setSuggestStatus('');
        suggestFboForm.style.display = 'none';
        btnSuggestFbo.setAttribute('aria-expanded', 'false');
      };
      btnSuggestFbo.addEventListener('click', () => {
        if (!isAuthenticatedPilot()) {
          openAuthModal({
            reason: `Sign in with a verified email to suggest an FBO for ${apt.faa || apt.icao}.`,
            onSuccess: () => {
              if (STATE.selectedAirport && STATE.selectedAirport.icao === apt.icao) {
                renderInspector(STATE.selectedAirport, false);
                const reopenForm = document.getElementById('suggest-fbo-form');
                const reopenBtn = document.getElementById('btn-toggle-suggest-fbo');
                if (reopenForm) reopenForm.style.display = 'block';
                if (reopenBtn) reopenBtn.setAttribute('aria-expanded', 'true');
                document.getElementById('suggest-fbo-name')?.focus();
              }
            }
          });
          return;
        }
        const opening = suggestFboForm.style.display === 'none';
        suggestFboForm.style.display = opening ? 'block' : 'none';
        btnSuggestFbo.setAttribute('aria-expanded', opening ? 'true' : 'false');
        if (opening) {
          setSuggestStatus('');
          document.getElementById('suggest-fbo-name')?.focus();
        }
      });
      document.getElementById('btn-cancel-suggest-fbo')?.addEventListener('click', collapseSuggestForm);
      suggestFboForm.addEventListener('keydown', (ev) => {
        if (ev.key === 'Escape' && suggestFboForm.style.display !== 'none') {
          ev.preventDefault();
          ev.stopPropagation();
          collapseSuggestForm();
        }
      });
      suggestFboForm.querySelectorAll('.suggest-fbo-prog-chip[data-suggest-prog]').forEach((chip) => {
        chip.addEventListener('click', () => {
          const active = chip.classList.toggle('active');
          chip.setAttribute('aria-pressed', active ? 'true' : 'false');
        });
      });
      suggestFboForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        if (!isAuthenticatedPilot()) {
          openAuthModal({ reason: 'Please sign in with a verified email to suggest an FBO.' });
          return;
        }
        const nameVal = (document.getElementById('suggest-fbo-name')?.value || '').trim();
        if (!nameVal) {
          setSuggestStatus('Please enter the FBO or operator name.');
          document.getElementById('suggest-fbo-name')?.focus();
          return;
        }
        const selectedPrograms = Array.from(suggestFboForm.querySelectorAll('.suggest-fbo-prog-chip.active'))
          .map((c) => c.getAttribute('data-suggest-prog'))
          .filter((k) => k && FUEL_PROGRAM_KEYS.has(k));
        const firstBrandKey = selectedPrograms.find((k) => FUEL_BRAND_PROGRAM_KEYS.has(k)) || '';
        const brandVal = firstBrandKey ? (FUEL_PROGRAM_LABEL_MAP[firstBrandKey] || '') : '';
        const phoneVal = (document.getElementById('suggest-fbo-phone')?.value || '').trim();
        const websiteVal = (document.getElementById('suggest-fbo-website')?.value || '').trim();
        const notesVal = (document.getElementById('suggest-fbo-notes')?.value || '').trim();

        const submitBtn = document.getElementById('btn-submit-suggest-fbo');
        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.textContent = '⏳ Submitting...';
        }
        setSuggestStatus('');
        try {
          const res = await fetch(`/api/airports/${encodeURIComponent(apt.icao)}/suggest-fbo`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            body: JSON.stringify({
              name: nameVal,
              brand: brandVal,
              programs: selectedPrograms,
              phone: phoneVal,
              website: websiteVal,
              notes: notesVal
            })
          });
          const data = await res.json().catch(() => ({}));
          if (res.status === 401) {
            STATE.authUser = null;
            updateAuthNavButton();
            openAuthModal({ reason: data.message || 'Please sign in to suggest an FBO.' });
            return;
          }
          if (!res.ok || data.status !== 'ok') {
            setSuggestStatus(data.message || 'Could not submit FBO suggestion.');
            return;
          }
          suggestFboForm.reset();
          suggestFboForm.querySelectorAll('.suggest-fbo-prog-chip.active').forEach((c) => {
            c.classList.remove('active');
            c.setAttribute('aria-pressed', 'false');
          });
          collapseSuggestForm();
          showToast(data.message || `🏢 Submitted FBO suggestion "${nameVal}" for ${apt.faa || apt.icao} — thank you!`);
        } catch (err) {
          setSuggestStatus(`Network error: ${err.message}`);
        } finally {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = '✅ Submit';
          }
        }
      });
    }

    // Bind What-If Sandbox Inspector Controls
    const wiInput = document.getElementById('whatif-price-input');
    const wiSlider = document.getElementById('whatif-price-slider');
    if (wiSlider) {
      wiSlider.addEventListener('input', function () {
        const val = Number(this.value);
        if (!Number.isFinite(val)) return;
        if (wiInput) wiInput.value = val.toFixed(2);
        setWhatIfAirportPrice(apt, val, { skipInspectorRerender: true, silent: true });
      });
    }
    if (wiInput) {
      wiInput.addEventListener('input', function () {
        const val = Number(this.value);
        if (!Number.isFinite(val) || val < 0.50 || val > 30.00) return;
        if (wiSlider) {
          const sMin = Number(wiSlider.min);
          const sMax = Number(wiSlider.max);
          wiSlider.value = String(Math.max(sMin, Math.min(sMax, val)).toFixed(2));
        }
        setWhatIfAirportPrice(apt, val, { skipInspectorRerender: true, silent: true });
      });
      wiInput.addEventListener('change', function () {
        const val = Number(this.value);
        if (!Number.isFinite(val) || val < 0.50 || val > 30.00) {
          showToast('⚠️ Simulated price must be between $0.50 and $30.00/gal.');
          const curEntry = getWhatIfPriceEntry(apt);
          const fallback = curEntry?.price ?? getEffectiveFuelInfo(apt, { ignoreWhatIf: true })?.price ?? 6.00;
          this.value = Number(fallback).toFixed(2);
          return;
        }
        this.value = (Math.round(val * 100) / 100).toFixed(2);
        setWhatIfAirportPrice(apt, val, { skipInspectorRerender: true });
      });
    }
    document.getElementById('btn-whatif-set-breakeven')?.addEventListener('click', () => {
      const be = computeHomeBaseBreakEvenPrice(apt);
      if (!be || !be.viable) {
        showToast('⚠️ Break-even price is not viable for current Home Base & operating cost.');
        return;
      }
      const target = Math.max(0.50, Math.min(30.00, Math.round(be.breakevenPrice * 100) / 100));
      if (setWhatIfAirportPrice(apt, target)) {
        showToast(`🎯 Set ${apt.faa || apt.icao} to $${target.toFixed(2)}/gal break-even vs ${be.homeCode}`);
      }
    });
    document.getElementById('btn-whatif-clear-apt')?.addEventListener('click', () => {
      clearWhatIfAirportPrice(apt.icao);
      showToast(`↺ Restored real pump price for ${apt.faa || apt.icao}`);
    });
    document.getElementById('btn-whatif-replan-route')?.addEventListener('click', () => {
      setActiveRailTab('route');
      planFuelRoute(0);
    });

    // Confirm a peer's pending quarantined pilot report
    host.querySelectorAll('.btn-confirm-quarantined').forEach(btn => {
      btn.addEventListener('click', async () => {
        const repId = Number(btn.getAttribute('data-report-id'));
        if (!repId) return;
        if (!STATE.authUser) {
          openAuthModal({
            reason: 'Sign in with a verified email to confirm a pending community price report.',
            onSuccess: () => inspectAirport(apt)
          });
          return;
        }
        btn.disabled = true;
        btn.textContent = '⏳ Confirming...';
        try {
          const res = await fetch(`/api/airports/${encodeURIComponent(apt.icao)}/quarantined-reports/${repId}/confirm`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            body: '{}'
          });
          const data = await res.json().catch(() => ({}));
          if (res.status === 401 && data.auth_required) {
            STATE.authUser = null;
            updateAuthNavButton();
            openAuthModal({ reason: data.message || 'Please sign in to confirm pending reports.' });
            return;
          }
          if (!res.ok || data.status !== 'ok') {
            showToast(`⚠️ ${data.message || 'Could not confirm pending report'}`);
            btn.disabled = false;
            btn.textContent = `✓ Confirm $${btn.getAttribute('data-report-price') || ''}`;
            return;
          }
          if (data.airport) {
            delete apt._publicSnapshot;
            syncUpdatedAirportData(apt, data.airport);
          }
          invalidatePriceHistoryCache(apt.icao);
          apt._pendingReports = Array.isArray(data.pending_reports) ? data.pending_reports : [];
          STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).filter(r => r.id !== repId);
          applyPersonalQuarantinedOverlay();
          refreshAllViews();
          renderInspector(apt, false);
          showToast(data.promoted ? `🎉 ${data.message}` : `✓ ${data.message}`);
        } catch (err) {
          showToast(`⚠️ Failed to confirm report (${err.message})`);
          btn.disabled = false;
        }
      });
    });

    // Corridor Pin / Avoid buttons
    document.getElementById('btn-inspector-pin-stop')?.addEventListener('click', () => {
      const code = (apt.icao || '').toUpperCase().trim();
      if (STATE.routePinStops.includes(code)) {
        STATE.routePinStops = STATE.routePinStops.filter(c => c !== code);
      } else {
        STATE.routePinStops.push(code);
        STATE.routeAvoidStops = STATE.routeAvoidStops.filter(c => c !== code);
      }
      setActiveRailTab('route');
      planFuelRoute(0);
    });
    document.getElementById('btn-inspector-avoid-stop')?.addEventListener('click', () => {
      const code = (apt.icao || '').toUpperCase().trim();
      if (STATE.routeAvoidStops.includes(code)) {
        STATE.routeAvoidStops = STATE.routeAvoidStops.filter(c => c !== code);
      } else {
        STATE.routeAvoidStops.push(code);
        STATE.routePinStops = STATE.routePinStops.filter(c => c !== code);
      }
      setActiveRailTab('route');
      planFuelRoute(0);
    });

    // Admin Inline Pilot Report Edit & Delete in Airport Inspector
    if (isAdminUser) {
      host.querySelectorAll('[data-admin-edit-report]').forEach(btn => {
        btn.addEventListener('click', () => {
          const repId = Number(btn.getAttribute('data-admin-edit-report') || 0);
          const rep = inspectorAdminReportsById.get(repId);
          if (!rep) return;
          const container = btn.closest('.pending-report-row, .fbo-card');
          const slot = container?.querySelector('.admin-report-edit-slot')
            || host.querySelector(`[data-admin-edit-slot="pending-${repId}"]`);
          if (!slot) return;
          mountAdminReportEditForm(slot, rep, {
            showIcaoHeader: false,
            onSaved: async (updatedRep) => {
              const targetIcao = (updatedRep && updatedRep.icao) || apt.icao;
              await refreshAirportCatalogFromServer({ inspectIcao: targetIcao });
            }
          });
        });
      });

      host.querySelectorAll('[data-admin-del-report]').forEach(btn => {
        btn.addEventListener('click', async () => {
          const repId = Number(btn.getAttribute('data-admin-del-report') || 0);
          if (!repId) return;
          const rep = inspectorAdminReportsById.get(repId);
          btn.disabled = true;
          const deleted = await deleteAdminReport(repId, (rep && rep.icao) || apt.icao);
          if (!deleted) btn.disabled = false;
        });
      });
    }

    // Pilot Report Toggle, Live Currency Preview, Cancel & Submit
    const btnReport = document.getElementById('btn-toggle-report-price');
    const btnReportHistorical = document.getElementById('btn-report-from-historical');
    const reportForm = document.getElementById('pilot-report-form');
    if (reportForm) {
      const reportPriceInput = document.getElementById('pilot-report-price');
      const reportUnitSelect = document.getElementById('pilot-report-unit');
      const reportPriceLabel = document.getElementById('pilot-report-price-label');
      const reportFxPreview = document.getElementById('pilot-report-fx-preview');
      const reportStatusEl = document.getElementById('pilot-report-status');

      const collapsePilotReportForm = () => {
        if (reportStatusEl) {
          reportStatusEl.textContent = '';
          reportStatusEl.style.display = 'none';
        }
        reportForm.style.display = 'none';
      };

      document.getElementById('btn-cancel-report-price')?.addEventListener('click', collapsePilotReportForm);
      reportForm.addEventListener('keydown', (ev) => {
        if (ev.key === 'Escape' && reportForm.style.display !== 'none') {
          ev.preventDefault();
          ev.stopPropagation();
          collapsePilotReportForm();
        }
      });

      const syncPilotReportUnitUI = () => {
        const isCad = (reportUnitSelect?.value || 'USD_GAL') === 'CAD_L';
        if (reportPriceLabel) {
          reportPriceLabel.textContent = isCad ? 'Price (CA$/L)' : 'Price (US$/gal)';
        }
        if (reportPriceInput) {
          reportPriceInput.min = isCad ? '0.50' : '2.00';
          reportPriceInput.max = isCad ? '6.00' : '20.00';
          reportPriceInput.placeholder = isCad ? '2.45' : '6.25';
        }
        if (reportFxPreview) {
          const val = parseFloat(reportPriceInput?.value || '');
          const rate = getUsdCadRate();
          if (Number.isFinite(val) && val > 0) {
            if (isCad) {
              const usdEq = cadLitreToUsdGal(val);
              reportFxPreview.textContent = `≈ US$${usdEq.toFixed(2)}/gal @ ${rate.toFixed(2)} USD/CAD`;
            } else if (apt.country === 'CA' || isCadLitreDisplay()) {
              const cadEq = usdGalToCadLitre(val);
              reportFxPreview.textContent = `≈ CA$${cadEq.toFixed(2)}/L @ ${rate.toFixed(2)} USD/CAD`;
            } else {
              reportFxPreview.textContent = '';
            }
          } else if (isCad) {
            reportFxPreview.textContent = `Canadian pump rate (CA$/L) • 1 USD = ${rate.toFixed(2)} CAD`;
          } else {
            reportFxPreview.textContent = '';
          }
        }
      };

      reportUnitSelect?.addEventListener('change', syncPilotReportUnitUI);
      reportPriceInput?.addEventListener('input', syncPilotReportUnitUI);
      syncPilotReportUnitUI();

      const reportFboInput = document.getElementById('pilot-report-fbo');
      const reportFboChips = Array.from(reportForm.querySelectorAll('.report-fbo-chip[data-pick-fbo]'));
      const syncFboQuickPickChips = () => {
        if (!reportFboInput || reportFboChips.length === 0) return;
        const current = reportFboInput.value.trim().toLowerCase();
        reportFboChips.forEach((chip) => {
          const pickVal = (chip.getAttribute('data-pick-fbo') || '').trim().toLowerCase();
          const isActive = Boolean(current && pickVal && current === pickVal);
          chip.classList.toggle('active', isActive);
          chip.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        });
      };
      reportFboChips.forEach((chip) => {
        chip.addEventListener('click', () => {
          if (!reportFboInput) return;
          const pickName = (chip.getAttribute('data-pick-fbo') || '').trim();
          if (pickName) {
            reportFboInput.value = pickName;
            syncFboQuickPickChips();
            reportFboInput.focus();
          }
        });
      });
      reportFboInput?.addEventListener('input', syncFboQuickPickChips);
      syncFboQuickPickChips();

      const prefillKnownFboIfEmpty = () => {
        if (reportFboInput && !reportFboInput.value.trim() && preferredKnownFbo) {
          reportFboInput.value = preferredKnownFbo;
        }
        syncFboQuickPickChips();
      };

      const openPilotReportForm = ({ forceCad = false, toggle = false } = {}) => {
        if (!STATE.authUser) {
          openAuthModal({
            reason: 'Sign in with a verified email to report or update fuel prices.',
            onSuccess: () => {
              const f = document.getElementById('pilot-report-form');
              const h = document.getElementById('pilot-report-auth-hint');
              const u = document.getElementById('pilot-report-unit');
              if (h && STATE.authUser) h.innerHTML = `🧑‍✈️ Submitting as <strong>${escHtml(STATE.authUser.email)}</strong>`;
              if (forceCad && u) u.value = 'CAD_L';
              prefillKnownFboIfEmpty();
              if (f) {
                f.style.display = 'block';
                syncPilotReportUnitUI();
                f.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                document.getElementById('pilot-report-price')?.focus();
              }
            }
          });
          return;
        }
        const openNow = toggle ? (reportForm.style.display === 'none') : true;
        if (forceCad && reportUnitSelect) reportUnitSelect.value = 'CAD_L';
        if (openNow) prefillKnownFboIfEmpty();
        reportForm.style.display = openNow ? 'block' : 'none';
        if (openNow) {
          syncPilotReportUnitUI();
          reportForm.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
          document.getElementById('pilot-report-price')?.focus();
        }
      };

      btnReport?.addEventListener('click', () => openPilotReportForm({ toggle: true }));
      btnReportHistorical?.addEventListener('click', () => openPilotReportForm({ forceCad: true, toggle: false }));

      reportForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const unitMode = document.getElementById('pilot-report-unit')?.value || 'USD_GAL';
        const isCad = unitMode === 'CAD_L';
        const priceVal = parseFloat(document.getElementById('pilot-report-price')?.value || '');
        if (isCad) {
          if (isNaN(priceVal) || priceVal < 0.50 || priceVal > 6.00) {
            showToast('⚠️ Price must be between CA$0.50 and CA$6.00/L.');
            return;
          }
        } else {
          if (isNaN(priceVal) || priceVal < 2.0 || priceVal > 20.0) {
            showToast('⚠️ Price must be between $2.00 and $20.00/gal.');
            return;
          }
        }
        const submittedCurrency = isCad ? 'CAD' : 'USD';
        const submittedUnit = isCad ? 'L' : 'gal';
        const submittedPriceDisplay = isCad ? `CA$${priceVal.toFixed(2)}/L` : `$${priceVal.toFixed(2)}/gal`;
        const submittedFuel = document.getElementById('pilot-report-fuel')?.value || '100LL';
        const submittedService = document.getElementById('pilot-report-service')?.value || 'Self-Serve';
        const wasNoFuel = Boolean(apt.no_fuel_reported || (apt._publicSnapshot && apt._publicSnapshot.no_fuel_reported));
        const submitBtn = document.getElementById('btn-submit-pilot-report');
        if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = '⏳ Saving...'; }
        try {
          const res = await fetch(`/api/airports/${encodeURIComponent(apt.icao)}/report-price`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            body: JSON.stringify({
              fuel_type: submittedFuel,
              service_type: submittedService,
              price: priceVal,
              currency: submittedCurrency,
              unit: submittedUnit,
              fbo_name: document.getElementById('pilot-report-fbo')?.value || '',
              notes: document.getElementById('pilot-report-notes')?.value || '',
              website: document.getElementById('pilot-report-website')?.value || ''
            })
          });
          const data = await res.json().catch(() => ({}));
          if (res.status === 401 && data.auth_required) {
            STATE.authUser = null;
            updateAuthNavButton();
            openAuthModal({ reason: data.message || 'Please sign in to submit fuel reports.' });
            return;
          }
          if (!res.ok || data.status !== 'ok') {
            showToast(`⚠️ ${data.message || 'Failed to save report'}`);
            return;
          }
          if (data.quarantined && data.report) {
            const rep = data.report;
            STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).filter(
              r => !(r.icao === rep.icao && r.fuel_type === rep.fuel_type && r.service_type === rep.service_type)
            );
            STATE.myQuarantinedReports.unshift(rep);
          } else if (data.promoted_by_consensus && data.report) {
            const rep = data.report;
            STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).filter(r => r.id !== rep.id);
            delete apt._publicSnapshot;
          }
          if (Array.isArray(data.pending_reports)) {
            apt._pendingReports = data.pending_reports;
          }
          if (data.airport) {
            if (!data.quarantined) delete apt._publicSnapshot;
            syncUpdatedAirportData(apt, data.airport);
          }
          invalidatePriceHistoryCache(apt.icao);
          if (data.quarantined) {
            applyPersonalQuarantinedOverlay();
          }
          refreshAllViews();
          renderInspector(apt, false);
          if (data.quarantined) {
            openReportSubmittedModal({
              icao: apt.icao,
              fuelType: submittedFuel,
              serviceType: submittedService,
              price: priceVal,
              currency: submittedCurrency,
              unit: submittedUnit,
              isNoFuel: wasNoFuel
            });
          } else if (data.promoted_by_consensus) {
            showToast(`🎉 Consensus reached! ${submittedPriceDisplay} for ${apt.icao} is now live for everyone.`);
          } else {
            showToast(`🧑‍✈️ Reported ${submittedPriceDisplay} for ${apt.icao}`);
          }
        } catch (err) {
          showToast(`⚠️ Failed to submit report (${err.message})`);
        } finally {
          const b = document.getElementById('btn-submit-pilot-report');
          if (b) { b.disabled = false; b.textContent = '✅ Submit Price Report'; }
        }
      });
    }

    const renderToken = ++inspectorRenderSeq;
    loadAndRenderPriceHistory(apt, renderToken);
    if (!apt._fboCommentsLoaded && !apt._detailsPromise && !apt._fboCommentsPromise && !isLoading) {
      loadAirportFboComments(apt);
    }
  }

  function normalizeFboCommentKey(rawName) {
    const cleaned = String(rawName || '')
      .replace(/<[^>]+>/g, '')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, ' ')
      .trim();
    return (cleaned || 'airport fuel facility').slice(0, 120);
  }

  function formatFboCommentDate(isoStr) {
    if (!isoStr) return '';
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return String(isoStr).slice(0, 10);
    const diffMs = Date.now() - d.getTime();
    const diffMin = Math.floor(diffMs / 60000);
    if (diffMin < 2) return 'just now';
    if (diffMin < 60) return `${diffMin}m ago`;
    const diffHr = Math.floor(diffMin / 60);
    if (diffHr < 24) return `${diffHr}h ago`;
    const diffDay = Math.floor(diffHr / 24);
    if (diffDay < 14) return `${diffDay}d ago`;
    return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
  }

  function renderFboCommentsBlockHtml(fboDisplayName, fboKey, fboIdx, comments) {
    const list = Array.isArray(comments) ? comments : [];
    const count = list.length;
    const isSignedIn = Boolean(STATE.authUser && STATE.authUser.email);
    const maxVisible = 3;
    const itemsHtml = list.map((c, idx) => {
      const hiddenClass = idx >= maxVisible ? ' is-collapsed-comment' : '';
      const roleClass = c.author_label === 'Admin' ? ' is-admin' : (c.is_mine ? ' is-mine' : '');
      const roleLabel = c.is_mine ? 'You' : (c.author_label || 'Verified Pilot');
      const delBtn = c.can_delete
        ? `<button type="button" class="fbo-comment-del-btn" data-comment-id="${Number(c.id)}" title="Delete comment" aria-label="Delete comment">🗑️</button>`
        : '';
      return `
        <div class="fbo-comment-item${hiddenClass}">
          <div class="fbo-comment-meta">
            <span class="fbo-comment-author${roleClass}">${escHtml(roleLabel)}</span>
            <span class="fbo-comment-time">${escHtml(formatFboCommentDate(c.created_iso))}</span>
            ${delBtn}
          </div>
          <div class="fbo-comment-text">${escHtml(c.comment)}</div>
        </div>
      `;
    }).join('');
    const showMoreHtml = count > maxVisible
      ? `<button type="button" class="auth-link-btn fbo-comments-more-btn" data-expand-fbo-idx="${fboIdx}">Show all ${count} comments</button>`
      : '';
    const toggleBtnLabel = isSignedIn ? '+ Add Comment' : '🔒 Sign in to comment';
    return `
      <div class="fbo-comments-section" data-fbo-idx="${fboIdx}" data-fbo-key="${escHtml(fboKey)}" data-fbo-name="${escHtml(fboDisplayName)}">
        <div class="fbo-comments-header">
          <span class="fbo-comments-title">💬 Pilot Comments${count > 0 ? ` <span class="fbo-comments-count">${count}</span>` : ''}</span>
          <button type="button" class="auth-link-btn fbo-comment-toggle-btn" data-fbo-toggle="${fboIdx}">${toggleBtnLabel}</button>
        </div>
        ${count > 0 ? `<div class="fbo-comments-list">${itemsHtml}${showMoreHtml}</div>` : ''}
        <form class="fbo-comment-form" data-fbo-form="${fboIdx}" style="display:none;">
          <textarea class="auth-text-input fbo-comment-input" maxlength="500" rows="2" placeholder="Share helpful tips (ramp fees, crew car, self-serve pump, hours)..." required></textarea>
          <input type="text" class="fbo-comment-hp" name="website" tabindex="-1" autocomplete="off" style="position:absolute;left:-9999px;width:1px;height:1px;" aria-hidden="true" />
          <div class="fbo-comment-form-footer">
            <span class="fbo-comment-char-count">0/500</span>
            <div class="fbo-comment-form-actions">
              <button type="button" class="btn-hud fbo-comment-cancel-btn">Cancel</button>
              <button type="submit" class="btn-hud btn-hud-primary fbo-comment-submit-btn">Post</button>
            </div>
          </div>
        </form>
      </div>
    `;
  }

  function loadAirportFboComments(apt) {
    if (!apt || !apt.icao) return;
    if (apt._fboCommentsPromise) return apt._fboCommentsPromise;
    const targetIcao = String(apt.icao).toUpperCase().trim();
    apt._fboCommentsPromise = fetch(`/api/airports/${encodeURIComponent(targetIcao)}/fbo-comments`, { credentials: 'same-origin' })
      .then(r => r.json())
      .then(data => {
        if (data && data.status === 'ok') {
          apt._fboComments = (data.comments_by_fbo && typeof data.comments_by_fbo === 'object') ? data.comments_by_fbo : {};
          apt._fboCommentsLoaded = true;
          if (STATE.selectedAirport && STATE.selectedAirport.icao === apt.icao) {
            renderInspector(apt, false);
          }
        }
      })
      .catch(() => {})
      .finally(() => { apt._fboCommentsPromise = null; });
    return apt._fboCommentsPromise;
  }

  function bindFboCommentListeners(host, apt) {
    if (!host || !apt) return;
    host.querySelectorAll('.fbo-comments-section').forEach(sec => {
      const fboName = sec.getAttribute('data-fbo-name') || '';
      const toggleBtn = sec.querySelector('.fbo-comment-toggle-btn');
      const form = sec.querySelector('.fbo-comment-form');
      const textarea = sec.querySelector('.fbo-comment-input');
      const charCount = sec.querySelector('.fbo-comment-char-count');
      const cancelBtn = sec.querySelector('.fbo-comment-cancel-btn');
      const submitBtn = sec.querySelector('.fbo-comment-submit-btn');
      const hpInput = sec.querySelector('.fbo-comment-hp');

      if (textarea && charCount) {
        textarea.addEventListener('input', () => {
          charCount.textContent = `${textarea.value.length}/500`;
        });
      }

      if (toggleBtn && form) {
        toggleBtn.addEventListener('click', () => {
          if (!STATE.authUser) {
            openAuthModal({
              reason: `Sign in with a verified email to post a comment for ${fboName || apt.icao}.`,
              onSuccess: () => {
                apt._fboCommentsLoaded = false;
                inspectAirport(apt, false);
              }
            });
            return;
          }
          const isOpen = form.style.display !== 'none';
          form.style.display = isOpen ? 'none' : 'flex';
          if (!isOpen) textarea?.focus();
        });
      }

      if (cancelBtn && form) {
        cancelBtn.addEventListener('click', () => {
          form.style.display = 'none';
        });
      }

      if (form) {
        form.addEventListener('submit', async (ev) => {
          ev.preventDefault();
          const text = (textarea?.value || '').trim();
          if (text.length < 3) {
            showToast('⚠️ Please write at least 3 characters.');
            return;
          }
          if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.textContent = '⏳';
          }
          try {
            const res = await fetch(`/api/airports/${encodeURIComponent(apt.icao)}/fbo-comments`, {
              method: 'POST',
              credentials: 'same-origin',
              headers: {
                'Content-Type': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
              },
              body: JSON.stringify({
                fbo_name: fboName,
                comment: text,
                website: hpInput?.value || ''
              })
            });
            const data = await res.json().catch(() => ({}));
            if (res.status === 401 && data.auth_required) {
              STATE.authUser = null;
              updateAuthNavButton();
              openAuthModal({ reason: data.message || 'Please sign in to post an FBO comment.' });
              return;
            }
            if (!res.ok || data.status !== 'ok') {
              showToast(`⚠️ ${data.message || 'Could not post comment'}`);
              return;
            }
            apt._fboComments = data.comments_by_fbo || {};
            apt._fboCommentsLoaded = true;
            showToast('💬 FBO comment posted!');
            renderInspector(apt, false);
          } catch (_err) {
            showToast('⚠️ Network error while posting comment.');
          } finally {
            if (submitBtn) {
              submitBtn.disabled = false;
              submitBtn.textContent = 'Post';
            }
          }
        });
      }

      const moreBtn = sec.querySelector('.fbo-comments-more-btn');
      if (moreBtn) {
        moreBtn.addEventListener('click', () => {
          sec.querySelectorAll('.fbo-comment-item.is-collapsed-comment').forEach(el => {
            el.classList.remove('is-collapsed-comment');
          });
          moreBtn.remove();
        });
      }

      sec.querySelectorAll('.fbo-comment-del-btn').forEach(delBtn => {
        delBtn.addEventListener('click', async () => {
          const cid = Number(delBtn.getAttribute('data-comment-id'));
          if (!cid) return;
          delBtn.disabled = true;
          try {
            const res = await fetch(`/api/airports/${encodeURIComponent(apt.icao)}/fbo-comments/${cid}`, {
              method: 'DELETE',
              credentials: 'same-origin',
              headers: { 'X-Requested-With': 'XMLHttpRequest' }
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok || data.status !== 'ok') {
              showToast(`⚠️ ${data.message || 'Could not delete comment'}`);
              delBtn.disabled = false;
              return;
            }
            apt._fboComments = data.comments_by_fbo || {};
            apt._fboCommentsLoaded = true;
            showToast('🗑️ Comment removed.');
            renderInspector(apt, false);
          } catch (_err) {
            showToast('⚠️ Network error while deleting comment.');
            delBtn.disabled = false;
          }
        });
      });
    });
  }

  function updateRouteCrossBorderControlsVisibility() {
    const box = document.getElementById('route-crossborder-options');
    if (!box) return;
    const origCountry = String(STATE.originAirport?.country || '').toUpperCase().trim();
    const destCountry = String(STATE.destinationAirport?.country || '').toUpperCase().trim();
    const endpointsCrossBorder = Boolean(
      STATE.originAirport && STATE.destinationAirport && origCountry && destCountry && origCountry !== destCountry
    );
    const show = endpointsCrossBorder || Boolean(STATE.activeRoute?.cross_border);
    box.style.display = show ? 'flex' : 'none';
  }

  // --- Interactive Optimal Fuel Route Planner (POST /api/route/plan) ---
  function syncTypedRouteEndpoints() {
    const routeOriginEl = document.getElementById('route-origin-input');
    const destEl = document.getElementById('destination-airport-input');

    if (routeOriginEl) {
      const rawOrigin = routeOriginEl.value.trim();
      if (rawOrigin) {
        const typedOrigin = resolveAirport(rawOrigin);
        if (typedOrigin && (!STATE.originAirport || STATE.originAirport.icao !== typedOrigin.icao)) {
          setOriginAirport(typedOrigin, { silent: true, recenterRing: false });
        }
      }
    }

    if (destEl) {
      const rawDest = destEl.value.trim();
      if (rawDest) {
        const typedDest = resolveAirport(rawDest);
        if (typedDest && (!STATE.destinationAirport || STATE.destinationAirport.icao !== typedDest.icao)) {
          setDestinationAirport(typedDest);
        }
      }
    }
    updateRouteCrossBorderControlsVisibility();
  }

  function setMobileRouteInputsCollapsed(collapsed) {
    STATE.routeInputsCollapsed = Boolean(collapsed);
    const pane = document.getElementById('tab-pane-route');
    const summaryBar = document.getElementById('route-mobile-summary-bar');
    const isMobile = window.innerWidth <= 860;
    const shouldCollapse = Boolean(STATE.routeInputsCollapsed && STATE.activeRoute && isMobile);
    pane?.classList.toggle('route-inputs-collapsed', shouldCollapse);
    if (summaryBar) {
      summaryBar.style.display = shouldCollapse ? 'flex' : 'none';
    }
    if (!shouldCollapse && isMobile && pane) {
      pane.scrollTop = 0;
    }
  }

  function updateRouteMobileSummaryBar(originCode, destCode, ac, startGal, usableGal, maxLegHours) {
    const titleEl = document.getElementById('route-mobile-summary-title');
    const metaEl = document.getElementById('route-mobile-summary-meta');
    if (titleEl) {
      titleEl.textContent = `${originCode} → ${destCode}`;
    }
    if (metaEl) {
      const planeName = ac?.name || 'Airplane';
      const maxPart = maxLegHours !== null ? ` • Max ${formatMaxLegHrsShort(maxLegHours)}h` : '';
      metaEl.textContent = `${planeName} • ${Math.round(startGal)}/${Math.round(usableGal)}g${maxPart}`;
    }
  }

  async function planFuelRoute(selectedIdx = 0) {
    syncTypedRouteEndpoints();

    if (!STATE.originAirport) {
      showToast('⚠️ Select an Origin Airport first');
      document.getElementById('route-origin-input')?.focus();
      return;
    }
    if (!STATE.destinationAirport) {
      showToast('⚠️ Select a Destination Airport first');
      document.getElementById('destination-airport-input')?.focus();
      return;
    }

    const ac = STATE.aircraft;
    const originCode = STATE.originAirport.icao || STATE.originAirport.faa;
    const destCode = STATE.destinationAirport.icao || STATE.destinationAirport.faa;
    const usableEl = document.getElementById('route-usable-gal');
    const startEl = document.getElementById('route-start-gal');
    const maxLegEl = document.getElementById('route-max-leg-hrs');

    const usableGal = Math.max(8, Number(usableEl?.value) || ac.usableGal);
    const startGal = Math.min(usableGal, Math.max(5, Number(startEl?.value) || usableGal));
    if (startEl && Number(startEl.value) > usableGal) {
      startEl.value = String(Math.round(usableGal));
    }

    const rawMaxLeg = (maxLegEl?.value ?? '').trim();
    const parsedMaxLeg = rawMaxLeg !== '' ? Number(rawMaxLeg) : NaN;
    const maxLegHours = (Number.isFinite(parsedMaxLeg) && parsedMaxLeg >= 0.5 && parsedMaxLeg <= 24)
      ? Math.round(parsedMaxLeg * 100) / 100
      : null;

    const rawHeadwind = Number(document.getElementById('route-headwind-kts')?.value) || 0;
    const headwindKts = isStatuteUnits() ? Math.round(rawHeadwind / NM_TO_MI) : Math.round(rawHeadwind);
    const destMode = document.getElementById('route-dest-mode')?.value || 'top_off_at_dest';
    const timeValue = Math.max(0, Number(document.getElementById('route-time-value')?.value) || 0);
    const routeFresh = Boolean(document.getElementById('route-fresh-only')?.checked || STATE.freshOnly);
    const lightedOnly = Boolean(document.getElementById('route-lighted-only')?.checked);
    const avoidResEl = document.getElementById('route-avoid-restricted');
    const avoidRestricted = avoidResEl ? Boolean(avoidResEl.checked) : true;
    const avoidMoa = Boolean(document.getElementById('route-avoid-moa')?.checked);
    const avoidTerrainEl = document.getElementById('route-avoid-terrain');
    const avoidTerrain = avoidTerrainEl ? Boolean(avoidTerrainEl.checked) : true;
    const terrainBufferFt = document.getElementById('route-terrain-mtn')?.checked ? 2000 : 1000;
    const requireCustomsAoe = Boolean(document.getElementById('route-require-aoe')?.checked);
    const hasCanpass = Boolean(document.getElementById('route-has-canpass')?.checked);
    const rawCruiseAlt = (document.getElementById('route-cruise-alt')?.value ?? '').trim();
    const parsedCruiseAlt = rawCruiseAlt !== '' ? Number(rawCruiseAlt) : NaN;
    const cruiseAltFt = (Number.isFinite(parsedCruiseAlt) && parsedCruiseAlt >= 1000 && parsedCruiseAlt <= 45000)
      ? Math.round(parsedCruiseAlt)
      : null;
    const rawMaxCeiling = (document.getElementById('route-max-ceiling')?.value ?? '').trim();
    const parsedMaxCeiling = rawMaxCeiling !== '' ? Number(rawMaxCeiling) : NaN;
    const maxCeilingFt = (Number.isFinite(parsedMaxCeiling) && parsedMaxCeiling >= 2000 && parsedMaxCeiling <= 45000)
      ? Math.round(parsedMaxCeiling)
      : null;

    let minRwyFt = 0;
    let pavedOnly = Boolean(ac.pavedOnly);
    if (STATE.minRunwayFilter === 'paved') {
      pavedOnly = true;
    } else if (STATE.minRunwayFilter !== '0') {
      minRwyFt = parseInt(STATE.minRunwayFilter, 10) || 0;
      pavedOnly = true;
    }

    const btnPlan = document.getElementById('btn-plan-route');
    if (btnPlan) {
      btnPlan.disabled = true;
      btnPlan.innerHTML = '<span class="route-spinner" aria-hidden="true"></span><span>Optimizing...</span>';
    }

    const hudEl = document.getElementById('route-itinerary-hud');
    if (hudEl) {
      hudEl.classList.add('is-loading');
      hudEl.querySelectorAll('.route-alt-chip').forEach((chip) => {
        chip.disabled = true;
        const cIdx = parseInt(chip.getAttribute('data-route-idx'), 10);
        if (cIdx === Number(selectedIdx)) {
          chip.classList.add('is-loading');
          const lblEl = chip.querySelector('.route-alt-label');
          if (lblEl && !lblEl.querySelector('.route-spinner')) {
            const chipSpin = document.createElement('span');
            chipSpin.className = 'route-spinner';
            chipSpin.setAttribute('aria-hidden', 'true');
            chipSpin.style.marginRight = '6px';
            chipSpin.style.verticalAlign = '-1px';
            lblEl.prepend(chipSpin);
          }
        }
      });
    }

    const payload = {
      origin: originCode,
      destination: destCode,
      fuel_type: STATE.selectedFuelType || 'all',
      service: STATE.selectedService || 'any',
      usable_gal: usableGal,
      reserve_min: ac.reserveMin,
      start_gal: startGal,
      can_fuel_at_origin: true,
      dest_fuel_mode: destMode,
      tas_kts: ac.tas,
      gph: ac.gph,
      headwind_kts: headwindKts,
      stop_overhead_min: 20,
      time_value_per_hr: timeValue,
      min_runway_ft: minRwyFt,
      paved_only: pavedOnly,
      lighted_only: lightedOnly,
      avoid_restricted: avoidRestricted,
      avoid_moa: avoidMoa,
      avoid_terrain: avoidTerrain,
      terrain_buffer_ft: terrainBufferFt,
      require_customs_aoe: requireCustomsAoe,
      has_canpass: hasCanpass,
      exclude_military_seaplane: true,
      max_price_age_days: routeFresh ? 30 : null,
      selected: selectedIdx,
      pin_stops: STATE.routePinStops.slice(),
      avoid_stops: STATE.routeAvoidStops.slice(),
      via_waypoints: serializeViaWaypointsForApi()
    };
    if (maxLegHours !== null) {
      payload.max_leg_hours = maxLegHours;
    }
    if (cruiseAltFt !== null) {
      payload.cruise_alt_ft = cruiseAltFt;
    }
    if (maxCeilingFt !== null) {
      payload.max_ceiling_ft = maxCeilingFt;
    }
    if (isAuthenticatedPilot() && STATE.whatIfMode) {
      const ovKeys = Object.keys(STATE.whatIfPrices);
      if (ovKeys.length > 0) {
        const priceOverrides = {};
        for (let i = 0; i < ovKeys.length && i < MAX_WHATIF_AIRPORTS; i++) {
          const code = ovKeys[i];
          const entry = STATE.whatIfPrices[code];
          if (entry && typeof entry.price === 'number' && Number.isFinite(entry.price)) {
            priceOverrides[code] = Math.round(entry.price * 100) / 100;
          }
        }
        if (Object.keys(priceOverrides).length > 0) {
          payload.price_overrides = priceOverrides;
        }
      }
    }
    const cleanProgramDiscounts = normalizeFuelDiscounts(STATE.fuelDiscounts);
    const cleanAirportDiscounts = normalizeAirportDiscounts(STATE.airportDiscounts);
    if (Object.keys(cleanProgramDiscounts).length > 0) {
      payload.program_discounts = cleanProgramDiscounts;
    }
    if (Object.keys(cleanAirportDiscounts).length > 0) {
      payload.airport_discounts = cleanAirportDiscounts;
    }

    try {
      const res = await fetch('/api/route/plan', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 401 && data.code === 'auth_required') {
        STATE.authUser = null;
        STATE.myQuarantinedReports = [];
        updateAuthNavButton();
        setWhatIfMode(false, { announce: false });
        openAuthModal({
          reason: data.message || 'Sign in to a registered pilot account to use What-If pricing simulation.'
        });
        return;
      }
      if (!res.ok || !data.success) {
        showToast(`⚠️ ${data.message || data.error || 'Could not compute fuel route'}`);
        return;
      }

      STATE.activeRoute = data;
      STATE.routeSelectedIdx = Number(data.selected_route_idx || selectedIdx || 0);
      updateRouteCrossBorderControlsVisibility();
      STATE.corridorCandidateMap.clear();
      if (Array.isArray(data.corridor_candidates)) {
        data.corridor_candidates.forEach(c => {
          if (c && c.icao) {
            const code = c.icao.toUpperCase().trim();
            STATE.corridorCandidateMap.set(code, c);
            if (code.startsWith('K') && code.length === 4) STATE.corridorCandidateMap.set(code.slice(1), c);
            else if (code.length === 3) STATE.corridorCandidateMap.set('K' + code, c);
          }
        });
      }

      renderRouteConstraintsBar();
      renderRouteOnMap(data);
      renderRouteItinerary(data);
      updateVisiblePillMarkers();
      if (STATE.selectedAirport) {
        renderInspector(STATE.selectedAirport, false);
      }

      const btnClear = document.getElementById('btn-clear-route');
      const btnCopy = document.getElementById('btn-copy-route');
      if (btnClear) btnClear.style.display = 'inline-flex';
      if (btnCopy) btnCopy.style.display = 'inline-flex';

      updateRouteMobileSummaryBar(originCode, destCode, ac, startGal, usableGal, maxLegHours);
      if (window.innerWidth <= 860) {
        setMobileRouteInputsCollapsed(true);
      }
      showToast(`✈️ Optimal route: ${data.route_string || `${originCode} → ${destCode}`}`);
    } catch (err) {
      showToast(`⚠️ Route calculation failed (${err.message})`);
    } finally {
      if (btnPlan) {
        btnPlan.disabled = false;
        btnPlan.innerHTML = '<span>✈️ Plan Optimal Route</span>';
      }
      if (hudEl) {
        hudEl.classList.remove('is-loading');
        hudEl.querySelectorAll('.route-alt-chip').forEach((chip) => {
          chip.disabled = false;
          chip.classList.remove('is-loading');
          chip.querySelector('.route-alt-label .route-spinner')?.remove();
        });
      }
    }
  }

  function roundCoord4(val) {
    return Math.round(Number(val) * 10000) / 10000;
  }

  function formatCoordLabel(lat, lon) {
    const la = Number(lat) || 0;
    const lo = Number(lon) || 0;
    return `${Math.abs(la).toFixed(2)}°${la >= 0 ? 'N' : 'S'} ${Math.abs(lo).toFixed(2)}°${lo >= 0 ? 'E' : 'W'}`;
  }

  function formatCoordTooltip(lat, lon) {
    const la = Number(lat) || 0;
    const lo = Number(lon) || 0;
    return `${Math.abs(la).toFixed(2)}°${la >= 0 ? 'N' : 'S'}, ${Math.abs(lo).toFixed(2)}°${lo >= 0 ? 'E' : 'W'}`;
  }

  function parseLatLonInput(raw) {
    const txt = String(raw || '').trim();
    if (!txt) return null;
    // Match "39.81, -120.46", "39.81 -120.46", "39.81°N 120.46°W", "39.81N, 120.46W"
    const m = txt.match(
      /^([+-]?\d{1,2}(?:\.\d+)?)\s*°?\s*([NSns])?(?:\s*[,/\s]\s*)([+-]?\d{1,3}(?:\.\d+)?)\s*°?\s*([EWew])?$/
    );
    if (!m) return null;
    let lat = parseFloat(m[1]);
    let lon = parseFloat(m[3]);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
    const latHem = (m[2] || '').toUpperCase();
    const lonHem = (m[4] || '').toUpperCase();
    if (latHem === 'S') lat = -Math.abs(lat);
    else if (latHem === 'N') lat = Math.abs(lat);
    if (lonHem === 'W') lon = -Math.abs(lon);
    else if (lonHem === 'E') lon = Math.abs(lon);
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) return null;
    return { lat: roundCoord4(lat), lon: roundCoord4(lon) };
  }

  function nextCustomViaLabel(existingList) {
    const used = new Set(
      (Array.isArray(existingList) ? existingList : [])
        .map(w => String(w?.label || '').toUpperCase().trim())
        .filter(Boolean)
    );
    for (let n = 1; n <= 99; n++) {
      const candidate = `WPT${n}`;
      if (!used.has(candidate)) return candidate;
    }
    return `WPT${Date.now() % 1000}`;
  }

  function distNmCoords(lat1, lon1, lat2, lon2) {
    return haversineMiles(lat1, lon1, lat2, lon2) / NM_TO_MI;
  }

  function findNearestSnapAirport(lat, lon, maxNm = ROUTE_SNAP_AIRPORT_NM) {
    const originIcao = String(STATE.originAirport?.icao || '').toUpperCase();
    const originFaa = String(STATE.originAirport?.faa || '').toUpperCase();
    const destIcao = String(STATE.destinationAirport?.icao || '').toUpperCase();
    const destFaa = String(STATE.destinationAirport?.faa || '').toUpperCase();
    const isEndpoint = (apt) => {
      const ic = String(apt?.icao || '').toUpperCase();
      const fa = String(apt?.faa || '').toUpperCase();
      return Boolean(
        (originIcao && (ic === originIcao || fa === originIcao)) ||
        (originFaa && (ic === originFaa || fa === originFaa)) ||
        (destIcao && (ic === destIcao || fa === destIcao)) ||
        (destFaa && (ic === destFaa || fa === destFaa))
      );
    };

    const candidates = STATE.spatialGrid.size > 0
      ? querySpatialCandidates(lat, lon, maxNm * NM_TO_MI + 1.5)
      : STATE.airports;
    let best = null;
    let bestNm = maxNm + 0.0001;
    for (let i = 0; i < candidates.length; i++) {
      const a = candidates[i];
      if (!a || !Number.isFinite(Number(a.lat)) || !Number.isFinite(Number(a.lon))) continue;
      if (isEndpoint(a)) continue;
      const dNm = distNmCoords(lat, lon, Number(a.lat), Number(a.lon));
      if (dNm <= bestNm) {
        bestNm = dNm;
        best = a;
      }
    }
    if (!best) return null;
    const ident = String(best.icao || best.faa || '').toUpperCase().trim();
    if (!ident) return null;
    return { apt: best, ident, distNm: bestNm };
  }

  function normalizeClientViaWaypoint(raw, existingList) {
    if (!raw || !Number.isFinite(Number(raw.lat)) || !Number.isFinite(Number(raw.lon))) return null;
    const lat = roundCoord4(raw.lat);
    const lon = roundCoord4(raw.lon);
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) return null;
    const icao = raw.icao ? String(raw.icao).toUpperCase().trim().slice(0, 8) : '';
    const kind = (raw.kind === 'airport' || icao) ? 'airport' : 'custom';
    const fallbackLbl = kind === 'airport' ? icao : nextCustomViaLabel(existingList || STATE.routeViaWaypoints);
    const label = String(raw.label || fallbackLbl).trim().slice(0, 24) || fallbackLbl;
    const out = { lat, lon, label, kind };
    if (icao) out.icao = icao;
    return out;
  }

  function serializeViaWaypointsForApi() {
    if (!Array.isArray(STATE.routeViaWaypoints) || STATE.routeViaWaypoints.length === 0) return [];
    return STATE.routeViaWaypoints.slice(0, MAX_ROUTE_VIA_WAYPOINTS).map((w, idx) => {
      const lat = roundCoord4(w.lat);
      const lon = roundCoord4(w.lon);
      const icao = w.icao ? String(w.icao).toUpperCase().trim() : '';
      const kind = (w.kind === 'airport' && icao) ? 'airport' : 'custom';
      const label = String(w.label || (icao || `WPT${idx + 1}`)).trim().slice(0, 24);
      const item = { lat, lon, label, kind };
      if (icao) item.icao = icao;
      return item;
    });
  }

  function renderRouteViaWaypointsUI() {
    const chipsEl = document.getElementById('route-waypoints-chips');
    const clearBtn = document.getElementById('btn-clear-route-waypoints');
    const inputEl = document.getElementById('route-waypoint-input');
    const list = Array.isArray(STATE.routeViaWaypoints) ? STATE.routeViaWaypoints : [];

    if (clearBtn) {
      clearBtn.style.display = list.length > 0 ? 'inline-flex' : 'none';
    }
    if (inputEl) {
      inputEl.placeholder = list.length >= MAX_ROUTE_VIA_WAYPOINTS
        ? `Max ${MAX_ROUTE_VIA_WAYPOINTS} via waypoints reached`
        : 'Add airport or lat, lon (or drag route on map)...';
    }
    if (!chipsEl) return;
    if (list.length === 0) {
      chipsEl.innerHTML = '';
      chipsEl.classList.remove('has-chips');
      return;
    }

    chipsEl.classList.add('has-chips');
    chipsEl.innerHTML = list.map((w, idx) => {
      const isAirport = w.kind === 'airport' && w.icao;
      const chipText = isAirport
        ? `✈️ ${w.icao}`
        : `◆ ${formatCoordLabel(w.lat, w.lon)}`;
      const titleText = isAirport
        ? `${w.icao} (${w.lat.toFixed(4)}, ${w.lon.toFixed(4)}) — click to focus`
        : `${w.label || `WPT${idx + 1}`} (${w.lat.toFixed(4)}, ${w.lon.toFixed(4)}) — click to focus`;
      return `<span class="route-wpt-chip ${isAirport ? 'is-airport' : 'is-custom'}" data-via-idx="${idx}" title="${escHtml(titleText)}">
        <span class="route-wpt-chip-label">${escHtml(chipText)}</span>
        <button type="button" class="route-wpt-chip-rm" data-via-rm="${idx}" aria-label="Remove ${escHtml(isAirport ? w.icao : (w.label || 'waypoint'))}">&times;</button>
      </span>`;
    }).join('');

    chipsEl.querySelectorAll('.route-wpt-chip-rm').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const idx = parseInt(btn.getAttribute('data-via-rm'), 10);
        if (Number.isFinite(idx)) {
          removeRouteViaWaypoint(idx, { autoPlan: Boolean(STATE.activeRoute) });
        }
      });
    });

    chipsEl.querySelectorAll('.route-wpt-chip').forEach((chip) => {
      chip.addEventListener('click', () => {
        const idx = parseInt(chip.getAttribute('data-via-idx'), 10);
        const w = STATE.routeViaWaypoints[idx];
        if (w && map) {
          map.flyTo([w.lat, w.lon], Math.max(map.getZoom(), 8), { duration: 0.55 });
        }
      });
    });
  }

  function addRouteViaWaypoint(rawWpt, { insertIdx = null, autoPlan = true, preserveView = false, silent = false } = {}) {
    if (STATE.routeViaWaypoints.length >= MAX_ROUTE_VIA_WAYPOINTS) {
      showToast(`⚠️ Maximum ${MAX_ROUTE_VIA_WAYPOINTS} via waypoints allowed`);
      return false;
    }
    const wpt = normalizeClientViaWaypoint(rawWpt, STATE.routeViaWaypoints);
    if (!wpt) return false;

    if (STATE.originAirport && distNmCoords(wpt.lat, wpt.lon, STATE.originAirport.lat, STATE.originAirport.lon) < 0.5) {
      if (!silent) showToast('⚠️ Waypoint is too close to Origin airport');
      return false;
    }
    if (STATE.destinationAirport && distNmCoords(wpt.lat, wpt.lon, STATE.destinationAirport.lat, STATE.destinationAirport.lon) < 0.5) {
      if (!silent) showToast('⚠️ Waypoint is too close to Destination airport');
      return false;
    }

    if (typeof insertIdx === 'number' && Number.isFinite(insertIdx) && insertIdx >= 0 && insertIdx <= STATE.routeViaWaypoints.length) {
      STATE.routeViaWaypoints.splice(insertIdx, 0, wpt);
    } else {
      STATE.routeViaWaypoints.push(wpt);
    }
    renderRouteViaWaypointsUI();

    if (autoPlan && STATE.originAirport && STATE.destinationAirport) {
      if (preserveView) _preserveMapViewOnNextRouteRender = true;
      planFuelRoute(0);
    } else if (!silent) {
      const disp = wpt.kind === 'airport' && wpt.icao ? wpt.icao : formatCoordLabel(wpt.lat, wpt.lon);
      showToast(`📍 Added via waypoint: ${disp}`);
    }
    return true;
  }

  function updateRouteViaWaypoint(idx, rawWpt, { autoPlan = true, preserveView = true } = {}) {
    if (idx < 0 || idx >= STATE.routeViaWaypoints.length) return false;
    const others = STATE.routeViaWaypoints.filter((_, i) => i !== idx);
    const wpt = normalizeClientViaWaypoint(rawWpt, others);
    if (!wpt) return false;
    STATE.routeViaWaypoints[idx] = wpt;
    renderRouteViaWaypointsUI();
    if (autoPlan && STATE.originAirport && STATE.destinationAirport) {
      if (preserveView) _preserveMapViewOnNextRouteRender = true;
      planFuelRoute(0);
    }
    return true;
  }

  function removeRouteViaWaypoint(idx, { autoPlan = true, preserveView = true } = {}) {
    if (idx < 0 || idx >= STATE.routeViaWaypoints.length) return;
    STATE.routeViaWaypoints.splice(idx, 1);
    renderRouteViaWaypointsUI();
    if (autoPlan && STATE.activeRoute && STATE.originAirport && STATE.destinationAirport) {
      if (preserveView) _preserveMapViewOnNextRouteRender = true;
      planFuelRoute(0);
    }
  }

  function clearRouteViaWaypoints({ autoPlan = false } = {}) {
    STATE.routeViaWaypoints = [];
    renderRouteViaWaypointsUI();
    if (autoPlan && STATE.activeRoute && STATE.originAirport && STATE.destinationAirport) {
      _preserveMapViewOnNextRouteRender = true;
      planFuelRoute(0);
    }
  }

  function bindRouteWaypointInput() {
    const input = document.getElementById('route-waypoint-input');
    const dropdown = document.getElementById('route-waypoint-dropdown');
    const btnAdd = document.getElementById('btn-add-route-waypoint');
    const btnClear = document.getElementById('btn-clear-route-waypoints');
    if (!input || !dropdown) return;

    let debounceTimer = null;
    let searchSeq = 0;

    function addAirportAsVia(apt) {
      if (!apt || !Number.isFinite(Number(apt.lat)) || !Number.isFinite(Number(apt.lon))) return;
      const ident = String(apt.icao || apt.faa || '').toUpperCase().trim();
      if (!ident) return;
      input.value = '';
      dropdown.style.display = 'none';
      dropdown.innerHTML = '';
      addRouteViaWaypoint(
        { lat: Number(apt.lat), lon: Number(apt.lon), label: ident, icao: ident, kind: 'airport' },
        { autoPlan: Boolean(STATE.activeRoute) }
      );
    }

    function addCoordAsVia(parsed) {
      if (!parsed) return;
      input.value = '';
      dropdown.style.display = 'none';
      dropdown.innerHTML = '';
      addRouteViaWaypoint(
        { lat: parsed.lat, lon: parsed.lon, label: nextCustomViaLabel(STATE.routeViaWaypoints), kind: 'custom' },
        { autoPlan: Boolean(STATE.activeRoute) }
      );
    }

    function renderWaypointDropdown(results, parsedCoord) {
      if (parsedCoord) {
        dropdown.innerHTML = `
          <div class="search-item is-custom-coord-item" data-via-coord="${parsedCoord.lat},${parsedCoord.lon}">
            <span class="search-item-code">◆ WPT</span>
            <span class="search-item-info">Add custom waypoint: ${escHtml(formatCoordLabel(parsedCoord.lat, parsedCoord.lon))}</span>
            <span class="search-item-price">${parsedCoord.lat.toFixed(2)}, ${parsedCoord.lon.toFixed(2)}</span>
          </div>
        `;
        dropdown.style.display = 'block';
        dropdown.querySelector('[data-via-coord]')?.addEventListener('mousedown', (e) => {
          e.preventDefault();
          addCoordAsVia(parsedCoord);
        });
        return;
      }
      if (!results || results.length === 0) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }
      dropdown.innerHTML = results.map((a) => {
        const caBadgeHtml = a.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
        const locStr = `${a.city || ''}${a.state ? (a.city ? ', ' : '') + a.state : ''}`;
        return `
          <div class="search-item" data-wpt-icao="${escHtml(a.icao)}">
            <span class="search-item-code">${escHtml(a.faa || a.icao)}</span>
            <span class="search-item-info">${escHtml(a.name || a.icao)}${locStr ? ` (${escHtml(locStr)})` : ''}${caBadgeHtml}</span>
          </div>
        `;
      }).join('');
      dropdown.style.display = 'block';

      dropdown.querySelectorAll('[data-wpt-icao]').forEach((row) => {
        row.addEventListener('mousedown', (e) => {
          e.preventDefault();
          searchSeq += 1;
          if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
          const code = row.getAttribute('data-wpt-icao');
          const apt = lookupAirportByCode(code);
          if (apt) addAirportAsVia(apt);
        });
      });
    }

    function findLocalAirportMatches(clean) {
      const exact = [];
      const prefix = [];
      const sub = [];
      for (let i = 0; i < STATE.airports.length; i++) {
        const a = STATE.airports[i];
        const icao = (a.icao || '').toUpperCase();
        const faa = (a.faa || '').toUpperCase();
        const name = (a.name || '').toUpperCase();
        const city = (a.city || '').toUpperCase();
        if (icao === clean || faa === clean) exact.push(a);
        else if (icao.startsWith(clean) || faa.startsWith(clean)) prefix.push(a);
        else if (name.includes(clean) || city.includes(clean)) sub.push(a);
        if (exact.length + prefix.length + sub.length > 30) break;
      }
      return exact.concat(prefix, sub).slice(0, 8);
    }

    async function submitWaypointText() {
      const raw = input.value.trim();
      if (!raw) return;
      if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
      searchSeq += 1;

      const parsedCoord = parseLatLonInput(raw);
      if (parsedCoord) {
        addCoordAsVia(parsedCoord);
        return;
      }

      const directApt = resolveAirport(raw);
      if (directApt) {
        addAirportAsVia(directApt);
        return;
      }

      const firstRow = dropdown.querySelector('[data-wpt-icao]');
      if (firstRow) {
        const apt = lookupAirportByCode(firstRow.getAttribute('data-wpt-icao'));
        if (apt) {
          addAirportAsVia(apt);
          return;
        }
      }

      const clean = raw.toUpperCase();
      if (clean.length >= 2) {
        try {
          const res = await fetch(
            `/api/airports/search?q=${encodeURIComponent(clean)}&include_private=1&limit=5`,
            { credentials: 'same-origin' }
          );
          if (res.ok) {
            const data = await res.json().catch(() => null);
            const firstItem = Array.isArray(data?.results) ? data.results[0] : null;
            if (firstItem) {
              const apt = isPrivateAirport(firstItem) ? registerPrivateAirport(firstItem) : (STATE.airportsMap.get(String(firstItem.icao || '').toUpperCase()) || firstItem);
              addAirportAsVia(apt);
              return;
            }
          }
        } catch (_err) {}
      }

      showToast('⚠️ Enter an airport code (e.g. KEVW) or lat, lon (e.g. 39.81, -120.46)');
    }

    input.addEventListener('input', () => {
      const raw = input.value.trim();
      if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
      const reqSeq = ++searchSeq;
      if (!raw) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }
      const parsedCoord = parseLatLonInput(raw);
      if (parsedCoord) {
        renderWaypointDropdown([], parsedCoord);
        return;
      }
      const clean = raw.toUpperCase();
      const localMatches = findLocalAirportMatches(clean);
      renderWaypointDropdown(localMatches, null);

      if (clean.length >= 2) {
        debounceTimer = setTimeout(async () => {
          debounceTimer = null;
          try {
            const res = await fetch(
              `/api/airports/search?q=${encodeURIComponent(clean)}&include_private=1&limit=8`,
              { credentials: 'same-origin' }
            );
            if (!res.ok || reqSeq !== searchSeq) return;
            if (document.activeElement !== input) return;
            const data = await res.json().catch(() => null);
            const serverResults = Array.isArray(data?.results) ? data.results : [];
            const byIcao = new Map();
            localMatches.forEach(a => { if (a?.icao) byIcao.set(String(a.icao).toUpperCase(), a); });
            serverResults.forEach(item => {
              if (!item?.icao) return;
              const code = String(item.icao).toUpperCase();
              const canon = isPrivateAirport(item) ? registerPrivateAirport(item) : (STATE.airportsMap.get(code) || item);
              if (!byIcao.has(code)) byIcao.set(code, canon);
            });
            renderWaypointDropdown(Array.from(byIcao.values()).slice(0, 8), null);
          } catch (_err) {}
        }, 180);
      }
    });

    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        submitWaypointText();
      } else if (e.key === 'Escape') {
        dropdown.style.display = 'none';
        input.blur();
      }
    });

    input.addEventListener('blur', () => {
      setTimeout(() => { dropdown.style.display = 'none'; }, 160);
    });

    btnAdd?.addEventListener('click', () => submitWaypointText());
    btnClear?.addEventListener('click', () => clearRouteViaWaypoints({ autoPlan: Boolean(STATE.activeRoute) }));
    renderRouteViaWaypointsUI();
  }

  function escXml(val) {
    return String(val ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&apos;');
  }

  function getActiveRouteSummary(routeData) {
    if (!routeData) return {};
    const routes = Array.isArray(routeData.routes) ? routeData.routes : [];
    const activeIdx = Number(routeData.selected_route_idx ?? STATE.routeSelectedIdx ?? 0);
    return routes.find(r => Number(r.idx) === activeIdx) || routes[0] || {};
  }

  function getActiveRouteLegs(routeData) {
    if (!routeData) return [];
    const activeSummary = getActiveRouteSummary(routeData);
    if (Array.isArray(activeSummary.legs)) return activeSummary.legs;
    if (Array.isArray(routeData.legs)) return routeData.legs;
    return [];
  }

  function getLegCombinedWaypoints(leg) {
    const out = [];
    const pushUnique = (wp) => {
      if (!wp || !Number.isFinite(Number(wp.lat)) || !Number.isFinite(Number(wp.lon))) return;
      const lat = Number(wp.lat);
      const lon = Number(wp.lon);
      const existingIdx = out.findIndex(
        (e) => Math.abs(e.lat - lat) < 1e-4 && Math.abs(e.lon - lon) < 1e-4
      );
      if (existingIdx >= 0) {
        if (wp.kind === 'custom_via' && out[existingIdx].kind !== 'custom_via') {
          out[existingIdx] = Object.assign({}, out[existingIdx], wp, { lat, lon });
        }
        return;
      }
      out.push(Object.assign({}, wp, { lat, lon }));
    };
    if (Array.isArray(leg?.turning_waypoints)) {
      leg.turning_waypoints.forEach(pushUnique);
    }
    if (Array.isArray(leg?.dogleg_waypoints)) {
      leg.dogleg_waypoints.forEach(pushUnique);
    }
    return out;
  }

  function countActiveRouteDoglegs(routeData) {
    let count = 0;
    getActiveRouteLegs(routeData).forEach((leg) => {
      getLegCombinedWaypoints(leg).forEach((wp) => {
        if (wp.kind !== 'custom_via') {
          count += 1;
        }
      });
    });
    return count;
  }

  function countActiveRouteCustomVia(routeData) {
    if (!routeData) return 0;
    let legCustomCount = 0;
    getActiveRouteLegs(routeData).forEach((leg) => {
      getLegCombinedWaypoints(leg).forEach((wp) => {
        if (wp.kind === 'custom_via') legCustomCount += 1;
      });
    });
    if (legCustomCount > 0) return legCustomCount;
    const summary = getActiveRouteSummary(routeData);
    if (Array.isArray(summary?.via_waypoints) && summary.via_waypoints.length > 0) {
      return summary.via_waypoints.length;
    }
    if (Array.isArray(routeData.via_waypoints) && routeData.via_waypoints.length > 0) {
      return routeData.via_waypoints.length;
    }
    return Array.isArray(STATE.routeViaWaypoints) ? STATE.routeViaWaypoints.length : 0;
  }

  function formatForeFlightCoordToken(lat, lon) {
    const la = Number(lat) || 0;
    const lo = Number(lon) || 0;
    return `${Math.abs(la).toFixed(4)}${la >= 0 ? 'N' : 'S'}/${Math.abs(lo).toFixed(4)}${lo >= 0 ? 'E' : 'W'}`;
  }

  function formatDmsCoordPart(val, degWidth, posHem, negHem) {
    const num = Number(val) || 0;
    const hem = num >= 0 ? posHem : negHem;
    const totalSec = Math.round(Math.abs(num) * 3600);
    const deg = Math.floor(totalSec / 3600);
    const min = Math.floor((totalSec % 3600) / 60);
    const sec = totalSec % 60;
    const pad2 = (n) => String(n).padStart(2, '0');
    return `${String(deg).padStart(degWidth, '0')}${pad2(min)}${pad2(sec)}${hem}`;
  }

  function formatSkyVectorCoordToken(lat, lon) {
    return `${formatDmsCoordPart(lat, 2, 'N', 'S')}${formatDmsCoordPart(lon, 3, 'E', 'W')}`;
  }

  function formatAirspaceAvoidBadgeText(names, detourNm) {
    const cleanNames = Array.isArray(names)
      ? [...new Set(names.map(n => String(n || '').trim()).filter(Boolean))]
      : [];
    const displayNames = cleanNames.length > 2
      ? `${cleanNames.slice(0, 2).join(', ')} +${cleanNames.length - 2}`
      : (cleanNames.length > 0 ? cleanNames.join(', ') : 'Restricted Airspace');
    const detVal = Number(detourNm || 0);
    const detSuffix = detVal >= 0.5 ? ` (+${formatNmDist(Math.round(detVal))})` : '';
    return `🛡️ Avoided ${displayNames}${detSuffix}`;
  }

  function isExportDoglegsEnabled() {
    if (countActiveRouteDoglegs(STATE.activeRoute) <= 0) return false;
    const chk = document.getElementById('chk-export-include-doglegs');
    return chk ? Boolean(chk.checked) : true;
  }

  function sanitizeGarminUserWptId(rawLabel, fallbackSeq) {
    const clean = String(rawLabel || '').toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 6);
    if (clean.length >= 2) return clean;
    return `WPT${String(fallbackSeq).padStart(2, '0')}`;
  }

  function getActiveRouteExportWaypoints({ includeDoglegs = false } = {}) {
    const routeData = STATE.activeRoute;
    if (!routeData || !Array.isArray(routeData.stops) || routeData.stops.length === 0) {
      return [];
    }
    const activeLegs = getActiveRouteLegs(routeData);
    const activeSummary = getActiveRouteSummary(routeData);
    const rawRouteVia = Array.isArray(activeSummary?.via_waypoints) && activeSummary.via_waypoints.length > 0
      ? activeSummary.via_waypoints
      : (Array.isArray(routeData.via_waypoints) && routeData.via_waypoints.length > 0
        ? routeData.via_waypoints
        : STATE.routeViaWaypoints);

    // Pre-build fallback per-leg custom_via list if legs didn't already carry custom_via items
    let anyLegHasCustomVia = false;
    activeLegs.forEach((leg) => {
      if (getLegCombinedWaypoints(leg).some(wp => wp.kind === 'custom_via')) {
        anyLegHasCustomVia = true;
      }
    });

    const fallbackViaByLeg = new Map();
    if (!anyLegHasCustomVia && Array.isArray(rawRouteVia) && rawRouteVia.length > 0 && routeData.stops.length >= 2) {
      const stopCoords = routeData.stops.map((s) => {
        const apt = resolveAirport(s.airport_code) || {};
        const lat = Number.isFinite(Number(s.lat)) ? Number(s.lat) : Number(apt.lat);
        const lon = Number.isFinite(Number(s.lon)) ? Number(s.lon) : Number(apt.lon);
        return [Number.isFinite(lat) ? lat : 0, Number.isFinite(lon) ? lon : 0];
      });
      const stopCodes = new Set(routeData.stops.map(s => String(s.airport_code || '').toUpperCase().trim()));
      const refCoords = [stopCoords[0]]
        .concat(rawRouteVia.map(v => [Number(v.lat), Number(v.lon)]))
        .concat([stopCoords[stopCoords.length - 1]]);
      const refCum = [0];
      for (let i = 1; i < refCoords.length; i++) {
        refCum.push(refCum[i - 1] + distNmCoords(refCoords[i - 1][0], refCoords[i - 1][1], refCoords[i][0], refCoords[i][1]));
      }
      const stopProgs = stopCoords.map((c, idx) => {
        if (idx === 0) return 0;
        if (idx === stopCoords.length - 1) return refCum[refCum.length - 1];
        return projectPointOntoPolyline(c[0], c[1], refCoords).alongNm;
      });
      rawRouteVia.forEach((v, vIdx) => {
        if (!v || !Number.isFinite(Number(v.lat)) || !Number.isFinite(Number(v.lon))) return;
        const vIcao = v.icao ? String(v.icao).toUpperCase().trim() : '';
        if (vIcao && stopCodes.has(vIcao)) return;
        const tooCloseToStop = stopCoords.some(sc => distNmCoords(Number(v.lat), Number(v.lon), sc[0], sc[1]) < 1.0);
        if (tooCloseToStop) return;
        const vp = refCum[vIdx + 1];
        let legIdx = 0;
        for (let i = 0; i < stopProgs.length - 1; i++) {
          if (vp >= stopProgs[i] && vp <= stopProgs[i + 1]) {
            legIdx = i;
            break;
          }
          if (vp > stopProgs[i]) legIdx = i;
        }
        if (!fallbackViaByLeg.has(legIdx)) fallbackViaByLeg.set(legIdx, []);
        fallbackViaByLeg.get(legIdx).push({
          lat: Number(v.lat),
          lon: Number(v.lon),
          label: v.label || vIcao || `VIA${vIdx + 1}`,
          icao: vIcao || null,
          kind: 'custom_via',
          via_index: vIdx
        });
      });
    }

    const out = [];
    let wptSeq = 1;
    let viaSeq = 1;
    const usedUserIds = new Set();

    routeData.stops.forEach((s, idx) => {
      const code = String(s.airport_code || '').toUpperCase().trim();
      if (!code) return;
      const apt = resolveAirport(code) || {};
      const lat = Number.isFinite(Number(s.lat)) ? Number(s.lat) : Number(apt.lat);
      const lon = Number.isFinite(Number(s.lon)) ? Number(s.lon) : Number(apt.lon);
      const country = String(s.country || apt.country || 'US').toUpperCase().trim();
      out.push({
        isDogleg: false,
        isCustomVia: false,
        isAirport: true,
        country: country === 'CA' ? 'CA' : 'US',
        code,
        name: String(s.airport_name || apt.name || code).trim(),
        lat: Number.isFinite(lat) ? lat : 0,
        lon: Number.isFinite(lon) ? lon : 0,
        buyGal: Number(s.buy_gal || 0),
        priceNum: typeof s.price_num === 'number' ? s.price_num : null,
        arrGal: Number(s.arrival_fuel_gal || 0),
        depGal: Number(s.departure_fuel_gal || 0),
        legNm: Number(s.distance_to_next_nm || 0),
        legTime: s.flight_time_label || (s.leg_time_min ? formatMinutesShort(s.leg_time_min) : '')
      });

      if (idx < routeData.stops.length - 1) {
        const leg = activeLegs[idx];
        const legWpts = getLegCombinedWaypoints(leg);
        const fallbackVias = fallbackViaByLeg.get(idx) || [];
        const combinedForLeg = legWpts.length > 0 ? legWpts : fallbackVias;

        combinedForLeg.forEach((wp) => {
          const isCustomVia = wp.kind === 'custom_via';
          if (!isCustomVia && !includeDoglegs) return;
          const wpIcao = wp.icao ? String(wp.icao).toUpperCase().trim() : '';
          if (isCustomVia && wpIcao) {
            const viaApt = resolveAirport(wpIcao) || {};
            const viaCountry = String(viaApt.country || (wpIcao.startsWith('C') ? 'CA' : 'US')).toUpperCase().trim();
            out.push({
              isDogleg: false,
              isCustomVia: true,
              isAirport: true,
              country: viaCountry === 'CA' ? 'CA' : 'US',
              code: wpIcao,
              label: wpIcao,
              reason: 'Custom via waypoint',
              name: String(viaApt.name || wpIcao).trim(),
              lat: Number(wp.lat),
              lon: Number(wp.lon),
              buyGal: 0,
              priceNum: null,
              arrGal: 0,
              depGal: 0,
              legNm: 0,
              legTime: ''
            });
            return;
          }

          let wptId;
          if (isCustomVia) {
            wptId = sanitizeGarminUserWptId(wp.label || `VIA${viaSeq}`, viaSeq);
            while (usedUserIds.has(wptId)) {
              viaSeq += 1;
              wptId = `VIA${String(viaSeq).padStart(2, '0')}`;
            }
            usedUserIds.add(wptId);
            viaSeq += 1;
          } else {
            wptId = `WPT${String(wptSeq).padStart(2, '0')}`;
            while (usedUserIds.has(wptId)) {
              wptSeq += 1;
              wptId = `WPT${String(wptSeq).padStart(2, '0')}`;
            }
            usedUserIds.add(wptId);
            wptSeq += 1;
          }
          const reason = isCustomVia
            ? (String(wp.reason || '').trim() || `Custom via waypoint (${formatCoordLabel(wp.lat, wp.lon)})`)
            : String(wp.reason || 'Route turning waypoint').trim();
          out.push({
            isDogleg: !isCustomVia,
            isCustomVia,
            isAirport: false,
            country: '',
            code: wptId,
            label: String(wp.label || wptId).trim(),
            reason,
            name: reason,
            lat: Number(wp.lat),
            lon: Number(wp.lon),
            buyGal: 0,
            priceNum: null,
            arrGal: 0,
            depGal: 0,
            legNm: 0,
            legTime: ''
          });
        });
      }
    });

    return out;
  }

  function buildRouteExportString(waypoints, includeDoglegs) {
    if (!waypoints.length) return '';
    const hasCustomVia = waypoints.some(w => w.isCustomVia);
    if (!includeDoglegs && !hasCustomVia) {
      return STATE.activeRoute?.route_string || waypoints.map(w => w.code).join(' ');
    }
    return waypoints.map((w) => (
      w.isAirport ? w.code : formatForeFlightCoordToken(w.lat, w.lon)
    )).join(' ');
  }

  function buildGarminFplXml(waypoints, routeName) {
    const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
    const seen = new Set();
    const uniqueWpts = [];
    waypoints.forEach((w) => {
      const isUserWpt = !w.isAirport;
      const key = `${isUserWpt ? 'U' : 'A'}:${w.code}`;
      if (!seen.has(key)) {
        seen.add(key);
        uniqueWpts.push(w);
      }
    });

    const wptXml = uniqueWpts.map((w) => {
      if (!w.isAirport) {
        return [
          '    <waypoint>',
          `      <identifier>${escXml(w.code)}</identifier>`,
          '      <type>USER WAYPOINT</type>',
          '      <country-code></country-code>',
          `      <lat>${w.lat.toFixed(6)}</lat>`,
          `      <lon>${w.lon.toFixed(6)}</lon>`,
          `      <comment>${escXml((w.reason || 'Custom via waypoint').slice(0, 60))}</comment>`,
          '    </waypoint>'
        ].join('\n');
      }
      const note = w.isCustomVia
        ? `${w.name} (Custom via waypoint)`
        : (w.buyGal > 0.2
          ? `${w.name} (Buy +${w.buyGal.toFixed(1)}g${w.priceNum !== null ? ' @ $' + w.priceNum.toFixed(2) : ''})`
          : w.name);
      const cc = w.country === 'CA' ? 'CA' : 'US';
      return [
        '    <waypoint>',
        `      <identifier>${escXml(w.code)}</identifier>`,
        '      <type>AIRPORT</type>',
        `      <country-code>${cc}</country-code>`,
        `      <lat>${w.lat.toFixed(6)}</lat>`,
        `      <lon>${w.lon.toFixed(6)}</lon>`,
        `      <comment>${escXml(note.slice(0, 60))}</comment>`,
        '    </waypoint>'
      ].join('\n');
    }).join('\n');

    const routePtsXml = waypoints.map((w) => {
      if (!w.isAirport) {
        return [
          '    <route-point>',
          `      <waypoint-identifier>${escXml(w.code)}</waypoint-identifier>`,
          '      <waypoint-type>USER WAYPOINT</waypoint-type>',
          '      <waypoint-country-code></waypoint-country-code>',
          '    </route-point>'
        ].join('\n');
      }
      const cc = w.country === 'CA' ? 'CA' : 'US';
      return [
        '    <route-point>',
        `      <waypoint-identifier>${escXml(w.code)}</waypoint-identifier>`,
        '      <waypoint-type>AIRPORT</waypoint-type>',
        `      <waypoint-country-code>${cc}</waypoint-country-code>`,
        '    </route-point>'
      ].join('\n');
    }).join('\n');

    return [
      '<?xml version="1.0" encoding="utf-8"?>',
      '<flight-plan xmlns="http://www8.garmin.com/xmlschemas/FlightPlan/v1">',
      `  <file-description>AvGas Map Optimal Fuel Route: ${escXml(routeName)}</file-description>`,
      `  <created>${nowIso}</created>`,
      '  <waypoint-table>',
      wptXml,
      '  </waypoint-table>',
      '  <route>',
      `    <route-name>${escXml(routeName.slice(0, 24))}</route-name>`,
      '    <flight-plan-index>1</flight-plan-index>',
      routePtsXml,
      '  </route>',
      '</flight-plan>',
      ''
    ].join('\n');
  }

  function buildUniversalGpxXml(waypoints, routeName) {
    const nowIso = new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
    const wptsXml = waypoints.map((w) => {
      const desc = !w.isAirport
        ? (w.reason || 'Custom via waypoint')
        : (w.isCustomVia
          ? `${w.name} — Custom via waypoint`
          : (w.buyGal > 0.2
            ? `${w.name} — Buy +${w.buyGal.toFixed(1)} gal${w.priceNum !== null ? ' @ $' + w.priceNum.toFixed(2) + '/gal' : ''}`
            : w.name));
      return [
        `  <wpt lat="${w.lat.toFixed(6)}" lon="${w.lon.toFixed(6)}">`,
        `    <name>${escXml(w.code)}</name>`,
        `    <desc>${escXml(desc)}</desc>`,
        '  </wpt>'
      ].join('\n');
    }).join('\n');

    const rtePtsXml = waypoints.map((w) => {
      if (!w.isAirport || w.isCustomVia) {
        return [
          `    <rtept lat="${w.lat.toFixed(6)}" lon="${w.lon.toFixed(6)}">`,
          `      <name>${escXml(w.code)}</name>`,
          `      <desc>${escXml(w.reason || 'Custom via waypoint')}</desc>`,
          '    </rtept>'
        ].join('\n');
      }
      return [
        `    <rtept lat="${w.lat.toFixed(6)}" lon="${w.lon.toFixed(6)}">`,
        `      <name>${escXml(w.code)}</name>`,
        '    </rtept>'
      ].join('\n');
    }).join('\n');

    return [
      '<?xml version="1.0" encoding="UTF-8"?>',
      '<gpx version="1.1" creator="AvGas Map" xmlns="http://www.topografix.com/GPX/1/1">',
      '  <metadata>',
      `    <name>${escXml(routeName)}</name>`,
      `    <time>${nowIso}</time>`,
      '  </metadata>',
      wptsXml,
      '  <rte>',
      `    <name>${escXml(routeName)}</name>`,
      rtePtsXml,
      '  </rte>',
      '</gpx>',
      ''
    ].join('\n');
  }

  function buildRouteBriefText(waypoints, routeData, includeDoglegs = false) {
    const ac = getActiveAirplane();
    const routeStr = buildRouteExportString(waypoints, includeDoglegs) || routeData.route_string || '';
    const activeSummary = getActiveRouteSummary(routeData);
    const distLbl = activeSummary.total_nm ? formatNmDist(activeSummary.total_nm) : (routeData.total_distance || '--');
    const timeLbl = activeSummary.total_time_min ? formatMinutesShort(activeSummary.total_time_min) : '--';
    const costLbl = `$${Number(activeSummary.total_fuel_cost ?? routeData.est_fuel_cost ?? 0).toFixed(0)}`;
    const lines = [
      `AvGas Map Route: ${routeStr}`,
      `Aircraft: ${ac.name} (${formatSpeedShort(ac.tas)}, ${Number(ac.gph).toFixed(1)} gph, ${ac.usableGal}g tank)`,
      `Summary: ${distLbl} | ${timeLbl} | Est. Fuel ${costLbl}`,
      ''
    ];
    const stopWpts = waypoints.filter(w => !w.isDogleg && !w.isCustomVia);
    let stopIdx = 0;
    waypoints.forEach((w) => {
      if (w.isCustomVia) {
        const token = w.isAirport ? `${w.code} (${w.name})` : `${w.code}: ${formatForeFlightCoordToken(w.lat, w.lon)}`;
        lines.push(`  VIA ${token} — Custom via waypoint`);
        return;
      }
      if (w.isDogleg) {
        const coordToken = formatForeFlightCoordToken(w.lat, w.lon);
        lines.push(`  TURN ${w.code}: ${coordToken} — ${w.reason}`);
        return;
      }
      const prefix = stopIdx === 0 ? 'DEP' : (stopIdx === stopWpts.length - 1 ? 'ARR' : `STOP ${stopIdx}`);
      stopIdx += 1;
      const fuelNote = w.buyGal > 0.2
        ? ` — Buy +${w.buyGal.toFixed(1)}g${w.priceNum !== null ? ' @ $' + w.priceNum.toFixed(2) : ''}`
        : '';
      const legNote = w.legNm > 0
        ? ` (Next leg: ${formatNmDist(w.legNm)}${w.legTime ? ', ' + w.legTime : ''})`
        : '';
      lines.push(`${prefix}: ${w.code} (${w.name})${fuelNote}${legNote}`);
    });
    return lines.join('\n');
  }

  function refreshRouteExportDialogState() {
    const routeData = STATE.activeRoute;
    if (!routeData) return;
    const includeDoglegs = isExportDoglegsEnabled();
    const wpts = getActiveRouteExportWaypoints({ includeDoglegs });
    if (!wpts.length) return;

    const ac = getActiveAirplane();
    const routeStr = buildRouteExportString(wpts, includeDoglegs);
    const strEl = document.getElementById('route-export-string-val');
    if (strEl) strEl.textContent = routeStr;

    const ffBtn = document.getElementById('btn-export-foreflight');
    if (ffBtn) {
      const spdToken = `${knotsToDisplaySpeed(ac.tas)}${getSpeedUnitLong()}`;
      const gphToken = `${Number(ac.gph).toFixed(1)}gph`;
      const ffTokens = wpts
        .map(w => encodeURIComponent(w.isAirport ? w.code : formatForeFlightCoordToken(w.lat, w.lon)))
        .concat([
          encodeURIComponent(spdToken),
          encodeURIComponent(gphToken)
        ]);
      ffBtn.setAttribute('href', `foreflightmobile://maps/search?q=${ffTokens.join('+')}`);
    }

    const svBtn = document.getElementById('btn-export-skyvector');
    if (svBtn) {
      const svRoute = wpts
        .map(w => (w.isAirport ? w.code : formatSkyVectorCoordToken(w.lat, w.lon)))
        .join(' ');
      svBtn.setAttribute('href', `https://skyvector.com/?fpl=${encodeURIComponent(svRoute)}`);
    }
  }

  let _routeExportDialogBound = false;
  function setupRouteExportDialog() {
    if (_routeExportDialogBound) return;
    const dlg = document.getElementById('route-export-dialog');
    if (!dlg) return;
    _routeExportDialogBound = true;

    bindDialogLightDismiss(dlg);
    const closeDlg = () => { if (dlg.open) dlg.close(); };
    document.getElementById('btn-close-route-export')?.addEventListener('click', closeDlg);
    document.getElementById('btn-route-export-done')?.addEventListener('click', closeDlg);

    document.getElementById('chk-export-include-doglegs')?.addEventListener('change', () => {
      refreshRouteExportDialogState();
    });

    document.getElementById('btn-export-copy-str')?.addEventListener('click', () => {
      const includeDoglegs = isExportDoglegsEnabled();
      const wpts = getActiveRouteExportWaypoints({ includeDoglegs });
      const str = buildRouteExportString(wpts, includeDoglegs) || STATE.activeRoute?.route_string;
      if (!str) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(str).then(() => showToast(`📋 Copied route: ${str}`)).catch(() => showToast(str));
      } else {
        showToast(`📋 Route: ${str}`);
      }
    });

    document.getElementById('btn-export-copy-brief')?.addEventListener('click', () => {
      const includeDoglegs = isExportDoglegsEnabled();
      const wpts = getActiveRouteExportWaypoints({ includeDoglegs });
      if (!wpts.length || !STATE.activeRoute) return;
      const brief = buildRouteBriefText(wpts, STATE.activeRoute, includeDoglegs);
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(brief).then(() => showToast('📝 Copied full stop-by-stop fuel plan')).catch(() => showToast('Could not access clipboard'));
      } else {
        showToast('Clipboard unavailable in this browser');
      }
    });

    document.getElementById('btn-export-fpl')?.addEventListener('click', () => {
      const includeDoglegs = isExportDoglegsEnabled();
      const wpts = getActiveRouteExportWaypoints({ includeDoglegs });
      if (!wpts.length) return;
      const stopWpts = wpts.filter(w => !w.isDogleg && !w.isCustomVia);
      const orig = (stopWpts[0] || wpts[0]).code;
      const dest = (stopWpts[stopWpts.length - 1] || wpts[wpts.length - 1]).code;
      const routeName = `${orig} ${dest}`;
      const xml = buildGarminFplXml(wpts, routeName);
      const safeFile = `avgas_${orig}_${dest}.fpl`.replace(/[^A-Za-z0-9._-]/g, '_');
      downloadBlob(xml, safeFile, 'application/xml');
      showToast(`🛰️ Downloaded ${safeFile} (Garmin Pilot / ForeFlight / Avionics)`);
    });

    document.getElementById('btn-export-gpx')?.addEventListener('click', () => {
      const includeDoglegs = isExportDoglegsEnabled();
      const wpts = getActiveRouteExportWaypoints({ includeDoglegs });
      if (!wpts.length) return;
      const stopWpts = wpts.filter(w => !w.isDogleg && !w.isCustomVia);
      const orig = (stopWpts[0] || wpts[0]).code;
      const dest = (stopWpts[stopWpts.length - 1] || wpts[wpts.length - 1]).code;
      const routeName = `${orig} to ${dest}`;
      const xml = buildUniversalGpxXml(wpts, routeName);
      const safeFile = `avgas_${orig}_${dest}.gpx`.replace(/[^A-Za-z0-9._-]/g, '_');
      downloadBlob(xml, safeFile, 'application/gpx+xml');
      showToast(`📍 Downloaded ${safeFile} (Universal GPX)`);
    });
  }

  function openRouteExportDialog() {
    const routeData = STATE.activeRoute;
    const baseWpts = getActiveRouteExportWaypoints({ includeDoglegs: false });
    if (!routeData || baseWpts.length === 0) {
      showToast('✈️ Plan a route first before exporting');
      return;
    }
    setupRouteExportDialog();
    const dlg = document.getElementById('route-export-dialog');
    if (!dlg) return;

    const ac = getActiveAirplane();
    const doglegCount = countActiveRouteDoglegs(routeData);
    const customViaCount = countActiveRouteCustomVia(routeData);
    const doglegWrap = document.getElementById('route-export-dogleg-wrap');
    const doglegChk = document.getElementById('chk-export-include-doglegs');
    const doglegLbl = document.getElementById('route-export-dogleg-label');

    if (doglegWrap && doglegChk) {
      if (doglegCount >= 1) {
        doglegWrap.style.display = 'block';
        doglegChk.checked = true;
        if (doglegLbl) {
          const viaSuffix = customViaCount > 0 ? ` (${customViaCount} custom via always included)` : '';
          doglegLbl.textContent = `Include terrain/airspace turning waypoints (${doglegCount})${viaSuffix}`;
        }
      } else {
        doglegWrap.style.display = 'none';
        doglegChk.checked = false;
      }
    }

    const subEl = document.getElementById('route-export-subtitle');
    if (subEl) {
      const stopWpts = baseWpts.filter(w => !w.isDogleg && !w.isCustomVia);
      const stopsCount = Math.max(0, stopWpts.length - 2);
      const stopTxt = stopsCount === 0 ? 'Direct nonstop' : `${stopsCount} fuel stop${stopsCount === 1 ? '' : 's'}`;
      const viaTxt = customViaCount > 0 ? ` • ${customViaCount} via` : '';
      const origCode = (stopWpts[0] || baseWpts[0]).code;
      const destCode = (stopWpts[stopWpts.length - 1] || baseWpts[baseWpts.length - 1]).code;
      subEl.textContent = `${origCode} → ${destCode} • ${stopTxt}${viaTxt} • ${ac.name}`;
    }

    refreshRouteExportDialogState();
    if (!dlg.open) dlg.showModal();
  }

  function clearFuelRoute() {
    STATE.activeRoute = null;
    STATE.routePinStops = [];
    STATE.routeAvoidStops = [];
    STATE.routeViaWaypoints = [];
    STATE.corridorCandidateMap.clear();
    corridorLayerGroup?.clearLayers();
    suaLayerGroup?.clearLayers();
    routeLayerGroup?.clearLayers();
    routeDragPreviewLayerGroup?.clearLayers();
    routeDragLayerGroup?.clearLayers();
    setMobileRouteInputsCollapsed(false);

    renderRouteViaWaypointsUI();
    renderRouteConstraintsBar();
    const hud = document.getElementById('route-itinerary-hud');
    if (hud) {
      hud.innerHTML = `
        <div class="route-empty-state">
          <div class="route-empty-icon">🗺️</div>
          <div class="route-empty-title">Optimal Fuel Stop Planner</div>
          <p class="route-empty-copy">Enter Origin &amp; Destination to compute the lowest-total-cost fuel stops, exact fuel quantities to buy at each stop, and clickable corridor alternates.</p>
        </div>
      `;
    }
    const btnClear = document.getElementById('btn-clear-route');
    const btnCopy = document.getElementById('btn-copy-route');
    if (btnClear) btnClear.style.display = 'none';
    if (btnCopy) btnCopy.style.display = 'none';
    updateRouteCrossBorderControlsVisibility();
    updateVisiblePillMarkers();
  }

  function renderRouteConstraintsBar() {
    const bar = document.getElementById('route-constraints-bar');
    if (!bar) return;
    if (STATE.routePinStops.length === 0 && STATE.routeAvoidStops.length === 0) {
      bar.style.display = 'none';
      bar.innerHTML = '';
      return;
    }
    const pins = STATE.routePinStops.map(c => `<span class="constraint-chip is-pin">📌 Stop: ${escHtml(c)} <button type="button" data-unpin="${escHtml(c)}" aria-label="Remove pinned stop">&times;</button></span>`);
    const avoids = STATE.routeAvoidStops.map(c => `<span class="constraint-chip is-avoid">Skipped: ${escHtml(c)} <button type="button" data-unavoid="${escHtml(c)}" aria-label="Allow stop again">&times;</button></span>`);
    bar.style.display = 'flex';
    bar.innerHTML = pins.concat(avoids).join('');

    bar.querySelectorAll('[data-unpin]').forEach(btn => {
      btn.addEventListener('click', () => {
        const c = btn.getAttribute('data-unpin');
        STATE.routePinStops = STATE.routePinStops.filter(x => x !== c);
        renderRouteConstraintsBar();
        if (STATE.activeRoute) planFuelRoute(0);
      });
    });
    bar.querySelectorAll('[data-unavoid]').forEach(btn => {
      btn.addEventListener('click', () => {
        const c = btn.getAttribute('data-unavoid');
        STATE.routeAvoidStops = STATE.routeAvoidStops.filter(x => x !== c);
        renderRouteConstraintsBar();
        if (STATE.activeRoute) planFuelRoute(0);
      });
    });
  }

  function projectPointOntoPolyline(lat, lon, coords) {
    if (!Array.isArray(coords) || coords.length === 0) {
      return { alongNm: 0, crossDistNm: Infinity, segIdx: 0, t: 0, projLat: lat, projLon: lon };
    }
    if (coords.length === 1) {
      return {
        alongNm: 0,
        crossDistNm: distNmCoords(lat, lon, coords[0][0], coords[0][1]),
        segIdx: 0,
        t: 0,
        projLat: coords[0][0],
        projLon: coords[0][1]
      };
    }
    let cumNm = 0;
    let best = { alongNm: 0, crossDistNm: Infinity, segIdx: 0, t: 0, projLat: coords[0][0], projLon: coords[0][1] };
    for (let i = 0; i < coords.length - 1; i++) {
      const a = coords[i];
      const b = coords[i + 1];
      const segNm = distNmCoords(a[0], a[1], b[0], b[1]);
      const avgLatRad = ((a[0] + b[0]) * 0.5) * Math.PI / 180;
      const cosLat = Math.max(0.05, Math.cos(avgLatRad));
      const ax = a[1] * cosLat;
      const ay = a[0];
      const bx = b[1] * cosLat;
      const by = b[0];
      const px = lon * cosLat;
      const py = lat;
      const dx = bx - ax;
      const dy = by - ay;
      const lenSq = dx * dx + dy * dy;
      let t = lenSq > 1e-12 ? ((px - ax) * dx + (py - ay) * dy) / lenSq : 0;
      t = Math.max(0, Math.min(1, t));
      const projLat = a[0] + t * (b[0] - a[0]);
      const projLon = a[1] + t * (b[1] - a[1]);
      const crossDistNm = distNmCoords(lat, lon, projLat, projLon);
      if (crossDistNm < best.crossDistNm) {
        best = { alongNm: cumNm + t * segNm, crossDistNm, segIdx: i, t, projLat, projLon };
      }
      cumNm += segNm;
    }
    return best;
  }

  function findVisualMidpointAlongPath(latLngs, anchorA, anchorB) {
    const fallback = [(anchorA.lat + anchorB.lat) * 0.5, (anchorA.lon + anchorB.lon) * 0.5];
    if (!Array.isArray(latLngs) || latLngs.length < 2) return fallback;

    let idxA = 0;
    let bestA = Infinity;
    for (let i = 0; i < latLngs.length; i++) {
      const d = distNmCoords(anchorA.lat, anchorA.lon, latLngs[i][0], latLngs[i][1]);
      if (d < bestA) { bestA = d; idxA = i; }
    }
    let idxB = latLngs.length - 1;
    let bestB = Infinity;
    for (let i = idxA; i < latLngs.length; i++) {
      const d = distNmCoords(anchorB.lat, anchorB.lon, latLngs[i][0], latLngs[i][1]);
      if (d < bestB) { bestB = d; idxB = i; }
    }

    const sub = [[anchorA.lat, anchorA.lon]];
    for (let i = idxA + 1; i < idxB; i++) {
      sub.push(latLngs[i]);
    }
    sub.push([anchorB.lat, anchorB.lon]);

    const cum = [0];
    for (let i = 1; i < sub.length; i++) {
      cum.push(cum[i - 1] + distNmCoords(sub[i - 1][0], sub[i - 1][1], sub[i][0], sub[i][1]));
    }
    const total = cum[cum.length - 1];
    if (total < 1e-4) return fallback;
    const half = total * 0.5;
    for (let i = 0; i < cum.length - 1; i++) {
      if (half >= cum[i] && half <= cum[i + 1]) {
        const span = cum[i + 1] - cum[i];
        const frac = span > 1e-6 ? (half - cum[i]) / span : 0.5;
        return [
          sub[i][0] + frac * (sub[i + 1][0] - sub[i][0]),
          sub[i][1] + frac * (sub[i + 1][1] - sub[i][1])
        ];
      }
    }
    return fallback;
  }

  function buildActiveRouteAnchors(stops, resolveStopCoord) {
    if (!Array.isArray(stops) || stops.length < 2) return [];
    const origCoord = resolveStopCoord(stops[0]);
    const destCoord = resolveStopCoord(stops[stops.length - 1]);
    if (!origCoord || !destCoord) return [];

    const viaList = Array.isArray(STATE.routeViaWaypoints) ? STATE.routeViaWaypoints : [];
    const refCoords = [origCoord]
      .concat(viaList.map(v => [Number(v.lat), Number(v.lon)]))
      .concat([destCoord]);
    const refCum = [0];
    for (let i = 1; i < refCoords.length; i++) {
      refCum.push(refCum[i - 1] + distNmCoords(refCoords[i - 1][0], refCoords[i - 1][1], refCoords[i][0], refCoords[i][1]));
    }
    const totalRefNm = refCum[refCum.length - 1];

    const anchors = [];
    anchors.push({
      lat: origCoord[0],
      lon: origCoord[1],
      type: 'stop',
      stopIdx: 0,
      icao: String(stops[0].airport_code || '').toUpperCase().trim(),
      viaIdx: null,
      progress: 0,
      tieOrder: 0
    });

    const viaAnchors = viaList.map((v, vIdx) => ({
      lat: Number(v.lat),
      lon: Number(v.lon),
      type: 'via',
      stopIdx: null,
      icao: v.icao ? String(v.icao).toUpperCase().trim() : '',
      label: v.label || (v.icao || `WPT${vIdx + 1}`),
      kind: v.kind || (v.icao ? 'airport' : 'custom'),
      viaIdx: vIdx,
      wpt: v,
      progress: refCum[vIdx + 1],
      tieOrder: 10 + vIdx
    }));
    viaAnchors.forEach(a => anchors.push(a));

    for (let i = 1; i < stops.length - 1; i++) {
      const sc = resolveStopCoord(stops[i]);
      if (!sc) continue;
      const stopCode = String(stops[i].airport_code || '').toUpperCase().trim();
      const matchedVia = viaAnchors.find(
        (va) => (va.icao && stopCode && va.icao === stopCode) || distNmCoords(va.lat, va.lon, sc[0], sc[1]) < 0.8
      );
      if (matchedVia) {
        matchedVia.alsoStop = true;
        matchedVia.stopIdx = i;
        continue;
      }
      const proj = projectPointOntoPolyline(sc[0], sc[1], refCoords);
      anchors.push({
        lat: sc[0],
        lon: sc[1],
        type: 'stop',
        stopIdx: i,
        icao: stopCode,
        viaIdx: null,
        progress: proj.alongNm,
        tieOrder: 100 + i
      });
    }

    anchors.push({
      lat: destCoord[0],
      lon: destCoord[1],
      type: 'stop',
      stopIdx: stops.length - 1,
      icao: String(stops[stops.length - 1].airport_code || '').toUpperCase().trim(),
      viaIdx: null,
      progress: totalRefNm + 1e-4,
      tieOrder: 999
    });

    anchors.sort((a, b) => {
      if (Math.abs(a.progress - b.progress) > 1e-3) return a.progress - b.progress;
      return a.tieOrder - b.tieOrder;
    });
    return anchors;
  }

  function renderRouteInteractiveHandles(stops, latLngs, resolveStopCoord) {
    if (!map || !routeDragLayerGroup || !routeDragPreviewLayerGroup) return;
    routeDragPreviewLayerGroup.clearLayers();
    routeDragLayerGroup.clearLayers();

    const anchors = buildActiveRouteAnchors(stops, resolveStopCoord);
    if (anchors.length < 2) return;

    const createPreviewLines = (prevLL, curLL, nextLL) => {
      routeDragPreviewLayerGroup.clearLayers();
      const glowLine = L.polyline([prevLL, curLL, nextLL], {
        color: '#f59e0b',
        weight: 6.5,
        opacity: 0.28,
        interactive: false
      }).addTo(routeDragPreviewLayerGroup);
      const dashLine = L.polyline([prevLL, curLL, nextLL], {
        color: '#fbbf24',
        weight: 2.6,
        opacity: 0.96,
        dashArray: '7, 7',
        interactive: false
      }).addTo(routeDragPreviewLayerGroup);
      return { glowLine, dashLine };
    };

    const formatLiveDragTooltip = (lat, lon, snap) => {
      if (snap) {
        return `✈️ Snap: <strong>${escHtml(snap.ident)}</strong> (${snap.distNm.toFixed(1)} NM)`;
      }
      return `📍 ${escHtml(formatCoordTooltip(lat, lon))}`;
    };

    // A. Midpoint Grab Handles on Every Segment (up to MAX_ROUTE_VIA_WAYPOINTS)
    const canAddMore = STATE.routeViaWaypoints.length < MAX_ROUTE_VIA_WAYPOINTS;
    if (canAddMore) {
      let maxViaSeen = -1;
      for (let r = 0; r < anchors.length - 1; r++) {
        const a = anchors[r];
        const b = anchors[r + 1];
        if (typeof a.viaIdx === 'number' && a.viaIdx > maxViaSeen) {
          maxViaSeen = a.viaIdx;
        }
        const insertIdx = maxViaSeen + 1;
        const segDirectNm = distNmCoords(a.lat, a.lon, b.lat, b.lon);
        if (segDirectNm < 3.0) continue;

        const midCoord = findVisualMidpointAlongPath(latLngs, a, b);
        const startMidLL = L.latLng(midCoord[0], midCoord[1]);
        const prevLL = L.latLng(a.lat, a.lon);
        const nextLL = L.latLng(b.lat, b.lon);

        const handleIcon = L.divIcon({
          className: 'route-drag-handle',
          html: '<div class="route-drag-handle-dot" title="Drag to bend flight path"></div>',
          iconSize: [28, 28],
          iconAnchor: [14, 14]
        });

        const handleMarker = L.marker(startMidLL, {
          icon: handleIcon,
          draggable: true,
          autoPan: true,
          zIndexOffset: 860,
          title: 'Drag to bend flight path'
        }).addTo(routeDragLayerGroup);

        let previewObj = null;
        let lastSnap = null;

        handleMarker.on('dragstart', () => {
          isHandleDragging = true;
          hideHoverTooltip();
          lastSnap = null;
          const ll = handleMarker.getLatLng();
          previewObj = createPreviewLines(prevLL, ll, nextLL);
          handleMarker.bindTooltip(
            formatLiveDragTooltip(ll.lat, ll.lng, null),
            { permanent: true, direction: 'top', offset: [0, -14], className: 'route-drag-tooltip' }
          ).openTooltip();
        });

        handleMarker.on('drag', () => {
          const ll = handleMarker.getLatLng();
          lastSnap = findNearestSnapAirport(ll.lat, ll.lng, ROUTE_SNAP_AIRPORT_NM);
          const vertexLL = lastSnap ? L.latLng(lastSnap.apt.lat, lastSnap.apt.lon) : ll;
          if (previewObj) {
            previewObj.glowLine.setLatLngs([prevLL, vertexLL, nextLL]);
            previewObj.dashLine.setLatLngs([prevLL, vertexLL, nextLL]);
          }
          handleMarker.setTooltipContent(formatLiveDragTooltip(ll.lat, ll.lng, lastSnap));
        });

        handleMarker.on('dragend', () => {
          const ll = handleMarker.getLatLng();
          routeDragPreviewLayerGroup.clearLayers();
          previewObj = null;
          handleMarker.unbindTooltip();
          isHandleDragging = false;
          lastHandleDragEndAt = Date.now();

          const movedNm = distNmCoords(startMidLL.lat, startMidLL.lng, ll.lat, ll.lng);
          if (movedNm < 0.5) {
            handleMarker.setLatLng(startMidLL);
            showToast('💡 Drag a route handle across the map to bend the flight path');
            return;
          }

          const snap = findNearestSnapAirport(ll.lat, ll.lng, ROUTE_SNAP_AIRPORT_NM);
          const newWpt = snap
            ? {
                lat: roundCoord4(snap.apt.lat),
                lon: roundCoord4(snap.apt.lon),
                label: snap.ident,
                icao: snap.ident,
                kind: 'airport'
              }
            : {
                lat: roundCoord4(ll.lat),
                lon: roundCoord4(ll.lng),
                label: nextCustomViaLabel(STATE.routeViaWaypoints),
                kind: 'custom'
              };
          addRouteViaWaypoint(newWpt, { insertIdx, autoPlan: true, preserveView: true });
        });
      }
    }

    // B. Draggable Custom Waypoint Diamond Markers (◆)
    for (let r = 0; r < anchors.length; r++) {
      const anc = anchors[r];
      if (typeof anc.viaIdx !== 'number') continue;
      const viaIdx = anc.viaIdx;
      const wp = STATE.routeViaWaypoints[viaIdx];
      if (!wp) continue;

      const prevAnc = anchors[Math.max(0, r - 1)];
      const nextAnc = anchors[Math.min(anchors.length - 1, r + 1)];
      const prevLL = L.latLng(prevAnc.lat, prevAnc.lon);
      const nextLL = L.latLng(nextAnc.lat, nextAnc.lon);
      const startLL = L.latLng(wp.lat, wp.lon);
      const isAirport = wp.kind === 'airport' && Boolean(wp.icao);
      const shortLbl = isAirport ? wp.icao : (wp.label || `WPT${viaIdx + 1}`);

      const diamondIcon = L.divIcon({
        className: `route-via-diamond${isAirport ? ' is-airport' : ''}`,
        html: `<div class="route-via-diamond-inner" title="${escHtml(shortLbl)} — drag to move, click for options"><span class="route-via-diamond-glyph" aria-hidden="true">◆</span></div>`,
        iconSize: [28, 28],
        iconAnchor: [14, 14]
      });

      const diamondMarker = L.marker(startLL, {
        icon: diamondIcon,
        draggable: true,
        autoPan: true,
        zIndexOffset: 940,
        title: `${shortLbl} — drag to reposition or click to remove`
      }).addTo(routeDragLayerGroup);

      const viaApt = isAirport ? lookupAirportByCode(wp.icao) : null;
      const popupTitle = isAirport
        ? `✈️ ${wp.icao}${viaApt?.name ? ` — ${viaApt.name}` : ''}`
        : `◆ ${shortLbl}`;
      const popupHtml = `
        <div class="route-via-popup-card">
          <div class="route-via-popup-title">${escHtml(popupTitle)}</div>
          <div class="route-via-popup-coords">${escHtml(formatCoordLabel(wp.lat, wp.lon))} (${wp.lat.toFixed(4)}, ${wp.lon.toFixed(4)})</div>
          <div class="route-via-popup-hint">Drag diamond on map to reposition</div>
          <button type="button" class="btn-hud btn-via-popup-remove" data-via-popup-rm="${viaIdx}">✕ Remove Waypoint</button>
        </div>
      `;

      diamondMarker.bindPopup(popupHtml, {
        closeButton: true,
        className: 'route-via-popup',
        offset: [0, -10]
      });

      diamondMarker.on('popupopen', (evt) => {
        const popupEl = evt.popup?.getElement?.();
        const rmBtn = popupEl?.querySelector('[data-via-popup-rm]');
        if (rmBtn) {
          rmBtn.addEventListener('click', (clickEvt) => {
            clickEvt.stopPropagation();
            diamondMarker.closePopup();
            removeRouteViaWaypoint(viaIdx, { autoPlan: true, preserveView: true });
          }, { once: true });
        }
      });

      let previewObj = null;
      let lastSnap = null;
      let suppressNextPopup = false;

      diamondMarker.on('click', () => {
        if (suppressNextPopup) {
          suppressNextPopup = false;
          diamondMarker.closePopup();
        }
      });

      diamondMarker.on('dragstart', () => {
        isHandleDragging = true;
        suppressNextPopup = true;
        hideHoverTooltip();
        diamondMarker.closePopup();
        lastSnap = null;
        const ll = diamondMarker.getLatLng();
        previewObj = createPreviewLines(prevLL, ll, nextLL);
        diamondMarker.bindTooltip(
          formatLiveDragTooltip(ll.lat, ll.lng, null),
          { permanent: true, direction: 'top', offset: [0, -14], className: 'route-drag-tooltip' }
        ).openTooltip();
      });

      diamondMarker.on('drag', () => {
        const ll = diamondMarker.getLatLng();
        lastSnap = findNearestSnapAirport(ll.lat, ll.lng, ROUTE_SNAP_AIRPORT_NM);
        const vertexLL = lastSnap ? L.latLng(lastSnap.apt.lat, lastSnap.apt.lon) : ll;
        if (previewObj) {
          previewObj.glowLine.setLatLngs([prevLL, vertexLL, nextLL]);
          previewObj.dashLine.setLatLngs([prevLL, vertexLL, nextLL]);
        }
        diamondMarker.setTooltipContent(formatLiveDragTooltip(ll.lat, ll.lng, lastSnap));
      });

      diamondMarker.on('dragend', () => {
        const ll = diamondMarker.getLatLng();
        routeDragPreviewLayerGroup.clearLayers();
        previewObj = null;
        diamondMarker.unbindTooltip();
        isHandleDragging = false;
        lastHandleDragEndAt = Date.now();
        setTimeout(() => { suppressNextPopup = false; }, 180);

        const movedNm = distNmCoords(startLL.lat, startLL.lng, ll.lat, ll.lng);
        if (movedNm < 0.25) {
          diamondMarker.setLatLng(startLL);
          return;
        }

        const snap = findNearestSnapAirport(ll.lat, ll.lng, ROUTE_SNAP_AIRPORT_NM);
        const updatedWpt = snap
          ? {
              lat: roundCoord4(snap.apt.lat),
              lon: roundCoord4(snap.apt.lon),
              label: snap.ident,
              icao: snap.ident,
              kind: 'airport'
            }
          : {
              lat: roundCoord4(ll.lat),
              lon: roundCoord4(ll.lng),
              label: (!isAirport && wp.label) ? wp.label : nextCustomViaLabel(STATE.routeViaWaypoints.filter((_, i) => i !== viaIdx)),
              kind: 'custom'
            };
        updateRouteViaWaypoint(viaIdx, updatedWpt, { autoPlan: true, preserveView: true });
      });
    }
  }

  function renderRouteOnMap(routeData) {
    if (!map || !routeLayerGroup || !corridorLayerGroup) return;
    corridorLayerGroup.clearLayers();
    suaLayerGroup?.clearLayers();
    routeLayerGroup.clearLayers();
    routeDragPreviewLayerGroup?.clearLayers();
    routeDragLayerGroup?.clearLayers();

    const geom = routeData.corridor_geometry || {};
    // 1. Shaded Route Corridor Ribbon Polygon
    if (Array.isArray(geom.ribbon_polygon) && geom.ribbon_polygon.length >= 3) {
      L.polygon(geom.ribbon_polygon, {
        color: '#38bdf8',
        weight: 1.2,
        opacity: 0.4,
        dashArray: '5, 6',
        fillColor: '#0284c7',
        fillOpacity: 0.08,
        interactive: false
      }).addTo(corridorLayerGroup);
    }

    // 2. Fuel-Window Highlight Arcs along centerline (where refueling is optimal/required)
    if (Array.isArray(geom.centerline) && geom.centerline.length >= 2 && Array.isArray(geom.fuel_windows)) {
      const cl = geom.centerline;
      const totalNm = Number(routeData.mission?.direct_nm || routeData.routes?.[0]?.total_nm || 0);
      if (totalNm > 0) {
        geom.fuel_windows.forEach(fw => {
          const fStart = Math.max(0, Math.min(1, Number(fw.min_nm || 0) / totalNm));
          const fEnd = Math.max(0, Math.min(1, Number(fw.max_nm || totalNm) / totalNm));
          const i0 = Math.floor(fStart * (cl.length - 1));
          const i1 = Math.ceil(fEnd * (cl.length - 1));
          const slice = cl.slice(i0, Math.max(i0 + 2, i1 + 1));
          if (slice.length >= 2) {
            L.polyline(slice, {
              color: '#10b981',
              weight: 10,
              opacity: 0.16,
              interactive: false
            }).addTo(corridorLayerGroup);
          }
        });
      }
    }

    // 2b. Special Use Airspace (SUA) & Canadian Class F Corridor Polygons (visible only while route is active)
    const corridorSuas = Array.isArray(routeData.corridor_suas) ? routeData.corridor_suas : [];
    if (suaLayerGroup && corridorSuas.length > 0) {
      corridorSuas.forEach((s) => {
        if (!s) return;
        const typeCode = String(s.type_code || '').toUpperCase().trim();
        const isCaAirspace = String(s.country || '').toUpperCase() === 'CA' || typeCode === 'CYR' || typeCode === 'CYD' || typeCode === 'CYA';
        const avoided = Boolean(s.avoided_by_route);
        let style;
        if (typeCode === 'P') {
          style = {
            color: '#ef4444',
            weight: avoided ? 2.2 : 1.4,
            opacity: avoided ? 0.92 : 0.65,
            fillColor: '#ef4444',
            fillOpacity: avoided ? 0.28 : 0.14
          };
        } else if (typeCode === 'R' || typeCode === 'CYR') {
          style = {
            color: '#f43f5e',
            weight: avoided ? 2.0 : 1.2,
            opacity: avoided ? 0.9 : 0.55,
            dashArray: avoided ? null : '5, 5',
            fillColor: '#f43f5e',
            fillOpacity: avoided ? 0.24 : 0.10
          };
        } else if (typeCode === 'CYD') {
          style = {
            color: '#f97316',
            weight: avoided ? 2.0 : 1.2,
            opacity: avoided ? 0.9 : 0.55,
            dashArray: avoided ? null : '5, 5',
            fillColor: '#f97316',
            fillOpacity: avoided ? 0.24 : 0.10
          };
        } else if (typeCode === 'MOA' || typeCode === 'M' || typeCode === 'CYA') {
          style = {
            color: '#a855f7',
            weight: avoided ? 1.8 : 1.2,
            opacity: avoided ? 0.85 : 0.5,
            dashArray: '5, 5',
            fillColor: '#a855f7',
            fillOpacity: avoided ? 0.20 : 0.08
          };
        } else {
          style = {
            color: '#f59e0b',
            weight: avoided ? 1.8 : 1.2,
            opacity: avoided ? 0.85 : 0.5,
            dashArray: '5, 5',
            fillColor: '#f59e0b',
            fillOpacity: avoided ? 0.18 : 0.08
          };
        }
        const typeLabel = typeCode === 'P' ? 'Prohibited'
          : (typeCode === 'R' ? 'Restricted'
          : (typeCode === 'CYR' ? 'Class F Restricted (CYR)'
          : (typeCode === 'CYD' ? 'Class F Danger (CYD)'
          : (typeCode === 'CYA' ? 'Class F Advisory (CYA)'
          : ((typeCode === 'MOA' || typeCode === 'M') ? 'MOA'
          : (typeCode === 'W' ? 'Warning' : (typeCode || 'SUA')))))));
        const typePrefix = isCaAirspace ? '🇨🇦 ' : '';
        const altLabel = s.altitude_label ? String(s.altitude_label) : '';
        const tipHtml = `<strong>${escHtml(s.name || 'SUA')}</strong><br>${typePrefix}${escHtml(typeLabel)}${altLabel ? ` • ${escHtml(altLabel)}` : ''}`;
        const rings = Array.isArray(s.rings) ? s.rings : (Array.isArray(s.ring) ? [s.ring] : []);
        rings.forEach((ring) => {
          if (!Array.isArray(ring) || ring.length < 3) return;
          const poly = L.polygon(ring, style).addTo(suaLayerGroup);
          poly.bindTooltip(tipHtml, { sticky: true, direction: 'top', className: 'sua-map-tooltip' });
        });
      });
    }

    // 3. Active Route Polyline (using leg.path_coords when available for SUA doglegs)
    const stops = Array.isArray(routeData.stops) ? routeData.stops : [];
    const activeLegs = getActiveRouteLegs(routeData);
    const resolveStopCoord = (stop) => {
      if (!stop) return null;
      let lat = stop.lat;
      let lon = stop.lon;
      if (lat == null || lon == null) {
        const apt = lookupAirportByCode(stop.airport_code);
        if (apt) { lat = apt.lat; lon = apt.lon; }
      }
      if (lat != null && lon != null && !isNaN(lat) && !isNaN(lon)) {
        return [Number(lat), Number(lon)];
      }
      return null;
    };

    const latLngs = [];
    const pushCoord = (coord) => {
      if (!coord || coord.length < 2) return;
      const lat = Number(coord[0]);
      const lon = Number(coord[1]);
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
      const prev = latLngs[latLngs.length - 1];
      if (prev && Math.abs(prev[0] - lat) < 1e-6 && Math.abs(prev[1] - lon) < 1e-6) return;
      latLngs.push([lat, lon]);
    };

    if (stops.length >= 2) {
      for (let i = 0; i < stops.length - 1; i++) {
        const leg = activeLegs[i];
        if (Array.isArray(leg?.path_coords) && leg.path_coords.length >= 2) {
          leg.path_coords.forEach(pushCoord);
        } else {
          pushCoord(resolveStopCoord(stops[i]));
          pushCoord(resolveStopCoord(stops[i + 1]));
        }
      }
    } else if (stops.length === 1) {
      pushCoord(resolveStopCoord(stops[0]));
    }

    if (latLngs.length >= 2) {
      const glow = L.polyline(latLngs, { color: '#38bdf8', weight: 6, opacity: 0.35, interactive: false }).addTo(routeLayerGroup);
      L.polyline(latLngs, { color: '#0284c7', weight: 3, opacity: 0.95, interactive: false }).addTo(routeLayerGroup);
      L.polyline(latLngs, { color: '#e0f2fe', weight: 1.5, opacity: 0.8, dashArray: '7, 10', interactive: false }).addTo(routeLayerGroup);

      // 4. Dogleg Turning-Point Markers (excluding custom_via which get interactive diamonds)
      let doglegIdx = 1;
      activeLegs.forEach((leg) => {
        const doglegs = getLegCombinedWaypoints(leg).filter(wp => wp.kind !== 'custom_via');
        doglegs.forEach((wp) => {
          if (!wp || !Number.isFinite(Number(wp.lat)) || !Number.isFinite(Number(wp.lon))) return;
          const lat = Number(wp.lat);
          const lon = Number(wp.lon);
          const nearViaDiamond = STATE.routeViaWaypoints.some(v => distNmCoords(lat, lon, v.lat, v.lon) < 0.35);
          if (nearViaDiamond) return;
          const label = String(wp.label || `WPT${String(doglegIdx).padStart(2, '0')}`);
          const reason = String(wp.reason || 'Route detour');
          doglegIdx += 1;
          const marker = L.circleMarker([lat, lon], {
            radius: 4.5,
            color: '#fbbf24',
            weight: 2,
            fillColor: '#38bdf8',
            fillOpacity: 0.95
          }).addTo(routeLayerGroup);
          marker.bindTooltip(
            `${escHtml(label)}: ${escHtml(reason)} (${lat.toFixed(3)}, ${lon.toFixed(3)})`,
            { direction: 'top', offset: [0, -6], className: 'sua-map-tooltip' }
          );
        });
      });

      // 5. Interactive Midpoint Drag Handles & Custom Via-Waypoint Diamonds
      renderRouteInteractiveHandles(stops, latLngs, resolveStopCoord);

      const preserveView = _preserveMapViewOnNextRouteRender;
      _preserveMapViewOnNextRouteRender = false;
      const routeBounds = glow.getBounds();
      if (!preserveView || !map.getBounds().contains(routeBounds)) {
        let padLeft = 48;
        if (window.innerWidth > 860 && !STATE.railCollapsed) {
          const railEl = document.getElementById('task-rail');
          const railRight = railEl ? Math.round(railEl.getBoundingClientRect().right) : 370;
          padLeft = Math.max(450, railRight + 82);
        }
        const padRight = (window.innerWidth > 860 && document.body.classList.contains('inspector-open')) ? 420 : 72;
        map.fitBounds(routeBounds, {
          paddingTopLeft: [padLeft, 80],
          paddingBottomRight: [padRight, 72],
          maxZoom: 10
        });
      }
    }
  }

  function renderRouteItinerary(routeData) {
    const hud = document.getElementById('route-itinerary-hud');
    if (!hud || !routeData) return;

    const routes = Array.isArray(routeData.routes) ? routeData.routes : [];
    const activeIdx = Number(routeData.selected_route_idx || 0);
    const activeSummary = routes.find(r => Number(r.idx) === activeIdx) || routes[0] || {};
    const stops = Array.isArray(routeData.stops) ? routeData.stops : [];
    const usableGal = Math.max(1, Number(routeData.mission?.usable_gal || STATE.aircraft.usableGal || 42));

    // Direct-vs-Stop Decision Banner
    let bannerHtml = '';
    const directOpt = routes.find(r => r.kind === 'direct');
    const optCost = routes.find(r => r.kind === 'optimal_cost') || routes[0];
    if (directOpt && optCost && optCost.kind !== 'direct' && typeof optCost.savings_vs_direct === 'number' && optCost.savings_vs_direct > 1) {
      const extraMin = Math.max(0, Math.round((optCost.total_time_min || 0) - (directOpt.total_time_min || 0)));
      const extraNm = Math.max(0, Math.round((optCost.total_nm || 0) - (directOpt.total_nm || 0)));
      bannerHtml = `
        <div class="route-decision-banner">
          💰 Fuel stop saves <strong>$${optCost.savings_vs_direct.toFixed(0)} net</strong> vs Direct ($${Number(directOpt.total_fuel_cost || 0).toFixed(0)}) • <strong>+${extraMin} min</strong>, +${formatNmDist(extraNm)} detour
        </div>
      `;
    } else if (activeSummary.kind === 'direct') {
      bannerHtml = `
        <div class="route-decision-banner is-direct">
          ✈️ <strong>Fly Direct Nonstop</strong> — No intermediate fuel stop beats direct total cost ($${Number(activeSummary.total_fuel_cost || routeData.est_fuel_cost || 0).toFixed(0)})
        </div>
      `;
    } else if (typeof routeData.savings_vs_fastest === 'number' && routeData.savings_vs_fastest > 1) {
      bannerHtml = `
        <div class="route-decision-banner">
          💰 Optimal fuel stops save <strong>$${routeData.savings_vs_fastest.toFixed(0)}</strong> vs fastest route
        </div>
      `;
    }

    const totalCostNum = Number(activeSummary.total_fuel_cost ?? routeData.est_fuel_cost ?? 0);
    const totalTimeMin = activeSummary.total_time_min ? formatMinutesShort(activeSummary.total_time_min) : '--';
    const distDisplay = activeSummary.total_nm
      ? formatNmDist(activeSummary.total_nm)
      : (routeData.total_distance || '--');
    const isRouteEnduranceLimited = Boolean(activeSummary.endurance_limited || routeData.aircraft?.endurance_limited);
    const routeMaxLegHrs = normalizeMaxLegHrs(
      activeSummary.max_leg_hours ?? routeData.aircraft?.max_leg_hours ?? routeData.mission?.max_leg_hours
    );
    const enduranceBadgeHtml = (isRouteEnduranceLimited && routeMaxLegHrs !== null)
      ? `<div class="route-endurance-pill">⏱️ Endurance-limited (max ${escHtml(formatMaxLegHrsShort(routeMaxLegHrs))}h)</div>`
      : '';
    const whatIfRouteBadgeHtml = routeData.what_if_active
      ? `<div class="route-endurance-pill" style="background:rgba(139,92,246,0.22);border-color:rgba(251,191,36,0.65);color:#fde68a;">🧪 What-If Simulated Route</div>`
      : '';
    const discountsRouteBadgeHtml = routeData.discounts_active
      ? `<div class="route-endurance-pill is-discount">🏷️ Personal Discounts Active</div>`
      : '';
    const routePillsHtml = (enduranceBadgeHtml || whatIfRouteBadgeHtml || discountsRouteBadgeHtml)
      ? `<div class="route-pills-row">${whatIfRouteBadgeHtml}${discountsRouteBadgeHtml}${enduranceBadgeHtml}</div>`
      : '';

    const altTabsHtml = routes.length > 1 ? `
      <div class="route-alt-chips">
        ${routes.map(r => {
          const isAct = Number(r.idx) === activeIdx;
          const lbl = r.label || (r.kind === 'direct' ? 'Direct — Nonstop' : (r.kind === 'optimal_cost' ? 'Cheapest Total' : (r.kind === 'fastest' ? 'Fastest' : `Alt #${Number(r.idx) + 1}`)));
          const rMaxH = normalizeMaxLegHrs(r.max_leg_hours);
          const endTag = (r.endurance_limited && rMaxH !== null) ? ` • ⏱️≤${formatMaxLegHrsShort(rMaxH)}h` : '';
          const rDistLabel = r.total_nm ? formatNmDist(r.total_nm) : (r.distance || '--');
          const meta = `$${Number(r.total_fuel_cost || 0).toFixed(0)} • ${rDistLabel}${r.total_time_min ? ' • ' + formatMinutesShort(r.total_time_min) : ''}${endTag}`;
          return `
            <button type="button" class="route-alt-chip ${isAct ? 'active' : ''}" data-route-idx="${Number(r.idx)}">
              <span class="route-alt-label">${escHtml(lbl)}</span>
              <span class="route-alt-meta">${escHtml(meta)}</span>
            </button>
          `;
        }).join('')}
      </div>
    ` : '';

    const activeLegs = Array.isArray(activeSummary.legs)
      ? activeSummary.legs
      : (Array.isArray(routeData.legs) ? routeData.legs : []);

    const stopsHtml = stops.map((s, idx) => {
      const isFirst = idx === 0;
      const isLast = idx === stops.length - 1;
      const badge = isFirst ? '🛫' : (isLast ? '🛬' : String(idx));
      const stopApt = lookupAirportByCode(s.airport_code);
      const isCaStop = (s.country || stopApt?.country) === 'CA';
      const caStopBadge = isCaStop ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
      const isNoFuelStop = Boolean(s.no_fuel_reported);
      const priceVal = isNoFuelStop
        ? 'No Fuel'
        : (typeof s.price_num === 'number'
          ? formatPumpPrice(s.price_num, { compact: false, withUnit: false })
          : (s.price || '--'));
      const arrGal = Number(s.arrival_fuel_gal ?? 0);
      const buyGal = Number(s.buy_gal ?? 0);
      const depGal = Number(s.departure_fuel_gal ?? (arrGal + buyGal));
      const arrPct = Math.max(0, Math.min(100, (arrGal / usableGal) * 100));
      const buyPct = Math.max(0, Math.min(100 - arrPct, (buyGal / usableGal) * 100));

      const actionLabel = s.fuel_action === 'tanker_full' ? 'FILL FULL'
        : ((s.fuel_action === 'min_buy' || s.fuel_action === 'min_next_leg') ? 'MIN FOR LEG'
        : (s.fuel_action === 'top_off' ? 'TOP OFF' : (buyGal > 0.5 ? `BUY ${buyGal.toFixed(1)}G` : 'NO FUEL')));

      const rwyBadge = s.longest_runway_ft
        ? `<span class="ops-chip ${s.paved === false ? 'is-turf' : ''}">${Number(s.longest_runway_ft).toLocaleString()}' ${s.paved === false ? 'Turf' : 'Paved'}${s.lighted ? ' · Lgt' : ''}</span>`
        : '';
      const ageBadge = isNoFuelStop
        ? '<span class="ops-chip is-stale">No Fuel</span>'
        : (typeof s.price_age_days === 'number'
          ? `<span class="ops-chip ${s.price_age_days > 30 ? 'is-stale' : 'is-fresh'}">${s.price_age_days > 30 ? '⚠ ' : ''}${Math.round(s.price_age_days)}d${s.confirm_count > 0 ? ' ✓' : ''}</span>`
          : (s.price_estimated ? '<span class="ops-chip is-stale">Est. Price</span>' : ''));

      const legObj = !isLast ? (activeLegs[idx] || null) : null;
      const legTimeLabel = !isLast
        ? (legObj?.flight_time_label || s.flight_time_label || (s.leg_time_min ? formatMinutesShort(s.leg_time_min) : ''))
        : '';
      const isLegEnduranceCapped = Boolean(!isLast && (legObj?.endurance_capped || s.endurance_capped));
      const legTimeBadgeHtml = legTimeLabel
        ? `<span class="route-leg-time-badge${isLegEnduranceCapped ? ' is-capped' : ''}" title="${isLegEnduranceCapped ? 'Leg capped near max endurance limit' : 'Estimated airborne leg time'}">⏱️ ${escHtml(legTimeLabel)}${isLegEnduranceCapped ? ' Max' : ''}</span>`
        : '';
      const isLegAirspaceRerouted = Boolean(!isLast && legObj && legObj.airspace_rerouted);
      const legAvoidNames = legObj?.airspace_avoided || legObj?.airspace_avoided_names || legObj?.avoided_names || [];
      const legAirspaceDetourNm = Number(legObj?.airspace_detour_nm ?? 0);
      const legAirspaceBadgeHtml = isLegAirspaceRerouted
        ? `<div class="route-leg-airspace-badge">${escHtml(formatAirspaceAvoidBadgeText(legAvoidNames, legAirspaceDetourNm))}</div>`
        : '';

      let legTerrainBadgeHtml = '';
      if (!isLast && legObj) {
        if (legObj.terrain_impassable) {
          const peakTxt = Number(legObj.max_terrain_ft).toLocaleString();
          const reqTxt = Number(legObj.min_required_alt_ft).toLocaleString();
          if (legObj.terrain_rerouted) {
            const detourTxt = formatNmDist(legObj.terrain_detour_nm || 0);
            legTerrainBadgeHtml = `<div class="route-leg-terrain-badge is-warn">${escHtml(`⚠️ Lowest pass ${peakTxt}' (+${detourTxt}) — needs ≥${reqTxt}'`)}</div>`;
          } else {
            legTerrainBadgeHtml = `<div class="route-leg-terrain-badge is-warn">${escHtml(`⚠️ Peak ${peakTxt}' — needs ≥${reqTxt}'`)}</div>`;
          }
        } else if (legObj.terrain_rerouted) {
          const peakTxt = Number(legObj.max_terrain_ft).toLocaleString();
          const detourTxt = formatNmDist(legObj.terrain_detour_nm || 0);
          legTerrainBadgeHtml = `<div class="route-leg-terrain-badge is-rerouted">${escHtml(`⛰️ Pass reroute · Peak ${peakTxt}' (+${detourTxt})`)}</div>`;
        } else if (typeof legObj.max_terrain_ft === 'number') {
          const peakTxt = Number(legObj.max_terrain_ft).toLocaleString();
          const clrPart = typeof legObj.terrain_clearance_ft === 'number'
            ? ` (+${Number(legObj.terrain_clearance_ft).toLocaleString()}' clr)`
            : '';
          legTerrainBadgeHtml = `<div class="route-leg-terrain-badge">${escHtml(`⛰️ Peak ${peakTxt}'${clrPart}`)}</div>`;
        }
      }

      const legBadgesRowHtml = (legAirspaceBadgeHtml || legTerrainBadgeHtml)
        ? `<div class="route-leg-badges-row">${legAirspaceBadgeHtml}${legTerrainBadgeHtml}</div>`
        : '';

      const legText = s.distance_to_next_nm
        ? `Next leg: ${formatNmDist(s.distance_to_next_nm)}${s.leg_burn_gal ? ' · ' + Number(s.leg_burn_gal).toFixed(1) + 'g' : ''}`
        : (isLast ? (isNoFuelStop ? 'Final Destination · No fuel on field' : 'Final Destination') : (s.distance_to_next || ''));

      const hasStopDiscount = Boolean(!isNoFuelStop && !s.price_simulated && s.discount_label);
      const stopRetailStrikeHtml = (hasStopDiscount && typeof s.retail_price === 'number' && typeof s.price_num === 'number' && s.retail_price > s.price_num)
        ? `<span class="retail-strike-price is-route">${escHtml(formatPumpPrice(s.retail_price, { compact: false, withUnit: false }))}</span>`
        : '';
      const stopDiscountBadgeHtml = hasStopDiscount
        ? `<span class="discount-applied-badge is-compact" title="Personal discount applied on route stop">🏷️ ${escHtml(s.discount_label)}</span>`
        : '';

      return `
        <div class="route-stop-card" data-stop-code="${escHtml(s.airport_code)}">
          <div class="route-stop-top">
            <div class="route-stop-left">
              <span class="route-stop-idx">${escHtml(badge)}</span>
              <div style="min-width:0;">
                <div class="route-stop-code">${escHtml(s.airport_code)}${caStopBadge}</div>
                <div class="route-stop-name">${escHtml(s.airport_name || s.location || '')}</div>
              </div>
            </div>
            <div class="route-stop-price-col">
              <div class="route-stop-price"${isNoFuelStop ? ' style="color:var(--text-dim);font-size:0.78rem;"' : ''}>${s.price_simulated ? '<span class="badge-whatif-icon" title="Simulated What-If price">🧪</span> ' : ''}${escHtml(priceVal)}${stopRetailStrikeHtml}</div>
              ${buyGal > 0.2 ? `<div class="route-stop-cost">$${Number(s.stop_cost_usd || (buyGal * (s.price_num || 0))).toFixed(0)}</div>` : ''}
            </div>
          </div>

          <div class="card-ops-row">
            ${rwyBadge}
            ${s.service ? `<span class="ops-chip ${s.service === 'Self-Serve' ? 'is-ss' : ''}">${s.service === 'Self-Serve' ? 'SS' : 'FS'}</span>` : ''}
            ${ageBadge}
            ${stopDiscountBadgeHtml}
          </div>

          ${(arrGal > 0 || buyGal > 0 || depGal > 0) ? `
            <div class="tanker-bar-wrap">
              <div class="tanker-bar-text">
                <span><span class="tanker-lbl-arr">Arr ${arrGal.toFixed(1)}g</span> → <span class="tanker-lbl-buy">Buy +${buyGal.toFixed(1)}g</span> → Dep ${depGal.toFixed(1)}g</span>
                <span class="tanker-action-pill">${escHtml(actionLabel)}</span>
              </div>
              <div class="tanker-bar-track">
                <div class="tanker-seg-arr" style="width:${arrPct.toFixed(1)}%;"></div>
                <div class="tanker-seg-buy" style="width:${buyPct.toFixed(1)}%;"></div>
              </div>
            </div>
          ` : ''}

          ${legBadgesRowHtml}

          <div class="route-stop-footer">
            <span class="route-stop-leg-meta">${escHtml(legText)} ${legTimeBadgeHtml}</span>
            ${(!isFirst && !isLast) ? `
              <div class="route-stop-actions">
                <button type="button" class="btn-stop-mini is-avoid" data-avoid-stop="${escHtml(s.airport_code)}" title="Exclude this airport from route planning and re-optimize" aria-label="Skip ${escHtml(s.airport_code)} as a fuel stop">✕ Skip Stop</button>
              </div>
            ` : ''}
          </div>
        </div>
      `;
    }).join('');

    const customsStatus = activeSummary?.customs_status || routeData.customs_status || null;
    const crossBorderBannerHtml = (() => {
      if (customsStatus && customsStatus.border_crossed !== false) {
        const entryCountryCode = String(customsStatus.entry_country || '').toUpperCase().trim();
        const entryCountryName = entryCountryCode === 'CA' ? 'Canada' : (entryCountryCode === 'US' ? 'the US' : (entryCountryCode || 'destination country'));
        const entryIcao = String(customsStatus.entry_icao || '').toUpperCase().trim() || '--';
        const entryAoeLabel = String(customsStatus.entry_aoe_label || 'Customs AOE').trim();
        if (customsStatus.compliant) {
          return `<div class="route-customs-banner is-ok" role="note"><div class="route-customs-banner-text">🛂 <strong>Border Crossing Verified:</strong> First landing in ${escHtml(entryCountryName)} is <strong>${escHtml(entryIcao)}</strong> (${escHtml(entryAoeLabel)}). Remember eAPIS &amp; customs notice.</div></div>`;
        }
        const reasonHtml = customsStatus.entry_canpass_only
          ? `⚠️ <strong>Customs Notice:</strong> First landing in ${escHtml(entryCountryName)} (<strong>${escHtml(entryIcao)}</strong>) is <strong>CANPASS-only</strong>. Enable <em>Have CANPASS</em> if eligible, or clear customs at a full AOE.`
          : `⚠️ <strong>Customs Notice:</strong> First landing in ${escHtml(entryCountryName)} (<strong>${escHtml(entryIcao)}</strong>) is <strong>not a designated Customs AOE</strong>.`;
        const suggestions = Array.isArray(customsStatus.suggested_aoe_stops)
          ? customsStatus.suggested_aoe_stops.filter(s => s && s.icao).slice(0, 3)
          : [];
        const suggestChipsHtml = suggestions.map((s) => {
          const code = String(s.icao || '').toUpperCase().trim();
          const aoeLbl = String(s.aoe_label || s.label || '').trim();
          const chipText = aoeLbl ? `Route via ${code} (${aoeLbl})` : `Route via ${code}`;
          return `<button type="button" class="route-aoe-suggest-chip" data-aoe-pin="${escHtml(code)}" title="Pin ${escHtml(code)} as a customs entry stop and replan">${escHtml(chipText)}</button>`;
        }).join('');
        const autoRouteBtnHtml = !customsStatus.require_customs_aoe
          ? `<button type="button" class="route-aoe-suggest-chip is-auto" data-aoe-auto-route="1" title="Enable Require Customs AOE and automatically replan via a compliant border airport">🛂 Auto-Route via Customs AOE</button>`
          : '';
        const chipsWrapHtml = (suggestChipsHtml || autoRouteBtnHtml)
          ? `<div class="route-aoe-suggest-row">${autoRouteBtnHtml}${suggestChipsHtml}</div>`
          : '';
        return `<div class="route-customs-banner is-warn" role="note"><div class="route-customs-banner-text">${reasonHtml}</div>${chipsWrapHtml}</div>`;
      }
      if (routeData.cross_border) {
        return `<div class="route-crossborder-banner" role="note">🛂 Cross-Border Flight (US ↔ Canada) — Verify Customs AOE, eAPIS / CANPASS &amp; current NOTAMs before flight.</div>`;
      }
      return '';
    })();

    hud.innerHTML = `
      ${crossBorderBannerHtml}
      ${bannerHtml}
      ${routePillsHtml}
      <div class="route-summary-stats">
        <div class="route-stat-box">
          <div class="route-stat-k">Distance</div>
          <div class="route-stat-v">${escHtml(distDisplay)}</div>
        </div>
        <div class="route-stat-box">
          <div class="route-stat-k">Est. Fuel</div>
          <div class="route-stat-v is-savings">$${totalCostNum.toFixed(0)}</div>
        </div>
        <div class="route-stat-box">
          <div class="route-stat-k">Trip Time</div>
          <div class="route-stat-v">${escHtml(totalTimeMin)}</div>
        </div>
      </div>
      <div class="route-drag-hint">💡 Drag any route midpoint handle on the map to bend the flight path.</div>
      ${altTabsHtml}
      <div class="route-stops-list">${stopsHtml}</div>
      <div class="price-disclaimer-note route-airspace-disclaimer">
        ⚠️ Planning use only — static FAA SUA / Canadian Class F boundaries &amp; ~2 NM North America &amp; Alaska terrain grid. Verify live TFRs, NOTAMs, Sectionals/VNCs, MEAs/OROCAs &amp; EFB Hazard Advisor before flight.
      </div>
    `;

    hud.querySelectorAll('[data-aoe-pin]').forEach(btn => {
      btn.addEventListener('click', () => {
        const code = (btn.getAttribute('data-aoe-pin') || '').toUpperCase().trim();
        if (!code) return;
        if (!STATE.routePinStops.includes(code)) {
          STATE.routePinStops.push(code);
        }
        STATE.routeAvoidStops = STATE.routeAvoidStops.filter(c => c !== code);
        renderRouteConstraintsBar();
        planFuelRoute(0);
      });
    });

    hud.querySelectorAll('[data-aoe-auto-route]').forEach(btn => {
      btn.addEventListener('click', () => {
        const reqChk = document.getElementById('route-require-aoe');
        if (reqChk) reqChk.checked = true;
        updateRouteCrossBorderControlsVisibility();
        planFuelRoute(0);
      });
    });

    hud.querySelectorAll('.route-alt-chip').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = parseInt(btn.getAttribute('data-route-idx'), 10) || 0;
        planFuelRoute(idx);
      });
    });

    hud.querySelectorAll('[data-avoid-stop]').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const code = (btn.getAttribute('data-avoid-stop') || '').toUpperCase().trim();
        if (code && !STATE.routeAvoidStops.includes(code)) {
          STATE.routeAvoidStops.push(code);
          STATE.routePinStops = STATE.routePinStops.filter(c => c !== code);
          planFuelRoute(0);
        }
      });
    });

    hud.querySelectorAll('.route-stop-card').forEach(card => {
      card.addEventListener('click', () => {
        const code = card.getAttribute('data-stop-code');
        const apt = lookupAirportByCode(code);
        if (apt) {
          if (window.innerWidth <= 860 && typeof window.closeAllMobileDrawers === 'function') {
            window.closeAllMobileDrawers();
          }
          map.flyTo([apt.lat, apt.lon], Math.max(map.getZoom(), 9.5), { duration: 0.7 });
          inspectAirport(apt);
        }
      });
    });
  }

  // --- Origin & Destination Setters ---
  function resolveAirport(input) {
    if (!input) return null;
    if (typeof input === 'object' && input.lat !== undefined) {
      if (isPrivateAirport(input) && input.icao) {
        return registerPrivateAirport(input);
      }
      return input;
    }
    let clean = String(input).toUpperCase().trim();
    if (clean.includes('-')) clean = clean.split('-')[0].trim();
    if (clean.includes(' ')) clean = clean.split(' ')[0].trim();
    if (!clean) return null;
    const direct = STATE.airportsMap.get(clean)
      || (clean.startsWith('K') && clean.length === 4 ? STATE.airportsMap.get(clean.slice(1)) : STATE.airportsMap.get('K' + clean));
    if (direct) return direct;
    const pubMatch = STATE.airports.find(a =>
      (a.icao && a.icao.toUpperCase() === clean) ||
      (a.faa && a.faa.toUpperCase() === clean) ||
      (a.iata && a.iata.toUpperCase() === clean)
    );
    if (pubMatch) return pubMatch;
    return STATE.privateAirportsMap.get(clean)
      || (clean.startsWith('K') && clean.length === 4
        ? STATE.privateAirportsMap.get(clean.slice(1))
        : STATE.privateAirportsMap.get('K' + clean))
      || null;
  }

  function panMapToAirport(apt, { minZoom = null, duration = 0.55 } = {}) {
    if (!map || !apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') return;
    const currentZoom = map.getZoom();
    const targetZoom = typeof minZoom === 'number' ? Math.max(currentZoom, minZoom) : currentZoom;

    let leftInset = 0;
    let rightInset = 0;
    if (window.innerWidth > 860) {
      const rail = document.getElementById('task-rail');
      if (rail && !STATE.railCollapsed && !rail.classList.contains('is-collapsed')) {
        const rr = rail.getBoundingClientRect();
        if (rr.width > 0 && rr.right > 0) leftInset = rr.right;
      }
      const insp = document.getElementById('airport-inspector');
      if (insp && insp.classList.contains('open')) {
        const ir = insp.getBoundingClientRect();
        if (ir.width > 0 && ir.left < window.innerWidth) rightInset = Math.max(0, window.innerWidth - ir.left);
      }
    }

    const dx = (rightInset - leftInset) / 2;
    if (Math.abs(dx) > 4) {
      const pt = map.project([apt.lat, apt.lon], targetZoom);
      const centeredLatLng = map.unproject(L.point(pt.x + dx, pt.y), targetZoom);
      map.flyTo(centeredLatLng, targetZoom, { duration });
    } else {
      map.flyTo([apt.lat, apt.lon], targetZoom, { duration });
    }
  }

  function setOriginAirport(identOrApt, { silent = false, recenterRing = true, panMap = true, minZoom = null } = {}) {
    const apt = resolveAirport(identOrApt);
    if (!apt) return;
    if (isPrivateAirport(apt)) {
      registerPrivateAirport(apt);
    }
    STATE.originAirport = {
      icao: apt.icao, faa: apt.faa || apt.icao, name: apt.name,
      city: apt.city, state: apt.state, country: apt.country || 'US', lat: apt.lat, lon: apt.lon,
      is_private: Boolean(isPrivateAirport(apt)),
      facility_type: apt.facility_type || (isPrivateAirport(apt) ? 'private' : 'public')
    };
    try { localStorage.setItem(ORIGIN_STORAGE_KEY, apt.icao); } catch (_e) {}
    if (recenterRing) {
      STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
    }
    STATE.prevSidebarSignature = '';
    updateOriginInputsUI();
    updateRouteCrossBorderControlsVisibility();
    rebuildRenderCache();
    updateRingVisuals();
    updateNearbyScopeAndList();
    updateVisiblePillMarkers();
    if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    if (panMap && !silent) panMapToAirport(apt, { minZoom });
    if (!silent) showToast(`🛫 Home Base set to ${apt.faa || apt.icao}`);
    if (isPrivateAirport(apt) && !apt._detailsLoaded) {
      ensureAirportDetails(apt).then((updated) => {
        computePrivateAirportRender(updated);
        updateOriginInputsUI();
        updateVisiblePillMarkers();
      });
    }
  }

  function clearOriginAirport({ silent = false } = {}) {
    STATE.originAirport = null;
    STATE.showEffPriceOnMap = false;
    STATE.prevSidebarSignature = '';
    try { localStorage.removeItem(ORIGIN_STORAGE_KEY); } catch (_e) {}
    updateOriginInputsUI();
    updateRouteCrossBorderControlsVisibility();
    rebuildRenderCache();
    updateRingVisuals();
    updateNearbyScopeAndList();
    updateVisiblePillMarkers();
    if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    if (!silent) showToast('🛫 Home Base cleared');
  }

  function updateOriginInputsUI() {
    const label = STATE.originAirport ? `${STATE.originAirport.faa || STATE.originAirport.icao} - ${STATE.originAirport.name}` : '';
    const has = Boolean(STATE.originAirport);

    const oIn = document.getElementById('origin-airport-input');
    const oClr = document.getElementById('btn-clear-origin');
    const rIn = document.getElementById('route-origin-input');
    const rClr = document.getElementById('btn-clear-route-origin');
    const homeTag = document.getElementById('origin-home-price-tag');
    const effBtn = document.getElementById('btn-map-eff-toggle');

    if (oIn) oIn.value = label;
    if (oClr) oClr.style.display = has ? 'inline-block' : 'none';
    if (rIn) rIn.value = label;
    if (rClr) rClr.style.display = has ? 'inline-block' : 'none';

    if (homeTag) {
      const hp = getHomeBaseFuelPrice();
      if (has && hp !== null) {
        homeTag.textContent = `Home: ${formatPumpPrice(hp, { compact: true })}`;
        homeTag.style.display = 'inline-flex';
      } else {
        homeTag.style.display = 'none';
      }
    }
    if (effBtn) {
      effBtn.disabled = !has;
      effBtn.classList.toggle('active', Boolean(has && STATE.showEffPriceOnMap));
      effBtn.setAttribute('aria-pressed', String(Boolean(has && STATE.showEffPriceOnMap)));
    }
  }

  function setDestinationAirport(identOrApt) {
    const apt = resolveAirport(identOrApt);
    if (!apt) return;
    if (isPrivateAirport(apt)) {
      registerPrivateAirport(apt);
    }
    STATE.destinationAirport = {
      icao: apt.icao, faa: apt.faa || apt.icao, name: apt.name,
      city: apt.city, state: apt.state, country: apt.country || 'US', lat: apt.lat, lon: apt.lon,
      is_private: Boolean(isPrivateAirport(apt)),
      facility_type: apt.facility_type || (isPrivateAirport(apt) ? 'private' : 'public')
    };
    const dIn = document.getElementById('destination-airport-input');
    const dClr = document.getElementById('btn-clear-destination');
    if (dIn) dIn.value = `${apt.faa || apt.icao} - ${apt.name}`;
    if (dClr) dClr.style.display = 'inline-block';
    updateRouteCrossBorderControlsVisibility();
    updateVisiblePillMarkers();
  }

  function clearDestinationAirport() {
    STATE.destinationAirport = null;
    const dIn = document.getElementById('destination-airport-input');
    const dClr = document.getElementById('btn-clear-destination');
    if (dIn) dIn.value = '';
    if (dClr) dClr.style.display = 'none';
    updateRouteCrossBorderControlsVisibility();
    clearFuelRoute();
  }

  // --- Multi-Airplane Profile Engine & Native <dialog> Editor ---
  let _airplanesRemoteSyncTimer = null;
  let _editingAirplaneId = '';
  let _airplaneDialogBound = false;

  function ensureAirplanesNonEmpty() {
    if (!Array.isArray(STATE.airplanes) || STATE.airplanes.length === 0) {
      const fallback = normalizeAirplaneProfile(DEFAULT_AIRCRAFT, 1);
      STATE.airplanes = [fallback];
      STATE.defaultAirplaneId = fallback.id;
      STATE.activeAirplaneId = fallback.id;
      STATE.aircraft = fallback;
    }
    if (!STATE.airplanes.some(p => p.id === STATE.defaultAirplaneId)) {
      STATE.defaultAirplaneId = STATE.airplanes[0].id;
    }
    if (!STATE.airplanes.some(p => p.id === STATE.activeAirplaneId)) {
      STATE.activeAirplaneId = STATE.defaultAirplaneId;
    }
  }

  function getAirplaneById(id) {
    ensureAirplanesNonEmpty();
    return STATE.airplanes.find(p => p.id === id) || null;
  }

  function getActiveAirplane() {
    ensureAirplanesNonEmpty();
    const active = STATE.airplanes.find(p => p.id === STATE.activeAirplaneId) || STATE.airplanes[0];
    STATE.activeAirplaneId = active.id;
    STATE.aircraft = active;
    return active;
  }

  function generateUniqueAirplaneId(base = 'plane') {
    ensureAirplanesNonEmpty();
    const existing = new Set(STATE.airplanes.map(p => p.id));
    const prefix = sanitizeAirplaneId(base, 1).slice(0, 28);
    for (let i = 1; i <= 999; i++) {
      const cand = `${prefix}-${i}`;
      if (!existing.has(cand)) return cand;
    }
    return `plane-${Date.now()}`;
  }

  function saveAirplanesLocal() {
    ensureAirplanesNonEmpty();
    const active = getActiveAirplane();
    try {
      localStorage.setItem(AIRPLANES_STORAGE_KEY, JSON.stringify({
        airplanes: STATE.airplanes,
        defaultAirplaneId: STATE.defaultAirplaneId,
        activeAirplaneId: STATE.activeAirplaneId
      }));
    } catch (_e) {}
    try {
      localStorage.setItem(AIRCRAFT_STORAGE_KEY, JSON.stringify(active));
    } catch (_e) {}
  }

  function saveAircraftProfile() {
    saveAirplanesLocal();
  }

  async function syncAirplanesToServerNow() {
    if (!STATE.authUser) return;
    if (_airplanesRemoteSyncTimer) {
      clearTimeout(_airplanesRemoteSyncTimer);
      _airplanesRemoteSyncTimer = null;
    }
    ensureAirplanesNonEmpty();
    const active = getActiveAirplane();
    try {
      const res = await fetch('/api/account/preferences', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify({
          airplanes: STATE.airplanes,
          default_airplane_id: STATE.defaultAirplaneId,
          active_airplane_id: STATE.activeAirplaneId,
          aircraft: active
        })
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.status === 'ok' && data.user) {
        STATE.authUser = data.user;
      }
    } catch (_err) {}
  }

  function scheduleAirplanesRemoteSync() {
    if (!STATE.authUser) return;
    if (_airplanesRemoteSyncTimer) clearTimeout(_airplanesRemoteSyncTimer);
    _airplanesRemoteSyncTimer = setTimeout(() => {
      _airplanesRemoteSyncTimer = null;
      syncAirplanesToServerNow();
    }, 650);
  }

  function formatAirplaneFuelLabel(fuelType) {
    const ft = normalizeAirplaneFuelType(fuelType);
    return ft === 'all' ? 'All Avgas' : ft;
  }

  function selectActiveAirplane(id, opts = {}) {
    const plane = getAirplaneById(id);
    if (!plane) return null;
    STATE.activeAirplaneId = plane.id;
    STATE.aircraft = plane;
    STATE.routeUsableGalCustom = false;
    STATE.routeStartGalCustom = false;
    STATE.routeMaxLegHrsCustom = false;
    STATE.routeCruiseAltCustom = false;
    STATE.routeMaxCeilingCustom = false;

    if (opts.applyFuel !== false && VALID_AIRPLANE_FUEL_TYPES.has(plane.fuelType)) {
      STATE.selectedFuelType = plane.fuelType;
      const fuelSel = document.getElementById('fuel-type-select');
      if (fuelSel) fuelSel.value = plane.fuelType;
    }

    saveAirplanesLocal();
    if (opts.persistRemote !== false && STATE.authUser) {
      scheduleAirplanesRemoteSync();
    }
    syncAircraftUI();
    updateMobileFilterBadge();

    if (opts.refreshUI !== false) {
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    }
    if (!opts.silent) {
      const fuelSuffix = plane.fuelType && plane.fuelType !== 'all' ? ` • ${plane.fuelType}` : '';
      showToast(`✈️ Active airplane: ${plane.name}${fuelSuffix}`);
    }
    return plane;
  }

  function syncAircraftUI() {
    const ac = getActiveAirplane();
    const fuelLbl = formatAirplaneFuelLabel(ac.fuelType);

    const summaryEl = document.getElementById('aircraft-chip-summary');
    if (summaryEl) {
      summaryEl.textContent = `${formatSpeedShort(ac.tas)} • ${Number(ac.gph).toFixed(1)}gph • ${ac.usableGal}gal • ${ac.reserveMin}m`;
    }

    const nearbySumEl = document.getElementById('nearby-airplane-summary');
    if (nearbySumEl) {
      nearbySumEl.textContent = `${ac.name} • ${fuelLbl} • ${ac.buyGal}g buy`;
    }

    const hasRouteOverride = Boolean(
      STATE.routeUsableGalCustom || STATE.routeStartGalCustom || STATE.routeMaxLegHrsCustom || STATE.routeCruiseAltCustom || STATE.routeMaxCeilingCustom
    );
    const routeSel = document.getElementById('route-airplane-select');
    if (routeSel) {
      routeSel.innerHTML = '';
      STATE.airplanes.forEach((p) => {
        const opt = document.createElement('option');
        opt.value = p.id;
        const star = p.id === STATE.defaultAirplaneId ? '⭐ ' : '';
        const ftTag = p.fuelType && p.fuelType !== 'all' ? ` (${p.fuelType})` : '';
        opt.textContent = `${star}${p.name}${ftTag}`;
        routeSel.appendChild(opt);
      });
      if (hasRouteOverride) {
        const resetOpt = document.createElement('option');
        resetOpt.value = '__reset__';
        resetOpt.textContent = `↺ Reload ${ac.name} defaults`;
        routeSel.appendChild(resetOpt);
      }
      routeSel.value = STATE.activeAirplaneId;
    }

    const resetOvBtn = document.getElementById('btn-route-reset-overrides');
    if (resetOvBtn) {
      resetOvBtn.style.display = hasRouteOverride ? 'inline-flex' : 'none';
    }

    const specsPill = document.getElementById('route-airplane-specs-pill');
    if (specsPill) {
      const maxPart = ac.maxLegHrs != null ? ` • Max ${formatMaxLegHrsShort(ac.maxLegHrs)}h` : '';
      const altPart = ac.cruiseAltFt != null ? ` • ${formatCruiseAltShort(ac.cruiseAltFt)}` : '';
      const ceilPart = ac.maxCeilingFt != null ? ` • Ceil ${formatMaxCeilingShort(ac.maxCeilingFt)}` : '';
      specsPill.textContent = `${formatSpeedShort(ac.tas)} • ${Number(ac.gph).toFixed(1)}gph • ${ac.usableGal}g tank • ${ac.reserveMin}m res${maxPart}${altPart}${ceilPart}`;
    }

    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if (el && document.activeElement !== el) el.value = v;
    };

    const usableEl = document.getElementById('route-usable-gal');
    if (!STATE.routeUsableGalCustom) {
      setVal('route-usable-gal', ac.usableGal);
    }
    const activeRouteUsable = STATE.routeUsableGalCustom && usableEl
      ? Math.max(8, Math.round(Number(usableEl.value) || ac.usableGal))
      : ac.usableGal;
    if (!STATE.routeStartGalCustom) {
      setVal('route-start-gal', activeRouteUsable);
    } else {
      const startEl = document.getElementById('route-start-gal');
      if (startEl && Number(startEl.value) > activeRouteUsable && document.activeElement !== startEl) {
        startEl.value = String(activeRouteUsable);
      }
    }
    if (!STATE.routeMaxLegHrsCustom) {
      setVal('route-max-leg-hrs', ac.maxLegHrs != null ? String(ac.maxLegHrs) : '');
    }
    if (!STATE.routeCruiseAltCustom) {
      setVal('route-cruise-alt', ac.cruiseAltFt != null ? String(ac.cruiseAltFt) : '');
    }
    if (!STATE.routeMaxCeilingCustom) {
      setVal('route-max-ceiling', ac.maxCeilingFt != null ? String(ac.maxCeilingFt) : '');
    }
    syncWhatIfBannerUI();

    const dlg = document.getElementById('airplane-editor-dialog');
    if (!dlg || !dlg.open) {
      const rangeBadge = document.getElementById('ac-derived-range');
      if (rangeBadge) rangeBadge.textContent = formatDerivedRangeBadge(ac);
    }

    updateMobileMenuUI();
  }

  function readAirplaneEditorFormValues(basePlane) {
    const base = basePlane || getActiveAirplane();
    const rawName = document.getElementById('ac-name')?.value;
    const rawFuel = document.getElementById('ac-fuel-type')?.value;
    const rawTasDisplay = Number(document.getElementById('ac-tas')?.value);
    const rawTas = displaySpeedToKnots(rawTasDisplay);
    const rawGph = Number(document.getElementById('ac-gph')?.value);
    const rawUsable = Number(document.getElementById('ac-usable')?.value);
    const rawReserve = Number(document.getElementById('ac-reserve')?.value);
    const rawMaxLeg = document.getElementById('ac-max-leg-hrs')?.value;
    const rawCruiseAlt = document.getElementById('ac-cruise-alt')?.value;
    const rawMaxCeiling = document.getElementById('ac-max-ceiling')?.value;
    const rawBuy = Number(document.getElementById('ac-gallons')?.value);
    const rawOp = Number(document.getElementById('ac-op-cost')?.value);
    const pavedEl = document.getElementById('ac-paved-only');

    return normalizeAirplaneProfile({
      id: base.id,
      name: (rawName !== undefined && rawName.trim()) ? rawName : base.name,
      fuelType: rawFuel !== undefined ? rawFuel : base.fuelType,
      tas: Number.isFinite(rawTas) && rawTas > 0 ? rawTas : base.tas,
      gph: Number.isFinite(rawGph) && rawGph > 0 ? rawGph : base.gph,
      usableGal: Number.isFinite(rawUsable) && rawUsable > 0 ? rawUsable : base.usableGal,
      reserveMin: Number.isFinite(rawReserve) && rawReserve > 0 ? rawReserve : base.reserveMin,
      maxLegHrs: rawMaxLeg !== undefined ? rawMaxLeg : base.maxLegHrs,
      cruiseAltFt: rawCruiseAlt !== undefined ? rawCruiseAlt : base.cruiseAltFt,
      maxCeilingFt: rawMaxCeiling !== undefined ? rawMaxCeiling : base.maxCeilingFt,
      buyGal: Number.isFinite(rawBuy) && rawBuy > 0 ? rawBuy : base.buyGal,
      opCostPerHr: Number.isFinite(rawOp) && rawOp >= 0 ? rawOp : base.opCostPerHr,
      pavedOnly: pavedEl ? Boolean(pavedEl.checked) : base.pavedOnly
    });
  }

  function commitAirplaneEditorFormToPlane(planeId) {
    const plane = getAirplaneById(planeId);
    if (!plane) return null;
    const updated = readAirplaneEditorFormValues(plane);
    Object.assign(plane, updated);
    saveAirplanesLocal();
    return plane;
  }

  function renderAirplaneDialogList() {
    const listEl = document.getElementById('airplane-dialog-list');
    if (!listEl) return;
    ensureAirplanesNonEmpty();
    listEl.innerHTML = STATE.airplanes.map((p) => {
      const isEditing = p.id === _editingAirplaneId;
      const isDefault = p.id === STATE.defaultAirplaneId;
      const ftShort = p.fuelType && p.fuelType !== 'all' ? p.fuelType : 'Any';
      return `
        <button type="button" class="airplane-pill${isEditing ? ' active' : ''}" data-plane-id="${escHtml(p.id)}">
          ${isDefault ? '<span class="airplane-pill-star" aria-hidden="true">⭐</span>' : ''}
          <span class="airplane-pill-name">${escHtml(p.name)}</span>
          <span class="airplane-pill-fuel">${escHtml(ftShort)}</span>
        </button>
      `;
    }).join('');

    listEl.querySelectorAll('[data-plane-id]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextId = btn.getAttribute('data-plane-id');
        if (!nextId || nextId === _editingAirplaneId) return;
        commitAirplaneEditorFormToPlane(_editingAirplaneId);
        _editingAirplaneId = nextId;
        renderAirplaneDialogList();
        const nextPlane = getAirplaneById(_editingAirplaneId);
        if (nextPlane) populateAirplaneEditorForm(nextPlane);
      });
    });

    const addBtn = document.getElementById('btn-airplane-add');
    if (addBtn) addBtn.disabled = STATE.airplanes.length >= MAX_AIRPLANES;
  }

  function populateAirplaneEditorForm(plane) {
    if (!plane) return;
    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.value = v;
    };
    setVal('ac-name', plane.name);
    setVal('ac-fuel-type', plane.fuelType || 'all');
    syncUnitSystemDOM();
    setVal('ac-tas', knotsToDisplaySpeed(plane.tas));
    setVal('ac-gph', plane.gph);
    setVal('ac-usable', plane.usableGal);
    setVal('ac-reserve', plane.reserveMin);
    setVal('ac-max-leg-hrs', plane.maxLegHrs != null ? String(plane.maxLegHrs) : '');
    setVal('ac-cruise-alt', plane.cruiseAltFt != null ? String(plane.cruiseAltFt) : '');
    setVal('ac-max-ceiling', plane.maxCeilingFt != null ? String(plane.maxCeilingFt) : '');
    setVal('ac-gallons', plane.buyGal);
    setVal('ac-op-cost', plane.opCostPerHr);
    const pavedEl = document.getElementById('ac-paved-only');
    if (pavedEl) pavedEl.checked = Boolean(plane.pavedOnly);
    const presetSel = document.getElementById('airplane-preset-select');
    if (presetSel) presetSel.value = '';

    const rangeBadge = document.getElementById('ac-derived-range');
    if (rangeBadge) rangeBadge.textContent = formatDerivedRangeBadge(plane);

    const defBtn = document.getElementById('btn-ac-set-default');
    if (defBtn) {
      const isDef = plane.id === STATE.defaultAirplaneId;
      defBtn.disabled = isDef;
      defBtn.textContent = isDef ? '⭐ Default' : '⭐ Set Default';
    }
    const delBtn = document.getElementById('btn-ac-delete');
    if (delBtn) delBtn.disabled = STATE.airplanes.length <= 1;
    const dupBtn = document.getElementById('btn-ac-duplicate');
    if (dupBtn) dupBtn.disabled = STATE.airplanes.length >= MAX_AIRPLANES;
    const addBtn = document.getElementById('btn-airplane-add');
    if (addBtn) addBtn.disabled = STATE.airplanes.length >= MAX_AIRPLANES;
  }

  function openAirplaneEditorDialog(planeId = null) {
    if (typeof window.closeAllMobileDrawers === 'function') window.closeAllMobileDrawers();
    const dlg = document.getElementById('airplane-editor-dialog');
    if (!dlg) return;
    setupAirplaneEditorDialog();
    ensureAirplanesNonEmpty();
    const target = (planeId && getAirplaneById(planeId)) ? getAirplaneById(planeId) : getActiveAirplane();
    _editingAirplaneId = target.id;
    renderAirplaneDialogList();
    populateAirplaneEditorForm(target);
    if (!dlg.open) {
      if (typeof dlg.showModal === 'function') {
        dlg.showModal();
      } else {
        dlg.setAttribute('open', '');
      }
    }
  }

  function setupAirplaneEditorDialog() {
    if (_airplaneDialogBound) return;
    const dlg = document.getElementById('airplane-editor-dialog');
    if (!dlg) return;
    _airplaneDialogBound = true;

    bindDialogLightDismiss(dlg);
    dlg.addEventListener('close', () => {
      syncAircraftUI();
      if (document.getElementById('profile-airplanes-list')) {
        renderAccountAirplanesList();
      }
    });

    const presetSel = document.getElementById('airplane-preset-select');
    if (presetSel && presetSel.options.length <= 1) {
      presetSel.innerHTML = '';
      const defOpt = document.createElement('option');
      defOpt.value = '';
      defOpt.textContent = 'Load Preset...';
      presetSel.appendChild(defOpt);
      Object.entries(AIRCRAFT_PRESETS).forEach(([key, preset]) => {
        const opt = document.createElement('option');
        opt.value = key;
        opt.textContent = `${preset.name} (${preset.fuelType})`;
        presetSel.appendChild(opt);
      });
    }

    const onFormEdit = () => {
      const plane = getAirplaneById(_editingAirplaneId);
      if (!plane) return;
      const preview = readAirplaneEditorFormValues(plane);
      Object.assign(plane, preview);
      const rangeBadge = document.getElementById('ac-derived-range');
      if (rangeBadge) rangeBadge.textContent = formatDerivedRangeBadge(plane);
      const pill = document.querySelector(`#airplane-dialog-list [data-plane-id="${CSS.escape(plane.id)}"]`);
      if (pill) {
        const nameSpan = pill.querySelector('.airplane-pill-name');
        const fuelSpan = pill.querySelector('.airplane-pill-fuel');
        if (nameSpan) nameSpan.textContent = plane.name;
        if (fuelSpan) fuelSpan.textContent = plane.fuelType && plane.fuelType !== 'all' ? plane.fuelType : 'Any';
      }
      saveAirplanesLocal();
    };

    ['ac-name', 'ac-fuel-type', 'ac-tas', 'ac-gph', 'ac-usable', 'ac-reserve', 'ac-max-leg-hrs', 'ac-cruise-alt', 'ac-max-ceiling', 'ac-gallons', 'ac-op-cost', 'ac-paved-only'].forEach((id) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener('input', onFormEdit);
      el.addEventListener('change', onFormEdit);
    });

    presetSel?.addEventListener('change', () => {
      const key = presetSel.value;
      if (key === 'custom') {
        const nameInput = document.getElementById('ac-name');
        nameInput?.focus();
        nameInput?.select();
        return;
      }
      const preset = AIRCRAFT_PRESETS[key];
      if (!preset) return;
      const plane = getAirplaneById(_editingAirplaneId);
      if (!plane) return;
      Object.assign(plane, normalizeAirplaneProfile(Object.assign({}, preset, { id: plane.id })));
      saveAirplanesLocal();
      renderAirplaneDialogList();
      populateAirplaneEditorForm(plane);
      showToast(`✈️ Loaded preset: ${preset.name}`);
    });

    document.getElementById('btn-airplane-add')?.addEventListener('click', () => {
      commitAirplaneEditorFormToPlane(_editingAirplaneId);
      if (STATE.airplanes.length >= MAX_AIRPLANES) {
        showToast(`⚠️ Maximum ${MAX_AIRPLANES} airplanes saved`);
        return;
      }
      const newPlane = normalizeAirplaneProfile(Object.assign({}, DEFAULT_AIRCRAFT, {
        id: generateUniqueAirplaneId('plane'),
        name: `Airplane ${STATE.airplanes.length + 1}`,
        fuelType: '100LL'
      }), STATE.airplanes.length + 1);
      STATE.airplanes.push(newPlane);
      _editingAirplaneId = newPlane.id;
      saveAirplanesLocal();
      renderAirplaneDialogList();
      populateAirplaneEditorForm(newPlane);
      const nameInput = document.getElementById('ac-name');
      nameInput?.focus();
      nameInput?.select();
    });

    document.getElementById('btn-ac-set-default')?.addEventListener('click', () => {
      const plane = commitAirplaneEditorFormToPlane(_editingAirplaneId);
      if (!plane) return;
      STATE.defaultAirplaneId = plane.id;
      saveAirplanesLocal();
      renderAirplaneDialogList();
      populateAirplaneEditorForm(plane);
      syncAircraftUI();
      scheduleAirplanesRemoteSync();
      showToast(`⭐ Default airplane: ${plane.name}`);
    });

    document.getElementById('btn-ac-duplicate')?.addEventListener('click', () => {
      const plane = commitAirplaneEditorFormToPlane(_editingAirplaneId);
      if (!plane) return;
      if (STATE.airplanes.length >= MAX_AIRPLANES) {
        showToast(`⚠️ Maximum ${MAX_AIRPLANES} airplanes saved`);
        return;
      }
      const copy = normalizeAirplaneProfile(Object.assign({}, plane, {
        id: generateUniqueAirplaneId('plane'),
        name: `${plane.name.slice(0, 41)} (Copy)`
      }), STATE.airplanes.length + 1);
      STATE.airplanes.push(copy);
      _editingAirplaneId = copy.id;
      saveAirplanesLocal();
      renderAirplaneDialogList();
      populateAirplaneEditorForm(copy);
      showToast(`📋 Duplicated ${plane.name}`);
    });

    document.getElementById('btn-ac-delete')?.addEventListener('click', () => {
      if (STATE.airplanes.length <= 1) {
        showToast('⚠️ Keep at least 1 airplane profile');
        return;
      }
      const delId = _editingAirplaneId;
      const delPlane = getAirplaneById(delId);
      STATE.airplanes = STATE.airplanes.filter(p => p.id !== delId);
      if (STATE.defaultAirplaneId === delId) {
        STATE.defaultAirplaneId = STATE.airplanes[0].id;
      }
      if (STATE.activeAirplaneId === delId) {
        STATE.activeAirplaneId = STATE.defaultAirplaneId;
        STATE.aircraft = getActiveAirplane();
        STATE.routeStartGalCustom = false;
        STATE.routeMaxLegHrsCustom = false;
        STATE.routeCruiseAltCustom = false;
        STATE.routeMaxCeilingCustom = false;
      }
      _editingAirplaneId = STATE.activeAirplaneId;
      saveAirplanesLocal();
      renderAirplaneDialogList();
      populateAirplaneEditorForm(getAirplaneById(_editingAirplaneId));
      syncAircraftUI();
      scheduleAirplanesRemoteSync();
      refreshAllViews();
      showToast(`🗑️ Deleted ${delPlane?.name || 'airplane'}`);
    });

    document.getElementById('btn-ac-reset')?.addEventListener('click', () => {
      const plane = getAirplaneById(_editingAirplaneId);
      if (!plane) return;
      Object.assign(plane, normalizeAirplaneProfile(Object.assign({}, DEFAULT_AIRCRAFT, {
        id: plane.id,
        name: plane.name
      })));
      saveAirplanesLocal();
      renderAirplaneDialogList();
      populateAirplaneEditorForm(plane);
      showToast('↺ Airplane specs reset to defaults');
    });

    document.getElementById('btn-ac-done')?.addEventListener('click', () => {
      const plane = commitAirplaneEditorFormToPlane(_editingAirplaneId);
      if (plane) {
        selectActiveAirplane(plane.id, { persistRemote: false, refreshUI: true, applyFuel: true, silent: false });
        if (STATE.authUser) syncAirplanesToServerNow();
      }
      if (dlg.open) dlg.close();
    });

    document.getElementById('btn-close-airplane-dialog')?.addEventListener('click', () => {
      if (dlg.open) dlg.close();
    });
  }

  function setupAircraftProfilesUI() {
    setupAirplaneEditorDialog();

    document.getElementById('btn-route-edit-airplane')?.addEventListener('click', () => {
      openAirplaneEditorDialog(STATE.activeAirplaneId);
    });
    document.getElementById('btn-nearby-airplane')?.addEventListener('click', () => {
      openAirplaneEditorDialog(STATE.activeAirplaneId);
    });
    const reloadActiveRouteOverrides = () => {
      const ac = getActiveAirplane();
      STATE.routeUsableGalCustom = false;
      STATE.routeStartGalCustom = false;
      STATE.routeMaxLegHrsCustom = false;
      STATE.routeCruiseAltCustom = false;
      STATE.routeMaxCeilingCustom = false;
      syncAircraftUI();
      showToast(`↺ Reloaded ${ac.name} fuel, endurance & altitude defaults`);
    };

    document.getElementById('btn-route-reset-overrides')?.addEventListener('click', reloadActiveRouteOverrides);
    document.getElementById('route-airplane-select')?.addEventListener('change', function () {
      if (this.value === '__reset__') {
        reloadActiveRouteOverrides();
        return;
      }
      if (this.value) {
        selectActiveAirplane(this.value, { persistRemote: true, refreshUI: true, applyFuel: true });
      }
    });

    const fuelSel = document.getElementById('fuel-type-select');
    if (fuelSel && VALID_AIRPLANE_FUEL_TYPES.has(STATE.selectedFuelType)) {
      fuelSel.value = STATE.selectedFuelType;
    }
    syncAircraftUI();
  }

  // --- Autocomplete Factory (Search, Home Base, Route Origin, Destination) ---
  function bindAirportAutocomplete(inputId, dropdownId, onSelect) {
    const input = document.getElementById(inputId);
    const dropdown = document.getElementById(dropdownId);
    if (!input || !dropdown) return;

    let debounceTimer = null;
    let searchSeq = 0;

    function findLocalPublicMatches(clean) {
      const exact = [];
      const prefix = [];
      const sub = [];
      for (let i = 0; i < STATE.airports.length; i++) {
        const a = STATE.airports[i];
        const icao = (a.icao || '').toUpperCase();
        const faa = (a.faa || '').toUpperCase();
        const name = (a.name || '').toUpperCase();
        const city = (a.city || '').toUpperCase();
        if (icao === clean || faa === clean) exact.push(a);
        else if (icao.startsWith(clean) || faa.startsWith(clean)) prefix.push(a);
        else if (name.includes(clean) || city.includes(clean)) sub.push(a);
        if (exact.length + prefix.length + sub.length > 40) break;
      }
      return exact.concat(prefix, sub).slice(0, 10);
    }

    function rankMergedMatches(list, clean) {
      const score = (a) => {
        const icao = (a.icao || '').toUpperCase();
        const faa = (a.faa || '').toUpperCase();
        const privBias = isPrivateAirport(a) ? 1 : 0;
        if (icao === clean || faa === clean) return privBias;
        if (icao.startsWith(clean) || faa.startsWith(clean)) return 10 + privBias;
        return 20 + privBias;
      };
      return list.slice().sort((a, b) => {
        const diff = score(a) - score(b);
        if (diff !== 0) return diff;
        return (a.icao || '').localeCompare(b.icao || '');
      });
    }

    function renderDropdown(results) {
      if (!results || results.length === 0) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }
      dropdown.innerHTML = results.map(a => {
        const isPriv = isPrivateAirport(a);
        const fi = a._render ? a._render.fuelInfo : getEffectiveFuelInfo(a);
        const fallbackBest = (!fi && typeof a.best_price === 'number' && a.best_price > 0) ? a.best_price : null;
        const priceNum = fi ? fi.price : fallbackBest;
        const privBadgeHtml = isPriv ? '<span class="search-private-badge">PRIVATE</span>' : '';
        const caBadgeHtml = a.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : '';
        const priceHtml = priceNum !== null
          ? `<span class="search-item-price">${escHtml(formatPumpPrice(priceNum, { compact: true, fuelInfo: fi }))}</span>`
          : (isPriv
            ? '<span class="search-item-price search-item-ppr">PPR</span>'
            : '<span class="search-item-price search-item-unreported">--</span>');
        const locStr = `${a.city || ''}${a.state ? (a.city ? ', ' : '') + a.state : ''}`;
        return `
          <div class="search-item${isPriv ? ' is-private-item' : ''}" data-ac-icao="${escHtml(a.icao)}">
            <span class="search-item-code">${escHtml(a.faa || a.icao)}</span>
            <span class="search-item-info">${escHtml(a.name || a.icao)}${locStr ? ` (${escHtml(locStr)})` : ''}${caBadgeHtml}</span>
            ${privBadgeHtml}
            ${priceHtml}
          </div>
        `;
      }).join('');
      dropdown.style.display = 'block';

      dropdown.querySelectorAll('.search-item').forEach(row => {
        row.addEventListener('mousedown', (e) => {
          e.preventDefault();
          searchSeq += 1;
          if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
          const code = row.getAttribute('data-ac-icao');
          const apt = lookupAirportByCode(code);
          dropdown.style.display = 'none';
          if (apt) {
            if (isPrivateAirport(apt)) registerPrivateAirport(apt);
            onSelect(apt);
          }
        });
      });
    }

    function handleInputQuery(q) {
      const clean = q.trim().toUpperCase();
      if (debounceTimer) {
        clearTimeout(debounceTimer);
        debounceTimer = null;
      }
      const reqSeq = ++searchSeq;
      if (!clean) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }

      const localResults = findLocalPublicMatches(clean);
      renderDropdown(localResults);

      if (clean.length >= 2) {
        debounceTimer = setTimeout(async () => {
          debounceTimer = null;
          try {
            const res = await fetch(
              `/api/airports/search?q=${encodeURIComponent(clean)}&include_private=1&limit=12`,
              { credentials: 'same-origin' }
            );
            if (!res.ok) return;
            const data = await res.json().catch(() => null);
            if (reqSeq !== searchSeq) return;
            if (input.value.trim().toUpperCase() !== clean) return;
            if (document.activeElement !== input) return;

            const serverResults = Array.isArray(data?.results) ? data.results : [];
            const byIcao = new Map();
            for (const a of localResults) {
              if (a && a.icao) byIcao.set(String(a.icao).toUpperCase().trim(), a);
            }
            for (const item of serverResults) {
              if (!item || !item.icao) continue;
              const code = String(item.icao).toUpperCase().trim();
              if (isPrivateAirport(item)) {
                const canonPriv = registerPrivateAirport(item);
                if (!byIcao.has(code)) byIcao.set(code, canonPriv);
              } else {
                const canonPub = STATE.airportsMap.get(code) || item;
                if (!byIcao.has(code)) byIcao.set(code, canonPub);
              }
            }
            const merged = rankMergedMatches(Array.from(byIcao.values()), clean).slice(0, 12);
            renderDropdown(merged);
          } catch (_err) {
            // Keep synchronous local results on transient search error
          }
        }, 180);
      }
    }

    input.addEventListener('input', () => handleInputQuery(input.value));
    input.addEventListener('keydown', async (e) => {
      if (e.key === 'Enter') {
        const rawVal = input.value.trim();
        const direct = resolveAirport(rawVal);
        if (direct) {
          e.preventDefault();
          searchSeq += 1;
          if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
          dropdown.style.display = 'none';
          if (isPrivateAirport(direct)) registerPrivateAirport(direct);
          onSelect(direct, { fromEnter: true });
          return;
        }
        const first = dropdown.querySelector('.search-item');
        if (first) {
          e.preventDefault();
          searchSeq += 1;
          if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
          const apt = lookupAirportByCode(first.getAttribute('data-ac-icao'));
          dropdown.style.display = 'none';
          if (apt) {
            if (isPrivateAirport(apt)) registerPrivateAirport(apt);
            onSelect(apt, { fromEnter: true });
          }
          return;
        }
        const clean = rawVal.toUpperCase();
        if (clean.length >= 2) {
          e.preventDefault();
          const reqSeq = ++searchSeq;
          if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
          try {
            const res = await fetch(
              `/api/airports/search?q=${encodeURIComponent(clean)}&include_private=1&limit=5`,
              { credentials: 'same-origin' }
            );
            if (!res.ok || reqSeq !== searchSeq) return;
            const data = await res.json().catch(() => null);
            const list = Array.isArray(data?.results) ? data.results : [];
            if (list.length > 0) {
              const firstItem = list[0];
              const apt = isPrivateAirport(firstItem)
                ? registerPrivateAirport(firstItem)
                : (lookupAirportByCode(firstItem.icao) || firstItem);
              dropdown.style.display = 'none';
              if (apt) onSelect(apt, { fromEnter: true });
            }
          } catch (_err) {}
        }
      } else if (e.key === 'Escape') {
        searchSeq += 1;
        if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
        dropdown.style.display = 'none';
        input.blur();
      }
    });
    input.addEventListener('blur', () => {
      setTimeout(() => { dropdown.style.display = 'none'; }, 160);
    });
  }

  // --- Watchlist Favorites ---
  function saveFavorites() {
    try { localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify(Array.from(STATE.favoriteIcaos))); } catch (_e) {}
  }

  function isFavoriteAirport(icao) {
    return Boolean(icao && STATE.favoriteIcaos.has(String(icao).toUpperCase().trim()));
  }

  function toggleFavoriteAirport(apt) {
    if (!apt || !apt.icao) return false;
    const code = String(apt.icao).toUpperCase().trim();
    const added = !STATE.favoriteIcaos.has(code);
    if (added) {
      STATE.favoriteIcaos.add(code);
      showToast(`★ Starred ${code} to Watchlist`);
    } else {
      STATE.favoriteIcaos.delete(code);
      showToast(`☆ Removed ${code} from Watchlist`);
    }
    saveFavorites();
    STATE.prevSidebarSignature = '';
    renderFavoritesWatchlist();
    updateNearbyScopeAndList();
    if (STATE.selectedAirport && STATE.selectedAirport.icao === code) {
      renderInspector(STATE.selectedAirport, false);
    }
    return added;
  }

  function renderFavoritesWatchlist() {
    const panel = document.getElementById('favorites-watchlist-panel');
    if (!panel) return;
    if (STATE.favoriteIcaos.size === 0) {
      panel.style.display = 'none';
      panel.innerHTML = '';
      return;
    }

    const entries = [];
    for (const code of STATE.favoriteIcaos) {
      const apt = lookupAirportByCode(code);
      if (apt) entries.push({ apt, r: apt._render || {} });
    }
    if (entries.length === 0) {
      panel.style.display = 'none';
      return;
    }
    entries.sort((a, b) => (a.r.price ?? Infinity) - (b.r.price ?? Infinity));
    const cheapest = entries.find(e => e.r.fuelInfo);
    const cheapestHtml = cheapest
      ? `<span class="fav-cheapest-pill">🏆 ${escHtml(cheapest.apt.faa || cheapest.apt.icao)} ${escHtml(formatPumpPrice(cheapest.r.price, { compact: true, fuelInfo: cheapest.r.fuelInfo }))}</span>`
      : '';

    panel.style.display = 'block';
    panel.innerHTML = `
      <div class="fav-panel-header" id="fav-panel-toggle">
        <span class="fav-panel-title">⭐ Watchlist (${entries.length})</span>
        <div style="display:flex;align-items:center;gap:6px;">
          ${cheapestHtml}
          <span style="font-size:0.70rem;color:var(--text-dim);">${STATE.favoritesCollapsed ? '▶' : '▼'}</span>
        </div>
      </div>
      ${STATE.favoritesCollapsed ? '' : `
        <div class="fav-rows">
          ${entries.map(({ apt, r }) => `
            <div class="fav-row" data-fav-row="${escHtml(apt.icao)}">
              <span class="fav-row-code">${escHtml(apt.faa || apt.icao)}${apt.country === 'CA' ? '<span class="ca-country-badge" title="Canada">🇨🇦</span>' : ''}</span>
              <span class="fav-row-name">${escHtml(apt.city || apt.name || '')}</span>
              <span class="fav-row-price">${r.fuelInfo ? escHtml(formatPumpPrice(r.price, { compact: true, fuelInfo: r.fuelInfo })) : '--'}</span>
              <button type="button" class="fav-row-remove" data-fav-rm="${escHtml(apt.icao)}">&times;</button>
            </div>
          `).join('')}
        </div>
      `}
    `;

    document.getElementById('fav-panel-toggle')?.addEventListener('click', () => {
      STATE.favoritesCollapsed = !STATE.favoritesCollapsed;
      renderFavoritesWatchlist();
    });
    panel.querySelectorAll('.fav-row').forEach(row => {
      row.addEventListener('click', (e) => {
        if (e.target.closest('.fav-row-remove')) return;
        const apt = lookupAirportByCode(row.getAttribute('data-fav-row'));
        if (apt) {
          if (window.innerWidth <= 860 && typeof window.closeAllMobileDrawers === 'function') window.closeAllMobileDrawers();
          map.flyTo([apt.lat, apt.lon], Math.max(map.getZoom(), 9.5), { duration: 0.7 });
          inspectAirport(apt);
        }
      });
    });
    panel.querySelectorAll('.fav-row-remove').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const apt = lookupAirportByCode(btn.getAttribute('data-fav-rm')) || { icao: btn.getAttribute('data-fav-rm') };
        toggleFavoriteAirport(apt);
      });
    });
  }

  // --- 90-Day Price History Sparkline & Interactive Hover Tooltip ---
  function formatHistorySourceLabel(rawSource) {
    const s = String(rawSource || '').toLowerCase().trim();
    if (!s || s === 'feed') return '';
    if (s === 'pilot_report' || s === 'pilot') return 'Pilot report';
    if (s === 'pilot_confirm' || s === 'confirm') return 'Confirmed';
    if (s.includes('fbo')) return 'FBO update';
    return '';
  }

  function buildPriceHistorySparkline(data, selectedFuel = null) {
    const available = Array.isArray(data?.available_fuels) ? data.available_fuels : [];
    const seriesMap = (data?.series && typeof data.series === 'object') ? data.series : {};
    const activeFuel = (selectedFuel && seriesMap[selectedFuel]) ? selectedFuel : (data?.fuel_type || available[0] || '100LL');
    const s = seriesMap[activeFuel] || data;

    const tabsHtml = available.length > 1 ? `
      <div class="history-fuel-tabs">
        ${available.map(g => `<button type="button" class="history-fuel-tab${g === activeFuel ? ' active' : ''}" data-history-fuel="${escHtml(g)}">${escHtml(g)}${seriesMap[g]?.current_price ? ' $' + Number(seriesMap[g].current_price).toFixed(2) : ''}</button>`).join('')}
      </div>
    ` : '';

    if (!s || !Array.isArray(s.points) || s.points.length === 0) {
      return {
        html: `
          <div class="price-history-header">
            <div class="section-heading" style="margin-bottom:0;">📈 90-Day Price Trend (${escHtml(activeFuel)})</div>
            <span class="trend-pill is-flat">No History Yet</span>
          </div>
          ${tabsHtml}
          <div style="font-size:0.72rem;color:var(--text-dim);">Confirm or report a pump price to begin tracking historical trends.</div>
        `,
        meta: null
      };
    }

    const pts = s.points;
    const minP = typeof s.min_90d === 'number' ? s.min_90d : pts[0].price;
    const maxP = typeof s.max_90d === 'number' ? s.max_90d : pts[0].price;
    const curP = typeof s.current_price === 'number' ? s.current_price : pts[pts.length - 1].price;
    const avg30 = typeof s.avg_30d === 'number' ? s.avg_30d : curP;
    const delta = typeof s.delta_vs_30d === 'number' ? s.delta_vs_30d : null;

    let badge = '<span class="trend-pill is-flat">Baseline</span>';
    if (delta !== null) {
      if (delta <= -0.05) badge = `<span class="trend-pill is-down">▼ $${Math.abs(delta).toFixed(2)} vs 30d</span>`;
      else if (delta >= 0.05) badge = `<span class="trend-pill is-up">▲ $${Math.abs(delta).toFixed(2)} vs 30d</span>`;
      else badge = '<span class="trend-pill is-flat">● Flat vs 30d</span>';
    }

    const w = 280; const h = 50; const padX = 8; const padY = 7;
    const spanY = Math.max(0.10, maxP - minP);
    const coords = pts.map((p, idx) => ({
      x: Number((pts.length === 1 ? w / 2 : padX + (idx / (pts.length - 1)) * (w - padX * 2)).toFixed(1)),
      y: Number((pts.length === 1 ? h / 2 : (h - padY) - ((p.price - minP) / spanY) * (h - padY * 2)).toFixed(1)),
      pt: p
    }));

    const stroke = s.trend === 'down' ? '#34d399' : (s.trend === 'up' ? '#fb7185' : '#38bdf8');
    const poly = coords.length === 1 ? `${padX},${coords[0].y} ${w - padX},${coords[0].y}` : coords.map(c => `${c.x},${c.y}`).join(' ');
    const area = `${coords[0].x},${h - 2} ${poly} ${coords[coords.length - 1].x},${h - 2}`;

    const html = `
      <div class="price-history-header">
        <div class="section-heading" style="margin-bottom:0;">📈 90-Day Trend (${escHtml(activeFuel)})</div>
        ${badge}
      </div>
      ${tabsHtml}
      <div class="sparkline-wrap" tabindex="0" role="img" aria-label="90-day ${escHtml(activeFuel)} price trend. Hover or use left and right arrow keys to inspect values.">
        <div class="sparkline-tooltip" role="tooltip" aria-hidden="true"></div>
        <svg class="sparkline-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
          <polygon points="${area}" fill="${stroke}" fill-opacity="0.16"></polygon>
          <polyline points="${poly}" fill="none" stroke="${stroke}" stroke-width="2" stroke-linecap="round"></polyline>
          <line class="sparkline-guide" x1="0" y1="2" x2="0" y2="${h - 2}" stroke="rgba(148,163,184,0.55)" stroke-width="1" stroke-dasharray="2.5 2.5"></line>
          ${coords.map((c, idx) => `<circle cx="${c.x}" cy="${c.y}" r="${idx === coords.length - 1 ? 3.2 : 2}" fill="${stroke}"></circle>`).join('')}
          <circle class="sparkline-active-ring" cx="0" cy="0" r="6" fill="${stroke}" fill-opacity="0.24"></circle>
          <circle class="sparkline-active-dot" cx="0" cy="0" r="3.4" fill="#ffffff" stroke="${stroke}" stroke-width="2"></circle>
        </svg>
      </div>
      <div class="price-history-stats">
        <div class="history-stat-cell"><div class="history-stat-label">Now</div><div class="history-stat-val">$${curP.toFixed(2)}</div></div>
        <div class="history-stat-cell"><div class="history-stat-label">30d Avg</div><div class="history-stat-val">$${avg30.toFixed(2)}</div></div>
        <div class="history-stat-cell"><div class="history-stat-label">90d Low</div><div class="history-stat-val" style="color:#34d399;">$${minP.toFixed(2)}</div></div>
        <div class="history-stat-cell"><div class="history-stat-label">90d High</div><div class="history-stat-val" style="color:#fbbf24;">$${maxP.toFixed(2)}</div></div>
      </div>
    `;
    return { html, meta: { w, h, coords, activeFuel } };
  }

  function bindSparklineHover(container, meta) {
    if (!container || !meta || !Array.isArray(meta.coords) || meta.coords.length === 0) return;
    const wrap = container.querySelector('.sparkline-wrap');
    const svg = wrap?.querySelector('.sparkline-svg');
    const tip = wrap?.querySelector('.sparkline-tooltip');
    const guide = wrap?.querySelector('.sparkline-guide');
    const ring = wrap?.querySelector('.sparkline-active-ring');
    const dot = wrap?.querySelector('.sparkline-active-dot');
    if (!wrap || !svg || !tip || !guide || !ring || !dot) return;

    const { w, coords } = meta;
    let activeIdx = -1;

    const showPoint = (idx) => {
      if (idx < 0 || idx >= coords.length) return;
      activeIdx = idx;
      const c = coords[idx];
      const pt = c.pt;
      const priceVal = Number(pt.price);
      const prevPrice = idx > 0 ? Number(coords[idx - 1].pt.price) : null;
      const diff = (prevPrice !== null && !isNaN(prevPrice)) ? (priceVal - prevPrice) : 0;

      let deltaHtml = '';
      if (Math.abs(diff) >= 0.01) {
        const cls = diff < 0 ? 'is-down' : 'is-up';
        const arrow = diff < 0 ? '▼' : '▲';
        deltaHtml = `<span class="sparkline-tooltip-delta ${cls}">${arrow} $${Math.abs(diff).toFixed(2)}</span>`;
      }
      const dateStr = formatShortDate(pt.date) || pt.date || '';
      const srcLabel = formatHistorySourceLabel(pt.source);
      const srcHtml = srcLabel ? `<span class="sparkline-tooltip-src">• ${escHtml(srcLabel)}</span>` : '';

      tip.innerHTML = `
        <div class="sparkline-tooltip-top">
          <span class="sparkline-tooltip-price">$${priceVal.toFixed(2)}/gal</span>
          ${deltaHtml}
        </div>
        <div class="sparkline-tooltip-sub">
          <span>${escHtml(dateStr)}</span>
          ${srcHtml}
        </div>
      `;

      guide.setAttribute('x1', String(c.x));
      guide.setAttribute('x2', String(c.x));
      ring.setAttribute('cx', String(c.x));
      ring.setAttribute('cy', String(c.y));
      dot.setAttribute('cx', String(c.x));
      dot.setAttribute('cy', String(c.y));

      wrap.classList.add('is-scrubbing');
      tip.classList.add('is-visible');
      tip.setAttribute('aria-hidden', 'false');

      const wrapRect = wrap.getBoundingClientRect();
      const svgRect = svg.getBoundingClientRect();
      if (wrapRect.width > 0 && svgRect.width > 0) {
        const pointPx = (svgRect.left - wrapRect.left) + (c.x / w) * svgRect.width;
        const tipW = tip.offsetWidth || 96;
        const leftPx = Math.max(2, Math.min(wrapRect.width - tipW - 2, pointPx - tipW / 2));
        const arrowPx = Math.max(10, Math.min(tipW - 10, pointPx - leftPx));
        tip.style.left = `${leftPx.toFixed(1)}px`;
        tip.style.setProperty('--arrow-x', `${arrowPx.toFixed(1)}px`);
      }
    };

    const hidePoint = () => {
      activeIdx = -1;
      wrap.classList.remove('is-scrubbing');
      tip.classList.remove('is-visible');
      tip.setAttribute('aria-hidden', 'true');
    };

    const scrubFromClientX = (clientX) => {
      const svgRect = svg.getBoundingClientRect();
      if (!svgRect.width) return;
      const svgX = Math.max(0, Math.min(w, ((clientX - svgRect.left) / svgRect.width) * w));
      let bestIdx = 0;
      let bestDist = Infinity;
      for (let i = 0; i < coords.length; i++) {
        const d = Math.abs(coords[i].x - svgX);
        if (d < bestDist) {
          bestDist = d;
          bestIdx = i;
        }
      }
      if (bestIdx !== activeIdx) showPoint(bestIdx);
    };

    wrap.addEventListener('pointermove', (e) => scrubFromClientX(e.clientX));
    wrap.addEventListener('pointerdown', (e) => scrubFromClientX(e.clientX));
    wrap.addEventListener('pointerleave', hidePoint);
    wrap.addEventListener('focus', () => showPoint(activeIdx >= 0 ? activeIdx : coords.length - 1));
    wrap.addEventListener('blur', hidePoint);
    wrap.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        hidePoint();
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        showPoint(Math.max(0, (activeIdx < 0 ? coords.length - 1 : activeIdx) - 1));
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        showPoint(Math.min(coords.length - 1, (activeIdx < 0 ? 0 : activeIdx) + 1));
      } else if (e.key === 'Home') {
        e.preventDefault();
        showPoint(0);
      } else if (e.key === 'End') {
        e.preventDefault();
        showPoint(coords.length - 1);
      }
    });
  }

  function invalidatePriceHistoryCache(icao) {
    const cleanIcao = String(icao || '').toUpperCase().trim();
    if (!cleanIcao) return;
    const prefix = `${cleanIcao}|`;
    for (const key of Array.from(priceHistoryCache.keys())) {
      if (key.startsWith(prefix)) priceHistoryCache.delete(key);
    }
    for (const key of Array.from(priceHistoryInFlight.keys())) {
      if (key.startsWith(prefix)) priceHistoryInFlight.delete(key);
    }
  }

  function renderPriceHistoryData(reqIcao, data, renderToken) {
    if (renderToken !== undefined && renderToken !== inspectorRenderSeq) return;
    const box = document.getElementById('modal-price-history-section');
    if (!box || !STATE.selectedAirport || STATE.selectedAirport.icao !== reqIcao) return;
    const pf = getActivePriorityFuel();
    const pref = STATE.selectedFuelType !== 'all' ? STATE.selectedFuelType : (pf !== 'none' ? pf : null);
    const renderAndBind = (fuelChoice) => {
      const built = buildPriceHistorySparkline(data, fuelChoice);
      box.innerHTML = built.html;
      bindSparklineHover(box, built.meta);
      box.querySelectorAll('.history-fuel-tab').forEach(btn => {
        btn.addEventListener('click', () => {
          renderAndBind(btn.getAttribute('data-history-fuel'));
        });
      });
    };
    renderAndBind(pref);
  }

  async function loadAndRenderPriceHistory(apt, renderToken) {
    const reqIcao = String(apt.icao || '').toUpperCase().trim();
    if (!reqIcao) return;
    const days = 90;
    const fuelType = STATE.selectedFuelType || 'all';
    const cacheKey = `${reqIcao}|${days}|${fuelType}`;

    const cached = priceHistoryCache.get(cacheKey);
    if (cached && (Date.now() - cached.fetchedAt) < PRICE_HISTORY_CACHE_TTL_MS) {
      renderPriceHistoryData(reqIcao, cached.data, renderToken);
      return;
    }

    let reqPromise = priceHistoryInFlight.get(cacheKey);
    if (!reqPromise) {
      reqPromise = (async () => {
        const res = await fetch(`/api/airports/${encodeURIComponent(reqIcao)}/history?days=${days}&fuel_type=${encodeURIComponent(fuelType)}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (priceHistoryCache.size >= PRICE_HISTORY_CACHE_MAX) {
          const oldestKey = priceHistoryCache.keys().next().value;
          if (oldestKey !== undefined) priceHistoryCache.delete(oldestKey);
        }
        priceHistoryCache.set(cacheKey, { data, fetchedAt: Date.now() });
        return data;
      })().finally(() => {
        if (priceHistoryInFlight.get(cacheKey) === reqPromise) {
          priceHistoryInFlight.delete(cacheKey);
        }
      });
      priceHistoryInFlight.set(cacheKey, reqPromise);
    }

    try {
      const data = await reqPromise;
      renderPriceHistoryData(reqIcao, data, renderToken);
    } catch (_err) {
      if (renderToken !== undefined && renderToken !== inspectorRenderSeq) return;
      const box = document.getElementById('modal-price-history-section');
      if (box && STATE.selectedAirport && STATE.selectedAirport.icao === reqIcao) {
        box.innerHTML = '<div style="font-size:0.72rem;color:var(--text-dim);">📈 Price trend unavailable</div>';
      }
    }
  }

  async function confirmAirportPrice(apt, fuelInfo = null, btn = null) {
    const cleanIcao = String(apt.icao || '').toUpperCase().trim();
    const eff = fuelInfo || getEffectiveFuelInfo(apt);
    if (!eff || typeof eff.price !== 'number') {
      showToast(`⚠️ No active fuel price to confirm for ${cleanIcao}`);
      return;
    }
    if (btn) { btn.disabled = true; btn.textContent = '⏳...'; }
    let shouldReRender = false;
    let tokenSubmitted = false;
    if (_turnstileState.confirm_price) {
      _turnstileState.confirm_price.onResolved = null;
    }
    try {
      let turnstileToken = '';
      if (isTurnstileConfigured()) {
        const check = await waitForTurnstileToken('confirm_price', 6000);
        turnstileToken = check.token;
        if (!turnstileToken) {
          if (check.needsInteraction) {
            if (_turnstileState.confirm_price) {
              _turnstileState.confirm_price.onResolved = () => {
                if (STATE.selectedAirport && STATE.selectedAirport.icao === cleanIcao) {
                  const freshBtn = document.getElementById('btn-confirm-price') || btn;
                  confirmAirportPrice(apt, eff, freshBtn);
                }
              };
            }
            showToast('🛡️ Please complete the Cloudflare check below — confirmation will submit automatically.');
          } else {
            cleanupTurnstileWidget('confirm_price');
            showToast('⚠️ Verification could not complete. Please wait a moment and try again.');
          }
          return;
        }
      }
      const payload = {
        fuel_type: eff.type || '100LL',
        service_type: eff.service || 'Self-Serve',
        price: eff.price
      };
      if (turnstileToken) {
        payload['cf-turnstile-response'] = turnstileToken;
        tokenSubmitted = true;
      }
      const res = await fetch(`/api/airports/${encodeURIComponent(cleanIcao)}/confirm-price`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        showToast(`${res.status === 429 ? '⏱️' : '⚠️'} ${data.message || 'Could not confirm price'}`);
        return;
      }
      if (data.airport) {
        syncUpdatedAirportData(apt, data.airport);
      } else if (data.confirmation) {
        apt.confirm_count = Number(data.confirmation.confirm_count || 1);
        apt.last_confirmed_at = data.confirmation.last_confirmed_at;
        if (isPrivateAirport(apt)) syncUpdatedAirportData(apt, null);
      }
      invalidatePriceHistoryCache(cleanIcao);
      refreshAllViews();
      if (STATE.selectedAirport && STATE.selectedAirport.icao === cleanIcao) {
        shouldReRender = true;
      }
      showToast(`✓ Confirmed $${eff.price.toFixed(2)}/gal ${eff.type} at ${cleanIcao}`);
    } catch (err) {
      showToast(`⚠️ Confirmation failed (${err.message})`);
    } finally {
      if (tokenSubmitted && isTurnstileConfigured()) {
        cleanupTurnstileWidget('confirm_price');
      }
      if (shouldReRender) {
        renderInspector(apt, false);
      } else if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.textContent = '✓ Confirm';
      }
    }
  }

  // --- Legend UI (Compact 3-Tier Pill) ---
  function updateLegendUI(totalReported, counts) {
    const headerCnt = document.getElementById('header-fuel-count');
    if (headerCnt) headerCnt.textContent = totalReported.toLocaleString();

    const p30 = STATE.p30 ?? 5.45;
    const p70 = STATE.p70 ?? 6.40;
    const elCheap = document.getElementById('legend-range-cheap');
    const elMid = document.getElementById('legend-range-mid');
    const elHigh = document.getElementById('legend-range-high');
    if (isCadLitreDisplay()) {
      const p30Cad = usdGalToCadLitre(p30);
      const p70Cad = usdGalToCadLitre(p70);
      if (elCheap) elCheap.textContent = `≤ C$${p30Cad.toFixed(2)}/L`;
      if (elMid) elMid.textContent = `C$${(p30Cad + 0.01).toFixed(2)}–C$${p70Cad.toFixed(2)}/L`;
      if (elHigh) elHigh.textContent = `> C$${p70Cad.toFixed(2)}/L`;
    } else {
      if (elCheap) elCheap.textContent = `≤ $${p30.toFixed(2)}`;
      if (elMid) elMid.textContent = `$${(p30 + 0.01).toFixed(2)}–$${p70.toFixed(2)}`;
      if (elHigh) elHigh.textContent = `> $${p70.toFixed(2)}`;
    }

    const setCnt = (id, n) => {
      const el = document.getElementById(id);
      if (el) el.textContent = `(${Number(n || 0).toLocaleString()})`;
    };
    setCnt('legend-count-cheap', counts.cheap);
    setCnt('legend-count-mid', counts.mid);
    setCnt('legend-count-high', counts.high);
    setCnt('legend-count-stale', counts.stale);
    setCnt('legend-count-no-fuel', counts['no-fuel']);
    setCnt('legend-count-unpriced', counts.unpriced);
    if (STATE.privateIndexLoaded) {
      setCnt('legend-count-private', STATE.privateIndexAirports.length);
    }

    const activeChip = document.getElementById('legend-active-filter-chip');
    const tier = STATE.selectedPriceTier || 'all';
    if (activeChip) {
      if (tier === 'all') {
        activeChip.style.display = 'none';
      } else {
        activeChip.style.display = 'inline-flex';
        activeChip.textContent = tier;
      }
    }
    document.querySelectorAll('.legend-tier-row').forEach(row => {
      row.classList.toggle('active-tier', row.getAttribute('data-tier') === tier);
    });
  }

  function syncPrivateAirportsToggleUI() {
    const on = Boolean(STATE.showPrivateFueledOnMap);
    const dsOn = document.getElementById('btn-ds-private-on');
    const dsOff = document.getElementById('btn-ds-private-off');
    if (dsOn) dsOn.classList.toggle('btn-hud-primary', on);
    if (dsOff) dsOff.classList.toggle('btn-hud-primary', !on);
    updateMobileMenuUI();
  }

  async function setPrivateAirportsOnMap(enabled, { announce = true } = {}) {
    const next = Boolean(enabled);
    STATE.showPrivateFueledOnMap = next;
    syncPrivateAirportsToggleUI();
    if (next) {
      if (!STATE.privateIndexLoaded) {
        await ensurePrivateIndexLoaded();
      }
      if (!STATE.privateFueledLoaded) {
        ensurePrivateFueledAirportsLoaded().then(() => {
          applyPersonalQuarantinedOverlay();
          refreshAllViews();
        });
      }
      refreshAllViews();
      if (announce) {
        const cnt = STATE.privateIndexAirports.length;
        showToast(cnt > 0
          ? `🟣 Showing ${cnt.toLocaleString()} private airports (purple dots, zoom ≥ 8)`
          : '🟣 Private airports ON');
      }
    } else {
      if (STATE.selectedPriceTier === 'private') STATE.selectedPriceTier = 'all';
      refreshAllViews();
      if (announce) showToast('🟣 Private airport dots hidden');
    }
  }

  function setPriceTierFilter(tier) {
    STATE.selectedPriceTier = (STATE.selectedPriceTier === tier) ? 'all' : (tier || 'all');
    if (STATE.selectedPriceTier === 'private') {
      STATE.showPrivateFueledOnMap = true;
      syncPrivateAirportsToggleUI();
      if (!STATE.privateIndexLoaded) ensurePrivateIndexLoaded();
      if (!STATE.privateFueledLoaded) {
        ensurePrivateFueledAirportsLoaded().then(() => {
          applyPersonalQuarantinedOverlay();
          refreshAllViews();
        });
      }
    }
    refreshAllViews();
    const labelMap = {
      all: 'Showing all tiers',
      cheap: 'Filtered: Cheap (0–30%)',
      mid: 'Filtered: Average (30–70%)',
      high: 'Filtered: Expensive (70–100%)',
      stale: 'Filtered: Outdated (>30d)',
      'no-fuel': 'Filtered: No Fuel Reported',
      unpriced: 'Filtered: Unknown',
      private: 'Filtered: Private Airports (Purple Dots)',
      'priced-only': 'Filtered: Priced Only'
    };
    showToast(`🏷️ ${labelMap[STATE.selectedPriceTier] || STATE.selectedPriceTier}`);
  }

  // --- Rail Tabs & Collapse ---
  function setActiveRailTab(tabName) {
    STATE.activeRailTab = tabName === 'route' ? 'route' : 'nearby';
    document.querySelectorAll('[data-rail-tab]').forEach(btn => {
      const act = btn.getAttribute('data-rail-tab') === STATE.activeRailTab;
      btn.classList.toggle('active', act);
      btn.setAttribute('aria-selected', String(act));
    });
    document.getElementById('tab-pane-nearby')?.classList.toggle('active', STATE.activeRailTab === 'nearby');
    document.getElementById('tab-pane-route')?.classList.toggle('active', STATE.activeRailTab === 'route');
    const mobTitle = document.getElementById('mobile-rail-title');
    if (mobTitle) mobTitle.textContent = STATE.activeRailTab === 'route' ? '✈️ Route Planner' : '⛽ Nearby';
  }

  function setRailCollapsed(collapsed) {
    STATE.railCollapsed = Boolean(collapsed);
    document.getElementById('task-rail')?.classList.toggle('collapsed', STATE.railCollapsed);
    const expBtn = document.getElementById('btn-rail-expand');
    if (expBtn) expBtn.style.display = STATE.railCollapsed ? 'inline-flex' : 'none';
  }

  // --- Full View Refresh ---
  function refreshAllViews() {
    STATE.prevSidebarSignature = '';
    rebuildRenderCache();
    updateOriginInputsUI();
    updateRingVisuals();
    updateNearbyScopeAndList();
    updateVisiblePillMarkers();
    renderFavoritesWatchlist();
  }

  // --- Airport Details Lazy Fetch & Personal Quarantine Overlay ---
  function applyPersonalQuarantinedOverlay() {
    // 1. Restore any airports previously overlaid so sign-out or promotion cleanly reverts
    for (let i = 0; i < STATE.airports.length; i++) {
      const a = STATE.airports[i];
      if (a._publicSnapshot) {
        Object.assign(a, a._publicSnapshot);
        delete a._publicSnapshot;
        a.has_personal_quarantined = false;
      }
    }
    const restoredPriv = new Set();
    for (const a of STATE.privateAirportsMap.values()) {
      if (!a || !a.icao || restoredPriv.has(a.icao)) continue;
      restoredPriv.add(a.icao);
      if (a._publicSnapshot) {
        Object.assign(a, a._publicSnapshot);
        delete a._publicSnapshot;
        a.has_personal_quarantined = false;
      }
    }

    const myQ = Array.isArray(STATE.myQuarantinedReports) ? STATE.myQuarantinedReports : [];
    if (myQ.length === 0) return;

    const byIcao = new Map();
    for (const rep of myQ) {
      const code = (rep.icao || '').toUpperCase().trim();
      if (!code) continue;
      if (!byIcao.has(code)) byIcao.set(code, []);
      byIcao.get(code).push(rep);
    }

    for (const [code, reps] of byIcao.entries()) {
      const apt = lookupAirportByCode(code);
      if (!apt) continue;
      apt._publicSnapshot = {
        fbos: JSON.parse(JSON.stringify(apt.fbos || [])),
        best_price: apt.best_price,
        primary_fuel: apt.primary_fuel,
        fuels_available: Array.isArray(apt.fuels_available) ? [...apt.fuels_available] : [],
        last_updated: apt.last_updated,
        fetched_at: apt.fetched_at,
        no_fuel_reported: apt.no_fuel_reported,
        has_pilot_reports: apt.has_pilot_reports,
        pilot_report_count: apt.pilot_report_count
      };

      const overridePairs = new Set(
        reps.map(r => `${(r.fuel_type || '').toLowerCase()}|${(r.service_type || 'Self-Serve').toLowerCase()}`)
      );
      const baseFbos = (apt.fbos || []).filter(f => f && !f.quarantined).map(f => {
        const fc = { ...f, fuels: {} };
        for (const [fk, fv] of Object.entries(f.fuels || {})) {
          const pair = `${(fv.type || '').toLowerCase()}|${(fv.service || 'Self-Serve').toLowerCase()}`;
          if (!overridePairs.has(pair)) fc.fuels[fk] = fv;
        }
        return fc;
      });

      const qFbos = reps.map(r => {
        const svcCode = (r.service_type || '').toLowerCase().includes('full') ? 'FS' : 'SS';
        const fkey = `${r.fuel_type}_${svcCode}`;
        return {
          name: r.fbo_name || 'Pilot Reported Pump',
          brand: 'Pending Confirmation',
          phone: 'N/A',
          notes: `Your Pending Report (awaiting confirmation) • Reported: ${(r.reported_iso || '').slice(0, 10)}${r.notes ? ' • ' + r.notes : ''}`,
          quote_date: (r.reported_iso || '').slice(0, 10) || null,
          pilot_reported: true,
          quarantined: true,
          fuels: {
            [fkey]: {
              price: Number(r.price),
              type: r.fuel_type,
              service: r.service_type || 'Self-Serve',
              label: `${r.fuel_type} (${r.service_type || 'Self-Serve'})`,
              pilot_reported: true,
              quarantined: true,
              report_id: r.id,
              notes: r.notes || '',
              native_price: r.native_price,
              native_currency: r.native_currency,
              native_unit: r.native_unit,
              reported_at: r.reported_iso
            }
          }
        };
      });

      apt.fbos = [...qFbos, ...baseFbos];
      const llPrices = [];
      const pistonPrices = [];
      const avail = new Set();
      for (const fbo of apt.fbos) {
        for (const fobj of Object.values(fbo.fuels || {})) {
          if (fobj && fobj.type && fobj.price != null) {
            avail.add(fobj.type);
            if (fobj.type !== 'Jet-A' && fobj.type !== 'SAF') {
              pistonPrices.push(Number(fobj.price));
              if (fobj.type === '100LL') llPrices.push(Number(fobj.price));
            }
          }
        }
      }
      apt.fuels_available = Array.from(avail).sort();
      const pool = llPrices.length ? llPrices : pistonPrices;
      apt.best_price = pool.length ? Math.round(Math.min(...pool) * 100) / 100 : null;
      apt.no_fuel_reported = false;
      apt.has_personal_quarantined = true;
      apt._ops = extractOperationalMeta(apt);
      STATE.fetchedAirports.add(apt.icao);
    }
  }

  function ensureAirportDetails(apt, opts = {}) {
    if (!apt) return Promise.resolve(apt);
    const clean = (apt.icao || '').toUpperCase().trim();
    const canonical = lookupAirportByCode(clean) || apt;
    const forceFresh = Boolean(opts.forceFresh);
    if (!forceFresh && (canonical._detailsLoaded || (canonical.runways?.length > 0 && canonical.frequencies?.length > 0))) {
      canonical._detailsLoaded = true;
      return Promise.resolve(canonical);
    }
    if (canonical._detailsPromise) return canonical._detailsPromise;
    canonical._detailsPromise = fetch(`/api/airport/${encodeURIComponent(clean)}`, { credentials: 'same-origin' })
      .then(r => r.json())
      .then(data => {
        if (data && data.status === 'ok' && data.airport) {
          const hadSnapshot = Boolean(canonical._publicSnapshot);
          if (!data.airport.has_personal_quarantined && hadSnapshot) {
            delete canonical._publicSnapshot;
          }
          if (isPrivateAirport(data.airport) || isPrivateAirport(canonical)) {
            syncUpdatedAirportData(canonical, data.airport);
          } else {
            Object.assign(canonical, data.airport);
            canonical._ops = extractOperationalMeta(canonical);
          }
          canonical._pendingReports = Array.isArray(data.pending_reports) ? data.pending_reports : [];
          if (data.fbo_comments && typeof data.fbo_comments === 'object') {
            canonical._fboComments = data.fbo_comments;
            canonical._fboCommentsLoaded = true;
          }
          canonical._detailsLoaded = true;
        }
        return canonical;
      })
      .catch(() => canonical)
      .finally(() => { canonical._detailsPromise = null; });
    return canonical._detailsPromise;
  }

  function savePersistedAirportsBatch(list) {
    if (!list || list.length === 0) return;
    try {
      const raw = localStorage.getItem(PERSISTED_AIRPORTS_KEY);
      const store = raw ? JSON.parse(raw) : {};
      for (const apt of list) {
        if (!apt || !apt.icao) continue;
        store[apt.icao.toUpperCase().trim()] = {
          icao: apt.icao, faa: apt.faa || apt.icao, name: apt.name, city: apt.city, state: apt.state,
          lat: apt.lat, lon: apt.lon, fbos: apt.fbos || [], best_price: apt.best_price,
          primary_fuel: apt.primary_fuel, fuels_available: apt.fuels_available || [],
          last_updated: apt.last_updated, fetched_at: apt.fetched_at || null
        };
      }
      localStorage.setItem(PERSISTED_AIRPORTS_KEY, JSON.stringify(store));
    } catch (_e) {}
  }

  function applyPersistedLocalData() {
    try {
      const raw = localStorage.getItem(PERSISTED_AIRPORTS_KEY);
      if (raw) {
        const store = JSON.parse(raw);
        for (const [icao, saved] of Object.entries(store)) {
          const target = STATE.airportsMap.get(icao.toUpperCase().trim());
          if (!target) continue;
          if (saved.fetched_at && (!target.fetched_at || saved.fetched_at > target.fetched_at)) {
            target.fbos = saved.fbos || target.fbos;
            target.best_price = saved.best_price;
            target.primary_fuel = saved.primary_fuel;
            target.last_updated = saved.last_updated;
            target.fetched_at = saved.fetched_at;
            STATE.fetchedAirports.add(target.icao);
          }
        }
      }
    } catch (_e) {}

    try {
      const savedOrigin = localStorage.getItem(ORIGIN_STORAGE_KEY);
      if (savedOrigin) {
        const apt = resolveAirport(savedOrigin);
        if (apt) {
          STATE.originAirport = {
            icao: apt.icao, faa: apt.faa || apt.icao, name: apt.name,
            city: apt.city, state: apt.state, lat: apt.lat, lon: apt.lon,
            is_private: Boolean(isPrivateAirport(apt)),
            facility_type: apt.facility_type || (isPrivateAirport(apt) ? 'private' : 'public')
          };
          if (!_initialSavedMapView) {
            STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
            if (map) map.setView([apt.lat, apt.lon], 9, { animate: false });
          }
        } else {
          hydratePrivateHomeBase(savedOrigin, { recenterRing: false, panMap: false });
        }
      }
    } catch (_e) {}
  }

  // --- Auth & Profile Modal (Preserving all v3.7.0 endpoints & CSRF headers) ---
  let pendingAuthCallback = null;

  function updateAuthNavButton() {
    const btn = document.getElementById('btn-auth-account');
    if (btn) {
      if (STATE.authUser && STATE.authUser.email) {
        const isAdmin = Boolean(STATE.authUser.is_admin);
        btn.classList.add('is-signed-in');
        btn.classList.toggle('is-admin-user', isAdmin);
        btn.innerHTML = `<span class="auth-btn-label">${isAdmin ? '🛡️' : '🧑‍✈️'} ${escHtml(STATE.authUser.email)}</span>`;
      } else {
        btn.classList.remove('is-signed-in', 'is-admin-user');
        btn.innerHTML = '<span class="auth-btn-label">👤 Sign In</span>';
      }
    }
    updateMobileMenuUI();
  }

  async function loadAuthStatus() {
    try {
      const res = await fetch('/api/auth/me', { credentials: 'same-origin' });
      const data = await res.json().catch(() => ({}));
      STATE.authUser = (res.ok && data.status === 'ok' && data.authenticated) ? (data.user || null) : null;
      STATE.myQuarantinedReports = (STATE.authUser && Array.isArray(data.quarantined_reports)) ? data.quarantined_reports : [];
    } catch (_e) {
      STATE.authUser = null;
      STATE.myQuarantinedReports = [];
    }
    updateAuthNavButton();
    if (isAuthenticatedPilot()) {
      if (_pendingWhatIfState && _pendingWhatIfState.enabled) {
        STATE.whatIfMode = true;
        STATE.whatIfPrices = _pendingWhatIfState.prices || {};
      }
      _pendingWhatIfState = null;
    } else {
      _pendingWhatIfState = null;
      if (STATE.whatIfMode || Object.keys(STATE.whatIfPrices).length > 0) {
        STATE.whatIfMode = false;
        STATE.whatIfPrices = {};
      }
      try { sessionStorage.removeItem(WHATIF_STORAGE_KEY); } catch (_e) {}
    }
    syncWhatIfBannerUI();
    updateMobileMenuUI();
    if (STATE.airports.length > 0) {
      applyPersonalQuarantinedOverlay();
      syncPriorityFuelFromAuthUser(true);
      if (STATE.whatIfMode) {
        refreshAllViews();
        if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
      } else if (STATE.selectedAirport && STATE.authUser?.is_admin) {
        inspectAirport(STATE.selectedAirport, false);
      }
    } else {
      syncPriorityFuelFromAuthUser(false);
    }
  }

  function closeAuthModal() {
    cleanupTurnstileWidget('register');
    cleanupTurnstileWidget('forgot_password');
    document.getElementById('auth-modal-backdrop')?.classList.remove('open');
    pendingAuthCallback = null;
  }

  function renderPasswordToggleInput(inputId, extraAttrs = '') {
    return `<div class="auth-password-field">
      <input type="password" id="${inputId}" class="auth-text-input" ${extraAttrs} />
      <button type="button" class="auth-password-toggle" data-pw-toggle="${inputId}" aria-controls="${inputId}" aria-pressed="false" aria-label="Show password" title="Show password">
        <svg class="pw-icon-show" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>
        <svg class="pw-icon-hide" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c6.5 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3.5 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><line x1="2" x2="22" y1="2" y2="22"/></svg>
      </button>
    </div>`;
  }

  function resetPasswordToggles(container) {
    if (!container) return;
    container.querySelectorAll('[data-pw-toggle]').forEach(btn => {
      const targetId = btn.getAttribute('data-pw-toggle');
      const input = targetId ? document.getElementById(targetId) : null;
      if (input && input.type !== 'password') input.type = 'password';
      btn.classList.remove('is-visible');
      btn.setAttribute('aria-pressed', 'false');
      btn.setAttribute('aria-label', 'Show password');
      btn.setAttribute('title', 'Show password');
    });
  }

  function bindPasswordToggles(container) {
    if (!container) return;
    container.querySelectorAll('[data-pw-toggle]').forEach(btn => {
      btn.addEventListener('click', () => {
        const targetId = btn.getAttribute('data-pw-toggle');
        const input = targetId ? document.getElementById(targetId) : null;
        if (!input) return;
        const willShow = input.type === 'password';
        input.type = willShow ? 'text' : 'password';
        btn.classList.toggle('is-visible', willShow);
        btn.setAttribute('aria-pressed', willShow ? 'true' : 'false');
        const label = willShow ? 'Hide password' : 'Show password';
        btn.setAttribute('aria-label', label);
        btn.setAttribute('title', label);
        input.focus({ preventScroll: true });
      });
    });
  }

  function openAuthModal(options = {}) {
    const backdrop = document.getElementById('auth-modal-backdrop');
    if (!backdrop) return;
    pendingAuthCallback = typeof options.onSuccess === 'function' ? options.onSuccess : null;
    if (STATE.authUser && STATE.authUser.email) {
      renderProfileModal(backdrop);
      return;
    }

    const reason = options.reason || 'Sign in or create a verified pilot account to submit fuel price reports. Confirming prices stays open to everyone.';
    backdrop.innerHTML = `
      <div class="modal-card auth-modal-card" role="dialog" aria-modal="true">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h2>✈️ Pilot Account</h2>
            <div class="modal-subtitle">Email + password with 6-digit verification</div>
          </div>
          <button type="button" class="modal-close-btn" id="auth-modal-close-x">&times;</button>
        </div>
        <div class="modal-body">
          <p class="auth-step-note">${escHtml(reason)}</p>
          <div class="auth-tabs" id="auth-mode-tabs">
            <button type="button" class="auth-tab-btn active" id="auth-tab-signin">Sign In</button>
            <button type="button" class="auth-tab-btn" id="auth-tab-register">Create Account</button>
          </div>
          <div id="auth-status-banner" class="auth-status-banner" style="display:none;"></div>

          <form id="auth-login-form" class="auth-step-form">
            <label class="pilot-report-label" for="auth-login-email">Email</label>
            <input type="email" id="auth-login-email" class="auth-text-input" required maxlength="254" autocomplete="username" spellcheck="false" placeholder="pilot@example.com" />
            <label class="pilot-report-label" for="auth-login-password">Password</label>
            ${renderPasswordToggleInput('auth-login-password', 'required maxlength="128" autocomplete="current-password"')}
            <input type="text" id="auth-login-website" name="website" tabindex="-1" style="position:absolute;left:-9999px;" aria-hidden="true" />
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-login-submit" style="width:100%;">✈️ Sign In</button>
            <div class="auth-secondary-links">
              <button type="button" class="auth-link-btn" id="btn-auth-forgot">Forgot password?</button>
              <button type="button" class="auth-link-btn" id="btn-auth-goto-verify">Have a code?</button>
            </div>
          </form>

          <form id="auth-register-form" class="auth-step-form" style="display:none;">
            <label class="pilot-report-label" for="auth-reg-email">Email</label>
            <input type="email" id="auth-reg-email" class="auth-text-input" required maxlength="254" autocomplete="username" spellcheck="false" />
            <label class="pilot-report-label" for="auth-reg-password">Password</label>
            ${renderPasswordToggleInput('auth-reg-password', 'required minlength="8" maxlength="128" autocomplete="new-password"')}
            <label class="pilot-report-label" for="auth-reg-password-confirm">Confirm Password</label>
            ${renderPasswordToggleInput('auth-reg-password-confirm', 'required minlength="8" maxlength="128" autocomplete="new-password"')}
            <input type="text" id="auth-reg-website" name="website" tabindex="-1" style="position:absolute;left:-9999px;" aria-hidden="true" />
            <div id="register-turnstile-slot" class="turnstile-slot"></div>
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-reg-submit" style="width:100%;">✉️ Create Account &amp; Send Code</button>
            <p class="auth-legal-consent">
              By creating an account, you agree to the
              <button type="button" class="auth-link-btn" data-open-legal="terms">Terms &amp; Conditions</button>
              and
              <button type="button" class="auth-link-btn" data-open-legal="privacy">Privacy Policy</button>.
            </p>
          </form>

          <form id="auth-code-form" class="auth-step-form" style="display:none;">
            <div class="auth-code-sent-to">Enter 6-digit code sent to <strong id="auth-code-email-display"></strong></div>
            <input type="email" id="auth-code-email-edit" class="auth-text-input" placeholder="pilot@example.com" style="display:none;" />
            <input type="text" id="auth-code-input" class="auth-code-input" inputmode="numeric" maxlength="6" placeholder="000000" required />
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-verify-code" style="width:100%;">✅ Verify &amp; Sign In</button>
            <div class="auth-secondary-links">
              <button type="button" class="auth-link-btn" id="btn-auth-resend-code">Resend code</button>
              <button type="button" class="auth-link-btn" id="btn-auth-change-email">Back</button>
            </div>
          </form>

          <form id="auth-forgot-form" class="auth-step-form" style="display:none;">
            <label class="pilot-report-label" for="auth-forgot-email">Account Email</label>
            <input type="email" id="auth-forgot-email" class="auth-text-input" required maxlength="254" />
            <div id="forgot-turnstile-slot" class="turnstile-slot"></div>
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-forgot-submit" style="width:100%;">✉️ Send Reset Code</button>
            <button type="button" class="auth-link-btn" id="btn-auth-forgot-back">Back to Sign In</button>
          </form>

          <form id="auth-reset-form" class="auth-step-form" style="display:none;">
            <div class="auth-code-sent-to">Resetting password for <strong id="auth-reset-email-display"></strong></div>
            <input type="text" id="auth-reset-code" class="auth-code-input" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000" required />
            ${renderPasswordToggleInput('auth-reset-password', 'required minlength="8" maxlength="128" autocomplete="new-password" placeholder="New password"')}
            ${renderPasswordToggleInput('auth-reset-password-confirm', 'required minlength="8" maxlength="128" autocomplete="new-password" placeholder="Confirm password"')}
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-reset-submit" style="width:100%;">🔐 Reset Password</button>
            <button type="button" class="auth-link-btn" id="btn-auth-reset-back">Back to Sign In</button>
          </form>
        </div>
        <div class="auth-legal-bar" aria-label="Legal documents">
          <button type="button" class="auth-link-btn" data-open-legal="privacy">Privacy Policy</button>
          <span class="auth-legal-sep" aria-hidden="true">•</span>
          <button type="button" class="auth-link-btn" data-open-legal="terms">Terms &amp; Conditions</button>
        </div>
      </div>
    `;
    backdrop.classList.add('open');
    bindPasswordToggles(backdrop);
    bindLegalTriggers(backdrop);
    document.getElementById('auth-modal-close-x')?.addEventListener('click', closeAuthModal);
    backdrop.onclick = (e) => { if (e.target === backdrop) closeAuthModal(); };

    let pendingEmail = '';
    let resetEmail = '';
    const banner = document.getElementById('auth-status-banner');
    const setBanner = (msg, kind = 'info') => {
      if (!banner) return;
      banner.style.display = msg ? 'block' : 'none';
      banner.className = `auth-status-banner is-${kind}`;
      banner.textContent = msg || '';
    };
    const showView = (v) => {
      setBanner('');
      resetPasswordToggles(backdrop);
      ['login', 'register', 'code', 'forgot', 'reset'].forEach(k => {
        const el = document.getElementById(`auth-${k}-form`);
        if (el) el.style.display = k === v ? 'flex' : 'none';
      });
      const tabs = document.getElementById('auth-mode-tabs');
      if (tabs) tabs.style.display = (v === 'login' || v === 'register') ? 'grid' : 'none';
      document.getElementById('auth-tab-signin')?.classList.toggle('active', v === 'login');
      document.getElementById('auth-tab-register')?.classList.toggle('active', v === 'register');
      if (v === 'register') ensureTurnstileWidget('register');
      if (v === 'forgot') ensureTurnstileWidget('forgot_password');
    };
    const finish = (user, msg) => {
      STATE.authUser = user;
      updateAuthNavButton();
      loadAuthStatus();
      if (STATE.selectedAirport) {
        STATE.selectedAirport._fboCommentsLoaded = false;
        loadAirportFboComments(STATE.selectedAirport);
      }
      const cb = pendingAuthCallback;
      closeAuthModal();
      showToast(msg || `✅ Signed in as ${user.email}`);
      if (typeof cb === 'function') cb(user);
    };

    document.getElementById('auth-tab-signin')?.addEventListener('click', () => showView('login'));
    document.getElementById('auth-tab-register')?.addEventListener('click', () => showView('register'));
    document.getElementById('btn-auth-forgot')?.addEventListener('click', () => showView('forgot'));
    document.getElementById('btn-auth-forgot-back')?.addEventListener('click', () => showView('login'));
    document.getElementById('btn-auth-reset-back')?.addEventListener('click', () => showView('login'));
    document.getElementById('btn-auth-change-email')?.addEventListener('click', () => showView('login'));
    document.getElementById('btn-auth-goto-verify')?.addEventListener('click', () => {
      showView('code');
      const ed = document.getElementById('auth-code-email-edit');
      if (ed) ed.style.display = 'block';
    });

    const postAuth = (url, body) => fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
      body: JSON.stringify(body)
    });

    document.getElementById('auth-login-form')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const email = document.getElementById('auth-login-email').value.trim();
      const password = document.getElementById('auth-login-password').value;
      const website = document.getElementById('auth-login-website').value;
      const res = await postAuth('/api/auth/login', { email, password, website });
      const data = await res.json().catch(() => ({}));
      if (res.status === 403 && data.verification_required) {
        pendingEmail = data.email || email;
        showView('code');
        document.getElementById('auth-code-email-display').textContent = pendingEmail;
        setBanner(data.message || 'Please verify your email.', 'warn');
        return;
      }
      if (!res.ok || data.status !== 'ok') { setBanner(data.message || 'Sign in failed.', 'error'); return; }
      finish(data.user);
    });

    document.getElementById('auth-register-form')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const email = document.getElementById('auth-reg-email').value.trim();
      const password = document.getElementById('auth-reg-password').value;
      const confirm = document.getElementById('auth-reg-password-confirm').value;
      if (password !== confirm) { setBanner('Passwords do not match.', 'error'); return; }
      const submitBtn = document.getElementById('btn-auth-reg-submit');
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '⏳ Creating Account...';
      }
      let tokenSubmitted = false;
      try {
        let turnstileToken = '';
        if (isTurnstileConfigured()) {
          const check = await waitForTurnstileToken('register');
          turnstileToken = check.token;
          if (!turnstileToken) {
            if (check.needsInteraction) {
              setBanner('Please complete the verification check below and try again.', 'warn');
            } else {
              setBanner('Verification could not complete. Please wait a moment and try again.', 'warn');
            }
            return;
          }
        }
        const body = { email, password, website: document.getElementById('auth-reg-website').value };
        if (turnstileToken) {
          body['cf-turnstile-response'] = turnstileToken;
          tokenSubmitted = true;
        }
        const res = await postAuth('/api/auth/register', body);
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') { setBanner(data.message || 'Registration failed.', 'error'); return; }
        pendingEmail = data.email || email;
        showView('code');
        document.getElementById('auth-code-email-display').textContent = pendingEmail;
        setBanner(data.message || 'Verification code sent!', 'success');
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        if (submitBtn && submitBtn.isConnected) {
          submitBtn.disabled = false;
          submitBtn.textContent = '✉️ Create Account & Send Code';
        }
        if (tokenSubmitted && isTurnstileConfigured()) {
          resetTurnstileWidget('register');
        }
      }
    });

    document.getElementById('auth-code-form')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const email = (document.getElementById('auth-code-email-edit')?.value || '').trim() || pendingEmail;
      const code = document.getElementById('auth-code-input').value.trim();
      const res = await postAuth('/api/auth/verify-code', { email, code });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') { setBanner(data.message || 'Invalid code.', 'error'); return; }
      finish(data.user, `✅ Verified & signed in as ${data.user.email}`);
    });

    document.getElementById('btn-auth-resend-code')?.addEventListener('click', async () => {
      const email = (document.getElementById('auth-code-email-edit')?.value || '').trim() || pendingEmail;
      if (!email) return;
      const res = await postAuth('/api/auth/request-code', { email });
      const data = await res.json().catch(() => ({}));
      setBanner(data.message || 'Code sent!', res.ok ? 'success' : 'error');
    });

    document.getElementById('auth-forgot-form')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      resetEmail = document.getElementById('auth-forgot-email').value.trim();
      const submitBtn = document.getElementById('btn-auth-forgot-submit');
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '⏳ Sending...';
      }
      let tokenSubmitted = false;
      try {
        let turnstileToken = '';
        if (isTurnstileConfigured()) {
          const check = await waitForTurnstileToken('forgot_password');
          turnstileToken = check.token;
          if (!turnstileToken) {
            if (check.needsInteraction) {
              setBanner('Please complete the verification check below and try again.', 'warn');
            } else {
              setBanner('Verification could not complete. Please wait a moment and try again.', 'warn');
            }
            return;
          }
        }
        const body = { email: resetEmail };
        if (turnstileToken) {
          body['cf-turnstile-response'] = turnstileToken;
          tokenSubmitted = true;
        }
        const res = await postAuth('/api/auth/forgot-password', body);
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') { setBanner(data.message || 'Failed to send code.', 'error'); return; }
        showView('reset');
        document.getElementById('auth-reset-email-display').textContent = resetEmail;
        setBanner(data.message || 'Reset code sent!', 'success');
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        if (submitBtn && submitBtn.isConnected) {
          submitBtn.disabled = false;
          submitBtn.textContent = '✉️ Send Reset Code';
        }
        if (tokenSubmitted && isTurnstileConfigured()) {
          resetTurnstileWidget('forgot_password');
        }
      }
    });

    document.getElementById('auth-reset-form')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const code = document.getElementById('auth-reset-code').value.trim();
      const password = document.getElementById('auth-reset-password').value;
      const confirm = document.getElementById('auth-reset-password-confirm').value;
      if (password !== confirm) { setBanner('Passwords do not match.', 'error'); return; }
      const res = await postAuth('/api/auth/reset-password', { email: resetEmail, code, password });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') { setBanner(data.message || 'Reset failed.', 'error'); return; }
      finish(data.user, '✅ Password updated & signed in');
    });
  }

  function renderAccountAirplanesList() {
    const listEl = document.getElementById('profile-airplanes-list');
    if (!listEl) return;
    ensureAirplanesNonEmpty();
    listEl.innerHTML = STATE.airplanes.map((p) => {
      const isActive = p.id === STATE.activeAirplaneId;
      const isDef = p.id === STATE.defaultAirplaneId;
      const maxPart = p.maxLegHrs != null ? ` • Max ${formatMaxLegHrsShort(p.maxLegHrs)}h` : '';
      const altPart = p.cruiseAltFt != null ? ` • ${formatCruiseAltShort(p.cruiseAltFt)}` : '';
      const ceilPart = p.maxCeilingFt != null ? ` • Ceil ${formatMaxCeilingShort(p.maxCeilingFt)}` : '';
      const specs = `${formatSpeedShort(p.tas)} • ${Number(p.gph).toFixed(1)}gph • ${p.usableGal}g • ${p.reserveMin}m${maxPart}${altPart}${ceilPart}`;
      return `
        <div class="account-airplane-card${isActive ? ' is-active' : ''}">
          <div class="account-airplane-header">
            <span class="account-airplane-name">${escHtml(p.name)}</span>
            <div class="account-airplane-badges">
              <span class="account-airplane-fuel-badge">${escHtml(formatAirplaneFuelLabel(p.fuelType))}</span>
              ${isDef ? '<span class="account-airplane-default-badge">⭐ Default</span>' : ''}
            </div>
          </div>
          <div class="account-airplane-specs">${escHtml(specs)}</div>
          <div class="account-airplane-actions">
            <button type="button" class="btn-hud btn-hud-subtle" data-acc-use="${escHtml(p.id)}"${isActive ? ' disabled' : ''}>${isActive ? 'Active' : 'Use'}</button>
            <button type="button" class="btn-hud btn-hud-subtle" data-acc-default="${escHtml(p.id)}"${isDef ? ' disabled' : ''}>${isDef ? '⭐ Default' : 'Set Default'}</button>
            <button type="button" class="btn-hud btn-hud-subtle" data-acc-edit="${escHtml(p.id)}">Edit</button>
            <button type="button" class="btn-hud btn-hud-danger" data-acc-delete="${escHtml(p.id)}"${STATE.airplanes.length <= 1 ? ' disabled' : ''}>Delete</button>
          </div>
        </div>
      `;
    }).join('');

    listEl.querySelectorAll('[data-acc-use]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.getAttribute('data-acc-use');
        if (!id) return;
        selectActiveAirplane(id, { persistRemote: true, refreshUI: true, applyFuel: true });
        renderAccountAirplanesList();
      });
    });

    listEl.querySelectorAll('[data-acc-default]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.getAttribute('data-acc-default');
        const plane = getAirplaneById(id);
        if (!plane) return;
        STATE.defaultAirplaneId = plane.id;
        saveAirplanesLocal();
        syncAircraftUI();
        scheduleAirplanesRemoteSync();
        renderAccountAirplanesList();
        showToast(`⭐ Default airplane: ${plane.name}`);
      });
    });

    listEl.querySelectorAll('[data-acc-edit]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.getAttribute('data-acc-edit');
        if (id) openAirplaneEditorDialog(id);
      });
    });

    listEl.querySelectorAll('[data-acc-delete]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (STATE.airplanes.length <= 1) {
          showToast('⚠️ Keep at least 1 airplane profile');
          return;
        }
        const id = btn.getAttribute('data-acc-delete');
        const delPlane = getAirplaneById(id);
        if (!delPlane) return;
        STATE.airplanes = STATE.airplanes.filter(p => p.id !== id);
        if (STATE.defaultAirplaneId === id) STATE.defaultAirplaneId = STATE.airplanes[0].id;
        if (STATE.activeAirplaneId === id) {
          STATE.activeAirplaneId = STATE.defaultAirplaneId;
          STATE.aircraft = getActiveAirplane();
          STATE.routeStartGalCustom = false;
          STATE.routeMaxLegHrsCustom = false;
          STATE.routeCruiseAltCustom = false;
          STATE.routeMaxCeilingCustom = false;
        }
        saveAirplanesLocal();
        syncAircraftUI();
        scheduleAirplanesRemoteSync();
        refreshAllViews();
        renderAccountAirplanesList();
        showToast(`🗑️ Deleted ${delPlane.name}`);
      });
    });

    const addBtn = document.getElementById('btn-profile-add-airplane');
    if (addBtn) addBtn.disabled = STATE.airplanes.length >= MAX_AIRPLANES;
  }

  // --- Phase H1: Admin Pilot Report Inline Edit/Delete & Admin Hub Helpers ---
  const ADMIN_FUEL_GRADES = ['100LL', '94UL', '100UL', '100R', 'Mogas', 'Jet-A', 'SAF'];

  function clearPersistedAirportEntry(icao) {
    const clean = String(icao || '').toUpperCase().trim();
    if (!clean) return;
    try {
      const raw = localStorage.getItem(PERSISTED_AIRPORTS_KEY);
      if (!raw) return;
      const store = JSON.parse(raw);
      if (store && Object.prototype.hasOwnProperty.call(store, clean)) {
        delete store[clean];
        localStorage.setItem(PERSISTED_AIRPORTS_KEY, JSON.stringify(store));
      }
    } catch (_e) {}
  }

  async function refreshAirportCatalogFromServer({ inspectIcao = null } = {}) {
    const cleanTarget = inspectIcao ? String(inspectIcao).toUpperCase().trim() : '';
    if (cleanTarget) {
      clearPersistedAirportEntry(cleanTarget);
      invalidatePriceHistoryCache(cleanTarget);
    }
    try {
      const res = await fetch(`/api/airports?_r=${Date.now()}`, {
        credentials: 'omit',
        cache: 'no-store'
      });
      if (res && res.ok) {
        const data = await res.json();
        const list = data.airports || (Array.isArray(data) ? data : []);
        if (Array.isArray(list) && list.length > 0) {
          STATE.airports = list;
          STATE.airportsMap.clear();
          for (let i = 0; i < STATE.airports.length; i++) {
            const a = STATE.airports[i];
            const cIcao = (a.icao || '').toUpperCase().trim();
            const cFaa = (a.faa || '').toUpperCase().trim();
            if (cIcao) STATE.airportsMap.set(cIcao, a);
            if (cFaa && cFaa !== cIcao) STATE.airportsMap.set(cFaa, a);
            if (cIcao.startsWith('K') && cIcao.length === 4 && !STATE.airportsMap.has(cIcao.slice(1))) {
              STATE.airportsMap.set(cIcao.slice(1), a);
            }
            if ((a.fbos && a.fbos.length > 0) || a.best_price != null || a.fetched_at) {
              if (cIcao) STATE.fetchedAirports.add(cIcao);
              if (cFaa) STATE.fetchedAirports.add(cFaa);
            }
          }
          if (data && data.fx) {
            applyFxSnapshot(data.fx, { refreshIfChanged: false });
          }
          buildSpatialGridIndex();
        }
      }
    } catch (_err) {}

    applyPersistedLocalData();
    applyPersonalQuarantinedOverlay();
    refreshAllViews();

    if (cleanTarget) {
      const selectedCode = (STATE.selectedAirport?.icao || '').toUpperCase().trim();
      const targetApt = lookupAirportByCode(cleanTarget) || (selectedCode === cleanTarget ? STATE.selectedAirport : null);
      if (targetApt) {
        delete targetApt._publicSnapshot;
        targetApt._detailsLoaded = false;
        if (selectedCode === cleanTarget) {
          await inspectAirport(targetApt, false);
        } else if (isPrivateAirport(targetApt)) {
          await ensureAirportDetails(targetApt, { forceFresh: true });
          refreshAllViews();
        }
      }
    }
  }

  function buildAdminReportEditFormHtml(rep, { showIcaoHeader = false } = {}) {
    const repId = Number(rep.id || 0);
    const origFbo = String(rep.fbo_name || '').trim();
    const curFuel = ADMIN_FUEL_GRADES.includes(rep.fuel_type) ? rep.fuel_type : '100LL';
    const curSvc = String(rep.service_type || '').toLowerCase().includes('full') ? 'Full-Serve' : 'Self-Serve';
    const isCadNative = String(rep.native_currency || '').toUpperCase() === 'CAD'
      && String(rep.native_unit || '').toUpperCase() === 'L'
      && Number.isFinite(Number(rep.native_price))
      && Number(rep.native_price) > 0;
    const defaultUnit = isCadNative ? 'CAD_L' : 'USD_GAL';
    const defaultPrice = isCadNative
      ? Number(rep.native_price).toFixed(2)
      : (Number.isFinite(Number(rep.price)) ? Number(rep.price).toFixed(2) : '');
    const curStatus = String(rep.status || 'active').toLowerCase() === 'quarantined' ? 'quarantined' : 'active';
    const curNotes = String(rep.notes || '');
    const headerTitle = showIcaoHeader && rep.icao
      ? `✏️ Edit Report #${repId} · ${escHtml(rep.icao)}`
      : `✏️ Edit Pilot Report #${repId}`;

    return `
      <form class="admin-report-edit-form" data-report-id="${repId}" data-orig-fbo="${escHtml(origFbo)}">
        <div class="admin-report-edit-head">
          <span class="admin-report-edit-title">${headerTitle}</span>
        </div>
        <div class="admin-report-edit-grid">
          <div class="admin-edit-field admin-edit-field-wide">
            <label class="pilot-report-label">FBO / Pump Name</label>
            <input type="text" name="fbo_name" class="hud-number-input" maxlength="80" placeholder="e.g. Skyservice / Self-Serve Island" value="${escHtml(origFbo)}" />
          </div>
          <div class="admin-edit-field">
            <label class="pilot-report-label">Fuel Grade</label>
            <select name="fuel_type" class="hud-select compact-select">
              ${ADMIN_FUEL_GRADES.map(g => `<option value="${g}"${curFuel === g ? ' selected' : ''}>${g}</option>`).join('')}
            </select>
          </div>
          <div class="admin-edit-field">
            <label class="pilot-report-label">Service</label>
            <select name="service_type" class="hud-select compact-select">
              <option value="Self-Serve"${curSvc === 'Self-Serve' ? ' selected' : ''}>Self-Serve</option>
              <option value="Full-Serve"${curSvc === 'Full-Serve' ? ' selected' : ''}>Full-Serve</option>
            </select>
          </div>
          <div class="admin-edit-field admin-edit-field-price">
            <label class="pilot-report-label admin-edit-price-label">${defaultUnit === 'CAD_L' ? 'Price (CA$/L)' : 'Price (US$/gal)'}</label>
            <div class="price-unit-row">
              <input type="number" name="price" class="hud-number-input" min="${defaultUnit === 'CAD_L' ? '0.50' : '2.00'}" max="${defaultUnit === 'CAD_L' ? '6.00' : '20.00'}" step="0.01" value="${escHtml(defaultPrice)}" required />
              <select name="price_unit" class="hud-select compact-select" aria-label="Price currency and unit">
                <option value="USD_GAL"${defaultUnit === 'USD_GAL' ? ' selected' : ''}>US$/gal</option>
                <option value="CAD_L"${defaultUnit === 'CAD_L' ? ' selected' : ''}>CA$/L</option>
              </select>
            </div>
          </div>
          <div class="admin-edit-field admin-edit-field-status">
            <label class="pilot-report-label">Status</label>
            <select name="status" class="hud-select compact-select">
              <option value="active"${curStatus === 'active' ? ' selected' : ''}>✓ Active (Live)</option>
              <option value="quarantined"${curStatus === 'quarantined' ? ' selected' : ''}>⏳ Quarantined (Pending)</option>
            </select>
          </div>
          <div class="admin-edit-field admin-edit-field-wide">
            <label class="pilot-report-label">Notes</label>
            <input type="text" name="notes" class="hud-number-input" maxlength="160" placeholder="Optional note" value="${escHtml(curNotes)}" />
          </div>
        </div>
        <div class="admin-edit-fx-hint"></div>
        <label class="hud-check-label admin-save-fbo-check">
          <input type="checkbox" name="save_fbo_to_directory" class="hud-checkbox" />
          <span>Save FBO name to airport directory</span>
        </label>
        <div class="admin-report-edit-error" style="display: none;" role="alert"></div>
        <div class="admin-report-edit-actions">
          <button type="button" class="btn-hud btn-hud-subtle btn-admin-edit-cancel">Cancel</button>
          <button type="submit" class="btn-hud btn-hud-primary btn-admin-edit-save">💾 Save Changes</button>
        </div>
      </form>
    `;
  }

  function mountAdminReportEditForm(slotEl, rep, { onSaved = null, onCancel = null, showIcaoHeader = false } = {}) {
    if (!slotEl || !rep || !rep.id) return;
    const repId = Number(rep.id);
    const existingForm = slotEl.querySelector('.admin-report-edit-form');
    if (existingForm && Number(existingForm.getAttribute('data-report-id')) === repId) {
      slotEl.innerHTML = '';
      if (typeof onCancel === 'function') onCancel();
      return;
    }

    slotEl.innerHTML = buildAdminReportEditFormHtml(rep, { showIcaoHeader });
    const form = slotEl.querySelector('.admin-report-edit-form');
    if (!form) return;

    const origFbo = String(rep.fbo_name || '').trim();
    const fboInput = form.querySelector('input[name="fbo_name"]');
    const fuelSelect = form.querySelector('select[name="fuel_type"]');
    const svcSelect = form.querySelector('select[name="service_type"]');
    const priceInput = form.querySelector('input[name="price"]');
    const unitSelect = form.querySelector('select[name="price_unit"]');
    const statusSelect = form.querySelector('select[name="status"]');
    const notesInput = form.querySelector('input[name="notes"]');
    const saveFboChk = form.querySelector('input[name="save_fbo_to_directory"]');
    const priceLabel = form.querySelector('.admin-edit-price-label');
    const fxHint = form.querySelector('.admin-edit-fx-hint');
    const errEl = form.querySelector('.admin-report-edit-error');
    const cancelBtn = form.querySelector('.btn-admin-edit-cancel');
    const saveBtn = form.querySelector('.btn-admin-edit-save');

    let userToggledSaveFbo = false;
    saveFboChk?.addEventListener('change', () => {
      userToggledSaveFbo = true;
    });
    fboInput?.addEventListener('input', () => {
      if (!userToggledSaveFbo && saveFboChk) {
        const cur = fboInput.value.trim();
        saveFboChk.checked = Boolean(cur && cur !== origFbo);
      }
    });

    const syncUnitUI = () => {
      const isCad = (unitSelect?.value || 'USD_GAL') === 'CAD_L';
      if (priceLabel) priceLabel.textContent = isCad ? 'Price (CA$/L)' : 'Price (US$/gal)';
      if (priceInput) {
        priceInput.min = isCad ? '0.50' : '2.00';
        priceInput.max = isCad ? '6.00' : '20.00';
      }
      if (fxHint) {
        const v = parseFloat(priceInput?.value || '');
        const rate = getUsdCadRate();
        if (isCad && Number.isFinite(v) && v > 0) {
          fxHint.textContent = `≈ US$${cadLitreToUsdGal(v).toFixed(2)}/gal @ ${rate.toFixed(2)} USD/CAD`;
        } else {
          fxHint.textContent = '';
        }
      }
    };
    unitSelect?.addEventListener('change', syncUnitUI);
    priceInput?.addEventListener('input', syncUnitUI);
    syncUnitUI();

    const closeForm = () => {
      slotEl.innerHTML = '';
      if (typeof onCancel === 'function') onCancel();
    };
    cancelBtn?.addEventListener('click', closeForm);
    form.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        closeForm();
      }
    });

    form.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      if (errEl) { errEl.style.display = 'none'; errEl.textContent = ''; }
      const isCad = (unitSelect?.value || 'USD_GAL') === 'CAD_L';
      const priceVal = parseFloat(priceInput?.value || '');
      if (isCad) {
        if (!Number.isFinite(priceVal) || priceVal < 0.50 || priceVal > 6.00) {
          if (errEl) { errEl.textContent = 'Price must be between CA$0.50 and CA$6.00/L.'; errEl.style.display = 'block'; }
          return;
        }
      } else if (!Number.isFinite(priceVal) || priceVal < 2.00 || priceVal > 20.00) {
        if (errEl) { errEl.textContent = 'Price must be between $2.00 and $20.00/gal.'; errEl.style.display = 'block'; }
        return;
      }

      if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = '⏳ Saving...'; }
      try {
        const payload = {
          fbo_name: (fboInput?.value || '').trim(),
          fuel_type: fuelSelect?.value || '100LL',
          service_type: svcSelect?.value || 'Self-Serve',
          price: priceVal,
          currency: isCad ? 'CAD' : 'USD',
          unit: isCad ? 'L' : 'gal',
          notes: (notesInput?.value || '').trim(),
          status: statusSelect?.value || 'active',
          save_fbo_to_directory: Boolean(saveFboChk?.checked)
        };
        const res = await fetch(`/api/admin/reports/${repId}`, {
          method: 'PATCH',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          const msg = data.message || `Failed to save report (HTTP ${res.status})`;
          if (errEl) { errEl.textContent = msg; errEl.style.display = 'block'; }
          showToast(`⚠️ ${msg}`);
          return;
        }
        const updatedRep = data.report || rep;
        if (updatedRep.status === 'active') {
          STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).filter(r => Number(r.id) !== repId);
        } else {
          STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).map(r => (Number(r.id) === repId ? Object.assign({}, r, updatedRep) : r));
        }
        slotEl.innerHTML = '';
        showToast(payload.save_fbo_to_directory && payload.fbo_name
          ? `✅ Updated report #${repId} & saved FBO "${payload.fbo_name}"`
          : `✅ Updated pilot report #${repId}`);
        if (typeof onSaved === 'function') {
          await onSaved(updatedRep);
        }
      } catch (err) {
        const msg = `Network error while saving report (${err.message})`;
        if (errEl) { errEl.textContent = msg; errEl.style.display = 'block'; }
        showToast(`⚠️ ${msg}`);
      } finally {
        if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = '💾 Save Changes'; }
      }
    });

    form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    fboInput?.focus();
  }

  async function deleteAdminReport(reportId, icao = '', { onDeleted = null } = {}) {
    const repId = Number(reportId || 0);
    if (!repId) return false;
    const label = icao ? `pilot report #${repId} (${String(icao).toUpperCase()})` : `pilot report #${repId}`;
    if (!window.confirm(`Delete ${label}? This action cannot be undone.`)) return false;
    try {
      const res = await fetch(`/api/admin/reports/${repId}`, {
        method: 'DELETE',
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' }
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        showToast(`⚠️ ${data.message || 'Could not delete report'}`);
        return false;
      }
      STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).filter(r => Number(r.id) !== repId);
      const targetIcao = data.icao || icao || '';
      showToast(`🗑️ Deleted ${label}`);
      await refreshAirportCatalogFromServer({ inspectIcao: targetIcao });
      if (typeof onDeleted === 'function') {
        await onDeleted(data);
      }
      return true;
    } catch (err) {
      showToast(`⚠️ Delete failed (${err.message})`);
      return false;
    }
  }

  function extractCatalogAirportCodes(primaryIcao, text) {
    const out = [];
    const seen = new Set();
    const pushCode = (raw) => {
      const code = String(raw || '').toUpperCase().trim();
      if (!code || code.length < 3 || code.length > 5) return;
      const apt = lookupAirportByCode(code);
      const key = apt ? String(apt.icao || code).toUpperCase() : code;
      if (seen.has(key)) return;
      seen.add(key);
      out.push(key);
    };
    if (primaryIcao) pushCode(primaryIcao);
    const body = String(text || '');
    const re = /\b([A-Z0-9]{3,4})\b/g;
    let m;
    while ((m = re.exec(body)) !== null) {
      const tok = m[1];
      const isStandardIcao = tok.length === 4 && /^[KCP][A-Z0-9]{3}$/.test(tok);
      const hasDigitAndLetter = /\d/.test(tok) && /[A-Z]/.test(tok);
      if (!isStandardIcao && !hasDigitAndLetter) continue;
      if (STATE.airportsMap.has(tok)) {
        pushCode(tok);
      }
    }
    return out;
  }

  async function jumpToAirportFromAdminHub(rawCode) {
    const clean = String(rawCode || '').toUpperCase().trim();
    if (!clean) return;
    closeAuthModal();
    let apt = lookupAirportByCode(clean) || resolveAirport(clean);
    if (!apt) {
      try {
        const res = await fetch(`/api/airport/${encodeURIComponent(clean)}`, { credentials: 'same-origin' });
        const data = await res.json().catch(() => null);
        if (res.ok && data && data.status === 'ok' && data.airport) {
          apt = syncUpdatedAirportData(data.airport, data.airport);
        }
      } catch (_e) {}
    }
    if (apt && typeof apt.lat === 'number' && typeof apt.lon === 'number') {
      if (map) {
        map.flyTo([apt.lat, apt.lon], Math.max(map.getZoom(), 9.5), { duration: 0.7 });
      }
      inspectAirport(apt);
    } else {
      showToast(`⚠️ Airport ${clean} not found in catalog.`);
    }
  }

  function renderProfileModal(backdrop) {
    const user = STATE.authUser;
    const isAdmin = Boolean(user.is_admin);
    backdrop.innerHTML = `
      <div class="modal-card auth-profile-card${isAdmin ? ' is-admin-modal' : ''}" role="dialog" aria-modal="true">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <div class="modal-title-row">
              <h2>${isAdmin ? '🛡️ Admin Account' : '🧑‍✈️ Pilot Profile'}</h2>
              <span class="auth-verified-pill">✓ Verified</span>
              ${isAdmin ? '<span class="auth-admin-pill">Admin</span>' : ''}
            </div>
            <div class="modal-subtitle">${escHtml(user.email)}</div>
          </div>
          <button type="button" class="modal-close-btn" id="auth-modal-close-x">&times;</button>
        </div>
        <div class="modal-body">
          <div class="auth-tabs profile-tabs${isAdmin ? ' has-admin-tab' : ''}">
            <button type="button" class="auth-tab-btn active" data-profile-tab="activity">Activity</button>
            <button type="button" class="auth-tab-btn" data-profile-tab="preferences">Preferences</button>
            <button type="button" class="auth-tab-btn" data-profile-tab="password">Password</button>
            <button type="button" class="auth-tab-btn is-danger-tab" data-profile-tab="delete">Delete</button>
            ${isAdmin ? '<button type="button" class="auth-tab-btn is-admin-tab" data-profile-tab="admin">🛡️ Admin</button>' : ''}
          </div>
          <div id="profile-status-banner" class="auth-status-banner" style="display:none;"></div>

          <div id="profile-pane-activity">
            ${isAdmin ? `<div class="profile-admin-bar">
              <span class="profile-admin-label">Admin Tools</span>
              <div class="profile-admin-bar-actions">
                <button type="button" class="btn-hud btn-hud-subtle profile-admin-hub-btn" id="btn-open-admin-hub">🛡️ Open Admin Hub</button>
                <a href="/admin/fbos" class="btn-hud btn-hud-primary profile-admin-link">⛽ FBO Console</a>
              </div>
            </div>` : ''}
            <div class="profile-stats-grid">
              <div class="profile-stat-card"><div class="profile-stat-val" id="profile-stat-reports">${Number(user.report_count || 0)}</div><div class="profile-stat-lbl">Reports</div></div>
              <div class="profile-stat-card"><div class="profile-stat-val" id="profile-stat-confirms">—</div><div class="profile-stat-lbl">Confirms</div></div>
              <div class="profile-stat-card"><div class="profile-stat-val" id="profile-stat-airports">—</div><div class="profile-stat-lbl">Airports</div></div>
            </div>
            <div id="profile-activity-content" class="profile-activity-content"><div class="profile-empty-note">Loading activity...</div></div>
          </div>

          <form id="profile-pane-preferences" class="auth-step-form profile-prefs-form" style="display:none;">
            ${(() => {
              const p = user.preferences || {};
              const ac = p.aircraft || STATE.aircraft || {};
              const curPf = p.priority_fuel || user.priority_fuel || '100LL';
              const curHome = p.home_airport || '';
              const curSvc = p.service_type || 'any';
              const curRwy = String(p.min_runway ?? '0');
              const curUnit = p.distance_unit || 'NM';
              const curPriceDisp = p.price_display || STATE.priceDisplay || 'usd_gal';
              const curRad = Number(p.default_radius || 50);
              const curSort = p.nearby_sort || 'eff_price';
              const curFresh = Boolean(p.fresh_only);
              const curEffMap = Boolean(p.show_eff_price_on_map);
              const curFuelDiscs = p.fuel_discounts !== undefined ? p.fuel_discounts : STATE.fuelDiscounts;
              const curAptDiscs = p.airport_discounts !== undefined ? p.airport_discounts : STATE.airportDiscounts;
              return `
            <div class="prefs-sync-bar">
              <span class="prefs-sync-note">☁️ Synced across devices when signed in</span>
              <button type="button" class="auth-link-btn" id="btn-prefs-pull-current" title="Fill this form with your current map filters, Home Base, and aircraft">📥 Copy Current</button>
            </div>

            <div class="prefs-section-heading">🏠 Home &amp; Fuel</div>
            <div class="prefs-grid-2">
              <div class="prefs-field">
                <label class="pilot-report-label" for="profile-home-airport">Home Airport</label>
                <input type="text" id="profile-home-airport" class="auth-text-input" maxlength="5" spellcheck="false" autocomplete="off" placeholder="e.g. KSQL, E16" value="${escHtml(curHome)}" />
              </div>
              <div class="prefs-field">
                <label class="pilot-report-label" for="profile-priority-fuel">Priority Fuel Grade</label>
                <select id="profile-priority-fuel" class="hud-select auth-text-input">
                  ${[['100LL', '100LL — Low Lead'], ['94UL', '94UL / UL94'], ['100UL', '100UL / G100UL'], ['100R', '100R Swift'], ['Mogas', 'Mogas'], ['Jet-A', 'Jet-A Turbine'], ['SAF', 'SAF'], ['none', 'Lowest (Any)']].map(([v, l]) => `<option value="${v}"${curPf === v ? ' selected' : ''}>${l}</option>`).join('')}
                </select>
              </div>
              <div class="prefs-field">
                <label class="pilot-report-label" for="profile-service-type">Service Mode</label>
                <select id="profile-service-type" class="hud-select auth-text-input">
                  ${[['any', 'Any Service'], ['self', 'Self-Serve (SS)'], ['full', 'Full-Serve (FS)']].map(([v, l]) => `<option value="${v}"${curSvc === v ? ' selected' : ''}>${l}</option>`).join('')}
                </select>
              </div>
              <div class="prefs-field">
                <label class="pilot-report-label" for="profile-min-runway">Minimum Runway</label>
                <select id="profile-min-runway" class="hud-select auth-text-input">
                  ${[['0', 'Any Runway'], ['paved', 'Paved Only'], ['2500', "2,500'+ Paved"], ['3000', "3,000'+ Paved"], ['4000', "4,000'+ Paved"], ['5000', "5,000'+ Paved"]].map(([v, l]) => `<option value="${v}"${curRwy === v ? ' selected' : ''}>${l}</option>`).join('')}
                </select>
              </div>
            </div>

            <div class="prefs-section-heading">📡 Radar &amp; Filter Defaults</div>
            <div class="prefs-grid-2">
              <div class="prefs-field">
                <label class="pilot-report-label" for="profile-default-radius">Default Scan Radius (${escHtml(getDistUnitLabel())})</label>
                <input type="number" id="profile-default-radius" class="auth-text-input" min="10" max="500" step="1" value="${curRad}" />
              </div>
              <div class="prefs-field">
                <label class="pilot-report-label" for="profile-nearby-sort">Nearby Sort</label>
                <select id="profile-nearby-sort" class="hud-select auth-text-input">
                  ${[['eff_price', 'Effective $/gal'], ['net_savings', 'Net Savings'], ['pump_price', 'Pump Price'], ['distance', 'Distance']].map(([v, l]) => `<option value="${v}"${curSort === v ? ' selected' : ''}>${l}</option>`).join('')}
                </select>
              </div>
            </div>
            <div class="prefs-toggles-row">
              <label class="hud-check-label">
                <input type="checkbox" id="profile-fresh-only" class="hud-checkbox"${curFresh ? ' checked' : ''} />
                <span>⏱️ Fresh Quotes Only (≤30d)</span>
              </label>
              <label class="hud-check-label">
                <input type="checkbox" id="profile-show-eff-map" class="hud-checkbox"${curEffMap ? ' checked' : ''} />
                <span>💰 Effective $/gal on Map Pills</span>
              </label>
            </div>

            ${renderFuelDiscountsEditorHtml('profile', curFuelDiscs, curAptDiscs)}

            <div class="prefs-section-heading-row" style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:6px;">
              <div class="prefs-section-heading" style="margin:0;">✈️ My Airplanes</div>
              <button type="button" class="btn-hud btn-hud-subtle" id="btn-profile-add-airplane">+ Add Airplane</button>
            </div>
            <div id="profile-airplanes-list" class="account-airplanes-list"></div>

            <button type="submit" class="btn-hud btn-hud-primary" style="width:100%;">💾 Save Preferences</button>
              `;
            })()}
          </form>

          <form id="profile-pane-password" class="auth-step-form" style="display:none;">
            ${user.has_password ? `<label class="pilot-report-label" for="profile-pw-current">Current Password</label>${renderPasswordToggleInput('profile-pw-current', 'required maxlength="128" autocomplete="current-password"')}` : ''}
            <label class="pilot-report-label" for="profile-pw-new">New Password</label>
            ${renderPasswordToggleInput('profile-pw-new', 'required minlength="8" maxlength="128" autocomplete="new-password"')}
            <label class="pilot-report-label" for="profile-pw-confirm">Confirm Password</label>
            ${renderPasswordToggleInput('profile-pw-confirm', 'required minlength="8" maxlength="128" autocomplete="new-password"')}
            <button type="submit" class="btn-hud btn-hud-primary" style="width:100%;">🔐 Update Password</button>
          </form>

          <form id="profile-pane-delete" class="auth-step-form" style="display:none;">
            <div class="profile-danger-box">
              <div class="profile-danger-title">⚠️ Permanently Delete Account</div>
              <p class="profile-danger-copy">Removes your login and email. Past community fuel entries remain anonymized.</p>
            </div>
            ${user.has_password ? renderPasswordToggleInput('profile-delete-password', 'placeholder="Current password" required maxlength="128" autocomplete="current-password"') : ''}
            <input type="text" id="profile-delete-confirm" class="auth-text-input" placeholder="Type DELETE to confirm" required />
            <button type="submit" class="btn-hud btn-hud-danger" style="width:100%;">🗑️ Delete Account</button>
          </form>

          ${isAdmin ? `
          <div id="profile-pane-admin" class="admin-hub-pane" style="display:none;">
            <div class="admin-hub-toolbar">
              <div class="admin-hub-toolbar-left">
                <span class="admin-hub-title">🛡️ Admin Hub</span>
                <span id="admin-hub-version-pill" class="admin-hub-version-pill" title="Live server version">v4.15.0</span>
              </div>
              <div class="admin-hub-toolbar-actions">
                <button type="button" class="btn-hud btn-hud-subtle" id="btn-admin-sync-ca" title="Sync Canadian fuel prices from live feed">🔄 Sync CA Fuel</button>
                <a href="/admin/fbos" class="btn-hud btn-hud-primary profile-admin-link">⛽ FBO Console</a>
              </div>
            </div>

            <div class="admin-hub-subtabs" role="tablist">
              <button type="button" class="admin-hub-subtab-btn active" data-admin-subtab="reports" role="tab" aria-selected="true">
                <span>⛽ Pilot Reports</span>
                <span id="admin-hub-reports-count" class="admin-hub-count-pill">0</span>
              </button>
              <button type="button" class="admin-hub-subtab-btn" data-admin-subtab="feedback" role="tab" aria-selected="false">
                <span>💬 Feedback</span>
                <span id="admin-hub-feedback-unread" class="admin-hub-count-pill is-unread is-zero">0</span>
              </button>
              <button type="button" class="admin-hub-subtab-btn" data-admin-subtab="suggestions" role="tab" aria-selected="false">
                <span>🏢 Suggestions</span>
                <span id="admin-hub-suggestions-pending" class="admin-hub-count-pill is-unread is-zero">0</span>
              </button>
            </div>

            <div id="admin-subpane-reports" class="admin-hub-subpane">
              <div class="admin-hub-filters">
                <div class="admin-hub-filter-chips">
                  <button type="button" class="admin-filter-chip active" data-admin-report-filter="all">All</button>
                  <button type="button" class="admin-filter-chip" data-admin-report-filter="quarantined">⏳ Pending</button>
                  <button type="button" class="admin-filter-chip" data-admin-report-filter="active">✓ Active</button>
                </div>
                <div class="admin-hub-search-wrap">
                  <input type="search" id="admin-reports-search" class="hud-text-input admin-hub-search-input" placeholder="Filter by ICAO, FBO, email..." autocomplete="off" spellcheck="false" aria-label="Filter pilot reports" />
                  <button type="button" class="btn-hud btn-hud-subtle btn-admin-mini" id="btn-admin-refresh-reports" title="Reload pilot reports">↻</button>
                </div>
              </div>
              <div id="admin-reports-list" class="admin-hub-list">
                <div class="profile-empty-note">Loading pilot reports...</div>
              </div>
            </div>

            <div id="admin-subpane-feedback" class="admin-hub-subpane" style="display:none;">
              <div class="admin-hub-filters">
                <div class="admin-hub-filter-chips">
                  <button type="button" class="admin-filter-chip active" data-admin-feedback-filter="">All</button>
                  <button type="button" class="admin-filter-chip" data-admin-feedback-filter="new">New</button>
                  <button type="button" class="admin-filter-chip" data-admin-feedback-filter="reviewed">Reviewed</button>
                  <button type="button" class="admin-filter-chip" data-admin-feedback-filter="resolved">Resolved</button>
                </div>
                <button type="button" class="btn-hud btn-hud-subtle btn-admin-mini" id="btn-admin-refresh-feedback" title="Reload feedback">↻</button>
              </div>
              <div id="admin-feedback-list" class="admin-hub-list">
                <div class="profile-empty-note">Loading pilot feedback...</div>
              </div>
            </div>

            <div id="admin-subpane-suggestions" class="admin-hub-subpane" style="display:none;">
              <div class="admin-hub-filters">
                <div class="admin-hub-filter-chips">
                  <button type="button" class="admin-filter-chip active" data-admin-suggestion-filter="pending">⏳ Pending</button>
                  <button type="button" class="admin-filter-chip" data-admin-suggestion-filter="approved">✓ Approved</button>
                  <button type="button" class="admin-filter-chip" data-admin-suggestion-filter="rejected">✕ Rejected</button>
                  <button type="button" class="admin-filter-chip" data-admin-suggestion-filter="all">All</button>
                </div>
                <button type="button" class="btn-hud btn-hud-subtle btn-admin-mini" id="btn-admin-refresh-suggestions" title="Reload FBO suggestions">↻</button>
              </div>
              <div id="admin-suggestions-list" class="admin-hub-list">
                <div class="profile-empty-note">Loading FBO suggestions...</div>
              </div>
            </div>
          </div>
          ` : ''}
        </div>
        <div class="auth-legal-bar" aria-label="Legal documents">
          <button type="button" class="auth-link-btn" data-open-legal="privacy">Privacy Policy</button>
          <span class="auth-legal-sep" aria-hidden="true">•</span>
          <button type="button" class="auth-link-btn" data-open-legal="terms">Terms &amp; Conditions</button>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn-hud btn-hud-danger" id="btn-auth-logout">Sign Out</button>
          <button type="button" class="btn-hud btn-hud-primary" id="auth-modal-done">Close</button>
        </div>
      </div>
    `;
    backdrop.classList.add('open');
    bindPasswordToggles(backdrop);
    bindLegalTriggers(backdrop);
    document.getElementById('auth-modal-close-x')?.addEventListener('click', closeAuthModal);
    backdrop.onclick = (e) => { if (e.target === backdrop) closeAuthModal(); };

    const setBanner = (msg, kind = 'info') => {
      const b = document.getElementById('profile-status-banner');
      if (!b) return;
      b.style.display = msg ? 'block' : 'none';
      b.className = `auth-status-banner is-${kind}`;
      b.textContent = msg || '';
    };

    const profilePrefsInit = user.preferences || {};
    const profileDiscountsCtrl = bindFuelDiscountsEditor(
      backdrop,
      'profile',
      profilePrefsInit.fuel_discounts !== undefined ? profilePrefsInit.fuel_discounts : STATE.fuelDiscounts,
      profilePrefsInit.airport_discounts !== undefined ? profilePrefsInit.airport_discounts : STATE.airportDiscounts,
      () => syncProfileDoneButton()
    );

    const readProfilePrefsValues = () => {
      const discVals = profileDiscountsCtrl.getValues();
      return {
        home_airport: (document.getElementById('profile-home-airport')?.value || '').trim().toUpperCase(),
        priority_fuel: document.getElementById('profile-priority-fuel')?.value || '100LL',
        service_type: document.getElementById('profile-service-type')?.value || 'any',
        min_runway: document.getElementById('profile-min-runway')?.value || '0',
        distance_unit: STATE.radiusUnit || 'NM',
        price_display: STATE.priceDisplay || 'usd_gal',
        default_radius: Number(document.getElementById('profile-default-radius')?.value || 50),
        nearby_sort: document.getElementById('profile-nearby-sort')?.value || 'eff_price',
        fresh_only: Boolean(document.getElementById('profile-fresh-only')?.checked),
        show_eff_price_on_map: Boolean(document.getElementById('profile-show-eff-map')?.checked),
        fuel_discounts: discVals.fuel_discounts,
        airport_discounts: discVals.airport_discounts
      };
    };
    let initialPrefsSnapshot = JSON.stringify(readProfilePrefsValues());
    const isProfilePrefsDirty = () => JSON.stringify(readProfilePrefsValues()) !== initialPrefsSnapshot;
    const syncProfileDoneButton = () => {
      const doneBtn = document.getElementById('auth-modal-done');
      if (!doneBtn) return;
      doneBtn.textContent = isProfilePrefsDirty() ? 'Save and Close' : 'Close';
    };

    const saveProfilePreferences = async ({ closeOnSuccess = false } = {}) => {
      ensureAirplanesNonEmpty();
      const activePlane = getActiveAirplane();
      const formVals = readProfilePrefsValues();
      const payload = Object.assign({}, formVals, {
        airplanes: STATE.airplanes,
        default_airplane_id: STATE.defaultAirplaneId,
        active_airplane_id: STATE.activeAirplaneId,
        aircraft: activePlane
      });
      const res = await fetch('/api/account/preferences', {
        method: 'PATCH', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify(payload)
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        setBanner(data.message || 'Save failed', 'error');
        return false;
      }
      if (data.user) {
        STATE.authUser = data.user;
        const canonHome = data.user.preferences?.home_airport ?? '';
        const homeEl = document.getElementById('profile-home-airport');
        if (homeEl) homeEl.value = canonHome;
        applyUserPreferences(data.user.preferences || payload, { refreshUI: true, fromExplicitSave: true });
        renderAccountAirplanesList();
      } else {
        applyUserPreferences(payload, { refreshUI: true, fromExplicitSave: true });
      }
      initialPrefsSnapshot = JSON.stringify(readProfilePrefsValues());
      syncProfileDoneButton();
      if (closeOnSuccess) {
        closeAuthModal();
        showToast('☁️ Preferences saved');
      } else {
        setBanner('Preferences saved & synced to your account!', 'success');
      }
      return true;
    };

    document.getElementById('auth-modal-done')?.addEventListener('click', async () => {
      if (!isProfilePrefsDirty()) {
        closeAuthModal();
        return;
      }
      const doneBtn = document.getElementById('auth-modal-done');
      if (doneBtn) {
        doneBtn.disabled = true;
        doneBtn.textContent = 'Saving...';
      }
      try {
        const ok = await saveProfilePreferences({ closeOnSuccess: true });
        if (!ok && doneBtn) {
          doneBtn.disabled = false;
          syncProfileDoneButton();
        }
      } catch (_err) {
        setBanner('Network error while saving preferences.', 'error');
        if (doneBtn) {
          doneBtn.disabled = false;
          syncProfileDoneButton();
        }
      }
    });

    const profileCardEl = backdrop.querySelector('.auth-profile-card');
    const profileTabKeys = isAdmin
      ? ['activity', 'preferences', 'password', 'delete', 'admin']
      : ['activity', 'preferences', 'password', 'delete'];

    let adminHubBooted = false;
    let adminReportFilter = 'all';
    let adminReportQuery = '';
    let adminFeedbackFilter = '';
    let adminSuggestionFilter = 'pending';
    let adminSearchDebounce = null;
    const adminHubReportsById = new Map();

    const loadAdminHealthVersion = () => {
      fetch('/api/health', { credentials: 'same-origin' })
        .then(r => r.json().catch(() => null))
        .then(d => {
          const pill = document.getElementById('admin-hub-version-pill');
          const ver = d && (d.version || d.app_version);
          if (pill && ver) {
            const cleanVer = String(ver).trim();
            pill.textContent = cleanVer.startsWith('v') ? cleanVer : `v${cleanVer}`;
          }
        })
        .catch(() => {});
    };

    const loadAdminHubReports = async () => {
      const listEl = document.getElementById('admin-reports-list');
      if (!listEl) return;
      listEl.innerHTML = '<div class="profile-empty-note">Loading pilot reports...</div>';
      try {
        const params = new URLSearchParams();
        params.set('status', adminReportFilter || 'all');
        params.set('limit', '150');
        if (adminReportQuery.trim()) params.set('q', adminReportQuery.trim());
        const res = await fetch(`/api/admin/reports?${params.toString()}`, { credentials: 'same-origin' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          listEl.innerHTML = `<div class="profile-empty-note">${escHtml(data.message || 'Could not load pilot reports.')}</div>`;
          return;
        }
        const reports = Array.isArray(data.reports) ? data.reports : [];
        const counts = data.counts || {};
        const countBadge = document.getElementById('admin-hub-reports-count');
        if (countBadge) {
          countBadge.textContent = String(counts.all ?? reports.length);
        }
        backdrop.querySelectorAll('[data-admin-report-filter]').forEach(chip => {
          const f = chip.getAttribute('data-admin-report-filter');
          if (f === 'all') chip.textContent = counts.all != null ? `All (${counts.all})` : 'All';
          else if (f === 'quarantined') chip.textContent = counts.quarantined != null ? `⏳ Pending (${counts.quarantined})` : '⏳ Pending';
          else if (f === 'active') chip.textContent = counts.active != null ? `✓ Active (${counts.active})` : '✓ Active';
        });

        adminHubReportsById.clear();
        if (reports.length === 0) {
          listEl.innerHTML = '<div class="profile-empty-note">No matching pilot reports found.</div>';
          return;
        }

        listEl.innerHTML = reports.map(rep => {
          const repId = Number(rep.id || 0);
          const icao = String(rep.icao || '').toUpperCase().trim();
          const st = String(rep.status || 'active').toLowerCase();
          const isPending = st === 'quarantined';
          const svcShort = String(rep.service_type || '').toLowerCase().includes('full') ? 'FS' : 'SS';
          const isCadNative = String(rep.native_currency || '').toUpperCase() === 'CAD'
            && String(rep.native_unit || '').toUpperCase() === 'L'
            && Number.isFinite(Number(rep.native_price))
            && Number(rep.native_price) > 0;
          const priceHtml = isCadNative
            ? `<strong>CA$${Number(rep.native_price).toFixed(2)}/L</strong> <span class="admin-hub-price-usd">(US$${Number(rep.price || 0).toFixed(2)}/gal)</span>`
            : `<strong>$${Number(rep.price || 0).toFixed(2)}/gal</strong>`;
          const reporterEmail = rep.reporter_email || rep.reported_by_email || rep.user_email || rep.email || '';
          const relTime = formatRelativeTime(rep.reported_iso || rep.created_iso);
          const notesTxt = String(rep.notes || '').trim();
          adminHubReportsById.set(repId, rep);

          return `
            <div class="admin-hub-row${isPending ? ' is-pending' : ''}" data-admin-report-row="${repId}">
              <div class="admin-hub-row-top">
                <div class="admin-hub-row-left">
                  <button type="button" class="admin-hub-icao-btn" data-admin-jump-icao="${escHtml(icao)}" title="Fly to ${escHtml(icao)} and open Inspector">${escHtml(icao)}</button>
                  <span class="admin-hub-fbo">${escHtml(rep.fbo_name || 'Self-Serve Island')}</span>
                  <span class="admin-hub-fuel-badge">${escHtml(rep.fuel_type || '100LL')} ${svcShort}</span>
                </div>
                <div class="admin-hub-row-right">
                  <span class="admin-hub-price">${priceHtml}</span>
                  <span class="admin-status-chip ${isPending ? 'is-pending' : 'is-live'}">${isPending ? '⏳ Pending' : '✓ Live'}</span>
                </div>
              </div>
              <div class="admin-hub-row-meta">
                <span>${reporterEmail ? `👤 ${escHtml(reporterEmail)}` : '👤 Pilot'}${relTime ? ` • ${escHtml(relTime)}` : ''}</span>
              </div>
              ${notesTxt ? `<div class="admin-hub-row-notes">📝 ${escHtml(notesTxt)}</div>` : ''}
              <div class="admin-report-actions">
                ${isPending ? `<button type="button" class="btn-hud btn-hud-primary btn-admin-mini" data-admin-approve-report="${repId}" title="Approve & publish report">✓ Approve</button>` : ''}
                <button type="button" class="btn-hud btn-admin-mini" data-admin-hub-edit-report="${repId}" title="Edit pilot report">✏️ Edit</button>
                <button type="button" class="btn-hud btn-hud-danger btn-admin-mini" data-admin-hub-del-report="${repId}" title="Delete pilot report">🗑️ Delete</button>
              </div>
              <div class="admin-report-edit-slot" data-admin-hub-edit-slot="${repId}"></div>
            </div>
          `;
        }).join('');

        listEl.querySelectorAll('[data-admin-jump-icao]').forEach(b => {
          b.addEventListener('click', () => jumpToAirportFromAdminHub(b.getAttribute('data-admin-jump-icao')));
        });

        listEl.querySelectorAll('[data-admin-approve-report]').forEach(b => {
          b.addEventListener('click', async () => {
            const repId = Number(b.getAttribute('data-admin-approve-report') || 0);
            const rep = adminHubReportsById.get(repId);
            if (!repId) return;
            b.disabled = true;
            b.textContent = '⏳...';
            try {
              const res = await fetch(`/api/admin/reports/${repId}`, {
                method: 'PATCH',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                body: JSON.stringify({ status: 'active' })
              });
              const d = await res.json().catch(() => ({}));
              if (!res.ok || d.status !== 'ok') {
                showToast(`⚠️ ${d.message || 'Could not approve report'}`);
                b.disabled = false;
                b.textContent = '✓ Approve';
                return;
              }
              STATE.myQuarantinedReports = (STATE.myQuarantinedReports || []).filter(r => Number(r.id) !== repId);
              showToast(`✓ Approved report #${repId}${rep?.icao ? ` (${rep.icao})` : ''}`);
              await Promise.all([
                loadAdminHubReports(),
                refreshAirportCatalogFromServer({ inspectIcao: (d.report && d.report.icao) || rep?.icao || null })
              ]);
            } catch (err) {
              showToast(`⚠️ Approve failed (${err.message})`);
              b.disabled = false;
              b.textContent = '✓ Approve';
            }
          });
        });

        listEl.querySelectorAll('[data-admin-hub-edit-report]').forEach(b => {
          b.addEventListener('click', () => {
            const repId = Number(b.getAttribute('data-admin-hub-edit-report') || 0);
            const rep = adminHubReportsById.get(repId);
            const slot = listEl.querySelector(`[data-admin-hub-edit-slot="${repId}"]`);
            if (!rep || !slot) return;
            mountAdminReportEditForm(slot, rep, {
              showIcaoHeader: true,
              onSaved: async (updatedRep) => {
                await Promise.all([
                  loadAdminHubReports(),
                  refreshAirportCatalogFromServer({ inspectIcao: (updatedRep && updatedRep.icao) || rep.icao || null })
                ]);
              }
            });
          });
        });

        listEl.querySelectorAll('[data-admin-hub-del-report]').forEach(b => {
          b.addEventListener('click', async () => {
            const repId = Number(b.getAttribute('data-admin-hub-del-report') || 0);
            const rep = adminHubReportsById.get(repId);
            if (!repId) return;
            b.disabled = true;
            const deleted = await deleteAdminReport(repId, rep?.icao || '', {
              onDeleted: async () => {
                await loadAdminHubReports();
              }
            });
            if (!deleted) b.disabled = false;
          });
        });
      } catch (err) {
        listEl.innerHTML = `<div class="profile-empty-note">Failed to load pilot reports (${escHtml(err.message)}).</div>`;
      }
    };

    const updateAdminFeedbackCounts = (counts) => {
      if (!counts || typeof counts !== 'object') return;
      const unreadBadge = document.getElementById('admin-hub-feedback-unread');
      if (unreadBadge) {
        const newCnt = Number(counts.new ?? 0);
        unreadBadge.textContent = String(newCnt);
        unreadBadge.classList.toggle('is-zero', newCnt <= 0);
      }
      backdrop.querySelectorAll('[data-admin-feedback-filter]').forEach(chip => {
        const f = chip.getAttribute('data-admin-feedback-filter');
        if (!f) chip.textContent = counts.total != null ? `All (${counts.total})` : 'All';
        else if (f === 'new') chip.textContent = counts.new != null ? `New (${counts.new})` : 'New';
        else if (f === 'reviewed') chip.textContent = counts.reviewed != null ? `Reviewed (${counts.reviewed})` : 'Reviewed';
        else if (f === 'resolved') chip.textContent = counts.resolved != null ? `Resolved (${counts.resolved})` : 'Resolved';
      });
    };

    const removeFeedbackCardSmoothly = (listEl, cardEl) => {
      if (!cardEl || !cardEl.isConnected) return;
      cardEl.classList.add('is-removing');
      window.setTimeout(() => {
        cardEl.remove();
        if (listEl && listEl.isConnected && !listEl.querySelector('.admin-feedback-card')) {
          listEl.innerHTML = '<div class="profile-empty-note">No feedback items match this filter.</div>';
        }
      }, 180);
    };

    const loadAdminHubFeedback = async () => {
      const listEl = document.getElementById('admin-feedback-list');
      if (!listEl) return;
      if (!listEl.querySelector('.admin-feedback-card')) {
        listEl.innerHTML = '<div class="profile-empty-note">Loading pilot feedback...</div>';
      }
      try {
        const params = new URLSearchParams();
        params.set('limit', '150');
        if (adminFeedbackFilter) params.set('status', adminFeedbackFilter);
        const res = await fetch(`/api/admin/feedback?${params.toString()}`, { credentials: 'same-origin' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          listEl.innerHTML = `<div class="profile-empty-note">${escHtml(data.message || 'Could not load feedback.')}</div>`;
          return;
        }
        const items = Array.isArray(data.feedback) ? data.feedback : [];
        updateAdminFeedbackCounts(data.counts || {});

        if (items.length === 0) {
          listEl.innerHTML = '<div class="profile-empty-note">No feedback items match this filter.</div>';
          return;
        }

        listEl.innerHTML = items.map(fb => {
          const fbId = Number(fb.id || 0);
          const catKey = String(fb.category || 'general').toLowerCase();
          const catLabel = fb.category_label || fb.category || 'General';
          const statusVal = String(fb.status || 'new').toLowerCase();
          const relTime = formatRelativeTime(fb.created_iso);
          const sender = fb.contact_email || 'Anonymous';
          const codes = extractCatalogAirportCodes(fb.airport_icao, fb.message);
          const airportBtnsHtml = codes.length > 0
            ? `<div class="admin-feedback-airports">${codes.map(c =>
                `<button type="button" class="admin-hub-icao-btn" data-admin-jump-icao="${escHtml(c)}" title="Fly to ${escHtml(c)} and open Inspector">✈️ ${escHtml(c)}</button>`
              ).join('')}</div>`
            : '';

          return `
            <div class="admin-feedback-card is-status-${escHtml(statusVal)}" data-admin-fb-card="${fbId}">
              <div class="admin-feedback-head">
                <div class="admin-feedback-head-left">
                  <span class="admin-status-chip admin-fb-cat is-cat-${escHtml(catKey)}">${escHtml(catLabel)}</span>
                  <span class="admin-feedback-time">${escHtml(relTime || fb.created_iso || '')}</span>
                </div>
                <div class="admin-feedback-head-right">
                  <select class="hud-select compact-select admin-feedback-status-select" data-admin-fb-status="${fbId}" data-prev-status="${escHtml(statusVal)}" aria-label="Feedback status">
                    ${[['new', 'New'], ['reviewed', 'Reviewed'], ['resolved', 'Resolved'], ['dismissed', 'Dismissed']].map(([v, l]) =>
                      `<option value="${v}"${statusVal === v ? ' selected' : ''}>${l}</option>`
                    ).join('')}
                  </select>
                  <button type="button" class="btn-hud btn-hud-danger btn-admin-mini" data-admin-fb-del="${fbId}" title="Delete feedback">🗑️ Delete</button>
                </div>
              </div>
              <div class="admin-feedback-sender">👤 ${escHtml(sender)}${fb.page_context ? ` • <span class="admin-feedback-ctx">${escHtml(fb.page_context)}</span>` : ''}</div>
              <div class="admin-feedback-msg">${escHtml(fb.message || '')}</div>
              ${airportBtnsHtml}
            </div>
          `;
        }).join('');

        listEl.querySelectorAll('[data-admin-jump-icao]').forEach(b => {
          b.addEventListener('click', () => jumpToAirportFromAdminHub(b.getAttribute('data-admin-jump-icao')));
        });

        listEl.querySelectorAll('[data-admin-fb-status]').forEach(sel => {
          sel.addEventListener('change', async () => {
            const fbId = Number(sel.getAttribute('data-admin-fb-status') || 0);
            const prevStatus = sel.getAttribute('data-prev-status') || 'new';
            const nextStatus = sel.value;
            if (!fbId) return;
            sel.disabled = true;
            try {
              const res = await fetch(`/api/admin/feedback/${fbId}`, {
                method: 'PATCH',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                body: JSON.stringify({ status: nextStatus })
              });
              const d = await res.json().catch(() => ({}));
              if (!res.ok || d.status !== 'ok') {
                sel.value = prevStatus;
                showToast(`⚠️ ${d.message || 'Could not update feedback status'}`);
                sel.disabled = false;
                return;
              }
              sel.setAttribute('data-prev-status', nextStatus);
              sel.disabled = false;
              if (d.counts) updateAdminFeedbackCounts(d.counts);
              const cardEl = sel.closest('.admin-feedback-card');
              if (cardEl) {
                cardEl.classList.remove('is-status-new', 'is-status-reviewed', 'is-status-resolved', 'is-status-dismissed');
                cardEl.classList.add(`is-status-${nextStatus}`);
                if (adminFeedbackFilter && adminFeedbackFilter !== nextStatus) {
                  removeFeedbackCardSmoothly(listEl, cardEl);
                }
              }
              showToast(`✓ Feedback #${fbId} marked ${nextStatus}`);
            } catch (err) {
              sel.value = prevStatus;
              showToast(`⚠️ Update failed (${err.message})`);
              sel.disabled = false;
            }
          });
        });

        listEl.querySelectorAll('[data-admin-fb-del]').forEach(b => {
          b.addEventListener('click', async () => {
            const fbId = Number(b.getAttribute('data-admin-fb-del') || 0);
            if (!fbId) return;
            if (!window.confirm(`Delete feedback #${fbId}? This cannot be undone.`)) return;
            b.disabled = true;
            try {
              const res = await fetch(`/api/admin/feedback/${fbId}`, {
                method: 'DELETE',
                credentials: 'same-origin',
                headers: { 'X-Requested-With': 'XMLHttpRequest' }
              });
              const d = await res.json().catch(() => ({}));
              if (!res.ok || d.status !== 'ok') {
                showToast(`⚠️ ${d.message || 'Could not delete feedback'}`);
                b.disabled = false;
                return;
              }
              if (d.counts) updateAdminFeedbackCounts(d.counts);
              const cardEl = b.closest('.admin-feedback-card');
              if (cardEl) {
                removeFeedbackCardSmoothly(listEl, cardEl);
              }
              showToast(`🗑️ Deleted feedback #${fbId}`);
            } catch (err) {
              showToast(`⚠️ Delete failed (${err.message})`);
              b.disabled = false;
            }
          });
        });
      } catch (err) {
        listEl.innerHTML = `<div class="profile-empty-note">Failed to load feedback (${escHtml(err.message)}).</div>`;
      }
    };

    const updateAdminSuggestionsCounts = (counts) => {
      if (!counts || typeof counts !== 'object') return;
      const pendingBadge = document.getElementById('admin-hub-suggestions-pending');
      if (pendingBadge) {
        const pendingCnt = Number(counts.pending ?? 0);
        pendingBadge.textContent = String(pendingCnt);
        pendingBadge.classList.toggle('is-zero', pendingCnt <= 0);
      }
      backdrop.querySelectorAll('[data-admin-suggestion-filter]').forEach(chip => {
        const f = chip.getAttribute('data-admin-suggestion-filter');
        if (f === 'pending') chip.textContent = counts.pending != null ? `⏳ Pending (${counts.pending})` : '⏳ Pending';
        else if (f === 'approved') chip.textContent = counts.approved != null ? `✓ Approved (${counts.approved})` : '✓ Approved';
        else if (f === 'rejected') chip.textContent = counts.rejected != null ? `✕ Rejected (${counts.rejected})` : '✕ Rejected';
        else if (f === 'all') chip.textContent = counts.total != null ? `All (${counts.total})` : 'All';
      });
    };

    const removeSuggestionCardSmoothly = (listEl, cardEl) => {
      if (!cardEl || !cardEl.isConnected) return;
      cardEl.classList.add('is-removing');
      window.setTimeout(() => {
        cardEl.remove();
        if (listEl && listEl.isConnected && !listEl.querySelector('.admin-suggestion-card')) {
          listEl.innerHTML = '<div class="profile-empty-note">No FBO suggestions match this filter.</div>';
        }
      }, 180);
    };

    const loadAdminHubSuggestions = async () => {
      const listEl = document.getElementById('admin-suggestions-list');
      if (!listEl) return;
      if (!listEl.querySelector('.admin-suggestion-card')) {
        listEl.innerHTML = '<div class="profile-empty-note">Loading FBO suggestions...</div>';
      }
      try {
        const params = new URLSearchParams();
        params.set('limit', '150');
        if (adminSuggestionFilter) params.set('status', adminSuggestionFilter);
        const res = await fetch(`/api/admin/fbo-suggestions?${params.toString()}`, { credentials: 'same-origin' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          listEl.innerHTML = `<div class="profile-empty-note">${escHtml(data.message || 'Could not load FBO suggestions.')}</div>`;
          return;
        }
        const items = Array.isArray(data.suggestions) ? data.suggestions : [];
        updateAdminSuggestionsCounts(data.counts || {});

        if (items.length === 0) {
          listEl.innerHTML = '<div class="profile-empty-note">No FBO suggestions match this filter.</div>';
          return;
        }

        listEl.innerHTML = items.map((sug) => {
          const sugId = Number(sug.id || 0);
          const icao = String(sug.icao || '').toUpperCase().trim();
          const st = String(sug.status || 'pending').toLowerCase();
          const isPending = st === 'pending';
          const statusChipClass = isPending ? 'is-pending' : (st === 'approved' ? 'is-live' : 'is-rejected');
          const statusChipLabel = isPending ? '⏳ Pending' : (st === 'approved' ? '✓ Approved' : '✕ Rejected');
          const relTime = formatRelativeTime(sug.created_iso);
          const submitter = sug.submitter_email || 'Pilot';
          const sugPrograms = getFboPrograms(sug);

          if (isPending) {
            const progChipsHtml = FUEL_PROGRAMS.map((p) => {
              const active = sugPrograms.includes(p.key);
              return `<button type="button" class="suggest-fbo-prog-chip${active ? ' active' : ''}" data-sug-prog="${escHtml(p.key)}" aria-pressed="${active ? 'true' : 'false'}">${escHtml(p.label)}</button>`;
            }).join('');
            return `
              <div class="admin-suggestion-card is-status-pending" data-admin-sug-card="${sugId}" data-sug-icao="${escHtml(icao)}">
                <div class="admin-suggestion-head">
                  <div class="admin-suggestion-head-left">
                    <button type="button" class="admin-hub-icao-btn" data-admin-jump-icao="${escHtml(icao)}" title="Fly to ${escHtml(icao)} and open Inspector">✈️ ${escHtml(icao)}</button>
                    <span class="admin-status-chip ${statusChipClass}">${statusChipLabel}</span>
                    <span class="admin-feedback-time">${escHtml(relTime || sug.created_iso || '')}</span>
                  </div>
                  <span class="admin-feedback-sender">👤 ${escHtml(submitter)}</span>
                </div>
                <div class="admin-suggestion-edit-grid">
                  <div class="admin-sug-field-wide">
                    <label class="pilot-report-label">FBO Name</label>
                    <input type="text" class="hud-text-input" data-sug-field="name" maxlength="90" value="${escHtml(sug.name || '')}" />
                  </div>
                  <div class="admin-sug-field-wide">
                    <span class="pilot-report-label">Brand / Programs</span>
                    <div class="suggest-fbo-program-chips">${progChipsHtml}</div>
                  </div>
                  <div>
                    <label class="pilot-report-label">Phone</label>
                    <input type="text" class="hud-text-input" data-sug-field="phone" maxlength="40" value="${escHtml(sug.phone || '')}" placeholder="Optional" />
                  </div>
                  <div>
                    <label class="pilot-report-label">Website</label>
                    <input type="text" class="hud-text-input" data-sug-field="website" maxlength="160" value="${escHtml(sug.website || '')}" placeholder="Optional" />
                  </div>
                  <div class="admin-sug-field-wide">
                    <label class="pilot-report-label">Notes</label>
                    <input type="text" class="hud-text-input" data-sug-field="notes" maxlength="200" value="${escHtml(sug.notes || '')}" placeholder="Optional" />
                  </div>
                </div>
                <div class="admin-report-actions">
                  <button type="button" class="btn-hud btn-hud-primary btn-admin-mini" data-admin-sug-approve="${sugId}">✓ Approve</button>
                  <button type="button" class="btn-hud btn-hud-danger btn-admin-mini" data-admin-sug-reject="${sugId}">✕ Reject</button>
                </div>
              </div>
            `;
          }

          const chipsHtml = renderFboProgramChipsHtml(sug);
          return `
            <div class="admin-suggestion-card is-status-${escHtml(st)}" data-admin-sug-card="${sugId}" data-sug-icao="${escHtml(icao)}">
              <div class="admin-suggestion-head">
                <div class="admin-suggestion-head-left">
                  <button type="button" class="admin-hub-icao-btn" data-admin-jump-icao="${escHtml(icao)}" title="Fly to ${escHtml(icao)} and open Inspector">✈️ ${escHtml(icao)}</button>
                  <strong class="admin-hub-fbo">${escHtml(sug.name || '')}</strong>
                  <span class="admin-status-chip ${statusChipClass}">${statusChipLabel}</span>
                </div>
                <span class="admin-feedback-time">${escHtml(relTime || sug.created_iso || '')}</span>
              </div>
              ${chipsHtml}
              <div class="admin-feedback-sender">👤 ${escHtml(submitter)}${sug.reviewed_by ? ` • Reviewed by ${escHtml(sug.reviewed_by)}` : ''}</div>
              ${(sug.phone || sug.website) ? `<div class="admin-suggestion-contact">${sug.phone ? `📞 ${escHtml(sug.phone)}` : ''}${sug.phone && sug.website ? ' • ' : ''}${sug.website ? `🌐 ${escHtml(sug.website)}` : ''}</div>` : ''}
              ${sug.notes ? `<div class="admin-hub-row-notes">📝 ${escHtml(sug.notes)}</div>` : ''}
            </div>
          `;
        }).join('');

        listEl.querySelectorAll('[data-admin-jump-icao]').forEach(b => {
          b.addEventListener('click', () => jumpToAirportFromAdminHub(b.getAttribute('data-admin-jump-icao')));
        });

        listEl.querySelectorAll('.suggest-fbo-prog-chip[data-sug-prog]').forEach(chip => {
          chip.addEventListener('click', () => {
            const active = chip.classList.toggle('active');
            chip.setAttribute('aria-pressed', active ? 'true' : 'false');
          });
        });

        listEl.querySelectorAll('[data-admin-sug-approve]').forEach(btn => {
          btn.addEventListener('click', async () => {
            const sugId = Number(btn.getAttribute('data-admin-sug-approve') || 0);
            const cardEl = btn.closest('.admin-suggestion-card');
            if (!sugId || !cardEl) return;
            const nameVal = (cardEl.querySelector('[data-sug-field="name"]')?.value || '').trim();
            if (!nameVal) {
              showToast('⚠️ FBO name cannot be empty');
              cardEl.querySelector('[data-sug-field="name"]')?.focus();
              return;
            }
            const selectedProgs = Array.from(cardEl.querySelectorAll('.suggest-fbo-prog-chip.active[data-sug-prog]'))
              .map(c => c.getAttribute('data-sug-prog'))
              .filter(k => k && FUEL_PROGRAM_KEYS.has(k));
            const firstBrandKey = selectedProgs.find(k => FUEL_BRAND_PROGRAM_KEYS.has(k)) || '';
            const overrides = {
              name: nameVal,
              brand: firstBrandKey ? (FUEL_PROGRAM_LABEL_MAP[firstBrandKey] || '') : '',
              programs: selectedProgs,
              phone: (cardEl.querySelector('[data-sug-field="phone"]')?.value || '').trim(),
              website: (cardEl.querySelector('[data-sug-field="website"]')?.value || '').trim(),
              notes: (cardEl.querySelector('[data-sug-field="notes"]')?.value || '').trim()
            };
            const rejectBtn = cardEl.querySelector('[data-admin-sug-reject]');
            btn.disabled = true;
            if (rejectBtn) rejectBtn.disabled = true;
            btn.textContent = '⏳...';
            try {
              const res = await fetch(`/api/admin/fbo-suggestions/${sugId}/approve`, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                body: JSON.stringify(overrides)
              });
              const d = await res.json().catch(() => ({}));
              if (!res.ok || d.status !== 'ok') {
                showToast(`⚠️ ${d.message || 'Could not approve FBO suggestion'}`);
                btn.disabled = false;
                if (rejectBtn) rejectBtn.disabled = false;
                btn.textContent = '✓ Approve';
                return;
              }
              if (d.counts) updateAdminSuggestionsCounts(d.counts);
              const sugIcao = (d.suggestion?.icao || cardEl.getAttribute('data-sug-icao') || '').toUpperCase().trim();
              if (adminSuggestionFilter === 'pending') {
                removeSuggestionCardSmoothly(listEl, cardEl);
              } else {
                cardEl.classList.remove('is-status-pending');
                cardEl.classList.add('is-status-approved');
                const chip = cardEl.querySelector('.admin-status-chip');
                if (chip) {
                  chip.className = 'admin-status-chip is-live';
                  chip.textContent = '✓ Approved';
                }
                const actions = cardEl.querySelector('.admin-report-actions');
                if (actions) actions.remove();
              }
              showToast(`✓ Approved FBO "${nameVal}"${sugIcao ? ` (${sugIcao})` : ''}`);
              refreshAirportCatalogFromServer({ inspectIcao: sugIcao || null });
            } catch (err) {
              showToast(`⚠️ Approve failed (${err.message})`);
              btn.disabled = false;
              if (rejectBtn) rejectBtn.disabled = false;
              btn.textContent = '✓ Approve';
            }
          });
        });

        listEl.querySelectorAll('[data-admin-sug-reject]').forEach(btn => {
          btn.addEventListener('click', async () => {
            const sugId = Number(btn.getAttribute('data-admin-sug-reject') || 0);
            const cardEl = btn.closest('.admin-suggestion-card');
            if (!sugId || !cardEl) return;
            const approveBtn = cardEl.querySelector('[data-admin-sug-approve]');
            btn.disabled = true;
            if (approveBtn) approveBtn.disabled = true;
            btn.textContent = '⏳...';
            try {
              const res = await fetch(`/api/admin/fbo-suggestions/${sugId}/reject`, {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
                body: '{}'
              });
              const d = await res.json().catch(() => ({}));
              if (!res.ok || d.status !== 'ok') {
                showToast(`⚠️ ${d.message || 'Could not reject FBO suggestion'}`);
                btn.disabled = false;
                if (approveBtn) approveBtn.disabled = false;
                btn.textContent = '✕ Reject';
                return;
              }
              if (d.counts) updateAdminSuggestionsCounts(d.counts);
              if (adminSuggestionFilter === 'pending') {
                removeSuggestionCardSmoothly(listEl, cardEl);
              } else {
                cardEl.classList.remove('is-status-pending');
                cardEl.classList.add('is-status-rejected');
                const chip = cardEl.querySelector('.admin-status-chip');
                if (chip) {
                  chip.className = 'admin-status-chip is-rejected';
                  chip.textContent = '✕ Rejected';
                }
                const actions = cardEl.querySelector('.admin-report-actions');
                if (actions) actions.remove();
              }
              showToast(`✕ Rejected FBO suggestion #${sugId}`);
            } catch (err) {
              showToast(`⚠️ Reject failed (${err.message})`);
              btn.disabled = false;
              if (approveBtn) approveBtn.disabled = false;
              btn.textContent = '✕ Reject';
            }
          });
        });
      } catch (err) {
        listEl.innerHTML = `<div class="profile-empty-note">Failed to load FBO suggestions (${escHtml(err.message)}).</div>`;
      }
    };

    const activateProfileTab = (tabName) => {
      setBanner('');
      resetPasswordToggles(backdrop);
      backdrop.querySelectorAll('[data-profile-tab]').forEach(b => {
        b.classList.toggle('active', b.getAttribute('data-profile-tab') === tabName);
      });
      profileTabKeys.forEach(k => {
        const p = document.getElementById(`profile-pane-${k}`);
        if (p) p.style.display = k === tabName ? (k === 'activity' || k === 'admin' ? 'block' : 'flex') : 'none';
      });
      if (profileCardEl) {
        profileCardEl.classList.toggle('is-admin-tab-active', tabName === 'admin');
      }
      if (isAdmin && tabName === 'admin' && !adminHubBooted) {
        adminHubBooted = true;
        loadAdminHealthVersion();
        loadAdminHubReports();
        loadAdminHubFeedback();
        loadAdminHubSuggestions();
      }
    };

    backdrop.querySelectorAll('[data-profile-tab]').forEach(btn => {
      btn.addEventListener('click', () => activateProfileTab(btn.getAttribute('data-profile-tab')));
    });

    if (isAdmin) {
      document.getElementById('btn-open-admin-hub')?.addEventListener('click', () => activateProfileTab('admin'));

      document.getElementById('btn-admin-sync-ca')?.addEventListener('click', async function () {
        const btn = this;
        btn.disabled = true;
        btn.textContent = '⏳ Syncing...';
        try {
          const res = await fetch('/api/admin/canada-fuel/sync', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            body: '{}'
          });
          const d = await res.json().catch(() => ({}));
          if (!res.ok || d.status !== 'ok') {
            showToast(`⚠️ ${d.message || 'CA fuel sync failed'}`);
          } else {
            const count = d.airports_updated ?? d.updated_count ?? d.count;
            showToast(d.message || (count != null ? `🍁 Synced Canadian fuel (${count} airports)` : '🍁 Canadian fuel sync complete'));
            await refreshAirportCatalogFromServer();
          }
        } catch (err) {
          showToast(`⚠️ CA fuel sync error (${err.message})`);
        } finally {
          btn.disabled = false;
          btn.textContent = '🔄 Sync CA Fuel';
        }
      });

      backdrop.querySelectorAll('[data-admin-subtab]').forEach(subBtn => {
        subBtn.addEventListener('click', () => {
          const target = subBtn.getAttribute('data-admin-subtab');
          backdrop.querySelectorAll('[data-admin-subtab]').forEach(b => {
            const active = b === subBtn;
            b.classList.toggle('active', active);
            b.setAttribute('aria-selected', active ? 'true' : 'false');
          });
          const repPane = document.getElementById('admin-subpane-reports');
          const fbPane = document.getElementById('admin-subpane-feedback');
          const sugPane = document.getElementById('admin-subpane-suggestions');
          if (repPane) repPane.style.display = target === 'reports' ? 'block' : 'none';
          if (fbPane) fbPane.style.display = target === 'feedback' ? 'block' : 'none';
          if (sugPane) sugPane.style.display = target === 'suggestions' ? 'block' : 'none';
        });
      });

      backdrop.querySelectorAll('[data-admin-suggestion-filter]').forEach(chip => {
        chip.addEventListener('click', () => {
          adminSuggestionFilter = chip.getAttribute('data-admin-suggestion-filter') || 'pending';
          backdrop.querySelectorAll('[data-admin-suggestion-filter]').forEach(c => c.classList.toggle('active', c === chip));
          loadAdminHubSuggestions();
        });
      });
      document.getElementById('btn-admin-refresh-suggestions')?.addEventListener('click', () => loadAdminHubSuggestions());

      backdrop.querySelectorAll('[data-admin-report-filter]').forEach(chip => {
        chip.addEventListener('click', () => {
          adminReportFilter = chip.getAttribute('data-admin-report-filter') || 'all';
          backdrop.querySelectorAll('[data-admin-report-filter]').forEach(c => c.classList.toggle('active', c === chip));
          loadAdminHubReports();
        });
      });

      const repSearchEl = document.getElementById('admin-reports-search');
      repSearchEl?.addEventListener('input', () => {
        adminReportQuery = repSearchEl.value || '';
        if (adminSearchDebounce) clearTimeout(adminSearchDebounce);
        adminSearchDebounce = setTimeout(() => loadAdminHubReports(), 240);
      });
      document.getElementById('btn-admin-refresh-reports')?.addEventListener('click', () => loadAdminHubReports());

      backdrop.querySelectorAll('[data-admin-feedback-filter]').forEach(chip => {
        chip.addEventListener('click', () => {
          adminFeedbackFilter = chip.getAttribute('data-admin-feedback-filter') || '';
          backdrop.querySelectorAll('[data-admin-feedback-filter]').forEach(c => c.classList.toggle('active', c === chip));
          loadAdminHubFeedback();
        });
      });
      document.getElementById('btn-admin-refresh-feedback')?.addEventListener('click', () => loadAdminHubFeedback());
    }

    fetch('/api/account/profile', { credentials: 'same-origin' })
      .then(r => r.json().catch(() => ({})))
      .then(data => {
        if (data?.status !== 'ok') return;
        const act = data.activity || {};
        document.getElementById('profile-stat-reports').textContent = String(act.reports_total ?? 0);
        document.getElementById('profile-stat-confirms').textContent = String(act.confirmations_total ?? 0);
        document.getElementById('profile-stat-airports').textContent = String(act.unique_airports_count ?? 0);
        const c = document.getElementById('profile-activity-content');
        const reps = act.reports || [];
        const confs = act.confirmations || [];
        const comms = act.comments || [];
        if (reps.length === 0 && confs.length === 0 && comms.length === 0) {
          c.innerHTML = '<div class="profile-empty-note">No activity yet. Click any airport on the map to report or confirm fuel rates, or leave an FBO comment.</div>';
          return;
        }
        const sections = [];
        if (reps.length > 0) {
          sections.push(`
            <div class="profile-section-heading">📝 Price Reports (${reps.length})</div>
            <div class="profile-activity-list">${reps.slice(0, 15).map(item => {
              const st = item.status || 'active';
              const statusChip = st === 'quarantined'
                ? '<span class="activity-status-chip is-pending">⏳ Pending</span>'
                : (st === 'confirmed_by_feed'
                  ? '<span class="activity-status-chip is-live">✓ Feed Matched</span>'
                  : (st === 'superseded'
                    ? '<span class="activity-status-chip is-muted">Superseded</span>'
                    : '<span class="activity-status-chip is-live">✓ Live</span>'));
              return `
              <button type="button" class="profile-activity-row" data-jump-icao="${escHtml(item.icao)}">
                <span class="profile-activity-icao">${escHtml(item.icao)}</span>
                <span class="profile-activity-meta"><span class="profile-activity-price">$${Number(item.price || 0).toFixed(2)}</span><span class="profile-activity-desc">${escHtml(item.fuel_type || '100LL')}</span>${statusChip}</span>
                <span class="profile-activity-time">${escHtml(formatRelativeTime(item.created_iso))}</span>
              </button>
            `;
            }).join('')}</div>
          `);
        }
        if (confs.length > 0) {
          sections.push(`
            <div class="profile-section-heading">✓ Price Confirmations (${confs.length})</div>
            <div class="profile-activity-list">${confs.slice(0, 15).map(item => `
              <button type="button" class="profile-activity-row" data-jump-icao="${escHtml(item.icao)}">
                <span class="profile-activity-icao">${escHtml(item.icao)}</span>
                <span class="profile-activity-meta"><span class="profile-activity-price">$${Number(item.price || 0).toFixed(2)}</span><span class="profile-activity-desc">${escHtml(item.fuel_type || '100LL')}</span><span class="activity-status-chip is-live">✓ Confirmed</span></span>
                <span class="profile-activity-time">${escHtml(formatRelativeTime(item.confirmed_iso))}</span>
              </button>
            `).join('')}</div>
          `);
        }
        if (comms.length > 0) {
          sections.push(`
            <div class="profile-section-heading">💬 FBO Comments (${comms.length})</div>
            <div class="profile-activity-list">${comms.slice(0, 15).map(item => {
              const snippet = String(item.comment || '').length > 52
                ? `${String(item.comment || '').slice(0, 52)}…`
                : String(item.comment || '');
              return `
              <button type="button" class="profile-activity-row" data-jump-icao="${escHtml(item.icao)}">
                <span class="profile-activity-icao">${escHtml(item.icao)}</span>
                <span class="profile-activity-meta"><span class="profile-activity-desc">${escHtml(item.fbo_name || 'FBO')} — ${escHtml(snippet)}</span></span>
                <span class="profile-activity-time">${escHtml(formatRelativeTime(item.created_iso))}</span>
              </button>
            `;
            }).join('')}</div>
          `);
        }
        c.innerHTML = sections.join('');
        c.querySelectorAll('[data-jump-icao]').forEach(b => {
          b.addEventListener('click', () => {
            const apt = resolveAirport(b.getAttribute('data-jump-icao'));
            closeAuthModal();
            if (apt) {
              map.flyTo([apt.lat, apt.lon], Math.max(map.getZoom(), 9.5), { duration: 0.7 });
              inspectAirport(apt);
            }
          });
        });
      }).catch(() => {});

    renderAccountAirplanesList();
    document.getElementById('btn-profile-add-airplane')?.addEventListener('click', () => {
      if (STATE.airplanes.length >= MAX_AIRPLANES) {
        showToast(`⚠️ Maximum ${MAX_AIRPLANES} airplanes saved`);
        return;
      }
      const newPlane = normalizeAirplaneProfile(Object.assign({}, DEFAULT_AIRCRAFT, {
        id: generateUniqueAirplaneId('plane'),
        name: `Airplane ${STATE.airplanes.length + 1}`,
        fuelType: '100LL'
      }), STATE.airplanes.length + 1);
      STATE.airplanes.push(newPlane);
      saveAirplanesLocal();
      renderAccountAirplanesList();
      openAirplaneEditorDialog(newPlane.id);
    });

    document.getElementById('btn-prefs-pull-current')?.addEventListener('click', () => {
      const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = String(v); };
      const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = Boolean(v); };
      setVal('profile-home-airport', STATE.originAirport?.icao || '');
      setVal('profile-priority-fuel', getActivePriorityFuel());
      setVal('profile-service-type', STATE.selectedService || 'any');
      setVal('profile-min-runway', STATE.minRunwayFilter || '0');
      setVal('profile-default-radius', STATE.radiusValue || 50);
      setVal('profile-nearby-sort', STATE.nearbySort || 'eff_price');
      setChk('profile-fresh-only', STATE.freshOnly);
      setChk('profile-show-eff-map', STATE.showEffPriceOnMap);
      profileDiscountsCtrl.setValues(STATE.fuelDiscounts, STATE.airportDiscounts);
      renderAccountAirplanesList();
      syncProfileDoneButton();
      setBanner('Copied current map & airplane settings — click Save and Close or Save Preferences to store them.', 'info');
    });

    const prefsFormEl = document.getElementById('profile-pane-preferences');
    prefsFormEl?.addEventListener('input', syncProfileDoneButton);
    prefsFormEl?.addEventListener('change', syncProfileDoneButton);
    prefsFormEl?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      await saveProfilePreferences({ closeOnSuccess: false });
    });

    document.getElementById('profile-pane-password')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const np = document.getElementById('profile-pw-new').value;
      if (np !== document.getElementById('profile-pw-confirm').value) { setBanner('Passwords do not match.', 'error'); return; }
      const res = await fetch('/api/account/password', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify({ currentPassword: document.getElementById('profile-pw-current')?.value || '', newPassword: np })
      });
      const data = await res.json().catch(() => ({}));
      setBanner(data.message || (res.ok ? 'Password updated.' : 'Update failed.'), res.ok ? 'success' : 'error');
    });

    document.getElementById('profile-pane-delete')?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const confirm = document.getElementById('profile-delete-confirm').value.trim();
      if (confirm.toUpperCase() !== 'DELETE') { setBanner('Type DELETE to confirm.', 'error'); return; }
      const res = await fetch('/api/account', {
        method: 'DELETE', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        body: JSON.stringify({ confirm, currentPassword: document.getElementById('profile-delete-password')?.value || '' })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') { setBanner(data.message || 'Delete failed.', 'error'); return; }
      STATE.authUser = null;
      STATE.myQuarantinedReports = [];
      setWhatIfMode(false, { announce: false });
      applyPersonalQuarantinedOverlay();
      updateAuthNavButton();
      syncPriorityFuelFromAuthUser(true);
      closeAuthModal();
      showToast('Account deleted.');
    });

    document.getElementById('btn-auth-logout')?.addEventListener('click', async () => {
      await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' } }).catch(() => {});
      STATE.authUser = null;
      STATE.myQuarantinedReports = [];
      setWhatIfMode(false, { announce: false });
      applyPersonalQuarantinedOverlay();
      updateAuthNavButton();
      syncPriorityFuelFromAuthUser(true);
      if (STATE.selectedAirport) inspectAirport(STATE.selectedAirport);
      closeAuthModal();
      showToast('Signed out.');
    });
  }

  // --- Settings / Data Status & Export Modal ---
  function csvSafeCell(val) {
    let s = String(val ?? '');
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return `"${s.replace(/"/g, '""')}"`;
  }

  function exportRadiusCSV() {
    let csv = 'ICAO,FAA,Name,City,State,Lat,Lon,Distance_NM,Fuel_Type,Service,Price_Per_Gal,Eff_Price_Per_Gal,Longest_Rwy_Ft,Paved,Towered,FBO\n';
    STATE.airportsInScope.forEach(({ apt, r, distRefMi }) => {
      const pVal = r.fuelInfo ? r.price.toFixed(2) : 'Unreported';
      const effVal = typeof r.effPrice === 'number' ? r.effPrice.toFixed(2) : '';
      csv += `${csvSafeCell(apt.icao)},${csvSafeCell(apt.faa || '')},${csvSafeCell(apt.name || '')},${csvSafeCell(apt.city || '')},${csvSafeCell(apt.state || '')},${Number(apt.lat)},${Number(apt.lon)},${(distRefMi / 1.15078).toFixed(1)},${csvSafeCell(r.fuelInfo?.type || '')},${csvSafeCell(r.fuelInfo?.service || '')},${pVal},${effVal},${r.maxRwyFt || ''},${r.isPaved ? 'Y' : 'N'},${r.isTowered ? 'Y' : 'N'},${csvSafeCell(r.fuelInfo?.fboName || '')}\n`;
    });
    downloadBlob(csv, `aerofuel_deals_${STATE.radiusValue}${STATE.radiusUnit}.csv`, 'text/csv');
  }

  function exportRadiusJSON() {
    downloadBlob(JSON.stringify(STATE.airportsInRadius, null, 2), `aerofuel_deals_${STATE.radiusValue}${STATE.radiusUnit}.json`, 'application/json');
  }

  function downloadBlob(content, filename, contentType) {
    const blob = new Blob([content], { type: contentType });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  }

  function openDataSourceModal() {
    if (typeof window.closeAllMobileDrawers === 'function') window.closeAllMobileDrawers();
    const backdrop = document.getElementById('data-source-modal-backdrop');
    if (!backdrop) return;
    backdrop.innerHTML = `
      <div class="modal-card">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h2>⛭ Settings &amp; Data Status</h2>
            <div class="modal-subtitle">FAA NASR directory, automated fuel feeds &amp; export</div>
          </div>
          <button type="button" class="modal-close-btn" id="ds-modal-close">&times;</button>
        </div>
        <div class="modal-body">
          <div class="fbo-card" style="border-color:rgba(56,189,248,0.35);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <strong>📏 Distance &amp; Speed Units</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">Applies to airspeed, winds, range, scan ring &amp; routes</div>
              </div>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn-hud${!isStatuteUnits() ? ' btn-hud-primary' : ''}" id="btn-ds-unit-nm">NM / kts</button>
                <button type="button" class="btn-hud${isStatuteUnits() ? ' btn-hud-primary' : ''}" id="btn-ds-unit-mi">mi / mph</button>
              </div>
            </div>
          </div>

          <div class="fbo-card" style="border-color:rgba(16,185,129,0.35);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <strong>💵 Fuel Price Currency &amp; Units</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">Display pump prices in US$/gal or Canadian CA$/L</div>
              </div>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn-hud${!isCadLitreDisplay() ? ' btn-hud-primary' : ''}" id="btn-ds-price-usd">US$ / gal</button>
                <button type="button" class="btn-hud${isCadLitreDisplay() ? ' btn-hud-primary' : ''}" id="btn-ds-price-cad">CA$ / L</button>
              </div>
            </div>
            <div id="ds-fx-caption" class="ds-fx-caption">${escHtml(formatFxRateCaption())}</div>
          </div>

          <div class="fbo-card" style="border-color:rgba(16,185,129,0.38);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <strong>💳 Personal Fuel Discounts</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">${isAuthenticatedPilot()
                  ? 'Manage global brand/program &amp; per-airport discounts in your account Preferences'
                  : 'Sign in to configure global brand/program &amp; per-airport fuel discounts'}</div>
              </div>
              <button type="button" class="btn-hud btn-hud-primary" id="btn-ds-open-discounts-prefs">${isAuthenticatedPilot() ? 'Open Preferences' : '🔒 Sign In'}</button>
            </div>
          </div>

          <div class="fbo-card" style="border-color:rgba(56,189,248,0.32);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <strong>🏷️ Fuel Brand / Program Filter</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">Filter map &amp; nearby airports by accepted fuel brand or card program</div>
              </div>
              <div class="select-wrapper" style="min-width:150px;">
                <select id="ds-fuel-program-select" class="hud-select compact-select" aria-label="Fuel Program Filter">
                  <option value="all"${STATE.selectedProgram === 'all' ? ' selected' : ''}>All Programs</option>
                  ${FUEL_PROGRAMS.map((p) => `<option value="${escHtml(p.key)}"${STATE.selectedProgram === p.key ? ' selected' : ''}>${escHtml(p.label)}</option>`).join('')}
                </select>
              </div>
            </div>
          </div>

          <div class="fbo-card" style="border-color:rgba(168,85,247,0.42);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <strong>🟣 Private Airports (PPR)</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">Show private-use airparks on the map (purple dots at zoom ≥ 8; fueled airparks at all zooms)</div>
              </div>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn-hud${STATE.showPrivateFueledOnMap ? ' btn-hud-primary' : ''}" id="btn-ds-private-on">Show</button>
                <button type="button" class="btn-hud${!STATE.showPrivateFueledOnMap ? ' btn-hud-primary' : ''}" id="btn-ds-private-off">Hide</button>
              </div>
            </div>
          </div>

          <div class="fbo-card" style="border-color:rgba(251,191,36,0.52);background:linear-gradient(135deg,rgba(46,26,78,0.45),rgba(30,20,52,0.55));">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
              <div>
                <strong>🧪 What-If Pricing Sandbox</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">${isAuthenticatedPilot()
                  ? 'Simulate custom fuel prices, break-even targets &amp; FBO catchment locally (zero server changes)'
                  : 'Sign in to a free registered account to simulate custom fuel prices, route stops &amp; FBO catchment'}</div>
              </div>
              <button type="button" class="btn-hud ${isAuthenticatedPilot() && STATE.whatIfMode ? 'btn-hud-danger' : 'btn-hud-primary'}" id="btn-ds-whatif-toggle">${!isAuthenticatedPilot() ? '🔒 Sign In to Use' : (STATE.whatIfMode ? 'Exit What-If Mode' : 'Enable What-If Mode')}</button>
            </div>
          </div>

          <div class="fbo-card" style="border-color:rgba(16,185,129,0.45);">
            <div style="display:flex;align-items:center;gap:8px;margin-bottom:5px;">
              <strong>🛫 FAA 28-Day NASR Directory</strong>
              <span class="badge-recommended" style="background:#059669;">AUTO-SYNCED</span>
            </div>
            <p style="font-size:0.75rem;color:var(--text-muted);margin-bottom:6px;">Airports, runways, elevations, tower status, and VHF comms sync automatically from the FAA 28-day AIRAC cycle.</p>
            <div id="faa-nasr-status-line" style="font-size:0.72rem;color:#6ee7b7;font-family:var(--font-mono);">Checking cycle status...</div>
          </div>

          <div class="fbo-card" style="border-color:rgba(56,189,248,0.45);">
            <div style="display:flex;align-items:center;gap:8px;margin-bottom:5px;">
              <strong>⛽ Automated Fuel Feed &amp; Pilot Reports</strong>
              <span class="badge-recommended">LIVE FEED</span>
            </div>
            <p style="font-size:0.75rem;color:var(--text-muted);margin-bottom:6px;">Fuel quotes refresh automatically in the background and via direct pilot confirmations/reports. Optimal fuel routing runs 100% locally.</p>
            <div id="fuel-feed-status-line" style="font-size:0.72rem;color:var(--accent-cyan);font-family:var(--font-mono);">Checking fuel cache status...</div>
          </div>

          <div class="fbo-card">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
              <div>
                <strong>💾 Export Active List (${STATE.airportsInScope.length} Airports)</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">Download ranked airports &amp; round-trip economics</div>
              </div>
              <div style="display:flex;gap:6px;">
                <button type="button" class="btn-hud" id="btn-export-csv">CSV</button>
                <button type="button" class="btn-hud" id="btn-export-json">JSON</button>
              </div>
            </div>
          </div>

          <div class="fbo-card" style="border-color:rgba(148,163,184,0.28);">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
              <div>
                <strong>💬 Send Feedback</strong>
                <div style="font-size:0.73rem;color:var(--text-muted);">Report a bug, airport data issue, or feature idea</div>
              </div>
              <button type="button" class="btn-hud btn-hud-primary" id="btn-ds-open-feedback">Feedback</button>
            </div>
          </div>
        </div>
        <div class="modal-footer">
          <div class="ds-footer-legal" aria-label="Legal documents">
            <button type="button" class="auth-link-btn" data-open-legal="privacy">Privacy Policy</button>
            <span class="auth-legal-sep" aria-hidden="true">•</span>
            <button type="button" class="auth-link-btn" data-open-legal="terms">Terms &amp; Conditions</button>
          </div>
          <button type="button" class="btn-hud btn-hud-primary" id="ds-modal-done">Close</button>
        </div>
      </div>
    `;
    backdrop.classList.add('open');
    bindLegalTriggers(backdrop);
    const closeDs = () => backdrop.classList.remove('open');
    document.getElementById('ds-modal-close')?.addEventListener('click', closeDs);
    document.getElementById('ds-modal-done')?.addEventListener('click', closeDs);
    backdrop.onclick = (e) => { if (e.target === backdrop) closeDs(); };

    document.getElementById('btn-ds-open-discounts-prefs')?.addEventListener('click', () => {
      closeDs();
      if (isAuthenticatedPilot()) {
        openProfileModal('preferences');
      } else {
        openAuthModal('login', {
          reason: 'Sign in to configure global program & per-airport fuel discounts in your Preferences.',
          onSuccess: () => openProfileModal('preferences')
        });
      }
    });

    document.getElementById('ds-fuel-program-select')?.addEventListener('change', function () {
      const nextProg = this.value || 'all';
      STATE.selectedProgram = nextProg;
      const topProgSel = document.getElementById('fuel-program-select');
      if (topProgSel) topProgSel.value = nextProg;
      updateMobileFilterBadge();
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    });
    const dsUnitNm = document.getElementById('btn-ds-unit-nm');
    const dsUnitMi = document.getElementById('btn-ds-unit-mi');
    const refreshDsUnitBtns = () => {
      dsUnitNm?.classList.toggle('btn-hud-primary', !isStatuteUnits());
      dsUnitMi?.classList.toggle('btn-hud-primary', isStatuteUnits());
    };
    dsUnitNm?.addEventListener('click', () => { setUnitSystem('NM', { announce: true }); refreshDsUnitBtns(); });
    dsUnitMi?.addEventListener('click', () => { setUnitSystem('mi', { announce: true }); refreshDsUnitBtns(); });
    const dsPriceUsd = document.getElementById('btn-ds-price-usd');
    const dsPriceCad = document.getElementById('btn-ds-price-cad');
    const refreshDsPriceBtns = () => {
      dsPriceUsd?.classList.toggle('btn-hud-primary', !isCadLitreDisplay());
      dsPriceCad?.classList.toggle('btn-hud-primary', isCadLitreDisplay());
    };
    dsPriceUsd?.addEventListener('click', () => { setPriceDisplay('usd_gal', { announce: true }); refreshDsPriceBtns(); });
    dsPriceCad?.addEventListener('click', () => { setPriceDisplay('cad_l', { announce: true }); refreshDsPriceBtns(); });
    const dsPrivateOn = document.getElementById('btn-ds-private-on');
    const dsPrivateOff = document.getElementById('btn-ds-private-off');
    dsPrivateOn?.addEventListener('click', async () => {
      if (STATE.showPrivateFueledOnMap) return;
      dsPrivateOn.disabled = true;
      try {
        await setPrivateAirportsOnMap(true, { announce: true });
      } finally {
        dsPrivateOn.disabled = false;
      }
    });
    dsPrivateOff?.addEventListener('click', () => {
      if (!STATE.showPrivateFueledOnMap) return;
      setPrivateAirportsOnMap(false, { announce: true });
    });
    document.getElementById('btn-ds-whatif-toggle')?.addEventListener('click', () => {
      if (!isAuthenticatedPilot()) {
        closeDs();
        setWhatIfMode(true, { announce: true });
        return;
      }
      const enabling = !STATE.whatIfMode;
      setWhatIfMode(enabling, { announce: true });
      if (enabling) closeDs();
    });

    document.getElementById('btn-export-csv')?.addEventListener('click', exportRadiusCSV);
    document.getElementById('btn-export-json')?.addEventListener('click', exportRadiusJSON);
    document.getElementById('btn-ds-open-feedback')?.addEventListener('click', () => {
      closeDs();
      openShortcutsModal('feedback');
    });

    fetch('/api/ourairports/status').then(r => r.json()).then(d => {
      const el = document.getElementById('faa-nasr-status-line');
      if (el && d?.status === 'ok') {
        el.textContent = [`AIRAC: ${d.nasr_effective_date || 'Bundled'}`, d.total_airports ? `${d.total_airports.toLocaleString()} US Airports` : ''].filter(Boolean).join(' • ');
      }
    }).catch(() => {});

    fetch('/api/health').then(r => r.json()).then(d => {
      const el = document.getElementById('fuel-feed-status-line');
      if (el && d?.status === 'ok') {
        el.textContent = `${Number(d.cached_airports || 0).toLocaleString()} cached airports • Local Optimal Fuel Router v2`;
      }
    }).catch(() => {});
  }

  // --- Legal Modals: Privacy Policy & Terms & Conditions (Native <dialog> Top Layer) ---
  let legalDialogFallbackBound = false;
  let reportNoticeFallbackBound = false;

  function bindDialogLightDismiss(dlg) {
    if (!dlg) return;
    dlg.addEventListener('close', () => {
      dlg.returnValue = '';
    });
    if (!('closedBy' in HTMLDialogElement.prototype)) {
      const isOutside = (e) => {
        const r = dlg.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      dlg.addEventListener('pointerdown', (e) => {
        pressedOutside = isOutside(e);
      });
      dlg.addEventListener('pointerup', (e) => {
        if (pressedOutside && isOutside(e)) dlg.close();
        pressedOutside = false;
      });
    }
  }

  function openReportSubmittedModal({ icao, fuelType, serviceType, price, currency = 'USD', unit = 'gal', isNoFuel }) {
    const isCad = String(currency || '').toUpperCase() === 'CAD' && String(unit || '').toUpperCase() === 'L';
    const formattedPrice = isCad ? `CA$${Number(price).toFixed(2)}/L` : `$${Number(price).toFixed(2)}/gal`;
    const dlg = document.getElementById('report-submitted-dialog');
    if (!dlg) {
      showToast(`⏳ Saved ${formattedPrice} — awaiting another pilot's confirmation.`);
      return;
    }
    const summaryText = `${String(icao || '').toUpperCase()} • ${String(fuelType || '100LL')} (${String(serviceType || 'Self-Serve')}) — ${formattedPrice}`;
    const noFuelNote = isNoFuel
      ? '<p class="report-notice-sub">Because this airport is currently listed as <strong>No Fuel</strong>, it will remain marked No Fuel publicly until confirmed.</p>'
      : '';
    dlg.innerHTML = `
      <div class="legal-dialog-surface">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h1 id="report-notice-title" class="legal-dialog-title">⏳ Price Saved — Confirmation Needed</h1>
          </div>
          <form method="dialog" class="legal-dialog-footer-form">
            <button type="submit" class="modal-close-btn" value="close" aria-label="Close confirmation notice">&times;</button>
          </form>
        </div>
        <div class="report-notice-body">
          <div class="report-notice-summary">${escHtml(summaryText)}</div>
          <p>Thanks for reporting! Your update is visible in your personal view now, and will publish for all pilots once <strong>another verified pilot confirms this price</strong> (or our fuel feed updates).</p>
          ${noFuelNote}
        </div>
        <div class="modal-footer" style="justify-content:flex-end;">
          <form method="dialog" class="legal-dialog-footer-form">
            <button type="submit" class="btn-hud btn-hud-primary" value="ok" autofocus>Got It</button>
          </form>
        </div>
      </div>
    `;
    if (!reportNoticeFallbackBound) {
      reportNoticeFallbackBound = true;
      bindDialogLightDismiss(dlg);
    }
    if (!dlg.open) {
      if (typeof dlg.showModal === 'function') {
        dlg.showModal();
      } else {
        dlg.setAttribute('open', '');
      }
    }
  }

  function closeLegalModal() {
    const dlg = document.getElementById('legal-modal-dialog');
    if (dlg && dlg.open) {
      dlg.close();
    }
  }

  function bindLegalTriggers(root) {
    if (!root) return;
    root.querySelectorAll('[data-open-legal]').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        const kind = btn.getAttribute('data-open-legal') === 'terms' ? 'terms' : 'privacy';
        openLegalModal(kind);
      });
    });
  }

  function renderPrivacyPolicyMarkup() {
    return `
      <div class="legal-callout-info">
        <strong>Plain-English Summary:</strong> AvGas Map does not sell your data, does not run ad trackers or analytics pixels, and never sends your device GPS coordinates to our servers. Creating an account is completely optional.
      </div>

      <section class="legal-section">
        <h2>1. Who We Are &amp; Scope</h2>
        <p>This Privacy Policy explains how <strong>AvGas Map</strong> (<code>https://avgas-map.com</code>) collects, uses, stores, and protects information when you browse airport fuel prices, plan fuel stops, or create an optional Pilot Account.</p>
      </section>

      <section class="legal-section">
        <h2>2. Information We Collect</h2>
        <ul>
          <li><strong>Optional Account Information:</strong> Browsing, searching, and route planning require no account. If you register, we store your email address, a salted cryptographic password hash (never plaintext), verification status, and synced preferences (home airport, priority fuel grade, service mode, minimum runway, units, scan radius, sort order, display toggles, and default aircraft performance profile).</li>
          <li><strong>Community Fuel Reports, FBO Comments, Confirmations &amp; Feedback:</strong> When you report or confirm a fuel price, post an FBO comment, or submit feedback, we store the airport identifier, FBO name, fuel grade/price or comment text, timestamp, optional contact email, and link submissions to your account (without displaying your email address publicly).</li>
          <li><strong>Device Location (On-Device Only):</strong> When you tap <em>Locate Me</em>, your browser requests GPS/location permission solely to center the map and optional scan ring near you. <strong>Your GPS coordinates stay strictly on your device and are never transmitted to or stored on our servers.</strong></li>
          <li><strong>Server Security &amp; Access Logs:</strong> Our servers automatically record IP addresses (including proxy headers from Cloudflare), timestamps, requested paths, HTTP status codes, and anti-abuse rate-limit counters strictly to prevent spam, secure logins, and diagnose service errors.</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>3. Cookies &amp; Browser Storage</h2>
        <ul>
          <li><strong>Essential Session Cookie Only:</strong> When signed in, we set a single strictly necessary <code>HttpOnly</code>, <code>Secure</code>, <code>SameSite=Lax</code> session cookie to authenticate your requests. We do not use advertising cookies, cross-site trackers, or third-party analytics.</li>
          <li><strong>Local Storage &amp; Offline Cache:</strong> Your browser stores your last map position, scan ring radius, aircraft inputs, filter preferences, and Progressive Web App offline cache locally on your device for fast ramp loading. You may clear this data at any time through your browser settings.</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>4. How We Use Information</h2>
        <ul>
          <li>Provide airport fuel comparisons, route economics, and cross-device preference synchronization.</li>
          <li>Send strictly transactional emails (6-digit email verification codes, password reset codes, and replies to feedback you submit) — never marketing blasts or newsletters.</li>
          <li>Maintain fuel price accuracy, enforce community confirmation rules, and protect the platform from scraping or abuse.</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>5. Data Sharing &amp; Third-Party Services</h2>
        <p><strong>We never sell, rent, or trade your personal information.</strong> Limited technical data is processed by infrastructure needed to deliver the app:</p>
        <ul>
          <li><strong>Network &amp; Email Delivery:</strong> Web traffic passes through Cloudflare for TLS/DDoS protection; transactional verification emails are delivered via our configured SMTP provider.</li>
          <li><strong>Map Tiles, Weather &amp; External Links:</strong> Map imagery, VFR sectionals, and NEXRAD weather overlays load from third-party providers (such as OpenStreetMap/Carto/Esri, FAA chart tiles, and Iowa Environmental Mesonet) which receive standard browser HTTP requests (IP address and user-agent). Clicking external airport or FBO links leaves AvGas Map under those sites' own policies.</li>
          <li><strong>Legal Compliance:</strong> We may disclose records only if strictly required by applicable law or valid legal process.</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>6. Data Retention &amp; Your Privacy Rights</h2>
        <ul>
          <li><strong>Self-Service Account Deletion:</strong> You may permanently delete your account at any time under <strong>Pilot Profile → Delete</strong>. Deletion immediately removes your email address, password hash, and saved preferences. Past community fuel entries remain anonymized (unlinked from your email or identity) to preserve historical fuel trends.</li>
          <li><strong>Automatic Expiration:</strong> Active pilot price reports expire automatically after their 14-day retention window; aggregated daily price history contains no personal identifiers.</li>
          <li><strong>Access, Correction &amp; Regional Rights (CCPA/CPRA, GDPR):</strong> Regardless of where you live, you may access, update, or delete your account data directly inside your profile or contact us via the in-app <strong>Help &amp; Feedback</strong> form.</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>7. Security, Children &amp; Policy Changes</h2>
        <p>All connections are encrypted over HTTPS/TLS, passwords are stored using salted cryptographic hashing, and account mutations enforce same-origin CSRF checks. AvGas Map is intended for pilots and aviation enthusiasts aged 13 and older (16+ in the EEA) and is not directed to children. We may update this policy from time to time and will revise the effective date above when material changes are made.</p>
      </section>
    `;
  }

  function renderTermsMarkup() {
    return `
      <div class="legal-callout-warn">
        <strong>⚠️ CRITICAL AVIATION SAFETY DISCLAIMER — NOT FOR NAVIGATION</strong>
        <p>AvGas Map is a supplemental, informational cost-comparison tool only. It is <strong>NOT</strong> an FAA-approved flight planning, navigation, dispatch, or weather briefing source. Under <strong>14 CFR § 91.103</strong>, the Pilot in Command (PIC) is solely responsible for preflight action, fuel calculations, reserves, aircraft performance, runway suitability, NOTAMs, TFRs, official weather, and verifying actual fuel availability, grade, operating hours, fees, and current pump prices directly with the airport or FBO prior to flight.</p>
      </div>

      <section class="legal-section">
        <h2>1. Acceptance of Terms</h2>
        <p>By accessing or using <strong>AvGas Map</strong> (<code>https://avgas-map.com</code>), you agree to be bound by these Terms &amp; Conditions and our Privacy Policy. If you do not agree, please discontinue use of the service.</p>
      </section>

      <section class="legal-section">
        <h2>2. Data Accuracy &amp; "As-Is" Disclaimer</h2>
        <ul>
          <li><strong>Informational Estimates Only:</strong> Fuel prices, FBO contact details, airport/runway metadata, NEXRAD overlays, effective price per gallon, detour burn, net savings, and route stop recommendations are estimates compiled from public FAA 28-day NASR datasets, periodic automated feeds, FBO updates, and community pilot submissions.</li>
          <li><strong>No Guarantee of Availability or Price:</strong> Pump prices change without notice, self-serve pumps may be out of service, FBOs may assess ramp/facility/after-hours fees not reflected in fuel prices, and fuel grades (e.g., 100LL, 94UL, 100UL, 100R, Mogas, Jet-A) must always be confirmed directly on-field.</li>
          <li><strong>No Warranties:</strong> The service is provided <strong>"AS IS" and "AS AVAILABLE"</strong> without warranties of any kind, express or implied, including merchantability, fitness for a particular purpose, accuracy, completeness, or uninterrupted availability.</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>3. Pilot Accounts &amp; Community Contributions</h2>
        <ul>
          <li><strong>Account Responsibility:</strong> You are responsible for safeguarding your login credentials and for all activity under your account.</li>
          <li><strong>Good-Faith Reporting:</strong> Price reports and confirmations must reflect genuine, recent observations. Submissions may be held for peer confirmation, modified, or removed at our discretion to maintain community data integrity.</li>
          <li><strong>License to Contributions:</strong> By submitting a fuel price report, confirmation, or feedback, you grant AvGas Map a non-exclusive, worldwide, royalty-free, perpetual license to display, aggregate, and retain anonymized pricing records for the aviation community (including after account deletion).</li>
        </ul>
      </section>

      <section class="legal-section">
        <h2>4. Acceptable Use &amp; Prohibited Conduct</h2>
        <p>You agree not to:</p>
        <ul>
          <li>Use automated scrapers, bots, crawlers, or bulk-harvesting scripts against AvGas Map or its APIs.</li>
          <li>Bypass rate limits, authentication checks, or security controls, or attempt unauthorized access to administrative endpoints.</li>
          <li>Submit deliberately false, misleading, or spam fuel prices, or impersonate an FBO or airport authority.</li>
          <li>Disrupt, overload, or interfere with the availability or integrity of the service.</li>
        </ul>
        <p>We reserve the right to rate-limit, suspend, or terminate access for any account or IP address that violates these Terms.</p>
      </section>

      <section class="legal-section">
        <h2>5. Third-Party Services, Links &amp; Trademarks</h2>
        <p>AvGas Map displays third-party map/weather tiles and provides outbound links to FBO websites and external airport directories for convenience. We do not control, endorse, or assume responsibility for third-party content, availability, or pricing. Airport names, FBO names, and fuel brand marks belong to their respective owners.</p>
      </section>

      <section class="legal-section">
        <h2>6. Limitation of Liability &amp; Indemnification</h2>
        <p>To the maximum extent permitted by law, AvGas Map and its operator shall not be liable for any direct, indirect, incidental, special, consequential, or punitive damages — including flight delays, diversions, fuel exhaustion, unexpected FBO/ramp fees, lost savings, equipment damage, or personal injury — arising out of or related to your use of or reliance on the service. You agree to indemnify and hold harmless AvGas Map and its operator from any claims or liabilities resulting from your misuse of the service or breach of these Terms.</p>
      </section>

      <section class="legal-section">
        <h2>7. Service Changes &amp; Governing Law</h2>
        <p>We may modify, suspend, or discontinue any feature or update these Terms at any time. Continued use after an update constitutes acceptance of the revised Terms. These Terms are governed by the laws of the State of California, United States, without regard to conflict-of-law principles.</p>
      </section>
    `;
  }

  function openLegalModal(initialTab = 'privacy') {
    const dlg = document.getElementById('legal-modal-dialog');
    if (!dlg) return;
    let activeTab = initialTab === 'terms' ? 'terms' : 'privacy';

    const renderContent = () => {
      const isTerms = activeTab === 'terms';
      dlg.innerHTML = `
        <div class="legal-dialog-surface">
          <div class="modal-header">
            <div class="modal-title-wrap">
              <h1 id="legal-modal-title" class="legal-dialog-title">${isTerms ? '📜 Terms &amp; Conditions' : '🔒 Privacy Policy'}</h1>
              <div class="modal-subtitle">AvGas Map (avgas-map.com) • Effective December 31, 2026</div>
            </div>
            <form method="dialog" class="legal-dialog-footer-form">
              <button type="submit" class="modal-close-btn" value="close" aria-label="Close legal dialog">&times;</button>
            </form>
          </div>
          <div class="legal-dialog-tabs-wrap">
            <div class="auth-tabs" role="tablist" aria-label="Legal documents">
              <button type="button" class="auth-tab-btn${!isTerms ? ' active' : ''}" id="legal-tab-privacy" role="tab" aria-selected="${!isTerms ? 'true' : 'false'}">🔒 Privacy Policy</button>
              <button type="button" class="auth-tab-btn${isTerms ? ' active' : ''}" id="legal-tab-terms" role="tab" aria-selected="${isTerms ? 'true' : 'false'}">📜 Terms &amp; Conditions</button>
            </div>
          </div>
          <div class="legal-doc-body" id="legal-doc-body" tabindex="0">
            ${isTerms ? renderTermsMarkup() : renderPrivacyPolicyMarkup()}
          </div>
          <div class="modal-footer">
            <button type="button" class="auth-link-btn" id="btn-legal-contact">💬 Questions or Data Request</button>
            <form method="dialog" class="legal-dialog-footer-form">
              <button type="submit" class="btn-hud btn-hud-primary" value="close" autofocus>Close</button>
            </form>
          </div>
        </div>
      `;

      document.getElementById('legal-tab-privacy')?.addEventListener('click', () => {
        if (activeTab === 'privacy') return;
        activeTab = 'privacy';
        renderContent();
        const body = document.getElementById('legal-doc-body');
        if (body) body.scrollTop = 0;
      });
      document.getElementById('legal-tab-terms')?.addEventListener('click', () => {
        if (activeTab === 'terms') return;
        activeTab = 'terms';
        renderContent();
        const body = document.getElementById('legal-doc-body');
        if (body) body.scrollTop = 0;
      });
      document.getElementById('btn-legal-contact')?.addEventListener('click', () => {
        closeLegalModal();
        closeAuthModal();
        document.getElementById('data-source-modal-backdrop')?.classList.remove('open');
        openShortcutsModal('feedback');
      });
    };

    renderContent();

    if (!legalDialogFallbackBound) {
      legalDialogFallbackBound = true;
      bindDialogLightDismiss(dlg);
    }

    if (!dlg.open) {
      if (typeof dlg.showModal === 'function') {
        dlg.showModal();
      } else {
        dlg.setAttribute('open', '');
      }
    }
    const body = document.getElementById('legal-doc-body');
    if (body) body.scrollTop = 0;
  }

  // --- Help, Keyboard Shortcuts & Feedback Modal (?) ---
  function openShortcutsModal(initialTab = 'shortcuts') {
    const backdrop = document.getElementById('shortcuts-modal-backdrop');
    if (!backdrop) return;
    const activeTab = initialTab === 'feedback' ? 'feedback' : 'shortcuts';
    const prefillIcao = (STATE.selectedAirport && STATE.selectedAirport.icao) ? String(STATE.selectedAirport.icao).toUpperCase() : '';
    const prefillEmail = (STATE.authUser && STATE.authUser.email) ? String(STATE.authUser.email) : '';
    const rows = [
      ['/', 'Focus Airport Search'],
      ['R', 'Toggle Optional Scan Ring'],
      ['U', 'Toggle Distance Units (NM / mi)'],
      ['L', 'Collapse / Expand Left Panel'],
      ['T', 'Toggle Price Tiers Legend'],
      ['W', 'Toggle Live NEXRAD Weather'],
      ['M', 'Toggle Distance Scale Bar'],
      ['B', 'Snap Scan Ring to Home Base'],
      ['P', 'Plan Optimal Route (A→B)'],
      ['X', 'Clear Active Route'],
      ['?', 'Open Help & Feedback'],
      ['Esc', 'Close Inspector / Modals']
    ];
    backdrop.innerHTML = `
      <div class="modal-card" style="max-width:490px;">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h2>✈️ Help &amp; Feedback</h2>
            <div class="modal-subtitle">Keyboard shortcuts, bug reports &amp; feature requests</div>
          </div>
          <button type="button" class="modal-close-btn" id="sc-modal-close" aria-label="Close">&times;</button>
        </div>
        <div class="modal-body">
          <div class="auth-tabs" id="help-mode-tabs">
            <button type="button" class="auth-tab-btn${activeTab === 'shortcuts' ? ' active' : ''}" id="help-tab-shortcuts" aria-pressed="${activeTab === 'shortcuts' ? 'true' : 'false'}">⌨️ Shortcuts</button>
            <button type="button" class="auth-tab-btn${activeTab === 'feedback' ? ' active' : ''}" id="help-tab-feedback" aria-pressed="${activeTab === 'feedback' ? 'true' : 'false'}">💬 Send Feedback</button>
          </div>

          <div id="help-pane-shortcuts" style="display:${activeTab === 'shortcuts' ? 'block' : 'none'};">
            <div class="shortcuts-grid">
              ${rows.map(([k, desc]) => `<div class="shortcut-row"><span>${escHtml(desc)}</span><span class="shortcut-key">${escHtml(k)}</span></div>`).join('')}
            </div>
            <div class="help-feedback-cta">
              <span>Spot a bug, bad airport info, or have an idea?</span>
              <button type="button" class="auth-link-btn" id="btn-sc-goto-feedback">Send Feedback →</button>
            </div>
          </div>

          <form id="help-pane-feedback" class="auth-step-form" style="display:${activeTab === 'feedback' ? 'flex' : 'none'};">
            <div id="feedback-status-banner" class="auth-status-banner" style="display:none;" role="status" aria-live="polite"></div>

            <div class="feedback-row-2col">
              <div class="feedback-field">
                <label class="pilot-report-label" for="feedback-category">Topic</label>
                <select id="feedback-category" class="hud-select auth-text-input">
                  <option value="bug">🐛 Bug Report</option>
                  <option value="feature">💡 Feature Idea</option>
                  <option value="data">⛽ Airport / Data Issue</option>
                  <option value="general" selected>💬 General Feedback</option>
                </select>
              </div>
              <div class="feedback-field">
                <label class="pilot-report-label" for="feedback-icao">Airport (Optional)</label>
                <input type="text" id="feedback-icao" class="auth-text-input" maxlength="6" spellcheck="false" placeholder="e.g. KSQL" value="${escHtml(prefillIcao)}" />
              </div>
            </div>

            <div class="feedback-field">
              <div class="feedback-label-row">
                <label class="pilot-report-label" for="feedback-message">Message</label>
                <span class="feedback-char-count" id="feedback-char-count">0 / 2,000</span>
              </div>
              <textarea id="feedback-message" class="auth-text-input feedback-textarea" rows="4" required minlength="5" maxlength="2000" placeholder="Tell us what's broken, missing, or could be better..."></textarea>
            </div>

            <div class="feedback-field">
              <label class="pilot-report-label" for="feedback-email">Your Email (Optional — for a reply)</label>
              <input type="email" id="feedback-email" class="auth-text-input" maxlength="254" autocomplete="email" spellcheck="false" placeholder="pilot@example.com" value="${escHtml(prefillEmail)}" />
            </div>

            <input type="text" id="feedback-website" name="website" tabindex="-1" style="position:absolute;left:-9999px;" aria-hidden="true" />
            <div id="feedback-turnstile-slot" class="turnstile-slot"></div>
            <button type="submit" class="btn-hud btn-hud-primary" id="btn-feedback-submit" style="width:100%;">📨 Send Feedback</button>
          </form>
        </div>
        <div class="modal-footer" style="justify-content:flex-end;">
          <button type="button" class="btn-hud btn-hud-primary" id="sc-modal-done">Done</button>
        </div>
      </div>
    `;
    backdrop.classList.add('open');
    const closeSc = () => {
      backdrop.classList.remove('open');
      cleanupTurnstileWidget('feedback');
    };
    document.getElementById('sc-modal-close')?.addEventListener('click', closeSc);
    document.getElementById('sc-modal-done')?.addEventListener('click', closeSc);
    backdrop.onclick = (e) => { if (e.target === backdrop) closeSc(); };

    const tabShortcuts = document.getElementById('help-tab-shortcuts');
    const tabFeedback = document.getElementById('help-tab-feedback');
    const paneShortcuts = document.getElementById('help-pane-shortcuts');
    const paneFeedback = document.getElementById('help-pane-feedback');
    const fbBanner = document.getElementById('feedback-status-banner');
    const fbMsg = document.getElementById('feedback-message');
    const fbCount = document.getElementById('feedback-char-count');

    const setFbBanner = (msg, kind = 'info') => {
      if (!fbBanner) return;
      fbBanner.style.display = msg ? 'block' : 'none';
      fbBanner.className = `auth-status-banner is-${kind}`;
      fbBanner.textContent = msg || '';
    };

    const switchTab = (tab) => {
      const isFb = tab === 'feedback';
      if (paneShortcuts) paneShortcuts.style.display = isFb ? 'none' : 'block';
      if (paneFeedback) paneFeedback.style.display = isFb ? 'flex' : 'none';
      tabShortcuts?.classList.toggle('active', !isFb);
      tabShortcuts?.setAttribute('aria-pressed', isFb ? 'false' : 'true');
      tabFeedback?.classList.toggle('active', isFb);
      tabFeedback?.setAttribute('aria-pressed', isFb ? 'true' : 'false');
      if (isFb) {
        ensureTurnstileWidget('feedback');
        setTimeout(() => fbMsg?.focus(), 20);
      }
    };

    tabShortcuts?.addEventListener('click', () => switchTab('shortcuts'));
    tabFeedback?.addEventListener('click', () => switchTab('feedback'));
    document.getElementById('btn-sc-goto-feedback')?.addEventListener('click', () => switchTab('feedback'));

    if (fbMsg && fbCount) {
      fbMsg.addEventListener('input', () => {
        fbCount.textContent = `${fbMsg.value.length.toLocaleString()} / 2,000`;
      });
    }

    if (activeTab === 'feedback') {
      ensureTurnstileWidget('feedback');
      setTimeout(() => fbMsg?.focus(), 20);
    }

    paneFeedback?.addEventListener('submit', async (e) => {
      e.preventDefault();
      setFbBanner('');
      const submitBtn = document.getElementById('btn-feedback-submit');
      const category = document.getElementById('feedback-category')?.value || 'general';
      const airportIcao = (document.getElementById('feedback-icao')?.value || '').trim().toUpperCase();
      const message = (fbMsg?.value || '').trim();
      const contactEmail = (document.getElementById('feedback-email')?.value || '').trim();
      const honeypot = document.getElementById('feedback-website')?.value || '';

      if (message.length < 5) {
        setFbBanner('Please enter at least 5 characters.', 'error');
        fbMsg?.focus();
        return;
      }

      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '⏳ Sending...';
      }
      let tokenSubmitted = false;
      try {
        let turnstileToken = '';
        if (isTurnstileConfigured()) {
          const check = await waitForTurnstileToken('feedback');
          turnstileToken = check.token;
          if (!turnstileToken) {
            if (check.needsInteraction) {
              setFbBanner('Please complete the verification check below and try again.', 'warn');
            } else {
              setFbBanner('Verification could not complete. Please wait a moment and try again.', 'warn');
            }
            return;
          }
        }
        const body = {
          category,
          airport_icao: airportIcao,
          message,
          contact_email: contactEmail,
          page_context: `fuel=${STATE.selectedFuelType || 'all'} zoom=${map ? Math.round(map.getZoom()) : ''}`,
          website: honeypot
        };
        if (turnstileToken) {
          body['cf-turnstile-response'] = turnstileToken;
          tokenSubmitted = true;
        }
        const res = await fetch('/api/feedback', {
          method: 'POST',
          credentials: 'same-origin',
          headers: {
            'Content-Type': 'application/json',
            'X-Requested-With': 'XMLHttpRequest'
          },
          body: JSON.stringify(body)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setFbBanner(data.message || 'Could not submit feedback. Please try again.', 'error');
          return;
        }
        if (fbMsg) fbMsg.value = '';
        if (fbCount) fbCount.textContent = '0 / 2,000';
        setFbBanner('✅ Thanks! Your feedback has been sent.', 'success');
        showToast('✅ Feedback sent — thank you!');
      } catch (err) {
        setFbBanner(`Network error: ${err.message}`, 'error');
      } finally {
        if (submitBtn && submitBtn.isConnected) {
          submitBtn.disabled = false;
          submitBtn.textContent = '📨 Send Feedback';
        }
        if (tokenSubmitted && isTurnstileConfigured()) {
          resetTurnstileWidget('feedback');
        }
      }
    });
  }

  function showToast(msg) {
    const c = document.getElementById('toast-container');
    if (!c) return;
    const t = document.createElement('div');
    t.className = 'hud-toast';
    t.textContent = msg;
    c.appendChild(t);
    setTimeout(() => {
      t.style.opacity = '0';
      t.style.transition = 'opacity 0.25s ease';
      setTimeout(() => t.remove(), 260);
    }, 2900);
  }

  // --- Mobile Drawer Architecture, Menu Drawer & Filter Badge ---
  function updateMobileFilterBadge() {
    let activeCount = 0;
    if (STATE.selectedFuelType && STATE.selectedFuelType !== 'all') activeCount += 1;
    if (STATE.selectedService && STATE.selectedService !== 'any') activeCount += 1;
    if (STATE.selectedProgram && STATE.selectedProgram !== 'all') activeCount += 1;
    if (STATE.minRunwayFilter && STATE.minRunwayFilter !== '0') activeCount += 1;
    if (STATE.freshOnly) activeCount += 1;
    const badge = document.getElementById('mobile-filters-badge');
    if (badge) {
      badge.textContent = String(activeCount);
      badge.style.display = activeCount > 0 ? 'inline-flex' : 'none';
    }
  }

  function updateMobileMenuUI() {
    const ac = STATE.aircraft || DEFAULT_AIRCRAFT;
    const planesSub = document.getElementById('mobile-menu-airplanes-sub');
    if (planesSub) {
      const countSuffix = Array.isArray(STATE.airplanes) && STATE.airplanes.length > 1
        ? ` (${STATE.airplanes.length} saved)`
        : '';
      planesSub.textContent = `${ac.name || 'My Airplane'} • ${formatAirplaneFuelLabel(ac.fuelType)}${countSuffix}`;
    }

    const accIcon = document.getElementById('mobile-menu-account-icon');
    const accTitle = document.getElementById('mobile-menu-account-title');
    const accSub = document.getElementById('mobile-menu-account-sub');
    const adminRow = document.getElementById('mobile-menu-admin-fbos');
    const user = STATE.authUser;
    if (user && user.email) {
      if (accIcon) accIcon.textContent = user.is_admin ? '🛡️' : '🧑‍✈️';
      if (accTitle) accTitle.textContent = user.email;
      if (accSub) accSub.textContent = 'Profile, synced airplanes & activity';
    } else {
      if (accIcon) accIcon.textContent = '👤';
      if (accTitle) accTitle.textContent = 'Sign In / Account';
      if (accSub) accSub.textContent = 'Sync airplanes & report fuel prices';
    }
    if (adminRow) {
      const isAdmin = Boolean(user && user.is_admin);
      adminRow.style.display = isAdmin ? 'flex' : 'none';
      if (isAdmin) {
        adminRow.setAttribute('href', '/admin/fbos');
      } else {
        adminRow.setAttribute('href', '#');
      }
    }

    const ringSub = document.getElementById('mobile-menu-ring-sub');
    const ringBadge = document.getElementById('mobile-menu-ring-badge');
    if (ringSub) {
      ringSub.textContent = `${STATE.ringEnabled ? 'ON' : 'OFF'} • ${STATE.radiusValue} ${STATE.radiusUnit}`;
    }
    if (ringBadge) {
      ringBadge.textContent = STATE.ringEnabled ? 'ON' : 'OFF';
      ringBadge.classList.toggle('is-on', Boolean(STATE.ringEnabled));
      ringBadge.classList.toggle('is-off', !STATE.ringEnabled);
    }

    const unitsSub = document.getElementById('mobile-menu-units-sub');
    const unitsBadge = document.getElementById('mobile-menu-units-badge');
    if (unitsSub) {
      unitsSub.textContent = isStatuteUnits() ? 'Statute (mi / mph)' : 'Nautical (NM / kts)';
    }
    if (unitsBadge) {
      unitsBadge.textContent = isStatuteUnits() ? 'mi / mph' : 'NM / kts';
    }

    const currencySub = document.getElementById('mobile-menu-currency-sub');
    const currencyBadge = document.getElementById('mobile-menu-currency-badge');
    if (currencySub) {
      currencySub.textContent = isCadLitreDisplay()
        ? `Canadian (CA$ / L · 1 USD = ${getUsdCadRate().toFixed(2)} CAD)`
        : 'US Dollars (US$ / gal)';
    }
    if (currencyBadge) {
      currencyBadge.textContent = isCadLitreDisplay() ? 'CA$/L' : 'US$/gal';
    }

    const privateSub = document.getElementById('mobile-menu-private-sub');
    const privateBadge = document.getElementById('mobile-menu-private-badge');
    if (privateSub) {
      privateSub.textContent = STATE.showPrivateFueledOnMap
        ? 'Showing purple dots on map (zoom ≥ 8)'
        : 'Hidden from map';
    }
    if (privateBadge) {
      privateBadge.textContent = STATE.showPrivateFueledOnMap ? 'ON' : 'OFF';
      privateBadge.classList.toggle('is-on', STATE.showPrivateFueledOnMap);
      privateBadge.classList.toggle('is-off', !STATE.showPrivateFueledOnMap);
    }

    const whatIfSub = document.getElementById('mobile-menu-whatif-sub');
    const whatIfBadge = document.getElementById('mobile-menu-whatif-badge');
    const whatIfAuthed = isAuthenticatedPilot();
    const whatIfActive = whatIfAuthed && STATE.whatIfMode;
    if (whatIfSub) {
      const ovCount = Object.keys(STATE.whatIfPrices).length;
      whatIfSub.textContent = !whatIfAuthed
        ? 'Sign in required to simulate prices'
        : (whatIfActive
          ? `ON • ${ovCount === 1 ? '1 simulated price' : `${ovCount} simulated prices`}`
          : 'Test custom prices & break-even');
    }
    if (whatIfBadge) {
      whatIfBadge.textContent = !whatIfAuthed ? '🔒' : (whatIfActive ? 'ON' : 'OFF');
      whatIfBadge.classList.toggle('is-on', whatIfActive);
      whatIfBadge.classList.toggle('is-off', !whatIfActive);
    }
  }

  function setupMobileInterface() {
    const backdrop = document.getElementById('mobile-drawer-backdrop');
    const topNav = document.getElementById('top-nav');
    const mapWrapper = document.getElementById('map-wrapper');
    const navControls = document.getElementById('nav-controls');
    const taskRail = document.getElementById('task-rail');
    const legendHud = document.getElementById('fuel-legend-hud');
    const mobileMenuDrawer = document.getElementById('mobile-menu-drawer');

    const btnNearby = document.getElementById('mobile-btn-nearby');
    const btnRoute = document.getElementById('mobile-btn-route');
    const btnFilters = document.getElementById('mobile-btn-filters');
    const btnRing = document.getElementById('mobile-btn-ring');
    const btnLegend = document.getElementById('mobile-btn-legend');
    const btnMenu = document.getElementById('mobile-btn-menu');

    function syncNavPlacement() {
      if (window.innerWidth <= 860) {
        if (navControls && mapWrapper && navControls.parentElement !== mapWrapper) {
          navControls.classList.add('mobile-drawer');
          mapWrapper.appendChild(navControls);
        }
      } else if (navControls && topNav && navControls.parentElement !== topNav) {
        navControls.classList.remove('mobile-drawer', 'mobile-open');
        topNav.appendChild(navControls);
      }
    }
    syncNavPlacement();

    function closeAllDrawers() {
      taskRail?.classList.remove('mobile-open');
      navControls?.classList.remove('mobile-open');
      legendHud?.classList.remove('mobile-open');
      mobileMenuDrawer?.classList.remove('mobile-open');
      backdrop?.classList.remove('active');
      [btnNearby, btnRoute, btnFilters, btnLegend, btnMenu].forEach(b => b?.classList.remove('active-tab'));
    }
    window.closeAllMobileDrawers = closeAllDrawers;

    function openDrawer(el, triggerBtn) {
      if (!el) return;
      syncNavPlacement();
      const alreadyOpen = el.classList.contains('mobile-open') && (!triggerBtn || triggerBtn.classList.contains('active-tab'));
      closeAllDrawers();
      closeInspector();
      if (!alreadyOpen) {
        el.classList.add('mobile-open');
        triggerBtn?.classList.add('active-tab');
        if (backdrop && el !== legendHud) backdrop.classList.add('active');
      }
    }

    btnMenu?.addEventListener('click', (e) => {
      e.stopPropagation();
      const alreadyOpen = mobileMenuDrawer?.classList.contains('mobile-open');
      closeAllDrawers();
      closeInspector();
      if (!alreadyOpen && mobileMenuDrawer) {
        updateMobileMenuUI();
        mobileMenuDrawer.classList.add('mobile-open');
        btnMenu.classList.add('active-tab');
        backdrop?.classList.add('active');
      }
    });

    btnNearby?.addEventListener('click', (e) => {
      e.stopPropagation();
      const sameOpen = taskRail?.classList.contains('mobile-open') && STATE.activeRailTab === 'nearby';
      if (sameOpen) { closeAllDrawers(); return; }
      setActiveRailTab('nearby');
      closeAllDrawers();
      closeInspector();
      taskRail?.classList.add('mobile-open');
      btnNearby.classList.add('active-tab');
      backdrop?.classList.add('active');
    });

    btnRoute?.addEventListener('click', (e) => {
      e.stopPropagation();
      const sameOpen = taskRail?.classList.contains('mobile-open') && STATE.activeRailTab === 'route';
      if (sameOpen) { closeAllDrawers(); return; }
      setActiveRailTab('route');
      closeAllDrawers();
      closeInspector();
      taskRail?.classList.add('mobile-open');
      btnRoute.classList.add('active-tab');
      backdrop?.classList.add('active');
    });

    btnFilters?.addEventListener('click', (e) => { e.stopPropagation(); openDrawer(navControls, btnFilters); });
    btnLegend?.addEventListener('click', (e) => { e.stopPropagation(); openDrawer(legendHud, btnLegend); });
    btnRing?.addEventListener('click', (e) => {
      e.stopPropagation();
      STATE.ringEnabled = !STATE.ringEnabled;
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
      showToast(STATE.ringEnabled ? '📡 Scan Ring ON' : '🗺️ Viewport Mode (Ring OFF)');
    });

    document.getElementById('mobile-menu-airplanes')?.addEventListener('click', () => {
      closeAllDrawers();
      openAirplaneEditorDialog(STATE.activeAirplaneId);
    });
    document.getElementById('mobile-menu-account')?.addEventListener('click', () => {
      closeAllDrawers();
      openAuthModal();
    });
    document.getElementById('mobile-menu-ring')?.addEventListener('click', () => {
      STATE.ringEnabled = !STATE.ringEnabled;
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
      updateMobileMenuUI();
      showToast(STATE.ringEnabled ? '📡 Scan Ring ON' : '🗺️ Viewport Mode (Ring OFF)');
    });
    document.getElementById('mobile-menu-units')?.addEventListener('click', () => {
      setUnitSystem(isStatuteUnits() ? 'NM' : 'mi', { announce: true });
      updateMobileMenuUI();
    });
    document.getElementById('mobile-menu-currency')?.addEventListener('click', () => {
      setPriceDisplay(isCadLitreDisplay() ? 'usd_gal' : 'cad_l', { announce: true });
      updateMobileMenuUI();
    });
    document.getElementById('mobile-menu-private')?.addEventListener('click', async () => {
      await setPrivateAirportsOnMap(!STATE.showPrivateFueledOnMap, { announce: true });
    });
    document.getElementById('mobile-menu-whatif')?.addEventListener('click', () => {
      const enabling = !STATE.whatIfMode;
      closeAllDrawers();
      setWhatIfMode(enabling, { announce: true });
    });
    document.getElementById('mobile-menu-settings')?.addEventListener('click', () => {
      closeAllDrawers();
      openDataSourceModal();
    });
    document.getElementById('mobile-menu-help')?.addEventListener('click', () => {
      closeAllDrawers();
      openShortcutsModal('shortcuts');
    });

    document.getElementById('btn-close-mobile-menu')?.addEventListener('click', closeAllDrawers);
    document.getElementById('btn-close-mobile-filters')?.addEventListener('click', closeAllDrawers);
    document.getElementById('btn-close-mobile-rail')?.addEventListener('click', closeAllDrawers);
    document.getElementById('btn-close-mobile-inspector')?.addEventListener('click', closeInspector);
    backdrop?.addEventListener('click', () => { closeAllDrawers(); closeInspector(); });

    window.addEventListener('resize', () => {
      syncNavPlacement();
      setMobileRouteInputsCollapsed(STATE.routeInputsCollapsed);
      if (window.innerWidth > 860) closeAllDrawers();
    });

    updateMobileMenuUI();
    updateMobileFilterBadge();
  }

  // --- Controls, Filters & Keyboard Wiring ---
  function setupControls() {
    setupMobileInterface();
    setupAircraftProfilesUI();

    // What-If Sandbox Top Banner Controls (Phase E v4.8.0)
    const applyWhatIfMissionParam = () => {
      const buyEl = document.getElementById('whatif-buy-gal');
      const opEl = document.getElementById('whatif-op-cost');
      if (buyEl) {
        const rawBuy = Number(buyEl.value);
        if (Number.isFinite(rawBuy) && rawBuy >= 1) {
          STATE.aircraft.buyGal = Math.round(rawBuy);
          const activePlane = getActiveAirplane();
          if (activePlane) activePlane.buyGal = STATE.aircraft.buyGal;
        }
      }
      if (opEl) {
        const rawOp = Number(opEl.value);
        if (Number.isFinite(rawOp) && rawOp >= 0) {
          STATE.aircraft.opCostPerHr = Math.round(rawOp);
          const activePlane = getActiveAirplane();
          if (activePlane) activePlane.opCostPerHr = STATE.aircraft.opCostPerHr;
        }
      }
      const nearbySumEl = document.getElementById('nearby-airplane-summary');
      if (nearbySumEl && STATE.aircraft) {
        nearbySumEl.textContent = `${STATE.aircraft.name} • ${formatAirplaneFuelLabel(STATE.aircraft.fuelType)} • ${STATE.aircraft.buyGal}g buy`;
      }
      refreshAllViews();
      if (STATE.selectedAirport) {
        updateInspectorWhatIfLiveUI(STATE.selectedAirport);
      }
    };
    document.getElementById('whatif-buy-gal')?.addEventListener('input', applyWhatIfMissionParam);
    document.getElementById('whatif-buy-gal')?.addEventListener('change', applyWhatIfMissionParam);
    document.getElementById('whatif-op-cost')?.addEventListener('input', applyWhatIfMissionParam);
    document.getElementById('whatif-op-cost')?.addEventListener('change', applyWhatIfMissionParam);
    document.getElementById('btn-whatif-reset')?.addEventListener('click', () => resetAllWhatIfPrices());
    document.getElementById('btn-whatif-exit')?.addEventListener('click', () => setWhatIfMode(false));
    syncWhatIfBannerUI();

    // Autocompletes
    bindAirportAutocomplete('airport-search', 'search-dropdown', (apt) => {
      document.getElementById('airport-search').value = '';
      map.flyTo([apt.lat, apt.lon], Math.max(map.getZoom(), 10), { duration: 0.7 });
      inspectAirport(apt);
    });
    bindAirportAutocomplete('origin-airport-input', 'origin-search-dropdown', (apt) => {
      setOriginAirport(apt, { minZoom: 9 });
    });
    bindAirportAutocomplete('route-origin-input', 'route-origin-dropdown', (apt) => {
      setOriginAirport(apt, { recenterRing: false, panMap: true });
    });
    bindAirportAutocomplete('destination-airport-input', 'destination-search-dropdown', (apt, meta) => {
      setDestinationAirport(apt);
      if (meta && meta.fromEnter) {
        syncTypedRouteEndpoints();
        if (STATE.originAirport) planFuelRoute(0);
      }
    });

    document.getElementById('btn-clear-origin')?.addEventListener('click', () => clearOriginAirport());
    document.getElementById('btn-clear-route-origin')?.addEventListener('click', () => clearOriginAirport());
    document.getElementById('btn-clear-destination')?.addEventListener('click', clearDestinationAirport);
    bindRouteWaypointInput();

    // If the user clears the Home Base text box manually via Backspace/Delete, immediately reset Origin & Inspector
    ['origin-airport-input', 'route-origin-input'].forEach(inputId => {
      document.getElementById(inputId)?.addEventListener('input', function () {
        if (!this.value.trim() && STATE.originAirport) {
          clearOriginAirport({ silent: true });
        }
      });
    });

    // Rail Tabs & Collapse
    document.querySelectorAll('[data-rail-tab]').forEach(btn => {
      btn.addEventListener('click', () => setActiveRailTab(btn.getAttribute('data-rail-tab')));
    });
    document.getElementById('btn-rail-collapse')?.addEventListener('click', () => setRailCollapsed(true));
    document.getElementById('btn-rail-expand')?.addEventListener('click', () => setRailCollapsed(false));

    // Map corner disclaimer pill popover (Option B)
    const discHud = document.getElementById('map-disclaimer-hud');
    const discBtn = document.getElementById('btn-disclaimer-toggle');
    if (discHud && discBtn) {
      discBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const openNow = discHud.classList.toggle('open');
        discBtn.setAttribute('aria-expanded', openNow ? 'true' : 'false');
      });
      document.addEventListener('click', (e) => {
        if (discHud.classList.contains('open') && !discHud.contains(e.target)) {
          discHud.classList.remove('open');
          discBtn.setAttribute('aria-expanded', 'false');
        }
      });
      document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && discHud.classList.contains('open')) {
          discHud.classList.remove('open');
          discBtn.setAttribute('aria-expanded', 'false');
        }
      });
    }

    // Top Nav Filters
    document.getElementById('fuel-type-select')?.addEventListener('change', function () {
      STATE.selectedFuelType = this.value;
      updateMobileFilterBadge();
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    });
    document.getElementById('service-type-select')?.addEventListener('change', function () {
      STATE.selectedService = this.value;
      updateMobileFilterBadge();
      refreshAllViews();
    });
    document.getElementById('fuel-program-select')?.addEventListener('change', function () {
      STATE.selectedProgram = this.value || 'all';
      updateMobileFilterBadge();
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
    });
    document.getElementById('min-runway-select')?.addEventListener('change', function () {
      STATE.minRunwayFilter = this.value;
      updateMobileFilterBadge();
      refreshAllViews();
    });
    document.getElementById('btn-fresh-toggle')?.addEventListener('click', function () {
      STATE.freshOnly = !STATE.freshOnly;
      this.classList.toggle('active', STATE.freshOnly);
      this.setAttribute('aria-pressed', String(STATE.freshOnly));
      updateMobileFilterBadge();
      refreshAllViews();
    });
    document.getElementById('btn-reset-mobile-filters')?.addEventListener('click', () => {
      STATE.selectedFuelType = 'all';
      STATE.selectedService = 'any';
      STATE.selectedProgram = 'all';
      STATE.minRunwayFilter = '0';
      STATE.freshOnly = false;
      const fuelSel = document.getElementById('fuel-type-select');
      const svcSel = document.getElementById('service-type-select');
      const progSel = document.getElementById('fuel-program-select');
      const rwySel = document.getElementById('min-runway-select');
      const freshBtn = document.getElementById('btn-fresh-toggle');
      if (fuelSel) fuelSel.value = 'all';
      if (svcSel) svcSel.value = 'any';
      if (progSel) progSel.value = 'all';
      if (rwySel) rwySel.value = '0';
      if (freshBtn) {
        freshBtn.classList.remove('active');
        freshBtn.setAttribute('aria-pressed', 'false');
      }
      updateMobileFilterBadge();
      refreshAllViews();
      if (STATE.selectedAirport) renderInspector(STATE.selectedAirport, false);
      showToast('↺ Filters reset to defaults');
    });

    // Ring Toggle, Units, Slider, Presets & Snap Home
    document.getElementById('btn-ring-toggle')?.addEventListener('click', () => {
      STATE.ringEnabled = !STATE.ringEnabled;
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
      showToast(STATE.ringEnabled ? '📡 Scan Ring ON' : '🗺️ Viewport Mode (Ring OFF)');
    });
    document.getElementById('radius-slider')?.addEventListener('input', function () {
      STATE.radiusValue = parseInt(this.value, 10) || 50;
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
    });
    document.querySelectorAll('.chip-btn').forEach(btn => {
      btn.addEventListener('click', function () {
        STATE.radiusValue = parseInt(this.getAttribute('data-val'), 10) || 50;
        updateRingVisuals();
        updateNearbyScopeAndList();
        updateVisiblePillMarkers();
      });
    });
    document.querySelectorAll('.unit-btn').forEach(btn => {
      btn.addEventListener('click', function () {
        setUnitSystem(this.getAttribute('data-unit') || 'NM', { announce: false });
      });
    });
    syncUnitSystemDOM();
    document.getElementById('btn-snap-origin')?.addEventListener('click', () => {
      if (!STATE.originAirport) return;
      STATE.circleCenter = { lat: STATE.originAirport.lat, lng: STATE.originAirport.lon };
      STATE.ringEnabled = true;
      updateRingVisuals();
      updateNearbyScopeAndList();
      updateVisiblePillMarkers();
      map.flyTo([STATE.originAirport.lat, STATE.originAirport.lon], Math.max(map.getZoom(), 9), { duration: 0.65 });
      showToast(`🎯 Ring centered on ${STATE.originAirport.faa || STATE.originAirport.icao}`);
    });

    // Nearby Sort & Eff $/gal Map Toggle
    document.getElementById('nearby-sort-select')?.addEventListener('change', function () {
      STATE.nearbySort = this.value;
      STATE.prevSidebarSignature = '';
      updateNearbyScopeAndList();
    });
    document.getElementById('btn-map-eff-toggle')?.addEventListener('click', function () {
      if (!STATE.originAirport) {
        showToast('🛫 Set a Home Base first to display effective round-trip $/gal');
        return;
      }
      STATE.showEffPriceOnMap = !STATE.showEffPriceOnMap;
      this.classList.toggle('active', STATE.showEffPriceOnMap);
      this.setAttribute('aria-pressed', String(STATE.showEffPriceOnMap));
      updateVisiblePillMarkers();
      showToast(STATE.showEffPriceOnMap ? '💰 Map pills showing effective round-trip $/gal' : '⛽ Map pills showing pump $/gal');
    });

    // Route Planner Inputs & Buttons (Usable Fuel in Route A→B is a per-trip override; does NOT mutate saved airplane profile)
    const onRouteUsableEdit = () => {
      const usableEl = document.getElementById('route-usable-gal');
      if (!usableEl) return;
      const raw = Number(usableEl.value);
      if (!Number.isFinite(raw) || raw < 8) return;
      const clamped = Math.round(Math.max(8, raw));
      const ac = getActiveAirplane();
      STATE.routeUsableGalCustom = (clamped !== Math.round(Number(ac.usableGal)));
      const startEl = document.getElementById('route-start-gal');
      if (startEl) {
        if (!STATE.routeStartGalCustom) {
          startEl.value = String(clamped);
        } else if (Number(startEl.value) > clamped) {
          startEl.value = String(clamped);
        }
      }
      syncAircraftUI();
    };
    document.getElementById('route-usable-gal')?.addEventListener('input', onRouteUsableEdit);
    document.getElementById('route-usable-gal')?.addEventListener('change', onRouteUsableEdit);

    document.getElementById('btn-route-full-fuel')?.addEventListener('click', () => {
      const usable = Math.max(8, Math.round(Number(document.getElementById('route-usable-gal')?.value) || STATE.aircraft.usableGal));
      const startEl = document.getElementById('route-start-gal');
      if (startEl) startEl.value = String(usable);
      STATE.routeStartGalCustom = false;
      syncAircraftUI();
      showToast(`⛽ Start fuel set to full tank (${usable} gal)`);
    });

    document.getElementById('route-start-gal')?.addEventListener('change', () => { STATE.routeStartGalCustom = true; syncAircraftUI(); });
    document.getElementById('route-max-leg-hrs')?.addEventListener('input', () => { STATE.routeMaxLegHrsCustom = true; syncAircraftUI(); });
    document.getElementById('route-max-leg-hrs')?.addEventListener('change', () => { STATE.routeMaxLegHrsCustom = true; syncAircraftUI(); });
    document.getElementById('route-cruise-alt')?.addEventListener('input', () => { STATE.routeCruiseAltCustom = true; syncAircraftUI(); });
    document.getElementById('route-cruise-alt')?.addEventListener('change', () => { STATE.routeCruiseAltCustom = true; syncAircraftUI(); });
    document.getElementById('route-max-ceiling')?.addEventListener('input', () => { STATE.routeMaxCeilingCustom = true; syncAircraftUI(); });
    document.getElementById('route-max-ceiling')?.addEventListener('change', () => { STATE.routeMaxCeilingCustom = true; syncAircraftUI(); });

    document.getElementById('route-require-aoe')?.addEventListener('change', () => {
      if (STATE.originAirport && STATE.destinationAirport) {
        planFuelRoute(0);
      }
    });
    document.getElementById('route-has-canpass')?.addEventListener('change', () => {
      if (STATE.originAirport && STATE.destinationAirport) {
        planFuelRoute(0);
      }
    });
    updateRouteCrossBorderControlsVisibility();

    document.getElementById('btn-plan-route')?.addEventListener('click', () => planFuelRoute(0));
    document.getElementById('btn-clear-route')?.addEventListener('click', clearFuelRoute);
    document.getElementById('btn-copy-route')?.addEventListener('click', () => {
      openRouteExportDialog();
    });
    document.getElementById('btn-route-mobile-edit')?.addEventListener('click', () => {
      setMobileRouteInputsCollapsed(false);
    });
    document.getElementById('btn-route-mobile-copy')?.addEventListener('click', () => {
      document.getElementById('btn-copy-route')?.click();
    });
    document.getElementById('btn-route-mobile-clear')?.addEventListener('click', () => {
      document.getElementById('btn-clear-route')?.click();
    });

    // Compact Legend Toggle & Tier Filtering
    const legendHud = document.getElementById('fuel-legend-hud');
    const toggleLegend = (e) => { e?.stopPropagation(); legendHud?.classList.toggle('collapsed'); };
    document.getElementById('legend-header-toggle')?.addEventListener('click', toggleLegend);
    document.getElementById('legend-toggle-btn')?.addEventListener('click', toggleLegend);
    document.querySelectorAll('.legend-tier-row').forEach(row => {
      row.addEventListener('click', (e) => {
        e.stopPropagation();
        setPriceTierFilter(row.getAttribute('data-tier'));
      });
    });

    // Header Utility Modals
    document.getElementById('btn-auth-account')?.addEventListener('click', () => openAuthModal());
    document.getElementById('btn-load-prices')?.addEventListener('click', openDataSourceModal);
    document.getElementById('btn-shortcuts-help')?.addEventListener('click', () => openShortcutsModal('shortcuts'));

    // Clean Keyboard Shortcuts (no Space mode-soup!)
    window.addEventListener('keydown', (e) => {
      const inInput = e.target && (['INPUT', 'SELECT', 'TEXTAREA'].includes(e.target.tagName) || e.target.isContentEditable);
      if (inInput) {
        if (e.key === 'Escape') e.target.blur();
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return;

      if (e.key === 'Escape') {
        if (
          document.getElementById('legal-modal-dialog')?.open ||
          document.getElementById('report-submitted-dialog')?.open ||
          document.getElementById('airplane-editor-dialog')?.open ||
          document.getElementById('route-export-dialog')?.open
        ) {
          return;
        }
        closeAuthModal();
        closeLocationHelpModal();
        document.getElementById('data-source-modal-backdrop')?.classList.remove('open');
        document.getElementById('shortcuts-modal-backdrop')?.classList.remove('open');
        cleanupTurnstileWidget('feedback');
        closeInspector();
        return;
      }

      if (document.querySelector('.modal-backdrop.open, dialog[open]')) return;

      const k = e.key.toLowerCase();
      if (e.key === '/') {
        e.preventDefault();
        const s = document.getElementById('airport-search');
        s?.focus(); s?.select();
      } else if (e.key === '?') {
        e.preventDefault();
        openShortcutsModal();
      } else if (k === 'r') {
        e.preventDefault();
        document.getElementById('btn-ring-toggle')?.click();
      } else if (k === 'u') {
        e.preventDefault();
        const nextU = STATE.radiusUnit === 'NM' ? 'mi' : 'NM';
        document.querySelector(`.unit-btn[data-unit="${nextU}"]`)?.click();
      } else if (k === 'l') {
        e.preventDefault();
        setRailCollapsed(!STATE.railCollapsed);
      } else if (k === 't') {
        e.preventDefault();
        legendHud?.classList.toggle('collapsed');
      } else if (k === 'w') {
        e.preventDefault();
        document.getElementById('btn-nexrad-toggle')?.click();
      } else if (k === 'm') {
        e.preventDefault();
        aeroScaleControl?.toggle();
      } else if (k === 'b' && STATE.originAirport) {
        e.preventDefault();
        document.getElementById('btn-snap-origin')?.click();
      } else if (k === 'p') {
        e.preventDefault();
        setActiveRailTab('route');
        planFuelRoute(0);
      } else if (k === 'x' && STATE.activeRoute) {
        e.preventDefault();
        clearFuelRoute();
      }
    });
  }

  // --- Data Loading & Init ---
  // Start public catalog fetch immediately (consumes <link rel="preload" as="fetch" crossorigin="anonymous">)
  let _earlyCatalogResponsePromise = fetch('/api/airports', { credentials: 'omit' }).catch(() => null);

  async function loadAirportCatalog() {
    try {
      const earlyPromise = _earlyCatalogResponsePromise;
      _earlyCatalogResponsePromise = null;
      const res = (earlyPromise ? await earlyPromise : null) || (await fetch('/api/airports', { credentials: 'omit' }));
      if (!res || !res.ok) return;
      const data = await res.json();
      STATE.airports = data.airports || (Array.isArray(data) ? data : []);
      STATE.airportsMap.clear();

      for (let i = 0; i < STATE.airports.length; i++) {
        const a = STATE.airports[i];
        const cIcao = (a.icao || '').toUpperCase().trim();
        const cFaa = (a.faa || '').toUpperCase().trim();
        if (cIcao) STATE.airportsMap.set(cIcao, a);
        if (cFaa && cFaa !== cIcao) STATE.airportsMap.set(cFaa, a);
        if (cIcao.startsWith('K') && cIcao.length === 4 && !STATE.airportsMap.has(cIcao.slice(1))) {
          STATE.airportsMap.set(cIcao.slice(1), a);
        }
        if ((a.fbos && a.fbos.length > 0) || a.best_price != null || a.fetched_at) {
          if (cIcao) STATE.fetchedAirports.add(cIcao);
          if (cFaa) STATE.fetchedAirports.add(cFaa);
        }
      }
      STATE.lastUpdated = data.last_synced_human || data.updated_at || null;
      STATE.dataSource = data.source || STATE.dataSource;
      if (data && data.fx) {
        applyFxSnapshot(data.fx, { refreshIfChanged: false });
      }
    } catch (err) {
      console.warn('Failed loading /api/airports:', err);
    }

    applyPersistedLocalData();
    applyPersonalQuarantinedOverlay();
    // Lazily fetch compact private airpark index + fueled private airparks after initial public paint
    setTimeout(() => {
      if (STATE.showPrivateFueledOnMap) {
        const jobs = [];
        if (!STATE.privateIndexLoaded) jobs.push(ensurePrivateIndexLoaded());
        if (!STATE.privateFueledLoaded) jobs.push(ensurePrivateFueledAirportsLoaded());
        if (jobs.length > 0) {
          Promise.all(jobs).then(() => {
            applyPersonalQuarantinedOverlay();
            rebuildRenderCache();
            updateVisiblePillMarkers();
          });
        }
      }
    }, 350);
  }

  let _geoPermState = 'unknown';
  let _geoPermStatusObj = null;

  function watchGeolocationPermission() {
    if (!navigator.permissions || typeof navigator.permissions.query !== 'function') return;
    navigator.permissions.query({ name: 'geolocation' }).then((status) => {
      _geoPermStatusObj = status;
      const syncState = () => {
        const prev = _geoPermState;
        _geoPermState = status.state || 'unknown';
        if (locateMeBtn) {
          locateMeBtn.classList.toggle('perm-denied', _geoPermState === 'denied');
          locateMeBtn.title = _geoPermState === 'denied'
            ? 'Locate Me — Location is currently blocked (click for quick unlock steps)'
            : 'Locate Me — Center on GPS & Nearest Airport';
        }
        // Auto-locate & close helper modal as soon as user flips Location to Allow!
        const helpOpen = document.getElementById('location-help-modal-backdrop')?.classList.contains('open');
        if (prev !== 'granted' && _geoPermState === 'granted' && helpOpen) {
          closeLocationHelpModal();
          locateUserOnMap(map);
        }
      };
      syncState();
      if (typeof status.addEventListener === 'function') {
        status.addEventListener('change', syncState);
      } else {
        status.onchange = syncState;
      }
    }).catch(() => {});
  }

  function detectLocationClientProfile() {
    const ua = navigator.userAgent || '';
    const platform = navigator.platform || '';
    const isIOS = /iPad|iPhone|iPod/i.test(ua) || (platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1);
    const isAndroid = /Android/i.test(ua);
    const isStandalone = Boolean(window.matchMedia?.('(display-mode: standalone)').matches || window.navigator.standalone);
    const isFirefox = /Firefox|FxiOS/i.test(ua);
    const isEdge = /Edg|EdgiOS|EdgA/i.test(ua);
    const isChrome = /Chrome|CriOS/i.test(ua) && !isEdge;
    const isSafari = /Safari/i.test(ua) && !isChrome && !isEdge && !isFirefox;
    const isMac = /Mac/i.test(platform) && !isIOS;
    const isWindows = /Win/i.test(platform);

    if (isIOS) {
      const browserName = isChrome ? 'Chrome' : (isFirefox ? 'Firefox' : 'Safari Websites');
      return {
        label: isStandalone ? 'iPhone / iPad Home Screen App' : `iPhone / iPad (${isChrome ? 'Chrome' : 'Safari'})`,
        steps: [
          `Open iPhone <strong>Settings → Privacy &amp; Security → Location Services</strong> and verify it is <strong>ON</strong>.`,
          `Scroll down to <strong>${browserName}</strong>, choose <strong>While Using the App</strong>, and turn <strong>Precise Location</strong> ON.${isStandalone ? ' (Home Screen web apps use the Safari Websites permission on iOS.)' : ''}`,
          isChrome
            ? 'In Chrome, tap the <strong>tune / lock icon</strong> in the address bar → <strong>Permissions → Location → Allow</strong>, then tap <strong>Try Again</strong> below.'
            : 'In Safari, tap the <strong>page / aA icon</strong> in the address bar → <strong>Website Settings → Location → Allow</strong>, then tap <strong>Try Again</strong> below.',
        ],
        tip: isStandalone
          ? 'If iOS does not prompt inside the Home Screen app, open avgas-map.com once in Safari, tap 📍 to allow location, then return here.'
          : 'Indoors, GPS can take a few seconds — turning on Wi-Fi helps iOS lock your position faster.',
      };
    }

    if (isAndroid) {
      return {
        label: isFirefox ? 'Android (Firefox)' : 'Android (Chrome)',
        steps: [
          'Tap the <strong>tune / lock icon</strong> to the left of <strong>avgas-map.com</strong> in the address bar → <strong>Permissions → Location → Allow</strong>.',
          'Swipe down from the top of your screen and confirm Android <strong>Location</strong> is turned <strong>ON</strong>.',
          'Check Android <strong>Settings → Apps → Chrome → Permissions → Location → Allow only while using the app</strong> (with <strong>Use precise location</strong> enabled).',
        ],
        tip: 'After enabling Location, tap Try Again below — AvGas Map will automatically center on your nearest airport.',
      };
    }

    if (isSafari) {
      return {
        label: 'Desktop Safari (macOS)',
        steps: [
          'In the top menu bar, click <strong>Safari → Settings for avgas-map.com…</strong> (or <strong>Settings → Websites → Location</strong>) and set <strong>Location</strong> to <strong>Allow</strong>.',
          'Also check macOS <strong>System Settings → Privacy &amp; Security → Location Services</strong> and ensure <strong>Safari</strong> is toggled <strong>ON</strong>.',
        ],
        tip: 'Once set to Allow, click Try Again below (or refresh the page if macOS Location Services was just turned on).',
      };
    }

    if (isFirefox) {
      return {
        label: 'Desktop Firefox',
        steps: [
          'Click the <strong>lock / permissions icon</strong> to the left of <strong>avgas-map.com</strong> in the address bar.',
          'Click the <strong>×</strong> next to <strong>Access Your Location (Blocked)</strong> to clear the block, then click <strong>Try Again</strong> below.',
          isMac
            ? 'On macOS, also confirm <strong>System Settings → Privacy &amp; Security → Location Services → Firefox</strong> is ON.'
            : 'Make sure your OS Location Service is turned ON.',
        ],
        tip: 'Firefox will prompt you immediately once the block is cleared.',
      };
    }

    // Default: Desktop Chrome / Edge / Brave / Arc
    const browserLabel = isEdge ? 'Edge' : 'Chrome';
    return {
      label: `Desktop ${browserLabel}`,
      steps: [
        `Click the <strong>tune / sliders icon</strong> (to the left of <strong>avgas-map.com</strong> in the address bar) and toggle <strong>Location</strong> to <strong>Allow</strong> (or click <strong>Site settings → Location → Allow</strong>).`,
        isMac
          ? `Also check macOS <strong>System Settings → Privacy &amp; Security → Location Services</strong> and make sure <strong>${browserLabel}</strong> is toggled <strong>ON</strong>.`
          : (isWindows
              ? `Also check Windows <strong>Settings → Privacy &amp; security → Location</strong> and confirm <strong>Location services</strong> and <strong>Let desktop apps access your location</strong> are ON.`
              : 'Also confirm your operating system location services are enabled.'),
      ],
      tip: 'As soon as you switch Location to Allow in the address bar, this popup will automatically detect it and center the map!',
    };
  }

  function closeLocationHelpModal() {
    document.getElementById('location-help-modal-backdrop')?.classList.remove('open');
  }

  function openLocationHelpModal(info = {}) {
    const backdrop = document.getElementById('location-help-modal-backdrop');
    if (!backdrop) return;

    const reason = info.reason || 'denied';
    const rawDetail = info.detail ? String(info.detail).trim() : '';
    const profile = detectLocationClientProfile();

    let title = 'Enable Location Access';
    let subtitle = 'Allow GPS so AvGas Map can snap to your nearest airfield';
    let statusBadge = 'Blocked by Browser or OS';
    let statusClass = 'warn';
    let needsReload = false;

    if (reason === 'policy_stale') {
      title = 'Quick Reload Needed for GPS';
      subtitle = 'This open tab loaded an older security header before GPS was enabled';
      statusBadge = 'Cached page needs reload';
      needsReload = true;
    } else if (reason === 'insecure') {
      title = 'HTTPS Required for GPS';
      subtitle = 'Browsers only allow GPS location on secure HTTPS pages';
      statusBadge = 'Use https://avgas-map.com';
    } else if (reason === 'unavailable') {
      title = 'Could Not Get a GPS Fix';
      subtitle = 'Location permission may be on, but your device could not determine coordinates';
      statusBadge = 'Position Unavailable';
    } else if (reason === 'timeout') {
      title = 'GPS Lookup Timed Out';
      subtitle = 'Your device took too long to return a position fix';
      statusBadge = 'Timed Out';
    } else if (reason === 'unsupported') {
      title = 'GPS Not Supported';
      subtitle = 'This browser does not expose geolocation';
      statusBadge = 'Unsupported Browser';
    }

    const hostLabel = escHtml(window.location.host || 'avgas-map.com');
    const stepsHtml = needsReload
      ? `<li>Click <strong>Reload App</strong> below to fetch the updated page with GPS enabled, then tap <strong>📍</strong> again.</li>`
      : profile.steps.map((s) => `<li>${s}</li>`).join('');

    const diagHtml = rawDetail
      ? `<div class="location-help-diag">Browser message: <code>${escHtml(rawDetail.slice(0, 180))}</code></div>`
      : '';

    backdrop.innerHTML = `
      <div class="modal-card" style="max-width:480px;" role="dialog" aria-modal="true" aria-labelledby="loc-help-title">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h2 id="loc-help-title">📍 ${escHtml(title)}</h2>
            <div class="modal-subtitle">${escHtml(subtitle)}</div>
          </div>
          <button type="button" class="modal-close-btn" id="loc-help-close" aria-label="Close">&times;</button>
        </div>
        <div class="modal-body">
          <div class="location-help-status ${statusClass}">
            <span class="loc-status-pill">${escHtml(statusBadge)}</span>
            <span class="loc-device-pill">${escHtml(profile.label)}</span>
          </div>

          <ol class="location-help-steps">
            ${stepsHtml}
          </ol>

          ${profile.tip && !needsReload ? `<div class="location-help-tip">💡 ${escHtml(profile.tip)}</div>` : ''}
          ${diagHtml}

          <div class="location-help-privacy">
            🔒 Your GPS coordinates stay strictly in your browser to center the map on ${hostLabel} — they are never sent to or stored on our server.
          </div>
        </div>
        <div class="modal-footer location-help-actions">
          <button type="button" class="btn-hud" id="loc-help-home">🛫 Set Home Base</button>
          ${needsReload
            ? '<button type="button" class="btn-hud btn-hud-primary" id="loc-help-reload">🔄 Reload App</button>'
            : '<button type="button" class="btn-hud btn-hud-primary" id="loc-help-retry">📍 Try Again</button>'}
        </div>
      </div>
    `;

    backdrop.classList.add('open');
    document.getElementById('loc-help-close')?.addEventListener('click', closeLocationHelpModal);
    backdrop.onclick = (e) => { if (e.target === backdrop) closeLocationHelpModal(); };

    document.getElementById('loc-help-retry')?.addEventListener('click', () => {
      closeLocationHelpModal();
      locateUserOnMap(map);
    });
    document.getElementById('loc-help-reload')?.addEventListener('click', () => {
      window.location.reload();
    });
    document.getElementById('loc-help-home')?.addEventListener('click', () => {
      closeLocationHelpModal();
      setActiveRailTab('deals');
      setRailCollapsed(false);
      if (window.innerWidth <= 860 && typeof window.DuoLayout?.openDrawer === 'function') {
        window.DuoLayout.openDrawer('rail');
      }
      const homeInput = document.getElementById('origin-airport-input');
      if (homeInput) {
        homeInput.focus();
        homeInput.select();
      }
    });
  }

  function locateUserOnMap(targetMap) {
    const m = targetMap || map;
    if (!m) return;

    if (!window.isSecureContext && window.location.hostname !== 'localhost' && window.location.hostname !== '127.0.0.1') {
      openLocationHelpModal({ reason: 'insecure' });
      return;
    }

    try {
      const pp = document.permissionsPolicy || document.featurePolicy;
      if (pp && typeof pp.allowsFeature === 'function' && !pp.allowsFeature('geolocation')) {
        openLocationHelpModal({ reason: 'policy_stale', detail: 'Permissions-Policy blocked geolocation on cached document.' });
        return;
      }
    } catch (_ppErr) {
      // Ignore Permissions-Policy inspection errors
    }

    if (!('geolocation' in navigator) || !navigator.geolocation) {
      openLocationHelpModal({ reason: 'unsupported' });
      return;
    }
    if (locateMeBtn?.classList.contains('locating')) return;
    locateMeBtn?.classList.add('locating');
    showToast('📍 Locating your GPS position...');

    let finished = false;
    const watchdogTimer = setTimeout(() => {
      if (finished) return;
      finished = true;
      locateMeBtn?.classList.remove('locating');
      openLocationHelpModal({
        reason: 'timeout',
        detail: 'No response from device GPS service within 18 seconds.',
      });
    }, 18000);

    const onSuccess = (pos) => {
      if (finished) return;
      finished = true;
      clearTimeout(watchdogTimer);
      locateMeBtn?.classList.remove('locating');
      closeLocationHelpModal();

      const lat = pos.coords.latitude;
      const lng = pos.coords.longitude;
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
        openLocationHelpModal({ reason: 'unavailable', detail: 'Received invalid GPS coordinates.' });
        return;
      }

      const gpsIcon = L.divIcon({
        className: 'gps-user-dot-icon',
        html: '<div class="gps-user-dot" title="Your Current Location"></div>',
        iconSize: [18, 18],
        iconAnchor: [9, 9],
      });
      if (gpsLocationMarker) {
        gpsLocationMarker.setLatLng([lat, lng]);
      } else {
        gpsLocationMarker = L.marker([lat, lng], {
          icon: gpsIcon,
          interactive: false,
          zIndexOffset: 900,
        }).addTo(m);
      }

      STATE.ringEnabled = true;
      STATE.circleCenter = { lat, lng };
      updateRingVisuals();
      m.setView([lat, lng], Math.max(m.getZoom(), 9));
      refreshAllViews();

      // Highlight nearest airfield within 100 NM
      let nearestApt = null;
      let nearestMi = Infinity;
      for (let i = 0; i < STATE.airports.length; i++) {
        const a = STATE.airports[i];
        if (a.lat == null || a.lon == null) continue;
        const dMi = haversineMiles(lat, lng, a.lat, a.lon);
        if (dMi < nearestMi) {
          nearestMi = dMi;
          nearestApt = a;
        }
      }
      const nearestNm = nearestMi * 0.868976;
      if (nearestApt && nearestNm <= 100) {
        inspectAirport(nearestApt);
        const ident = nearestApt.faa || nearestApt.icao;
        showToast(`📍 Located near ${ident} (${nearestNm.toFixed(1)} NM)`);
      } else {
        showToast('📍 Map & Scan Ring centered on your location');
      }
    };

    const handleFinalError = (err) => {
      if (finished) return;
      finished = true;
      clearTimeout(watchdogTimer);
      locateMeBtn?.classList.remove('locating');

      const code = err && typeof err.code === 'number' ? err.code : 0;
      const msg = (err && err.message) ? String(err.message) : '';
      if (/permissions policy|feature policy/i.test(msg)) {
        openLocationHelpModal({ reason: 'policy_stale', detail: msg });
      } else if (code === 1) {
        openLocationHelpModal({ reason: 'denied', detail: msg });
      } else if (code === 3) {
        openLocationHelpModal({ reason: 'timeout', detail: msg });
      } else {
        openLocationHelpModal({ reason: 'unavailable', detail: msg });
      }
    };

    // Pass 1: Precise GPS / Wi-Fi fix (synchronous inside click gesture for iOS Safari!)
    navigator.geolocation.getCurrentPosition(
      onSuccess,
      (err) => {
        if (finished) return;
        // Pass 2: On POSITION_UNAVAILABLE (2) or TIMEOUT (3), automatically fall back to fast coarse location
        if (err && (err.code === 2 || err.code === 3)) {
          navigator.geolocation.getCurrentPosition(
            onSuccess,
            handleFinalError,
            { enableHighAccuracy: false, timeout: 12000, maximumAge: 300000 }
          );
          return;
        }
        handleFinalError(err);
      },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 }
    );
  }

  let _offlineSwToastShown = false;
  function registerServiceWorker() {
    if (!('serviceWorker' in navigator)) return;
    navigator.serviceWorker.addEventListener('message', (event) => {
      if (event.data && event.data.type === 'OFFLINE_CACHED_DATA' && !_offlineSwToastShown) {
        _offlineSwToastShown = true;
        showToast('📡 Offline — showing cached fuel prices');
      }
    });
    const doRegister = () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch((err) => {
        console.warn('Service worker registration skipped:', err);
      });
    };
    if (document.readyState === 'complete') {
      doRegister();
    } else {
      window.addEventListener('load', doRegister, { once: true });
    }
  }

  async function handleInitialAirportDeepLink() {
    try {
      const params = new URLSearchParams(window.location.search || '');
      const raw = (params.get('airport') || '').trim().toUpperCase();
      if (!raw || !/^[A-Z0-9]{3,5}$/.test(raw)) return;
      let apt = lookupAirportByCode(raw) || resolveAirport(raw);
      if (!apt) {
        const res = await fetch(`/api/airport/${encodeURIComponent(raw)}`, { credentials: 'same-origin' });
        const data = await res.json().catch(() => null);
        if (res.ok && data && data.status === 'ok' && data.airport) {
          apt = syncUpdatedAirportData(data.airport, data.airport);
        }
      }
      if (apt && typeof apt.lat === 'number' && typeof apt.lon === 'number') {
        if (map) {
          map.setView([apt.lat, apt.lon], Math.max(map.getZoom(), 9.5), { animate: false });
        }
        inspectAirport(apt);
      }
    } catch (_err) {}
  }

  async function init() {
    registerServiceWorker();
    const catalogPromise = loadAirportCatalog();
    fetchLiveFxRate();
    initMap();
    watchGeolocationPermission();
    setupControls();
    loadAuthStatus();
    await catalogPromise;
    buildSpatialGridIndex();
    if (STATE.authUser && STATE.authUser.preferences) {
      applyUserPreferences(STATE.authUser.preferences, { refreshUI: false, fromExplicitSave: false });
    }
    syncWhatIfBannerUI();
    updateMobileMenuUI();
    refreshAllViews();
    handleInitialAirportDeepLink();

    window.AeroFuelApp = {
      inspectAirport,
      closeInspector,
      setOriginAirport,
      clearOriginAirport,
      setDestinationAirport,
      clearDestinationAirport,
      planFuelRoute,
      clearFuelRoute,
      selectActiveAirplane,
      openAirplaneEditorDialog,
      setMobileRouteInputsCollapsed,
      updateMobileFilterBadge,
      calculateTripFuelCost,
      computeSafeLegNm,
      computeHomeBaseBreakEvenPrice,
      computeAirportCatchmentStats,
      getWhatIfPriceEntry,
      setWhatIfAirportPrice,
      clearWhatIfAirportPrice,
      resetAllWhatIfPrices,
      setWhatIfMode,
      setPriceDisplay,
      isCadLitreDisplay,
      usdGalToCadLitre,
      cadLitreToUsdGal,
      formatPumpPrice,
      formatSecondaryPriceHint,
      getEffectiveFuelInfo,
      FUEL_PROGRAMS,
      getFboPrograms,
      computePersonalDiscountForFbo,
      getAirportDateInfo,
      getAirportQuoteAgeDays,
      getFuelTierInfo,
      rebuildRenderCache,
      updateVisiblePillMarkers,
      toggleFavoriteAirport,
      confirmAirportPrice,
      openAuthModal,
      closeAuthModal,
      openShortcutsModal,
      getMap: () => map,
      getState: () => STATE
    };
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
