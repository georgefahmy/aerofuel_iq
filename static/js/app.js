/**
 * AeroFuel IQ — Airport Fuel Price Radar
 * High-performance spatial aviation fuel lookup and interactive radar
 * Supports 5,000+ public airports across all US states and territories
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

  // --- Configuration & Defaults ---
  const STATE = {
    airports: [],
    airportsMap: new Map(),
    spatialGrid: new Map(), // "latBucket,lonBucket" -> Array of airports
    gridBucketSize: 1.0, // 1 degree lat/lon buckets (~69 miles)
    circleCenter: { lat: 37.5119, lng: -122.2495 }, // San Carlos KSQL / SF Bay Area default
    originAirport: null, // Origin reference airport object { icao, faa, name, city, state, lat, lon }
    destinationAirport: null, // Destination airport object { icao, faa, name, city, state, lat, lon }
    activeRoute: null, // Active calculated fuel route object
    activePopupIcao: null, // Currently open popup airport identifier (pinned against radius cull/removal)
    radarEnabled: true, // true = radar search active, false = radar turned off entirely
    hoverInfoEnabled: (function() {
      try {
        const saved = localStorage.getItem('aerofuel_hover_info_enabled');
        return saved !== null ? saved === 'true' : true;
      } catch (e) {
        return true;
      }
    })(), // true = hover over airport shows it in bottom info panel, false = locked to lowest/selected
    radiusValue: 50, // default 50
    radiusUnit: 'mi', // 'mi' (statute miles), 'NM' (nautical miles), 'km'
    isLocked: true, // true = anchored circle (default), false = follows mouse (Free Scan)
    selectedFuelType: 'all', // 'all', '100LL', '94UL', '100UL', '100R', 'Mogas', 'Jet-A', 'SAF'
    priorityFuel: '100LL', // User profile preference when selectedFuelType === 'all' ('none' = lowest price)
    selectedService: 'any', // 'any', 'self', 'full'
    selectedPriceTier: 'all', // 'all', 'ultra-cheap', 'budget', 'avg', 'high', 'exp', 'priced-only', 'unpriced', 'no-fuel'
    selectedMaxAgeDays: 0, // 0 = any quote age, > 0 = max age in days
    favoriteIcaos: (function () {
      try {
        const raw = localStorage.getItem('AEROFUEL_FAVORITES_V1');
        const parsed = raw ? JSON.parse(raw) : [];
        return new Set(Array.isArray(parsed) ? parsed.map(s => String(s).toUpperCase().trim()).filter(Boolean) : []);
      } catch (e) {
        return new Set();
      }
    })(),
    favoritesCollapsed: false,
    flightGallons: 30, // Number of gallons to purchase at destination
    flightGph: 8.0, // Fuel flow in GPH (defaults from fleet summary telemetry)
    flightSpeed: 135, // Average cruise speed in Knots
    sortByTripCost: true, // Sort airports by total trip cost including return fuel burn
    activeAirportModal: null,
    selectedAirport: null, // User-selected airport for info card when radar is off or focused
    lowestAirport: null,
    airportsInRadius: [],
    markers: new Map(), // icao -> { marker, apt, tierClass, fuelInfo }
    activeHighlightedIcaos: new Set(),
    fetchedAirports: new Set(), // ICAOs that have been fetched via AirNav on-demand
    p20: 5.20,
    p40: 5.80,
    p60: 6.40,
    p80: 7.00,
    p25: 5.20,
    p75: 6.50,
    cachedPriceValues: [],
    customPrices: {}, // stored in localStorage / user sessions
    lastUpdated: null,
    dataSource: 'AeroFuel National GA Fuel Network / FAA Public Airfield Directory',
    prevLowestIcao: null,
    prevInRadiusIcaos: new Set(),
    prevSidebarSignature: '',
    prevBestDealSignature: '',
    prevSelectedHudSignature: '',
    authUser: null,
    smtpConfigured: false
  };

  const PERSISTED_AIRPORTS_STORAGE_KEY = 'AEROFUEL_PERSISTED_AIRPORTS_V2';
  const ORIGIN_AIRPORT_STORAGE_KEY = 'AEROFUEL_ORIGIN_AIRPORT';
  const FLIGHT_PARAMS_STORAGE_KEY = 'AEROFUEL_FLIGHT_PARAMS_V1';
  const FAVORITES_STORAGE_KEY = 'AEROFUEL_FAVORITES_V1';

  function savePersistedAirportToStorage(apt) {
    if (!apt || !apt.icao) return;
    try {
      const raw = localStorage.getItem(PERSISTED_AIRPORTS_STORAGE_KEY);
      const store = raw ? JSON.parse(raw) : {};
      const cleanIcao = apt.icao.toUpperCase().trim();
      const cleanFaa = apt.faa ? apt.faa.toUpperCase().trim() : cleanIcao;
      const dataToSave = {
        icao: cleanIcao,
        faa: cleanFaa,
        iata: apt.iata || '',
        name: apt.name || `${cleanIcao} Airport`,
        city: apt.city || '',
        state: apt.state || '',
        country: apt.country || 'US',
        lat: apt.lat,
        lon: apt.lon,
        elevation_ft: (apt.elevation_ft !== undefined && apt.elevation_ft !== null) ? apt.elevation_ft : null,
        facility_type: apt.facility_type || 'public',
        ctaf_freq: apt.ctaf_freq || null,
        unicom_freq: apt.unicom_freq || null,
        tower: apt.tower || false,
        runways: apt.runways || [],
        fbos: apt.fbos || [],
        best_price: apt.best_price,
        primary_fuel: apt.primary_fuel,
        fuels_available: apt.fuels_available || [],
        last_updated: apt.last_updated,
        fetched_at: apt.fetched_at || null,
        source: apt.source
      };
      store[cleanIcao] = dataToSave;
      if (cleanFaa && cleanFaa !== cleanIcao) {
        store[cleanFaa] = dataToSave;
      }
      localStorage.setItem(PERSISTED_AIRPORTS_STORAGE_KEY, JSON.stringify(store));
    } catch (e) {
      console.warn('Failed to save airport to localStorage:', e);
    }
  }

  function savePersistedAirportsBatchToStorage(airportsList) {
    if (!airportsList || airportsList.length === 0) return;
    try {
      const raw = localStorage.getItem(PERSISTED_AIRPORTS_STORAGE_KEY);
      const store = raw ? JSON.parse(raw) : {};
      for (let i = 0; i < airportsList.length; i++) {
        const apt = airportsList[i];
        if (apt && apt.icao) {
          const cleanIcao = apt.icao.toUpperCase().trim();
          const cleanFaa = apt.faa ? apt.faa.toUpperCase().trim() : cleanIcao;
          const dataToSave = {
            icao: cleanIcao,
            faa: cleanFaa,
            iata: apt.iata || '',
            name: apt.name || `${cleanIcao} Airport`,
            city: apt.city || '',
            state: apt.state || '',
            country: apt.country || 'US',
            lat: apt.lat,
            lon: apt.lon,
            elevation_ft: (apt.elevation_ft !== undefined && apt.elevation_ft !== null) ? apt.elevation_ft : null,
            facility_type: apt.facility_type || 'public',
            ctaf_freq: apt.ctaf_freq || null,
            unicom_freq: apt.unicom_freq || null,
            tower: apt.tower || false,
            runways: apt.runways || [],
            fbos: apt.fbos || [],
            best_price: apt.best_price,
            primary_fuel: apt.primary_fuel,
            fuels_available: apt.fuels_available || [],
            last_updated: apt.last_updated,
            fetched_at: apt.fetched_at || null,
            source: apt.source
          };
          store[cleanIcao] = dataToSave;
          if (cleanFaa && cleanFaa !== cleanIcao) {
            store[cleanFaa] = dataToSave;
          }
        }
      }
      localStorage.setItem(PERSISTED_AIRPORTS_STORAGE_KEY, JSON.stringify(store));
    } catch (e) {
      console.warn('Failed to save batch airports to localStorage:', e);
    }
  }

  function applyPersistedAirportsFromStorage() {
    try {
      // Purge stale legacy unversioned storage key if present
      if (localStorage.getItem('AEROFUEL_PERSISTED_AIRPORTS')) {
        localStorage.removeItem('AEROFUEL_PERSISTED_AIRPORTS');
      }
      const raw = localStorage.getItem(PERSISTED_AIRPORTS_STORAGE_KEY);
      if (!raw) return;
      const store = JSON.parse(raw);
      for (const [icao, savedApt] of Object.entries(store)) {
        const cleanIcao = icao.toUpperCase().trim();
        let target = STATE.airportsMap.get(cleanIcao);
        if (target) {
          target.fbos = savedApt.fbos || [];
          target.best_price = savedApt.best_price;
          target.primary_fuel = savedApt.primary_fuel;
          target.fuels_available = savedApt.fuels_available || [];
          target.last_updated = savedApt.last_updated;
          target.fetched_at = savedApt.fetched_at || target.fetched_at || null;
          target.source = savedApt.source || target.source;
        } else if (savedApt.lat !== undefined && savedApt.lon !== undefined) {
          const newApt = Object.assign({}, savedApt);
          STATE.airports.push(newApt);
          STATE.airportsMap.set(cleanIcao, newApt);
          if (newApt.faa && newApt.faa !== cleanIcao) {
            STATE.airportsMap.set(newApt.faa.toUpperCase().trim(), newApt);
          }
        }

        // Mark as fetched and populate customPrices
        STATE.fetchedAirports.add(cleanIcao);
        if (savedApt.faa) {
          STATE.fetchedAirports.add(savedApt.faa.toUpperCase().trim());
        }
        if (!STATE.customPrices[cleanIcao]) {
          STATE.customPrices[cleanIcao] = {};
        }
        if (savedApt.fetched_at) {
          STATE.customPrices[cleanIcao].fetched_at = savedApt.fetched_at;
        }
        if (savedApt.faa) {
          const faaKey = savedApt.faa.toUpperCase().trim();
          if (!STATE.customPrices[faaKey]) {
            STATE.customPrices[faaKey] = {};
          }
          if (savedApt.fetched_at) {
            STATE.customPrices[faaKey].fetched_at = savedApt.fetched_at;
          }
        }
        if (savedApt.fbos && savedApt.fbos.length > 0) {
          for (let f = 0; f < savedApt.fbos.length; f++) {
            const fbo = savedApt.fbos[f];
            for (const [fkey, fval] of Object.entries(fbo.fuels || {})) {
              if (fval && fval.price !== undefined) {
                STATE.customPrices[cleanIcao][fkey] = fval.price;
                if (savedApt.faa) {
                  STATE.customPrices[savedApt.faa.toUpperCase().trim()][fkey] = fval.price;
                }
              }
            }
          }
        }
      }
    } catch (e) {
      console.warn('Failed to load persisted airports from localStorage:', e);
    }
  }

  // --- Origin Airport Persistence & Selection Helpers ---
  function setOriginAirport(identOrApt) {
    if (!identOrApt) {
      clearOriginAirport();
      return;
    }
    let apt = null;
    if (typeof identOrApt === 'string') {
      let clean = identOrApt.toUpperCase().trim();
      if (clean.startsWith('{')) {
        try {
          const parsed = JSON.parse(clean);
          clean = (parsed.icao || parsed.faa || '').toUpperCase().trim();
        } catch (e) {}
      }
      if (clean.includes('-')) {
        clean = clean.split('-')[0].trim();
      }
      if (clean.includes(' ')) {
        clean = clean.split(' ')[0].trim();
      }
      apt = STATE.airportsMap.get(clean);
      if (!apt && clean.startsWith('K') && clean.length === 4) {
        apt = STATE.airportsMap.get(clean.slice(1));
      } else if (!apt && clean.length === 3) {
        apt = STATE.airportsMap.get('K' + clean);
      }
    } else if (typeof identOrApt === 'object' && identOrApt !== null) {
      if (identOrApt.lat !== undefined && identOrApt.lon !== undefined) {
        apt = identOrApt;
      } else if (identOrApt.icao || identOrApt.faa) {
        const code = (identOrApt.icao || identOrApt.faa).toUpperCase().trim();
        apt = STATE.airportsMap.get(code) || (code.startsWith('K') ? STATE.airportsMap.get(code.slice(1)) : STATE.airportsMap.get('K' + code));
      }
    }

    if (apt) {
      STATE.originAirport = {
        icao: apt.icao,
        faa: apt.faa || apt.icao,
        iata: apt.iata || '',
        name: apt.name,
        city: apt.city,
        state: apt.state,
        lat: apt.lat,
        lon: apt.lon
      };
      try {
        localStorage.setItem(ORIGIN_AIRPORT_STORAGE_KEY, apt.icao);
      } catch (e) {
        console.warn('Failed to save origin airport to localStorage:', e);
      }
      STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
      STATE.isLocked = true;
      updateCirclePosition(apt.lat, apt.lon);
      updateOriginUI();
      updateUIControls();
      renderAllAirportMarkers();
      showToast(`🛫 Origin & Radar anchored to ${apt.faa || apt.icao} (${apt.name})`);
    }
  }

  function clearOriginAirport() {
    STATE.originAirport = null;
    try {
      localStorage.removeItem(ORIGIN_AIRPORT_STORAGE_KEY);
    } catch (e) {
      console.warn('Failed to clear origin airport from localStorage:', e);
    }
    updateOriginUI();
    updateUIControls();
    updateOriginVectorLine();
    recalculateRadiusAirports();
    renderAllAirportMarkers();
    showToast('🛫 Origin airport reference cleared');
  }

  function updateOriginUI() {
    const input = document.getElementById('origin-airport-input');
    const clearBtn = document.getElementById('btn-clear-origin');
    if (input) {
      if (STATE.originAirport) {
        const ident = STATE.originAirport.faa || STATE.originAirport.icao;
        input.value = `${ident} - ${STATE.originAirport.name}`;
        if (clearBtn) clearBtn.style.display = 'flex';
      } else {
        input.value = '';
        if (clearBtn) clearBtn.style.display = 'none';
      }
    }

    const inputGallons = document.getElementById('input-gallons');
    if (inputGallons && document.activeElement !== inputGallons) {
      inputGallons.value = STATE.flightGallons || 30;
    }
    const inputGph = document.getElementById('input-fuel-flow');
    if (inputGph && document.activeElement !== inputGph) {
      inputGph.value = STATE.flightGph || 8.0;
    }
    const inputSpeed = document.getElementById('input-speed');
    if (inputSpeed && document.activeElement !== inputSpeed) {
      inputSpeed.value = STATE.flightSpeed || 135;
    }
    const chkSortCost = document.getElementById('chk-sort-by-total-cost');
    if (chkSortCost) {
      chkSortCost.checked = STATE.sortByTripCost !== false;
    }
  }

  // --- Destination Airport Selection & Helpers ---
  function setDestinationAirport(identOrApt) {
    if (!identOrApt) {
      clearDestinationAirport();
      return;
    }
    let apt = null;
    if (typeof identOrApt === 'string') {
      let clean = identOrApt.toUpperCase().trim();
      if (clean.includes('-')) {
        clean = clean.split('-')[0].trim();
      }
      if (clean.includes(' ')) {
        clean = clean.split(' ')[0].trim();
      }
      apt = STATE.airportsMap.get(clean);
      if (!apt && clean.startsWith('K') && clean.length === 4) {
        apt = STATE.airportsMap.get(clean.slice(1));
      } else if (!apt && clean.length === 3) {
        apt = STATE.airportsMap.get('K' + clean);
      }
    } else if (typeof identOrApt === 'object' && identOrApt !== null) {
      if (identOrApt.lat !== undefined && identOrApt.lon !== undefined) {
        apt = identOrApt;
      } else if (identOrApt.icao || identOrApt.faa) {
        const code = (identOrApt.icao || identOrApt.faa).toUpperCase().trim();
        apt = STATE.airportsMap.get(code) || (code.startsWith('K') ? STATE.airportsMap.get(code.slice(1)) : STATE.airportsMap.get('K' + code));
      }
    }

    if (apt) {
      STATE.destinationAirport = {
        icao: apt.icao,
        faa: apt.faa || apt.icao,
        iata: apt.iata || '',
        name: apt.name,
        city: apt.city,
        state: apt.state,
        lat: apt.lat,
        lon: apt.lon
      };
      updateDestinationUI();
      recalculateRadiusAirports();
      renderAllAirportMarkers();
      showToast(`🛬 Destination airport set to ${apt.faa || apt.icao} (${apt.name})`);
    }
  }

  function clearDestinationAirport() {
    STATE.destinationAirport = null;
    updateDestinationUI();
    clearFuelRoute();
    showToast('🛬 Destination airport cleared');
  }

  function updateDestinationUI() {
    const input = document.getElementById('destination-airport-input');
    const clearBtn = document.getElementById('btn-clear-destination');
    if (input) {
      if (STATE.destinationAirport) {
        const ident = STATE.destinationAirport.faa || STATE.destinationAirport.icao;
        input.value = `${ident} - ${STATE.destinationAirport.name}`;
        if (clearBtn) clearBtn.style.display = 'flex';
      } else {
        input.value = '';
        if (clearBtn) clearBtn.style.display = 'none';
      }
    }
  }

  // --- AirNav Fuel Route Planning & Map Rendering ---
  async function planFuelRoute(selectedRouteIdx = 0) {
    if (!STATE.originAirport) {
      showToast('⚠️ Please specify an Origin Airport first (e.g. KSQL)');
      const originInput = document.getElementById('origin-airport-input');
      if (originInput) originInput.focus();
      return;
    }
    if (!STATE.destinationAirport) {
      showToast('⚠️ Please specify a Destination Airport (e.g. KDEN)');
      const destInput = document.getElementById('destination-airport-input');
      if (destInput) destInput.focus();
      return;
    }

    const originCode = STATE.originAirport.faa || STATE.originAirport.icao;
    const destCode = STATE.destinationAirport.faa || STATE.destinationAirport.icao;
    const rangeInput = document.getElementById('route-range-input');
    const rangeVal = rangeInput ? (parseInt(rangeInput.value, 10) || 400) : 400;
    const minRunwaySel = document.getElementById('route-min-runway-select');
    const minRunwayVal = minRunwaySel ? (parseInt(minRunwaySel.value, 10) || 0) : 0;
    const speedVal = Math.max(40, Number(STATE.flightSpeed) || 135);
    const gphVal = Math.max(2, Number(STATE.flightGph) || 8.0);
    const fuelTypeVal = STATE.selectedFuelType || 'all';
    const serviceVal = STATE.selectedService || 'any';

    const btnPlan = document.getElementById('btn-plan-route');
    if (btnPlan) {
      btnPlan.disabled = true;
      btnPlan.innerHTML = '<span>⏳ Planning...</span>';
    }

    try {
      const url = `/api/airnav/route?origin=${encodeURIComponent(originCode)}&destination=${encodeURIComponent(destCode)}&range=${rangeVal}&selected=${selectedRouteIdx}&speed=${encodeURIComponent(speedVal)}&gph=${encodeURIComponent(gphVal)}&fuel_type=${encodeURIComponent(fuelTypeVal)}&service=${encodeURIComponent(serviceVal)}&min_runway=${minRunwayVal}`;
      const res = await fetch(url);
      const data = await res.json();

      if (!res.ok || !data.success) {
        if (res.status === 429 || res.status === 503 || data.rate_limited) {
          const waitHint = data.retry_after ? ` (try again in ${formatDurationHuman(data.retry_after)})` : '';
          showToast(`⏱️ ${data.message || data.error || 'Route planner temporarily rate-limited'}${waitHint}`);
        } else {
          showToast(`⚠️ ${data.message || data.error || 'Failed to compute fuel route'}`);
        }
        return;
      }

      STATE.activeRoute = data;
      renderRouteOnMap(data);
      renderRouteItinerary(data);
      updateOriginVectorLine(); // Re-snap vector to nearest route stop
      const btnClear = document.getElementById('btn-clear-route');
      if (btnClear) btnClear.style.display = 'block';

      const sourceTag = data.engine === 'local' ? ' (local)' : ((data.stale_fallback || data.from_cache) ? ' (cached)' : '');
      showToast(`✈️ Route computed${sourceTag}: ${data.route_string} (${data.total_distance || ''})`);
    } catch (err) {
      showToast(`⚠️ Fuel route calculation failed (${err.message}).`);
    } finally {
      if (btnPlan) {
        btnPlan.disabled = false;
        btnPlan.innerHTML = '<span>✈️ Plan Route</span><kbd class="ui-kbd">P</kbd>';
      }
    }
  }

  function clearFuelRoute() {
    STATE.activeRoute = null;
    if (routeLayerGroup) {
      routeLayerGroup.clearLayers();
    }
    const hud = document.getElementById('route-itinerary-hud');
    if (hud) {
      hud.style.display = 'none';
      hud.innerHTML = '';
    }
    const btnClear = document.getElementById('btn-clear-route');
    if (btnClear) btnClear.style.display = 'none';
    updateOriginVectorLine(); // Restore vector back to origin airport
    recalculateRadiusAirports();
    renderAllAirportMarkers();
  }

  function renderRouteOnMap(routeData) {
    if (!routeLayerGroup || !map || !routeData || !routeData.stops || routeData.stops.length === 0) return;

    routeLayerGroup.clearLayers();

    const latLngs = [];
    const stops = routeData.stops;

    stops.forEach((stop, idx) => {
      let lat = stop.lat;
      let lon = stop.lon;

      // Fallback coordinate lookup from client DB
      if (lat === null || lon === null || lat === undefined || lon === undefined) {
        const apt = STATE.airportsMap.get(stop.airport_code) || STATE.airportsMap.get('K' + stop.airport_code);
        if (apt) {
          lat = apt.lat;
          lon = apt.lon;
          stop.lat = lat;
          stop.lon = lon;
        }
      }

      if (lat !== null && lon !== null && !isNaN(lat) && !isNaN(lon)) {
        latLngs.push([lat, lon]);
      }
    });

    if (latLngs.length > 1) {
      // Outer glow line
      const glowPolyline = L.polyline(latLngs, {
        color: '#38bdf8',
        weight: 7,
        opacity: 0.45,
        className: 'flight-path-glow',
        interactive: false
      });
      glowPolyline.addTo(routeLayerGroup);

      // Core crisp aviation line
      const corePolyline = L.polyline(latLngs, {
        color: '#0284c7',
        weight: 3.5,
        opacity: 0.95,
        interactive: false
      });
      corePolyline.addTo(routeLayerGroup);

      // Animated dashed overlay line
      const dashPolyline = L.polyline(latLngs, {
        color: '#ffffff',
        weight: 2,
        opacity: 0.8,
        dashArray: '8, 12',
        className: 'flight-path-dashed',
        interactive: false
      });
      dashPolyline.addTo(routeLayerGroup);

      // Smoothly pan & fit bounds to include entire flight path
      map.fitBounds(glowPolyline.getBounds(), {
        padding: [70, 70],
        maxZoom: 12
      });
    }

    // Refresh markers to render unified route waypoint badges
    recalculateRadiusAirports();
    renderAllAirportMarkers();
  }

  function renderRouteItinerary(routeData) {
    const hud = document.getElementById('route-itinerary-hud');
    if (!hud || !routeData) return;

    const stops = routeData.stops || [];
    let stopsHtml = '';

    stops.forEach((s, idx) => {
      const isFirst = idx === 0;
      const isLast = idx === stops.length - 1;
      const badgeText = isFirst ? '🛫' : (isLast ? '🛬' : `${idx}`);
      const priceText = (() => {
        if (!s.price) return '--';
        const num = parseFloat(String(s.price).replace(/[^0-9.]/g, ''));
        if (isNaN(num)) return s.price;
        const prefix = String(s.price).trimStart().startsWith('$') ? '$' : '';
        return `${prefix}${num.toFixed(2)}`;
      })();
      const legText = s.distance_to_next ? `${s.distance_to_next}` : (isLast ? 'Destination' : '');

      stopsHtml += `
        <div class="route-stop-item" data-code="${escHtml(s.airport_code)}">
          <div class="route-stop-info">
            <span class="route-stop-idx">${escHtml(badgeText)}</span>
            <div>
              <div class="route-stop-code">${escHtml(s.airport_code)}</div>
              <div class="route-stop-name">${escHtml(s.airport_name || s.location || '')}</div>
            </div>
          </div>
          <div class="route-stop-metrics">
            <span class="route-stop-price">${escHtml(priceText)}</span>
            <span class="route-stop-leg">${escHtml(legText)}</span>
          </div>
        </div>
      `;
    });

    const savingsHtml = routeData.savings && routeData.savings > 0
      ? `<div class="route-stat-pill route-stat-savings">Est. Savings: <span class="route-stat-val">$${routeData.savings.toFixed(2)}</span></div>`
      : '';
    const estCostHtml = routeData.est_fuel_cost
      ? `<div class="route-stat-pill">Est. Fuel: <span class="route-stat-val">$${Number(routeData.est_fuel_cost).toFixed(0)}</span></div>`
      : '';
    const engineBadge = routeData.engine === 'local'
      ? `<span class="route-engine-badge" title="Computed locally from cached fuel data">⚡ Local${routeData.fuel_type && routeData.fuel_type !== 'all' ? ' • ' + escHtml(routeData.fuel_type) : ''}</span>`
      : '';

    const altRoutes = Array.isArray(routeData.routes) ? routeData.routes : [];
    const activeRouteIdx = Number(routeData.selected_route_idx || 0);
    const altChipsHtml = altRoutes.length > 1
      ? `<div class="route-alt-chips">${altRoutes.map(r => `<button type="button" class="route-alt-chip ${r.idx === activeRouteIdx ? 'active' : ''}" data-route-idx="${Number(r.idx)}" title="${escHtml(r.route)} (${escHtml(r.distance)})">#${Number(r.idx) + 1} ${escHtml(r.distance)}${r.est_fuel_cost ? ' • $' + Number(r.est_fuel_cost).toFixed(0) : ''}</button>`).join('')}</div>`
      : '';

    hud.innerHTML = `
      <div class="route-itinerary-header">
        <div class="route-itinerary-title">
          <span>✈️ Fuel Plan Itinerary</span>
          ${engineBadge}
        </div>
        <span style="font-size: 0.7rem; color: var(--text-dim);">${stops.length} Stops</span>
      </div>
      <div class="route-itinerary-stats">
        <div class="route-stat-pill">Dist: <span class="route-stat-val">${escHtml(routeData.total_distance || '--')}</span></div>
        <div class="route-stat-pill">Max Leg: <span class="route-stat-val">${escHtml(routeData.longest_leg || '--')}</span></div>
        ${estCostHtml}
        ${savingsHtml}
      </div>
      ${altChipsHtml}
      <div class="route-stops-list">
        ${stopsHtml}
      </div>
    `;

    hud.style.display = 'block';

    hud.querySelectorAll('.route-alt-chip').forEach(btn => {
      btn.addEventListener('click', function () {
        const idx = parseInt(this.getAttribute('data-route-idx'), 10) || 0;
        planFuelRoute(idx);
      });
    });

    hud.querySelectorAll('.route-stop-item').forEach(item => {
      item.addEventListener('click', function () {
        const code = this.getAttribute('data-code');
        const apt = STATE.airportsMap.get(code) || STATE.airportsMap.get('K' + code);
        if (apt) {
          map.flyTo([apt.lat, apt.lon], 10, { duration: 0.8 });
          openAirportPopup(apt, false);
        }
      });
    });
  }

  function applyPersistedOriginAirportFromStorage() {
    try {
      const savedIcao = localStorage.getItem(ORIGIN_AIRPORT_STORAGE_KEY);
      if (savedIcao) {
        let clean = savedIcao.toUpperCase().trim();
        if (clean.startsWith('{')) {
          try {
            const parsed = JSON.parse(clean);
            clean = (parsed.icao || parsed.faa || '').toUpperCase().trim();
          } catch (e) {}
        }
        const apt = STATE.airportsMap.get(clean) || (clean.startsWith('K') ? STATE.airportsMap.get(clean.slice(1)) : STATE.airportsMap.get('K' + clean));
        if (apt) {
          STATE.originAirport = {
            icao: apt.icao,
            faa: apt.faa || apt.icao,
            iata: apt.iata || '',
            name: apt.name,
            city: apt.city,
            state: apt.state,
            lat: apt.lat,
            lon: apt.lon
          };
          STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
          STATE.isLocked = true;
          updateCirclePosition(apt.lat, apt.lon);
          if (map) {
            map.setView([apt.lat, apt.lon], map.getZoom(), { animate: false });
          }
          updateOriginVectorLine();
          updateUIControls();
        }
      }
    } catch (e) {
      console.warn('Failed to restore origin airport from localStorage:', e);
    }

    // Restore saved flight parameters (Gallons, GPH, Cruise Speed, and Sort By Trip Cost)
    try {
      const savedParams = localStorage.getItem(FLIGHT_PARAMS_STORAGE_KEY);
      if (savedParams) {
        const parsed = JSON.parse(savedParams);
        if (typeof parsed.gallons === 'number' && !isNaN(parsed.gallons)) STATE.flightGallons = parsed.gallons;
        if (typeof parsed.gph === 'number' && !isNaN(parsed.gph)) STATE.flightGph = parsed.gph;
        if (typeof parsed.speed === 'number' && !isNaN(parsed.speed)) STATE.flightSpeed = parsed.speed;
        if (typeof parsed.sortByTripCost === 'boolean') STATE.sortByTripCost = parsed.sortByTripCost;
      }
    } catch (e) {
      console.warn('Failed to restore flight params from localStorage:', e);
    }

    updateOriginUI();
  }

  /**
   * Computes great-circle distance and initial bearing from active Origin Airport
   * to a target airport. Returns null if no Origin Airport is configured or if target is origin itself.
   */
  function getOriginDistanceInfo(apt) {
    if (!STATE.originAirport || !apt) return null;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const originIcao = (STATE.originAirport.icao || '').toUpperCase().trim();
    const originFaa = (STATE.originAirport.faa || '').toUpperCase().trim();

    // If target airport is the origin airport itself, return null so badge doesn't show redundant 0.0 mi
    if ((cleanIcao && cleanIcao === originIcao) || (cleanFaa && cleanFaa === originFaa)) {
      return null;
    }

    const originLat = STATE.originAirport.lat;
    const originLon = STATE.originAirport.lon;
    const distMiles = haversineMiles(originLat, originLon, apt.lat, apt.lon);
    const bearing = calculateBearing(originLat, originLon, apt.lat, apt.lon);
    const originIdent = STATE.originAirport.faa || STATE.originAirport.icao;
    return {
      distMiles: distMiles,
      distFormatted: formatDistance(distMiles),
      bearing: bearing,
      direction: getCompassDirection(bearing),
      originIdent: originIdent,
      originName: STATE.originAirport.name
    };
  }

  /**
   * Calculates round-trip fuel burn and total cost back to the starting airport
   * matching the original fuel checker logic:
   *   dist_nm = dist_miles / 1.15078
   *   fuel_cost = gallons * price
   *   if dist_nm > 0: used_to_return = taxi_takeoff (2 gal) + (dist_nm / speed_kts * gph)
   *   total_cost = (used_to_return * price) + fuel_cost
   * Returns { distNm, usedToReturnGal, fuelCost, totalCost, gallons, gph, speed } or null.
   */
  function calculateTripFuelCost(apt, fuelPrice) {
    if (!STATE.originAirport || !apt || typeof fuelPrice !== 'number' || isNaN(fuelPrice)) {
      return null;
    }
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const originIcao = (STATE.originAirport.icao || '').toUpperCase().trim();
    const originFaa = (STATE.originAirport.faa || '').toUpperCase().trim();

    const isOriginItself = (cleanIcao && cleanIcao === originIcao) || (cleanFaa && cleanFaa === originFaa);

    const originLat = STATE.originAirport.lat;
    const originLon = STATE.originAirport.lon;
    const distMiles = isOriginItself ? 0 : haversineMiles(originLat, originLon, apt.lat, apt.lon);
    const distNm = distMiles / 1.15078;

    const gallons = Math.max(0, Number(STATE.flightGallons) || 30);
    const gph = Math.max(1, Number(STATE.flightGph) || 8.0);
    const speed = Math.max(30, Number(STATE.flightSpeed) || 135);
    const taxiTakeoffGal = 2.0;

    const fuelCost = gallons * fuelPrice;
    let usedToReturnGal = 0;
    if (distNm > 0.05) {
      usedToReturnGal = taxiTakeoffGal + ((distNm / speed) * gph);
    }
    const totalCost = (usedToReturnGal * fuelPrice) + fuelCost;

    return {
      isOriginItself: isOriginItself,
      distNm: distNm,
      distMiles: distMiles,
      usedToReturnGal: usedToReturnGal,
      fuelCost: fuelCost,
      totalCost: totalCost,
      gallons: gallons,
      gph: gph,
      speed: speed
    };
  }

  /**
   * Computes route stop metadata if airport is part of the currently active flight route.
   * Returns { index, isFirst, isLast, label, price, distance_to_next, heading_to_next } or null.
   */
  function getRouteStopInfo(apt) {
    if (!STATE.activeRoute || !STATE.activeRoute.stops || STATE.activeRoute.stops.length === 0 || !apt) return null;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const stops = STATE.activeRoute.stops;

    for (let idx = 0; idx < stops.length; idx++) {
      const stop = stops[idx];
      const stopCode = (stop.airport_code || '').toUpperCase().trim();
      if (cleanIcao === stopCode || cleanFaa === stopCode || (stopCode.startsWith('K') && (cleanFaa === stopCode.slice(1) || cleanIcao === stopCode.slice(1))) || ('K' + cleanFaa === stopCode) || ('K' + cleanIcao === stopCode)) {
        const isFirst = idx === 0;
        const isLast = idx === stops.length - 1;
        const badgeLabel = isFirst ? '🛫 START' : (isLast ? '🛬 END' : `🛑 STOP ${idx}`);
        return {
          index: idx,
          isFirst: isFirst,
          isLast: isLast,
          label: badgeLabel,
          price: stop.price,
          distance_to_next: stop.distance_to_next,
          heading_to_next: stop.heading_to_next
        };
      }
    }
    return null;
  }

  // Unit conversion multipliers to meters (for Leaflet circle)
  const UNIT_TO_METERS = {
    mi: 1609.344,
    NM: 1852.0,
    km: 1000.0
  };

  // Multiplier to statute miles (for calculation)
  const UNIT_TO_MILES = {
    mi: 1.0,
    NM: 1.15078,
    km: 0.621371
  };

  // Map & Overlay References
  let map = null;
  let radiusCircle = null;
  let centerReticleMarker = null;
  let radiusResizeMarker = null;
  let isRadarHandleDragging = false;
  let isResizeHandleDragging = false;
  let lastRadarHandleDragEndAt = 0;
  let radarHandleDragRaf = null;
  let vectorLine = null;
  let originVectorLine = null;
  let originVectorLabel = null;
  let markersLayerGroup = null;
  let routeLayerGroup = null;
  let animFrameId = null;
  let mousePendingPos = null;
  let lastMouseClientPos = null;
  let isMapDragging = false;
  let airportCanvasEl = null;
  let airportCanvasCtx = null;
  let aeroScaleControl = null;
  let scaleToggleBtn = null;
  let nexradLayer = null;
  let nexradToggleBtn = null;
  let nexradRefreshTimer = null;
  let isNexradEnabled = false;

  // --- Spatial Grid Indexing ---
  function buildSpatialGridIndex() {
    STATE.spatialGrid.clear();
    const size = STATE.gridBucketSize;
    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      const latB = Math.floor(apt.lat / size);
      const lonB = Math.floor(apt.lon / size);
      const key = `${latB},${lonB}`;
      let bucket = STATE.spatialGrid.get(key);
      if (!bucket) {
        bucket = [];
        STATE.spatialGrid.set(key, bucket);
      }
      bucket.push(apt);
    }
  }

  /**
   * Fast spatial grid bounding query.
   * Returns a small candidate subset of airports intersecting the radius circle bounding box.
   */
  function querySpatialCandidates(centerLat, centerLon, radiusMiles) {
    const latDelta = radiusMiles / 68.7;
    const minLat = Math.max(-89.9, centerLat - latDelta);
    const maxLat = Math.min(89.9, centerLat + latDelta);

    const maxAbsLat = Math.max(Math.abs(minLat), Math.abs(maxLat));
    const cosLat = Math.max(0.01, Math.cos(maxAbsLat * Math.PI / 180));
    const lonDelta = Math.min(180.0, radiusMiles / (68.7 * cosLat));

    const minLon = centerLon - lonDelta;
    const maxLon = centerLon + lonDelta;

    const size = STATE.gridBucketSize;
    const minLatB = Math.floor(minLat / size);
    const maxLatB = Math.floor(maxLat / size);
    const minLonB = Math.floor(minLon / size);
    const maxLonB = Math.floor(maxLon / size);

    const candidates = [];
    for (let latB = minLatB; latB <= maxLatB; latB++) {
      for (let lonB = minLonB; lonB <= maxLonB; lonB++) {
        const bucket = STATE.spatialGrid.get(`${latB},${lonB}`);
        if (bucket) {
          for (let k = 0; k < bucket.length; k++) {
            const a = bucket[k];
            // Fast bounding box check
            if (a.lat >= minLat && a.lat <= maxLat && a.lon >= minLon && a.lon <= maxLon) {
              candidates.push(a);
            }
          }
        }
      }
    }
    return candidates;
  }

  // --- Spatial Math Functions ---
  /**
   * Great circle distance using Haversine formula (returns statute miles)
   */
  function haversineMiles(lat1, lon1, lat2, lon2) {
    const R = 3958.8; // Earth radius in statute miles
    const dLat = (lat2 - lat1) * Math.PI / 180;
    const dLon = (lon2 - lon1) * Math.PI / 180;
    const a =
      Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) *
      Math.sin(dLon / 2) * Math.sin(dLon / 2);
    const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    return R * c;
  }

  /**
   * Initial bearing from point 1 to point 2 in degrees (0-360)
   */
  function calculateBearing(lat1, lon1, lat2, lon2) {
    const y = Math.sin((lon2 - lon1) * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180);
    const x = Math.cos(lat1 * Math.PI / 180) * Math.sin(lat2 * Math.PI / 180) -
              Math.sin(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) * Math.cos((lon2 - lon1) * Math.PI / 180);
    const brng = (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
    return Math.round(brng);
  }

  function getCompassDirection(bearing) {
    const directions = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
    const idx = Math.round(bearing / 22.5) % 16;
    return directions[idx];
  }

  /**
   * Converts distance in statute miles to the user's active display unit
   */
  function formatDistance(distMiles) {
    if (STATE.radiusUnit === 'NM') {
      return `${(distMiles / 1.15078).toFixed(1)} NM`;
    } else if (STATE.radiusUnit === 'km') {
      return `${(distMiles * 1.60934).toFixed(1)} km`;
    }
    return `${distMiles.toFixed(1)} mi`;
  }

  /**
   * Formats an ISO 8601 timestamp into a sleek relative time string (e.g. 'Just now', '15m ago', '3h ago', '2d ago').
   */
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
    const ageHours = Math.floor(ageMin / 60);
    if (ageHours < 24) return `${ageHours}h ago`;
    const ageDays = Math.floor(ageHours / 24);
    return `${ageDays}d ago`;
  }

  /**
   * Formats a duration in seconds using adaptive units:
   * seconds (<60s), minutes (<=60m), hours (>60m..24h), and days (>24h).
   */
  function formatDurationHuman(totalSeconds) {
    const secs = Math.max(1, Math.round(Number(totalSeconds) || 0));
    if (secs < 60) return `${secs}s`;
    const mins = Math.ceil(secs / 60);
    if (mins <= 60) return `${mins}m`;
    if (mins <= 1440) {
      const hrs = Math.floor(mins / 60);
      const remMins = mins % 60;
      return remMins > 0 ? `${hrs}h ${remMins}m` : `${hrs}h`;
    }
    const totalHours = Math.floor(mins / 60);
    const days = Math.floor(totalHours / 24);
    const remHrs = totalHours % 24;
    return remHrs > 0 ? `${days}d ${remHrs}h` : `${days}d`;
  }

  /**
   * Validates if a string is a legitimate quote date rather than runway heading (e.g. 18/36, 11/29) or hours (24/7).
   */
  function isValidQuoteDate(str) {
    if (!str || typeof str !== 'string') return false;
    str = str.trim();
    if (!str) return false;
    const lower = str.toLowerCase();
    if (['jet-a', '100-ll', 'saf', 'avgas', '24/7', '24/7/365'].includes(lower)) return false;

    // DD-Mmm or DD-Mmm-YYYY (e.g. 23-Aug, 07-Oct-2026)
    const mDash = str.match(/^(\d{1,2})-([A-Za-z]{3})(?:-(\d{2,4}))?$/);
    if (mDash) {
      const day = parseInt(mDash[1], 10);
      const months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
      return day >= 1 && day <= 31 && months.includes(mDash[2].toLowerCase());
    }

    // MM/DD/YYYY or M/D/YY (must have 3 parts including year; 2-part XX/YY rejected as it's almost always a runway)
    const mSlash = str.match(/^(\d{1,2})\/(\d{1,2})\/(\d{2,4})$/);
    if (mSlash) {
      const month = parseInt(mSlash[1], 10);
      const day = parseInt(mSlash[2], 10);
      const year = parseInt(mSlash[3], 10);
      if (mSlash[3].length === 4 && (year < 1990 || year > 2100)) return false;
      return month >= 1 && month <= 12 && day >= 1 && day <= 31;
    }

    // YYYY-MM-DD
    const mIso = str.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (mIso) {
      const year = parseInt(mIso[1], 10);
      const month = parseInt(mIso[2], 10);
      const day = parseInt(mIso[3], 10);
      return year >= 1990 && year <= 2100 && month >= 1 && month <= 12 && day >= 1 && day <= 31;
    }

    return false;
  }

  /**
   * Cleans FBO notes by stripping invalid Quote references (e.g. Quote: 18/36).
   */
  function cleanFboNotes(notes) {
    if (!notes || typeof notes !== 'string') return '';
    return notes
      .replace(/(?:^|\s*•\s*)Quote:\s*([^\s•]+)/gi, (match, q) => isValidQuoteDate(q) ? match : '')
      .replace(/\bAirNav Public Retail Fuel Feed\b/gi, 'Public Retail Fuel Feed')
      .replace(/\bAirNav Local Fuel Feed\b/gi, 'Retail FBO Fuel Feed')
      .replace(/\bAirNav\s+/gi, '')
      .replace(/^\s*•\s*/, '')
      .replace(/\s*•\s*$/, '')
      .replace(/\s*•\s*•\s*/g, ' • ')
      .trim();
  }

  function cleanFboDisplayName(name) {
    if (!name || typeof name !== 'string') return 'Airport Fuel Island';
    return name
      .replace(/\bAirNav Reported Fuel Island\b/gi, 'Airport Fuel Island')
      .replace(/\bAirNav\s+/gi, '')
      .trim() || 'Airport Fuel Island';
  }

  function formatShortDate(dateOrIso) {
    if (!dateOrIso || typeof dateOrIso !== 'string') return '';
    const trimmed = dateOrIso.trim();
    if (!trimmed) return '';
    if (/^\d{1,2}-[A-Za-z]{3}(?:-\d{2,4})?$/i.test(trimmed)) {
      return trimmed;
    }
    const monthNames = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const nowYear = new Date().getFullYear();

    const mIso = trimmed.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
    if (mIso) {
      const y = parseInt(mIso[1], 10);
      const m = parseInt(mIso[2], 10);
      const d = parseInt(mIso[3], 10);
      if (m >= 1 && m <= 12 && d >= 1 && d <= 31) {
        const dd = String(d).padStart(2, '0');
        return y === nowYear ? `${dd}-${monthNames[m - 1]}` : `${dd}-${monthNames[m - 1]}-${y}`;
      }
    }

    const parsedMs = Date.parse(trimmed);
    if (!isNaN(parsedMs)) {
      const dt = new Date(parsedMs);
      const dd = String(dt.getDate()).padStart(2, '0');
      const mon = monthNames[dt.getMonth()];
      const yr = dt.getFullYear();
      return yr === nowYear ? `${dd}-${mon}` : `${dd}-${mon}-${yr}`;
    }

    return trimmed;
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

  function _parseQuoteDateAgeDays(quoteDate) {
    if (!quoteDate || typeof quoteDate !== 'string') return null;
    const nowMs = Date.now();
    const mMatch = quoteDate.trim().match(/^(\d{1,2})-([A-Za-z]{3})(?:-(\d{4}))?$/i);
    if (mMatch) {
      const day = parseInt(mMatch[1], 10);
      const monthNames = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
      const monthIdx = monthNames.indexOf(mMatch[2].toLowerCase());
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
    if (!isNaN(parsed)) {
      return Math.max(0, (nowMs - parsed) / 86400000);
    }
    return null;
  }

  /**
   * Pure helper: returns true quote age in days (preferring FBO quote_date over scrape
   * timestamp so a recent scrape never masks an old quote), or null if unknown.
   */
  const STALE_QUOTE_DAYS = 30;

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
        quoteDate: quoteDate,
        ageDays: fAge,
        isPilotReported: Boolean(fuelInfo.pilot_reported),
        reportedAt: fuelInfo.reported_at || null,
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
        if (m && isValidQuoteDate(m[1])) {
          cand = m[1];
        }
      }
      let fboReportedAt = null;
      if (fbo.pilot_reported && fbo.fuels) {
        for (const fval of Object.values(fbo.fuels)) {
          if (fval && fval.reported_at && (!fboReportedAt || fval.reported_at > fboReportedAt)) {
            fboReportedAt = fval.reported_at;
          }
        }
      }
      if (!cand && fboReportedAt) {
        cand = fboReportedAt.slice(0, 10);
      }
      if (cand) {
        let qAge = _parseQuoteDateAgeDays(cand);
        if (fboReportedAt && !isNaN(Date.parse(fboReportedAt))) {
          qAge = Math.max(0, (nowMs - Date.parse(fboReportedAt)) / 86400000);
        }
        if (
          !best
          || (qAge !== null && (best.ageDays === null || qAge < best.ageDays))
        ) {
          best = {
            quoteDate: cand,
            ageDays: qAge,
            isPilotReported: Boolean(fbo.pilot_reported),
            reportedAt: fboReportedAt,
          };
        }
      }
    }
    return best || { quoteDate: null, ageDays: null, isPilotReported: false, reportedAt: null };
  }

  function _getFreshestQuoteDateForAirport(canonical, fuelInfo = null) {
    return _getFreshestFboQuoteInfo(canonical, fuelInfo).quoteDate;
  }

  function getAirportQuoteAgeDays(apt, fuelInfo = null) {
    if (!apt) return null;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
    const nowMs = Date.now();

    let confirmAge = null;
    if (canonical.last_confirmed_at) {
      const confMs = Date.parse(canonical.last_confirmed_at);
      if (!isNaN(confMs)) {
        confirmAge = Math.max(0, (nowMs - confMs) / 86400000);
      }
    }

    const fboInfo = _getFreshestFboQuoteInfo(canonical, fuelInfo);
    const quoteAge = fboInfo.ageDays;
    if (quoteAge !== null) {
      return confirmAge !== null ? Math.min(quoteAge, confirmAge) : quoteAge;
    }

    const fallbackAges = [];
    if (confirmAge !== null) fallbackAges.push(confirmAge);

    const fetchedAt = canonical.fetched_at
      || (STATE.customPrices[cleanIcao] && STATE.customPrices[cleanIcao].fetched_at)
      || (cleanFaa && STATE.customPrices[cleanFaa] && STATE.customPrices[cleanFaa].fetched_at)
      || null;
    if (fetchedAt) {
      const fMs = Date.parse(fetchedAt);
      if (!isNaN(fMs)) fallbackAges.push(Math.max(0, (nowMs - fMs) / 86400000));
    }
    if (canonical.last_updated) {
      const uMs = Date.parse(canonical.last_updated);
      if (!isNaN(uMs)) fallbackAges.push(Math.max(0, (nowMs - uMs) / 86400000));
    }

    if (fallbackAges.length === 0) return null;
    return Math.min(...fallbackAges);
  }

  function isAirportQuoteStale(apt, fuelInfo = null) {
    const ageDays = getAirportQuoteAgeDays(apt, fuelInfo);
    return ageDays !== null && ageDays > STALE_QUOTE_DAYS;
  }

  /**
   * Evaluates and formats the airport fuel quote/update date and staleness.
   * Direct pilot confirmations/reports take precedence over older AirNav FBO quotes.
   */
  function getAirportDateInfo(apt, fuelInfo) {
    if (!apt) return null;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
    setSelectedMarkerHighlight(canonical.icao);

    // 1. Check freshest FBO / AirNav / Pilot-Reported quote
    const fboInfo = _getFreshestFboQuoteInfo(canonical, fuelInfo);
    const fboQuoteDate = fboInfo.quoteDate;
    const fboAgeDays = fboInfo.ageDays;

    // 2. Check fetched_at / last_updated / confirmation
    const fetchedAt = canonical.fetched_at || (STATE.customPrices[cleanIcao] && STATE.customPrices[cleanIcao].fetched_at) || (cleanFaa && STATE.customPrices[cleanFaa] && STATE.customPrices[cleanFaa].fetched_at) || null;
    const lastUpdated = canonical.last_updated || null;
    const confirmCount = Number(canonical.confirm_count || 0);
    const lastConfirmedAt = canonical.last_confirmed_at || null;
    const confirmAgeDays = lastConfirmedAt && !isNaN(Date.parse(lastConfirmedAt))
      ? Math.max(0, (Date.now() - Date.parse(lastConfirmedAt)) / 86400000)
      : null;
    const isConfirmed = Boolean(confirmCount > 0 && confirmAgeDays !== null && confirmAgeDays <= 14);
    const usedConfirmation = Boolean(
      lastConfirmedAt
      && confirmAgeDays !== null
      && (fboAgeDays === null || confirmAgeDays <= fboAgeDays)
    );
    const ageDays = getAirportQuoteAgeDays(canonical, fuelInfo);

    let dateStr = '';
    let relStr = '';
    let prefix = 'Updated: ';
    const isStale = ageDays !== null ? ageDays > 30 : false;
    let title = '';

    if (usedConfirmation) {
      dateStr = formatShortDate(lastConfirmedAt) || formatRelativeTime(lastConfirmedAt) || 'Today';
      relStr = formatRelativeTime(lastConfirmedAt);
      prefix = 'Confirmed: ';
      title = `Pilot Confirmed: ${dateStr}${relStr ? ` (${relStr})` : ''}${fboQuoteDate ? ` • Fallback quote: ${formatShortDate(fboQuoteDate)}` : ''}`;
    } else if (fboQuoteDate) {
      dateStr = formatShortDate(fboQuoteDate);
      if (fboInfo.isPilotReported && fboInfo.reportedAt) {
        relStr = formatRelativeTime(fboInfo.reportedAt);
      } else if (fetchedAt) {
        relStr = formatRelativeTime(fetchedAt);
      }
      prefix = fboInfo.isPilotReported ? 'Reported: ' : 'Quote: ';
      title = fboInfo.isPilotReported
        ? `Pilot Price Report: ${dateStr}${relStr ? ` (${relStr})` : ''}`
        : `FBO Fuel Quote: ${dateStr}${fetchedAt ? ` (Fetched ${fetchedAt})` : ''}`;
    } else if (lastUpdated) {
      dateStr = formatShortDate(lastUpdated) || lastUpdated;
      relStr = fetchedAt ? formatRelativeTime(fetchedAt) : '';
      prefix = 'Updated: ';
      title = `Last Updated: ${dateStr}${fetchedAt ? ` (Fetched ${fetchedAt})` : ''}`;
    } else if (fetchedAt) {
      relStr = formatRelativeTime(fetchedAt);
      dateStr = relStr || 'Recently';
      prefix = 'Updated: ';
      title = `Fetched: ${fetchedAt}`;
    }

    if (!dateStr) {
      return null;
    }

    if (isConfirmed && !usedConfirmation) {
      title = `✓ Confirmed by ${confirmCount} pilot${confirmCount > 1 ? 's' : ''} (${formatRelativeTime(lastConfirmedAt)}) • ${title}`;
    } else if (isConfirmed && usedConfirmation && confirmCount > 1) {
      title = `✓ Confirmed by ${confirmCount} pilots • ${title}`;
    } else if (isStale && ageDays !== null) {
      title = `⚠️ Quote is ${Math.floor(ageDays)}d old • ${title}`;
    }

    return {
      dateStr: dateStr,
      quoteDate: usedConfirmation ? null : fboQuoteDate,
      fallbackQuoteDate: fboQuoteDate,
      usedConfirmation: usedConfirmation,
      prefix: prefix,
      fetchedAt: fetchedAt,
      lastUpdated: lastUpdated,
      relStr: relStr,
      label: dateStr,
      isStale: isStale,
      ageDays: ageDays,
      isConfirmed: isConfirmed,
      confirmCount: confirmCount,
      lastConfirmedAt: lastConfirmedAt,
      title: title
    };
  }

  // --- Priority Fuel Profile Preference Helpers ---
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
    if (pf === 'none') {
      opt.textContent = '⛽ All Avgas (Lowest Price)';
    } else if (pf === 'Jet-A' || pf === 'SAF') {
      opt.textContent = `⛽ All Fuels (${pf} Priority)`;
    } else {
      opt.textContent = `⛽ All Avgas (${pf} Priority)`;
    }
  }

  function applyPriorityFuelSetting(rawFuel, { refreshUI = true } = {}) {
    const nextPf = normalizePriorityFuel(rawFuel);
    const changed = STATE.priorityFuel !== nextPf;
    STATE.priorityFuel = nextPf;
    updateFuelFilterAllOptionLabel();

    if (refreshUI && changed && STATE.airportsMap && STATE.airportsMap.size > 0) {
      STATE.prevSidebarSignature = '';
      renderAllAirportMarkers();
      renderFavoritesPanel();
      if (STATE.activePopupIcao) {
        const popApt = STATE.airportsMap.get(STATE.activePopupIcao);
        if (popApt) updateActivePopupContent(popApt);
      }
      if (STATE.selectedAirport) {
        showSelectedAirportHUD(STATE.selectedAirport);
      }
      if (STATE.activeAirportModal && typeof renderModalContent === 'function') {
        const cleanModalIcao = String(STATE.activeAirportModal.icao || '').toUpperCase().trim();
        const freshModalApt = STATE.airportsMap.get(cleanModalIcao) || STATE.activeAirportModal;
        renderModalContent(freshModalApt, false);
      }
    }
    return nextPf;
  }

  function syncPriorityFuelFromAuthUser(refreshUI = true) {
    const targetPf = (STATE.authUser && STATE.authUser.priority_fuel)
      ? STATE.authUser.priority_fuel
      : '100LL';
    return applyPriorityFuelSetting(targetPf, { refreshUI });
  }

  // --- Price Extraction & Filtering ---
  /**
   * Checks if an airport has active fetched live fuel prices in session state.
   */
  function hasFetchedPrice(airport) {
    if (!airport) return false;
    const cleanIcao = (airport.icao || '').toUpperCase().trim();
    const cleanFaa = (airport.faa || '').toUpperCase().trim();
    if (STATE.fetchedAirports) {
      if (cleanIcao && STATE.fetchedAirports.has(cleanIcao)) return true;
      if (cleanFaa && STATE.fetchedAirports.has(cleanFaa)) return true;
    }
    if (STATE.customPrices) {
      if (cleanIcao && STATE.customPrices[cleanIcao] && Object.keys(STATE.customPrices[cleanIcao]).length > 0) return true;
      if (cleanFaa && STATE.customPrices[cleanFaa] && Object.keys(STATE.customPrices[cleanFaa]).length > 0) return true;
    }
    if (airport.fbos && airport.fbos.length > 0) return true;
    if (airport.fetched_at || (airport.best_price !== null && airport.best_price !== undefined)) return true;
    return false;
  }

  /**
   * Computes the effective non-jet fuel price for an airport based on active filters.
   * Returns null if airport has not been fetched on demand or has no matching commercial fuel prices.
   */
  function getEffectiveFuelInfo(airport) {
    if (!airport) return null;
    const cleanIcao = (airport.icao || '').toUpperCase().trim();
    const cleanFaa = (airport.faa || '').toUpperCase().trim();
    const canonicalApt = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || airport;

    if (!hasFetchedPrice(canonicalApt)) {
      return null;
    }
    if (!canonicalApt.fbos || canonicalApt.fbos.length === 0) {
      if (canonicalApt.best_price && typeof canonicalApt.best_price === 'number' && canonicalApt.best_price > 0) {
        return {
          price: canonicalApt.best_price,
          type: canonicalApt.primary_fuel || '100LL',
          service: 'Self-Serve',
          label: `${canonicalApt.primary_fuel || '100LL'}`,
          fboName: 'Local FBO',
          phone: '',
          quote_date: null
        };
      }
      return null;
    }

    const custom = STATE.customPrices[cleanIcao] || (cleanFaa ? STATE.customPrices[cleanFaa] : null) || STATE.customPrices[airport.icao];
    const priorityFuel = getActivePriorityFuel();
    const eligiblePrices = [];

    // Scan all FBOs at this airport
    for (let i = 0; i < canonicalApt.fbos.length; i++) {
      const fbo = canonicalApt.fbos[i];
      const fuels = fbo.fuels || {};
      for (const [fuelKey, fuelObj] of Object.entries(fuels)) {
        if (!fuelObj || fuelObj.price === undefined) continue;
        // Ignore Jet-A/SAF by default unless explicitly filtered or chosen as profile priority fuel
        if (fuelObj.type === 'Jet-A' || fuelObj.type === 'SAF') {
          const explicitlyFiltered = STATE.selectedFuelType === fuelObj.type;
          const profilePrioritized = STATE.selectedFuelType === 'all' && priorityFuel === fuelObj.type;
          if (!explicitlyFiltered && !profilePrioritized) continue;
        }

        // Filter by Fuel Type
        if (STATE.selectedFuelType !== 'all') {
          if (fuelObj.type !== STATE.selectedFuelType) continue;
        }

        // Filter by Service Type
        if (STATE.selectedService === 'self' && fuelObj.service !== 'Self-Serve') continue;
        if (STATE.selectedService === 'full' && fuelObj.service !== 'Full-Serve') continue;

        let price = fuelObj.price;
        if (custom && custom[fuelKey] !== undefined) {
          price = custom[fuelKey];
        }

        if (price && typeof price === 'number' && price > 0) {
          eligiblePrices.push({
            price: price,
            type: fuelObj.type,
            service: fuelObj.service,
            label: fuelObj.label || `${fuelObj.type} (${fuelObj.service})`,
            fboName: fbo.name,
            phone: fbo.phone,
            quote_date: fbo.quote_date || null
          });
        }
      }
    }

    if (eligiblePrices.length === 0) {
      return null;
    }

    // Prioritize the user's configured priority fuel when viewing All Avgas/Fuels
    let pool = eligiblePrices;
    if (STATE.selectedFuelType === 'all' && priorityFuel !== 'none') {
      const prioPrices = eligiblePrices.filter(p => p.type === priorityFuel);
      if (prioPrices.length > 0) {
        pool = prioPrices;
      }
    }

    // Sort to find lowest price in the prioritized pool for this airport
    pool.sort((a, b) => a.price - b.price);
    return pool[0];
  }

  /**
   * Evaluates if an airport/fuel matches the currently selected price quantile and freshness filter.
   */
  function matchesPriceTier(fuelInfo, isSearched, apt = null) {
    const selected = STATE.selectedPriceTier || 'all';
    let tierOk = true;

    if (selected === 'priced-only') {
      tierOk = fuelInfo !== null && typeof fuelInfo.price === 'number';
    } else if (selected === 'stale') {
      tierOk = Boolean(fuelInfo && typeof fuelInfo.price === 'number' && isAirportQuoteStale(apt, fuelInfo));
    } else if (selected === 'unpriced') {
      tierOk = fuelInfo === null;
    } else if (selected === 'no-fuel') {
      tierOk = isSearched && fuelInfo === null;
    } else if (selected !== 'all') {
      if (!fuelInfo || typeof fuelInfo.price !== 'number' || isAirportQuoteStale(apt, fuelInfo)) {
        tierOk = false;
      } else {
        const tierInfo = getFuelTierInfo(fuelInfo.price);
        tierOk = Boolean(tierInfo && tierInfo.tier === selected);
      }
    }

    if (!tierOk) return false;

    if (STATE.selectedMaxAgeDays > 0) {
      if (!fuelInfo || typeof fuelInfo.price !== 'number') {
        return false;
      }
      if (apt) {
        const ageDays = getAirportQuoteAgeDays(apt, fuelInfo);
        if (ageDays === null || ageDays > STATE.selectedMaxAgeDays) {
          return false;
        }
      }
    }

    return true;
  }

  /**
   * Returns comprehensive color, label, and style metadata for a fuel price based on 5-tier quintiles.
   */
  function getFuelTierInfo(price) {
    if (price === null || price === undefined || isNaN(price)) {
      return {
        tier: 'unpriced',
        tierClass: 'tier-ident',
        label: 'Unpriced',
        sublabel: 'Unfetched',
        color: '#64748b',
        priceColor: '#94a3b8',
        badgeBg: 'rgba(15, 23, 42, 0.88)',
        badgeBorder: 'rgba(148, 163, 184, 0.2)',
        glow: 'rgba(148, 163, 184, 0.3)',
        alpha: 0.55
      };
    }
    const p20 = STATE.p20 ?? 5.20;
    const p40 = STATE.p40 ?? 5.80;
    const p60 = STATE.p60 ?? 6.40;
    const p80 = STATE.p80 ?? 7.00;

    if (price <= p20) {
      return {
        tier: 'ultra-cheap',
        tierClass: 'tier-ultra-cheap',
        label: 'Ultra-Cheap',
        sublabel: 'Best Value (0–20%)',
        color: '#10b981', // Emerald Green
        priceColor: '#34d399',
        badgeBg: 'rgba(6, 78, 59, 0.92)',
        badgeBorder: '#10b981',
        glow: 'rgba(16, 185, 129, 0.5)',
        alpha: 0.90
      };
    } else if (price <= p40) {
      return {
        tier: 'budget',
        tierClass: 'tier-budget',
        label: 'Budget',
        sublabel: 'Cheap (20–40%)',
        color: '#06b6d4', // Cyan / Teal
        priceColor: '#22d3ee',
        badgeBg: 'rgba(8, 51, 68, 0.92)',
        badgeBorder: '#06b6d4',
        glow: 'rgba(6, 182, 212, 0.5)',
        alpha: 0.85
      };
    } else if (price <= p60) {
      return {
        tier: 'avg',
        tierClass: 'tier-avg',
        label: 'Moderate',
        sublabel: 'Average (40–60%)',
        color: '#38bdf8', // Sky Blue
        priceColor: '#38bdf8',
        badgeBg: 'rgba(15, 23, 42, 0.92)',
        badgeBorder: '#38bdf8',
        glow: 'rgba(56, 189, 248, 0.4)',
        alpha: 0.80
      };
    } else if (price <= p80) {
      return {
        tier: 'high',
        tierClass: 'tier-high',
        label: 'High',
        sublabel: 'Above Avg (60–80%)',
        color: '#f59e0b', // Amber / Orange
        priceColor: '#fbbf24',
        badgeBg: 'rgba(69, 26, 3, 0.92)',
        badgeBorder: '#f59e0b',
        glow: 'rgba(245, 158, 11, 0.5)',
        alpha: 0.85
      };
    } else {
      return {
        tier: 'exp',
        tierClass: 'tier-exp',
        label: 'Expensive',
        sublabel: 'Premium (80–100%)',
        color: '#ec4899', // Vivid Magenta / Fuchsia Pink
        priceColor: '#f472b6',
        badgeBg: 'rgba(80, 7, 36, 0.92)',
        badgeBorder: '#ec4899',
        glow: 'rgba(236, 72, 153, 0.55)',
        alpha: 0.90
      };
    }
  }

  // --- Tri-Unit Aviation Map Scale Control (mi, NM, km in Bottom-Left) ---
  function getNiceScaleNumber(maxUnits) {
    if (maxUnits <= 0) return 1;
    const pow10 = Math.pow(10, Math.floor(Math.log10(maxUnits)));
    const d = maxUnits / pow10;
    let factor = 1;
    if (d >= 5) {
      factor = 5;
    } else if (d >= 2) {
      factor = 2;
    } else {
      factor = 1;
    }
    const val = factor * pow10;
    return val >= 1 ? Math.round(val) : parseFloat(val.toPrecision(2));
  }

  function updateScaleButtonState(isExpanded) {
    if (scaleToggleBtn) {
      if (isExpanded) {
        scaleToggleBtn.classList.add('active');
        scaleToggleBtn.setAttribute('aria-expanded', 'true');
      } else {
        scaleToggleBtn.classList.remove('active');
        scaleToggleBtn.setAttribute('aria-expanded', 'false');
      }
    }
  }

  const AeroScaleControl = L.Control.extend({
    options: {
      position: 'bottomright',
      maxWidth: 110,
      updateWhenIdle: false
    },

    onAdd: function (mapInstance) {
      this._map = mapInstance;
      const container = L.DomUtil.create('div', 'leaflet-control-aero-scale');
      this._container = container;
      this._buildDom();
      this._update();

      this._map.on('zoom', this._update, this);
      this._map.on('move', this._update, this);
      this._map.on('viewreset', this._update, this);
      this._map.on('resize', this._update, this);
      this._map.whenReady(this._update, this);

      return container;
    },

    onRemove: function () {
      if (this._map) {
        this._map.off('zoom', this._update, this);
        this._map.off('move', this._update, this);
        this._map.off('viewreset', this._update, this);
        this._map.off('resize', this._update, this);
      }
    },

    collapse: function () {
      if (this._container) {
        this._container.classList.add('scale-collapsed');
      }
      updateScaleButtonState(false);
    },

    expand: function () {
      if (this._container) {
        this._container.classList.remove('scale-collapsed');
      }
      updateScaleButtonState(true);
      this._update();
    },

    toggle: function () {
      if (this.isCollapsed()) {
        this.expand();
      } else {
        this.collapse();
      }
    },

    isCollapsed: function () {
      return this._container ? this._container.classList.contains('scale-collapsed') : false;
    },

    _buildDom: function () {
      this._container.innerHTML = `
        <div class="aero-scale-hud">
          <div class="aero-scale-header" id="aero-scale-header-toggle" title="Click to collapse scale">
            <div class="aero-scale-header-left">
              <span class="aero-scale-title">RADAR SCALE</span>
              <span class="aero-scale-lat-indicator" id="aero-scale-lat-ind">--°</span>
            </div>
            <button type="button" class="aero-scale-close-btn" id="aero-scale-close-btn" title="Collapse Scale" aria-label="Collapse Scale">&times;</button>
          </div>
          <div class="aero-scale-row aero-scale-mi">
            <span class="aero-scale-unit-label">mi</span>
            <div class="aero-scale-bar-wrapper">
              <div class="aero-scale-bar" id="aero-scale-bar-mi"></div>
            </div>
            <span class="aero-scale-val" id="aero-scale-val-mi">-- mi</span>
          </div>
          <div class="aero-scale-row aero-scale-nm">
            <span class="aero-scale-unit-label">NM</span>
            <div class="aero-scale-bar-wrapper">
              <div class="aero-scale-bar" id="aero-scale-bar-nm"></div>
            </div>
            <span class="aero-scale-val" id="aero-scale-val-nm">-- NM</span>
          </div>
          <div class="aero-scale-row aero-scale-km">
            <span class="aero-scale-unit-label">km</span>
            <div class="aero-scale-bar-wrapper">
              <div class="aero-scale-bar" id="aero-scale-bar-km"></div>
            </div>
            <span class="aero-scale-val" id="aero-scale-val-km">-- km</span>
          </div>
        </div>
      `;
      this._latInd = this._container.querySelector('#aero-scale-lat-ind');
      this._barMi = this._container.querySelector('#aero-scale-bar-mi');
      this._valMi = this._container.querySelector('#aero-scale-val-mi');
      this._barNm = this._container.querySelector('#aero-scale-bar-nm');
      this._valNm = this._container.querySelector('#aero-scale-val-nm');
      this._barKm = this._container.querySelector('#aero-scale-bar-km');
      this._valKm = this._container.querySelector('#aero-scale-val-km');

      const closeBtn = this._container.querySelector('#aero-scale-close-btn');
      if (closeBtn) {
        L.DomEvent.on(closeBtn, 'click', (e) => {
          L.DomEvent.preventDefault(e);
          L.DomEvent.stopPropagation(e);
          this.collapse();
        });
      }
    },

    _update: function () {
      if (!this._map) return;
      const center = this._map.getCenter();
      const lat = center.lat;
      const zoom = this._map.getZoom();
      const maxWidth = this.options.maxWidth || 110;

      // Ground resolution in meters per pixel with cos(lat) latitude correction
      const metersPerPixel = (40075016.68557849 * Math.cos(lat * Math.PI / 180)) / (256 * Math.pow(2, zoom));
      const maxMeters = maxWidth * metersPerPixel;

      if (isNaN(maxMeters) || maxMeters <= 0) return;

      if (this._latInd) {
        const dir = lat >= 0 ? 'N' : 'S';
        this._latInd.textContent = `${Math.abs(lat).toFixed(1)}°${dir}`;
      }

      this._updateUnitScale(maxMeters, 1609.344, 'mi', this._barMi, this._valMi, metersPerPixel, maxWidth);
      this._updateUnitScale(maxMeters, 1852.0, 'NM', this._barNm, this._valNm, metersPerPixel, maxWidth);
      this._updateUnitScale(maxMeters, 1000.0, 'km', this._barKm, this._valKm, metersPerPixel, maxWidth);
    },

    _updateUnitScale: function (maxMeters, metersPerUnit, unitLabel, barEl, valEl, metersPerPixel, maxWidth) {
      const maxUnits = maxMeters / metersPerUnit;
      const niceNum = getNiceScaleNumber(maxUnits);
      const targetMeters = niceNum * metersPerUnit;
      const widthPx = Math.max(1, Math.min(maxWidth, Math.round(targetMeters / metersPerPixel)));

      if (barEl) {
        barEl.style.width = widthPx + 'px';
      }
      if (valEl) {
        valEl.textContent = `${niceNum} ${unitLabel}`;
      }
    }
  });

  L.control.aeroScale = function (options) {
    return new AeroScaleControl(options);
  };

  // --- Smooth Continuous Wheel Zoom Handler (OpenLayers / globe.adsbexchange.com Style) ---
  if (typeof L !== 'undefined' && L.Map) {
    L.Map.mergeOptions({
      smoothWheelZoom: true,
      smoothSensitivity: 1
    });

    L.Map.SmoothWheelZoom = L.Handler.extend({
      addHooks: function () {
        L.DomEvent.on(this._map._container, 'wheel', this._onWheelScroll, this);
      },

      removeHooks: function () {
        L.DomEvent.off(this._map._container, 'wheel', this._onWheelScroll, this);
        if (this._zoomAnimationId) {
          cancelAnimationFrame(this._zoomAnimationId);
        }
        clearTimeout(this._timeoutId);
        this._zoomAnimationId = null;
        this._isWheeling = false;
        this._moved = false;
        this._zooming = false;
      },

      _onWheelScroll: function (e) {
        if (!this._isWheeling) {
          this._onWheelStart(e);
        }
        this._onWheeling(e);
      },

      _onWheelStart: function (e) {
        const map = this._map;
        this._isWheeling = true;
        this._wheelMousePosition = map.mouseEventToContainerPoint(e);
        this._centerPoint = map.getSize()._divideBy(2);
        this._startLatLng = map.containerPointToLatLng(this._centerPoint);
        this._wheelMouseLatLng = map.containerPointToLatLng(this._wheelMousePosition);
        this._startZoom = map.getZoom();
        this._moved = false;
        this._zooming = true;
        this._lastWheelTime = performance.now();

        map._stop();
        if (map._panAnim) map._panAnim.stop();

        this._goalZoom = map.getZoom();
        this._prevCenter = map.getCenter();
        this._prevZoom = map.getZoom();

        cancelAnimationFrame(this._zoomAnimationId);
        this._zoomAnimationId = requestAnimationFrame(this._updateWheelZoom.bind(this));
      },

      _onWheeling: function (e) {
        const map = this._map;
        const now = performance.now();
        const timeDelta = Math.max(8, now - (this._lastWheelTime || now));
        this._lastWheelTime = now;

        let deltaPx = e.deltaY;
        if (deltaPx === undefined && e.detail) deltaPx = e.detail * 20;
        if (deltaPx === undefined && e.wheelDelta) deltaPx = -e.wheelDelta / 2;
        if (!deltaPx) return;
        if (e.deltaMode === 1) deltaPx *= 28;
        else if (e.deltaMode === 2) deltaPx *= 200;

        // Speed ramping: faster scrolling scales zoom rate exponentially
        const velocity = Math.abs(deltaPx) / timeDelta;
        let speedMultiplier = 1.0;
        if (velocity > 0.3) {
          speedMultiplier = 1.0 + Math.min(3.0, Math.pow((velocity - 0.3) * 1.5, 1.15));
        }

        const baseScale = 0.0016 * (map.options.smoothSensitivity || 1.0);
        const zoomChange = (deltaPx > 0 ? -1 : 1) * Math.min(Math.abs(deltaPx) * baseScale, 1.2) * speedMultiplier;

        this._goalZoom = this._goalZoom + zoomChange;
        this._goalZoom = Math.max(map.getMinZoom(), Math.min(map.getMaxZoom(), this._goalZoom));

        this._wheelMousePosition = map.mouseEventToContainerPoint(e);
        this._wheelMouseLatLng = map.containerPointToLatLng(this._wheelMousePosition);

        clearTimeout(this._timeoutId);
        this._timeoutId = setTimeout(this._onWheelEnd.bind(this), 220);

        if (!this._zoomAnimationId) {
          this._zoomAnimationId = requestAnimationFrame(this._updateWheelZoom.bind(this));
        }

        L.DomEvent.preventDefault(e);
        L.DomEvent.stopPropagation(e);
      },

      _onWheelEnd: function () {
        this._isWheeling = false;
      },

      _computeCenterForZoom: function (zoom) {
        const map = this._map;
        if (map.options.smoothWheelZoom === 'center') {
          return this._startLatLng || map.getCenter();
        }
        const delta = this._wheelMousePosition && this._centerPoint
          ? this._wheelMousePosition.subtract(this._centerPoint)
          : L.point(0, 0);
        if (delta.x === 0 && delta.y === 0) {
          return this._startLatLng || map.getCenter();
        }
        return map.unproject(map.project(this._wheelMouseLatLng, zoom).subtract(delta), zoom);
      },

      _updateWheelZoom: function () {
        const map = this._map;
        this._zoomAnimationId = null;

        if (!this._prevCenter) {
          this._prevCenter = map.getCenter();
          this._prevZoom = map.getZoom();
        }

        if (!map.getCenter().equals(this._prevCenter, 1e-5) || Math.abs(map.getZoom() - this._prevZoom) > 1e-4) {
          this._isWheeling = false;
          this._zooming = false;
          if (this._moved) {
            this._moved = false;
            map._moveEnd(true);
          }
          return;
        }

        const currentZoom = map.getZoom();
        const diff = this._goalZoom - currentZoom;

        if (!this._isWheeling && Math.abs(diff) < 0.005) {
          if (this._moved) {
            const finalCenter = this._computeCenterForZoom(this._goalZoom);
            map._move(finalCenter, this._goalZoom);
            map._moveEnd(true);
            this._moved = false;
          }
          this._zooming = false;
          return;
        }

        let nextZoom = Math.abs(diff) < 0.005 ? this._goalZoom : (currentZoom + diff * 0.22);
        nextZoom = Math.round(nextZoom * 1000) / 1000;
        if (nextZoom === currentZoom && Math.abs(diff) >= 0.0005) {
          nextZoom = this._goalZoom;
        }
        this._zoom = nextZoom;

        if (nextZoom !== currentZoom) {
          this._center = this._computeCenterForZoom(nextZoom);

          if (!this._moved) {
            map._moveStart(true, false);
            this._moved = true;
          }

          map._move(this._center, nextZoom);
          this._prevCenter = map.getCenter();
          this._prevZoom = map.getZoom();
        }

        this._zoomAnimationId = requestAnimationFrame(this._updateWheelZoom.bind(this));
      }
    });

    L.Map.addInitHook('addHandler', 'smoothWheelZoom', L.Map.SmoothWheelZoom);
  }

  // --- Map Initialization ---
  function initMap() {
    const commonTileOptions = {
      minZoom: 2,
      maxZoom: 20,
      maxNativeZoom: 19,
      keepBuffer: 10,
      updateWhenZooming: true,
      updateWhenIdle: false,
      updateInterval: 35
    };

    const cartoMidnight = L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?key=cb1_272f_1_6642cd2a2abfdf826cc7fc9c', {
      ...commonTileOptions,
      attribution: '&copy; CARTO &copy; OpenStreetMap'
    });

    const cartoDark = L.tileLayer('https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png?key=cb1_272f_1_6642cd2a2abfdf826cc7fc9c', {
      ...commonTileOptions,
      attribution: '&copy; <a href="https://carto.com/">CARTO</a>, &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
    });

    const osm = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      ...commonTileOptions,
      attribution: '&copy; OpenStreetMap contributors'
    });

    const satellite = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
      ...commonTileOptions,
      maxNativeZoom: 18,
      attribution: '&copy; Esri, Maxar, Earthstar Geographics'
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

    function createNexradTileUrl(bucket) {
      return `https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png?t=${bucket}`;
    }

    nexradLayer = L.tileLayer(createNexradTileUrl(Math.floor(Date.now() / 300000)), {
      minZoom: 2,
      maxZoom: 20,
      maxNativeZoom: 12,
      opacity: 0.58,
      transparent: true,
      zIndex: 350,
      crossOrigin: true,
      attribution: 'NEXRAD &copy; Iowa Environmental Mesonet (IEM)'
    });

    map = L.map('map', {
      center: [STATE.circleCenter.lat, STATE.circleCenter.lng],
      zoom: 9,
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

    // Custom zoom control that performs animated zoom transitions for + / - buttons
    const customZoomControl = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function (mapInstance) {
        const container = L.DomUtil.create('div', 'leaflet-control-zoom leaflet-bar leaflet-control');
        const zoomInBtn = L.DomUtil.create('a', 'leaflet-control-zoom-in', container);
        zoomInBtn.href = '#';
        zoomInBtn.title = 'Zoom in';
        zoomInBtn.role = 'button';
        zoomInBtn.ariaLabel = 'Zoom in';
        zoomInBtn.innerHTML = '<span aria-hidden="true">+</span>';

        const zoomOutBtn = L.DomUtil.create('a', 'leaflet-control-zoom-out', container);
        zoomOutBtn.href = '#';
        zoomOutBtn.title = 'Zoom out';
        zoomOutBtn.role = 'button';
        zoomOutBtn.ariaLabel = 'Zoom out';
        zoomOutBtn.innerHTML = '<span aria-hidden="true">&#x2212;</span>';

        L.DomEvent.disableClickPropagation(container);
        L.DomEvent.disableScrollPropagation(container);

        L.DomEvent.on(zoomInBtn, 'click', function (e) {
          L.DomEvent.preventDefault(e);
          mapInstance.zoomIn(mapInstance.options.zoomDelta || 1, { animate: true });
        });

        L.DomEvent.on(zoomOutBtn, 'click', function (e) {
          L.DomEvent.preventDefault(e);
          mapInstance.zoomOut(mapInstance.options.zoomDelta || 1, { animate: true });
        });

        return container;
      }
    });

    new customZoomControl().addTo(map);

    // Tri-unit Map Scale Control in bottom-right (Statute Miles, Nautical Miles, Kilometers)
    aeroScaleControl = L.control.aeroScale({
      position: 'bottomright',
      maxWidth: 110
    }).addTo(map);

    const baseMaps = {
      "Aero Midnight (Dark)": cartoMidnight,
      "OpenStreetMap": osm,
      "Aviation VFR (Light)": cartoDark,
      "Satellite Imagery": satellite,
      "FAA VFR Sectional": faaVfrSectional
    };

    const overlayMaps = {
      "🌧️ NEXRAD Weather Radar": nexradLayer
    };

    L.control.layers(baseMaps, overlayMaps, { position: 'topright' }).addTo(map);

    function syncNexradState(active, showNotification = false) {
      isNexradEnabled = Boolean(active);
      if (nexradToggleBtn) {
        nexradToggleBtn.classList.toggle('active', isNexradEnabled);
        nexradToggleBtn.setAttribute('aria-pressed', isNexradEnabled ? 'true' : 'false');
      }
      if (nexradRefreshTimer) {
        clearInterval(nexradRefreshTimer);
        nexradRefreshTimer = null;
      }
      if (isNexradEnabled) {
        nexradRefreshTimer = setInterval(() => {
          if (nexradLayer && map && map.hasLayer(nexradLayer)) {
            nexradLayer.setUrl(createNexradTileUrl(Math.floor(Date.now() / 300000)));
          }
        }, 300000);
        if (showNotification) {
          showToast('🌧️ Live NEXRAD Weather Radar enabled (auto-refreshes every 5m)');
        }
      } else if (showNotification) {
        showToast('🌤️ NEXRAD Weather Radar hidden');
      }
    }

    map.on('overlayadd', (e) => {
      if (e && e.layer === nexradLayer) {
        if (nexradLayer) {
          nexradLayer.setUrl(createNexradTileUrl(Math.floor(Date.now() / 300000)));
        }
        syncNexradState(true, true);
      }
    });

    map.on('overlayremove', (e) => {
      if (e && e.layer === nexradLayer) {
        syncNexradState(false, true);
      }
    });

    // Scale Toggle Button under Map Layers Control
    const ScaleToggleControl = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function () {
        const container = L.DomUtil.create('div', 'leaflet-control-scale-toggle leaflet-bar leaflet-control');
        const btn = L.DomUtil.create('a', 'leaflet-control-scale-btn', container);
        btn.href = '#';
        btn.title = 'Toggle Distance Scale (mi / NM / km) (Shortcut: M)';
        btn.role = 'button';
        btn.ariaLabel = 'Toggle Distance Scale';
        btn.innerHTML = '<span class="scale-btn-icon" aria-hidden="true">📏</span><kbd class="map-ctrl-kbd">M</kbd>';
        scaleToggleBtn = btn;

        L.DomEvent.disableClickPropagation(container);
        L.DomEvent.disableScrollPropagation(container);

        L.DomEvent.on(btn, 'click', function (e) {
          L.DomEvent.preventDefault(e);
          if (aeroScaleControl) {
            aeroScaleControl.toggle();
          }
        });

        return container;
      }
    });
    new ScaleToggleControl().addTo(map);

    // Quick NEXRAD Weather Radar Toggle Button under Scale Toggle
    const NexradToggleControl = L.Control.extend({
      options: { position: 'topright' },
      onAdd: function (mapInstance) {
        const container = L.DomUtil.create('div', 'leaflet-control-nexrad-toggle leaflet-bar leaflet-control');
        const btn = L.DomUtil.create('a', 'leaflet-control-nexrad-btn', container);
        btn.href = '#';
        btn.id = 'btn-nexrad-toggle';
        btn.title = 'Toggle Live NEXRAD Weather Radar Overlay (Shortcut: W)';
        btn.role = 'button';
        btn.ariaLabel = 'Toggle Live NEXRAD Weather Radar Overlay';
        btn.setAttribute('aria-pressed', 'false');
        btn.innerHTML = '<span class="nexrad-btn-icon" aria-hidden="true">🌧️</span><kbd class="map-ctrl-kbd">W</kbd>';
        nexradToggleBtn = btn;

        L.DomEvent.disableClickPropagation(container);
        L.DomEvent.disableScrollPropagation(container);

        L.DomEvent.on(btn, 'click', function (e) {
          L.DomEvent.preventDefault(e);
          if (!nexradLayer || !mapInstance) return;
          if (mapInstance.hasLayer(nexradLayer)) {
            mapInstance.removeLayer(nexradLayer);
          } else {
            nexradLayer.setUrl(createNexradTileUrl(Math.floor(Date.now() / 300000)));
            mapInstance.addLayer(nexradLayer);
          }
        });

        return container;
      }
    });
    new NexradToggleControl().addTo(map);

    if (window.innerWidth <= 860) {
      aeroScaleControl.collapse();
    } else {
      updateScaleButtonState(true);
    }

    // Markers layer
    markersLayerGroup = L.layerGroup().addTo(map);

    // Fuel Route layer
    routeLayerGroup = L.layerGroup().addTo(map);

    // Search Radius Circle
    const radiusMeters = getRadiusInMeters();
    radiusCircle = L.circle([STATE.circleCenter.lat, STATE.circleCenter.lng], {
      radius: radiusMeters,
      color: '#38bdf8',
      weight: 2,
      opacity: 0.85,
      dashArray: '6, 6',
      fillColor: '#0284c7',
      fillOpacity: 0.12,
      interactive: false
    }).addTo(map);

    // Center Crosshair Reticle Icon (draggable when anchored)
    const reticleIcon = L.divIcon({
      className: 'center-reticle',
      html: `
        <div class="radar-center-handle" title="Drag crosshair to reposition search radar">
          <div style="position: absolute; top: 50%; left: -6px; width: 36px; height: 2px; background: #38bdf8; transform: translateY(-50%); pointer-events: none;"></div>
          <div style="position: absolute; left: 50%; top: -6px; height: 36px; width: 2px; background: #38bdf8; transform: translateX(-50%); pointer-events: none;"></div>
          <div style="position: absolute; top: 50%; left: 50%; width: 6px; height: 6px; background: #fff; border-radius: 50%; transform: translate(-50%, -50%); pointer-events: none;"></div>
        </div>
      `,
      iconSize: [0, 0]
    });

    centerReticleMarker = L.marker([STATE.circleCenter.lat, STATE.circleCenter.lng], {
      icon: reticleIcon,
      interactive: true,
      draggable: true,
      zIndexOffset: 9200
    }).addTo(map);

    centerReticleMarker.on('dragstart', function () {
      isRadarHandleDragging = true;
      if (animFrameId) {
        cancelAnimationFrame(animFrameId);
        animFrameId = null;
      }
    });

    centerReticleMarker.on('drag', function (e) {
      const ll = e && e.target ? e.target.getLatLng() : null;
      if (!ll) return;
      STATE.circleCenter = { lat: ll.lat, lng: ll.lng };
      if (radiusCircle) {
        radiusCircle.setLatLng([ll.lat, ll.lng]);
      }
      updateRadiusResizeHandle();
      updateOriginVectorLine();
      if (!radarHandleDragRaf) {
        radarHandleDragRaf = requestAnimationFrame(() => {
          radarHandleDragRaf = null;
          recalculateRadiusAirports();
        });
      }
    });

    centerReticleMarker.on('dragend', function (e) {
      const ll = e && e.target ? e.target.getLatLng() : null;
      isRadarHandleDragging = false;
      lastRadarHandleDragEndAt = Date.now();
      if (ll) {
        STATE.circleCenter = { lat: ll.lat, lng: ll.lng };
        STATE.isLocked = true;
        updateCirclePosition(ll.lat, ll.lng);
      }
      updateUIControls();
      recalculateRadiusAirports();
    });

    // Draggable East-edge Resize Pill Handle
    const resizeHandleIcon = L.divIcon({
      className: 'radar-resize-div-icon',
      html: `<div class="radar-resize-handle" title="Drag left/right to resize radar radius">↔ ${STATE.radiusValue} ${STATE.radiusUnit}</div>`,
      iconSize: [0, 0]
    });

    radiusResizeMarker = L.marker(
      computeEastEdgeLatLng(STATE.circleCenter.lat, STATE.circleCenter.lng, radiusMeters),
      {
        icon: resizeHandleIcon,
        interactive: true,
        draggable: true,
        zIndexOffset: 9200
      }
    ).addTo(map);

    radiusResizeMarker.on('dragstart', function () {
      isRadarHandleDragging = true;
      isResizeHandleDragging = true;
      if (animFrameId) {
        cancelAnimationFrame(animFrameId);
        animFrameId = null;
      }
    });

    radiusResizeMarker.on('drag', function (e) {
      const ll = e && e.target ? e.target.getLatLng() : null;
      if (!ll) return;
      const distMiles = haversineMiles(STATE.circleCenter.lat, STATE.circleCenter.lng, ll.lat, ll.lng);
      const unitFactor = UNIT_TO_MILES[STATE.radiusUnit] || 1.0;
      const rawUnitVal = distMiles / unitFactor;
      const clamped = Math.max(10, Math.min(500, Math.round(rawUnitVal / 5) * 5));
      STATE.radiusValue = clamped;
      if (radiusCircle) {
        radiusCircle.setRadius(getRadiusInMeters());
      }
      const sliderEl = document.getElementById('radius-slider');
      if (sliderEl) sliderEl.value = clamped;
      const numEl = document.getElementById('radius-display-num');
      if (numEl) numEl.innerText = clamped;
      const handleEl = document.querySelector('.radar-resize-handle');
      if (handleEl) handleEl.textContent = `↔ ${clamped} ${STATE.radiusUnit}`;
      if (!radarHandleDragRaf) {
        radarHandleDragRaf = requestAnimationFrame(() => {
          radarHandleDragRaf = null;
          recalculateRadiusAirports();
        });
      }
    });

    radiusResizeMarker.on('dragend', function () {
      isRadarHandleDragging = false;
      isResizeHandleDragging = false;
      lastRadarHandleDragEndAt = Date.now();
      updateRadiusResizeHandle();
      updateUIControls();
      recalculateRadiusAirports();
    });

    updateRadiusResizeHandle();

    // Vector line connecting center to lowest price airport
    vectorLine = L.polyline([], {
      color: '#10b981',
      weight: 2.5,
      opacity: 0.9,
      dashArray: '5, 8',
      interactive: false
    }).addTo(map);

    // Navigational Vector line connecting center back towards Origin Airport
    originVectorLine = L.polyline([], {
      color: '#818cf8',
      weight: 2.5,
      opacity: 0.9,
      dashArray: '6, 6',
      interactive: false
    }).addTo(map);

    const vectorLabelIcon = L.divIcon({
      className: 'custom-vector-label-div-icon',
      html: '<div class="origin-vector-badge" style="display: none;"></div>',
      iconSize: [0, 0]
    });

    originVectorLabel = L.marker([STATE.circleCenter.lat, STATE.circleCenter.lng], {
      icon: vectorLabelIcon,
      interactive: false,
      zIndexOffset: 8500
    }).addTo(map);

    // Initialize fast canvas overlay for background airport dots
    initAirportCanvas();

    // Setup mouse movement, drag & click listeners
    setupMapListeners();

    updateOriginVectorLine();
  }

  function getRadiusInMeters() {
    const factor = UNIT_TO_METERS[STATE.radiusUnit] || 1609.344;
    return STATE.radiusValue * factor;
  }

  function getRadiusInMiles() {
    const factor = UNIT_TO_MILES[STATE.radiusUnit] || 1.0;
    return STATE.radiusValue * factor;
  }

  // --- Canvas Background Layer for Airport Dots (Zero DOM Bloat) ---
  let canvasBounds = null;

  function initAirportCanvas() {
    if (airportCanvasEl) return;
    airportCanvasEl = L.DomUtil.create('canvas', 'airport-dots-canvas leaflet-zoom-animated');
    airportCanvasEl.style.position = 'absolute';
    airportCanvasEl.style.pointerEvents = 'none'; // Clicks handled via map hit-testing
    airportCanvasEl.style.zIndex = '450';

    // Append to Leaflet's overlayPane so canvas is hardware-transformed with map tiles
    map.getPanes().overlayPane.appendChild(airportCanvasEl);
    airportCanvasCtx = airportCanvasEl.getContext('2d');

    const updateCanvasAndRedraw = () => {
      if (!map || !airportCanvasEl || !airportCanvasCtx) return;
      redrawAirportCanvas();
    };

    let moveRafPending = false;
    const scheduleRedraw = () => {
      if (moveRafPending) return;
      moveRafPending = true;
      requestAnimationFrame(() => {
        moveRafPending = false;
        redrawAirportCanvas();
      });
    };

    map.on('move', scheduleRedraw);
    map.on('drag', scheduleRedraw);

    // During zoom animation: perform zero CPU loops, only GPU CSS transform scaling!
    map.on('zoomanim', (e) => {
      if (!airportCanvasEl || !map || !canvasBounds || !e) return;
      const scale = map.getZoomScale(e.zoom, map.getZoom());
      const offset = map._latLngToNewLayerPoint(canvasBounds.getNorthWest(), e.zoom, e.center);
      L.DomUtil.setTransform(airportCanvasEl, offset, scale);
    });

    map.on('moveend', () => {
      syncVectorRendererIfZoomStale();
      if (radiusCircle && radiusCircle._renderer && radiusCircle._renderer._zoom === map.getZoom()) {
        radiusCircle._renderer._update();
      }
      redrawAirportCanvas();
      recalculateRadiusAirports();
    });
    map.on('zoomend', () => {
      if (radiusCircle && radiusCircle._renderer && !map._animatingZoom) {
        if (typeof radiusCircle._renderer._reset === 'function') {
          radiusCircle._renderer._reset();
        } else if (typeof radiusCircle._renderer._update === 'function') {
          radiusCircle._renderer._update();
        }
      } else if (radiusCircle && radiusCircle._renderer && typeof radiusCircle._renderer._update === 'function') {
        radiusCircle._renderer._update();
      }
      redrawAirportCanvas();
      recalculateRadiusAirports();
    });
    map.on('resize', updateCanvasAndRedraw);
    map.on('viewreset', updateCanvasAndRedraw);

    updateCanvasAndRedraw();
  }

  function redrawAirportCanvas() {
    if (!airportCanvasCtx || !map || !STATE.airports || STATE.airports.length === 0) return;

    const size = map.getSize();
    const pixelRatio = window.devicePixelRatio || 1;
    const bounds = map.getBounds();
    canvasBounds = bounds;
    const topLeft = map.latLngToLayerPoint(bounds.getNorthWest());

    // Position canvas element exactly at current layer top-left point inside overlayPane
    L.DomUtil.setPosition(airportCanvasEl, topLeft);
    L.DomUtil.setTransform(airportCanvasEl, topLeft, 1);

    // Synchronize canvas buffer dimensions with map viewport
    const targetWidth = Math.round(size.x * pixelRatio);
    const targetHeight = Math.round(size.y * pixelRatio);
    if (airportCanvasEl.width !== targetWidth || airportCanvasEl.height !== targetHeight) {
      airportCanvasEl.width = targetWidth;
      airportCanvasEl.height = targetHeight;
      airportCanvasEl.style.width = size.x + 'px';
      airportCanvasEl.style.height = size.y + 'px';
    }

    airportCanvasCtx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    airportCanvasCtx.clearRect(0, 0, size.x, size.y);

    const padLat = (bounds.getNorth() - bounds.getSouth()) * 0.15;
    const padLon = (bounds.getEast() - bounds.getWest()) * 0.15;
    const minLat = bounds.getSouth() - padLat;
    const maxLat = bounds.getNorth() + padLat;
    const minLon = bounds.getWest() - padLon;
    const maxLon = bounds.getEast() + padLon;

    const zoom = map.getZoom();
    const dotRadius = Math.max(1.2, Math.min(4.5, 0.35 * zoom));

    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      if (apt.lat < minLat || apt.lat > maxLat || apt.lon < minLon || apt.lon > maxLon) {
        continue;
      }

      // Skip drawing dot ONLY if a live interactive DOM marker is currently mounted on top
      if (STATE.markers && STATE.markers.has(apt.icao)) {
        continue;
      }

      // Compute exact layer point and offset relative to canvas element top-left
      const layerPt = map.latLngToLayerPoint([apt.lat, apt.lon]);
      const x = layerPt.x - topLeft.x;
      const y = layerPt.y - topLeft.y;

      if (x < -10 || x > size.x + 10 || y < -10 || y > size.y + 10) {
        continue;
      }

      const fuelInfo = getEffectiveFuelInfo(apt);
      const isSearched = hasFetchedPrice(apt);

      if (!matchesPriceTier(fuelInfo, isSearched, apt)) {
        continue;
      }

      if (fuelInfo) {
        if (isAirportQuoteStale(apt, fuelInfo)) {
          // Outdated (>30d) price: hollow muted silver-gray ring without tier color
          airportCanvasCtx.beginPath();
          airportCanvasCtx.arc(x, y, Math.max(1.2, dotRadius - 0.5), 0, Math.PI * 2);
          airportCanvasCtx.fillStyle = '#0f172a';
          airportCanvasCtx.globalAlpha = 0.80;
          airportCanvasCtx.fill();

          airportCanvasCtx.beginPath();
          airportCanvasCtx.arc(x, y, dotRadius + (zoom >= 8 ? 1.5 : 1.0), 0, Math.PI * 2);
          airportCanvasCtx.strokeStyle = '#94a3b8';
          airportCanvasCtx.lineWidth = 1.6;
          airportCanvasCtx.globalAlpha = 0.85;
          airportCanvasCtx.stroke();
        } else {
          const tier = getFuelTierInfo(fuelInfo.price);
          const color = tier.color;
          const alpha = tier.alpha;

          // Draw outer stroke ring / bright halo for airports with fresh fuel prices
          airportCanvasCtx.beginPath();
          airportCanvasCtx.arc(x, y, dotRadius + (zoom >= 8 ? 2.5 : 1.8), 0, Math.PI * 2);
          airportCanvasCtx.strokeStyle = color;
          airportCanvasCtx.lineWidth = 1.4;
          airportCanvasCtx.globalAlpha = 0.50;
          airportCanvasCtx.stroke();

          airportCanvasCtx.beginPath();
          airportCanvasCtx.arc(x, y, dotRadius, 0, Math.PI * 2);
          airportCanvasCtx.fillStyle = color;
          airportCanvasCtx.globalAlpha = alpha;
          airportCanvasCtx.fill();
        }
      } else if (isSearched) {
        // Searched on AirNav but confirmed NO matching commercial fuel available:
        // Render with distinct muted charcoal-slate fill and an amber-red "no-fuel" ring indicator
        airportCanvasCtx.beginPath();
        airportCanvasCtx.arc(x, y, dotRadius + (zoom >= 8 ? 2.0 : 1.4), 0, Math.PI * 2);
        airportCanvasCtx.strokeStyle = '#f43f5e'; // Rose-red ring
        airportCanvasCtx.lineWidth = 1.2;
        airportCanvasCtx.globalAlpha = 0.70;
        airportCanvasCtx.stroke();

        airportCanvasCtx.beginPath();
        airportCanvasCtx.arc(x, y, Math.max(1.0, dotRadius - 0.4), 0, Math.PI * 2);
        airportCanvasCtx.fillStyle = '#475569'; // Dark slate center
        airportCanvasCtx.globalAlpha = 0.85;
        airportCanvasCtx.fill();
      } else {
        // Unsearched / Unfetched airport: subtle neutral slate dot
        airportCanvasCtx.beginPath();
        airportCanvasCtx.arc(x, y, dotRadius, 0, Math.PI * 2);
        airportCanvasCtx.fillStyle = '#64748b';
        airportCanvasCtx.globalAlpha = 0.45;
        airportCanvasCtx.fill();
      }
    }
    airportCanvasCtx.globalAlpha = 1.0;
  }

  function isTouchDevice() {
    return (window.innerWidth <= 860) || ('ontouchstart' in window) || (navigator.maxTouchPoints > 0);
  }

  /**
   * Returns true if an airport is currently visible on the map (either explicitly
   * highlighted/pinned as a DOM marker or passing the active price tier / freshness filters).
   */
  function isAirportVisibleOnMap(apt) {
    if (!apt) return false;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    if (STATE.activeHighlightedIcaos && (
      (cleanIcao && STATE.activeHighlightedIcaos.has(cleanIcao)) ||
      (cleanFaa && STATE.activeHighlightedIcaos.has(cleanFaa))
    )) {
      return true;
    }
    const isSearched = hasFetchedPrice(apt);
    const fuelInfo = isSearched ? getEffectiveFuelInfo(apt) : null;
    return matchesPriceTier(fuelInfo, isSearched, apt);
  }

  /**
   * Spatial hit testing: finds closest airport to map click coordinates.
   * Performs oriented capsule/bounding box hit-testing in screen space:
   * 1. Dot distance: within 20px (36px on mobile/touch) of coordinate center dot
   * 2. Badge bounding box: horizontal distance |dx| <= 65px (80px on touch), vertical distance -45px <= dy <= 15px (-55px to 22px on touch)
   */
  function findAirportNearPoint(latlng, maxPixelDist = 20, options = {}) {
    if (!map || !latlng || latlng.lat === undefined || latlng.lng === undefined || !STATE.airports || STATE.airports.length === 0) return null;
    const includeBadgeHit = options.includeBadgeHit !== false;
    const isMobile = isTouchDevice();
    const hitTolerance = isMobile ? Math.max(maxPixelDist, 36) : Math.max(maxPixelDist, 20);
    const clickPt = map.latLngToContainerPoint(latlng);
    let closestApt = null;
    let bestDist = Infinity;

    // Search candidates with zoom-adaptive geographic radius (converting ~95px screen distance to miles)
    let searchRadiusMiles = isMobile ? 60 : 40;
    try {
      const p1 = clickPt;
      const p2 = map.containerPointToLatLng([p1.x + 95, p1.y]);
      const p3 = map.containerPointToLatLng([p1.x, p1.y - 75]);
      const r1 = haversineMiles(latlng.lat, latlng.lng, p2.lat, p2.lng);
      const r2 = haversineMiles(latlng.lat, latlng.lng, p3.lat, p3.lng);
      searchRadiusMiles = Math.max(isMobile ? 60 : 40, r1 * 1.5, r2 * 1.5);
    } catch (e) {
      searchRadiusMiles = 70;
    }

    const candidates = querySpatialCandidates(latlng.lat, latlng.lng, searchRadiusMiles);
    for (let i = 0; i < candidates.length; i++) {
      const apt = candidates[i];
      if (!isAirportVisibleOnMap(apt)) {
        continue;
      }
      const pt = map.latLngToContainerPoint([apt.lat, apt.lon]);
      const dx = clickPt.x - pt.x;
      const dy = clickPt.y - pt.y;
      const dotDist = Math.sqrt(dx * dx + dy * dy);

      // Hit test 1: Within dot radius (adaptive tolerance for touch / mouse)
      const isDotHit = dotDist <= hitTolerance;

      // Hit test 2: Within bubble badge bounding area only when a DOM badge is rendered
      const hasDomBadge = includeBadgeHit && Boolean(STATE.markers && STATE.markers.has(apt.icao));
      const isBadgeHit = hasDomBadge && (isMobile
        ? (Math.abs(dx) <= 80 && dy >= -55 && dy <= 22)
        : (Math.abs(dx) <= 65 && dy >= -45 && dy <= 15));

      if (isDotHit || isBadgeHit) {
        // Distance to badge center (approx 18px above coordinate point) or dot
        const badgeCenterDist = Math.sqrt(dx * dx + (dy + 18) * (dy + 18));
        const effectiveDist = Math.min(dotDist, badgeCenterDist);
        if (effectiveDist < bestDist) {
          bestDist = effectiveDist;
          closestApt = apt;
        }
      }
    }
    return closestApt;
  }

  // --- Map Event Handlers ---
  function handlePopupButtonClick(e) {
    if (!e || !e.target) return;

    const btnDetails = e.target.closest('.btn-popup-open-details');
    if (btnDetails) {
      if (e.preventDefault) e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      const icao = btnDetails.getAttribute('data-icao');
      const cleanIcao = (icao || '').toUpperCase().trim();
      const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
      if (targetApt) {
        openAirportModal(targetApt, false);
      }
      return;
    }

    const btnRefresh = e.target.closest('.btn-popup-refresh');
    if (btnRefresh) {
      if (e.preventDefault) e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      const icao = btnRefresh.getAttribute('data-icao');
      const cleanIcao = (icao || '').toUpperCase().trim();
      const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
      if (targetApt) {
        fetchAirportFuelAndHighlight(targetApt, true);
      }
      return;
    }

    const btnOrigin = e.target.closest('.btn-popup-set-origin');
    if (btnOrigin) {
      if (e.preventDefault) e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      const icao = btnOrigin.getAttribute('data-icao');
      const cleanIcao = (icao || '').toUpperCase().trim();
      const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
      if (targetApt) {
        setOriginAirport(targetApt);
      }
      return;
    }

    const btnConfirm = e.target.closest('.btn-popup-confirm-price');
    if (btnConfirm) {
      if (e.preventDefault) e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      const icao = btnConfirm.getAttribute('data-icao');
      const cleanIcao = (icao || '').toUpperCase().trim();
      const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
      if (targetApt) {
        confirmAirportPrice(targetApt, getEffectiveFuelInfo(targetApt), btnConfirm);
      }
      return;
    }

    const btnFav = e.target.closest('.btn-popup-favorite');
    if (btnFav) {
      if (e.preventDefault) e.preventDefault();
      if (e.stopPropagation) e.stopPropagation();
      const icao = btnFav.getAttribute('data-icao');
      const cleanIcao = (icao || '').toUpperCase().trim();
      const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
      if (targetApt) {
        toggleFavoriteAirport(targetApt);
      }
      return;
    }
  }

  function isolatePopupEvents(popup) {
    if (!popup) return;
    const el = popup.getElement ? popup.getElement() : (popup._container || null);
    if (el) {
      if (!el._aerofuelEventsIsolated) {
        el._aerofuelEventsIsolated = true;
        L.DomEvent.disableClickPropagation(el);
        L.DomEvent.disableScrollPropagation(el);
        const stopProp = (e) => {
          if (e && e.stopPropagation) e.stopPropagation();
          if (e && e.originalEvent && e.originalEvent.stopPropagation) {
            e.originalEvent.stopPropagation();
          }
        };
        el.addEventListener('mousemove', stopProp);
        el.addEventListener('pointermove', stopProp);
        el.addEventListener('mouseenter', stopProp);
        el.addEventListener('mouseover', stopProp);
        el.addEventListener('pointerdown', stopProp);
        el.addEventListener('pointerup', stopProp);
        el.addEventListener('mousedown', stopProp);
        el.addEventListener('mouseup', stopProp);
      }
      if (!el._aerofuelButtonListenerAttached) {
        el._aerofuelButtonListenerAttached = true;
        el.addEventListener('click', handlePopupButtonClick);
      }
    }
  }

  function setupMapListeners() {
    const mapContainer = map.getContainer();

    // Listen for Leaflet popup lifecycle events for event isolation and state tracking
    map.on('popupopen', function (e) {
      if (e && e.popup) {
        isolatePopupEvents(e.popup);
        activeAirportPopup = e.popup;
      }
    });

    map.on('popupclose', function (e) {
      if (e && e.popup && (activeAirportPopup === e.popup || (STATE.activePopupIcao && (!activeAirportPopup || !activeAirportPopup.isOpen())))) {
        STATE.activePopupIcao = null;
        activeAirportPopup = null;
        recalculateRadiusAirports();
      }
    });

    function settleAfterDrag(mouseEvt) {
      if (!isMapDragging) return;
      isMapDragging = false;
      if (STATE.radarEnabled && !STATE.isLocked && map) {
        if (mouseEvt) {
          const latlng = map.mouseEventToLatLng(mouseEvt);
          if (latlng) {
            mousePendingPos = latlng;
            if (!animFrameId) {
              animFrameId = requestAnimationFrame(handleMouseMoveFrame);
            }
          }
        }
      }
    }

    map.on('dragstart', function () {
      isMapDragging = true;
      cancelPendingMouseHoverFrame();
      clearAllTransientHoverMarkers();
    });

    map.on('dragend', function (e) {
      settleAfterDrag(e && e.originalEvent ? e.originalEvent : null);
    });

    window.addEventListener('mouseup', function (e) {
      if (isMapDragging) {
        settleAfterDrag(mapContainer && mapContainer.contains(e.target) ? e : null);
      }
    });

    // Track mouse move for 60 FPS circle repositioning (in Free Scan) or single airport tooltip hover
    mapContainer.addEventListener('mousemove', function (e) {
      if (isRadarHandleDragging) {
        return;
      }
      if (isMapDragging || (e.buttons !== undefined && e.buttons > 0)) {
        return;
      }
      lastMouseClientPos = { x: e.clientX, y: e.clientY };
      const latlng = map.mouseEventToLatLng(e);
      if (latlng) {
        mousePendingPos = latlng;
        if (!animFrameId) {
          animFrameId = requestAnimationFrame(handleMouseMoveFrame);
        }
      }
    });

    function clearHoverOnMapExit() {
      cancelPendingMouseHoverFrame();
      if (!STATE.radarEnabled) {
        clearRadarOffHoverMarker();
      } else {
        clearLockedRadarHoverMarker();
        if (hoveredAirportIcao || STATE.hoveredAirport || STATE.hoveredCanvasApt) {
          hoveredAirportIcao = null;
          STATE.hoveredAirport = null;
          STATE.hoveredCanvasApt = null;
          if (STATE.lowestAirport) {
            updateBestDealHUD(STATE.lowestAirport, STATE.airportsInRadius);
          } else {
            updateBestDealHUD(null, []);
          }
        }
      }
    }

    mapContainer.addEventListener('mouseleave', clearHoverOnMapExit);
    document.addEventListener('mouseleave', clearHoverOnMapExit);
    window.addEventListener('blur', clearHoverOnMapExit);

    // Smooth map panning & dragging without jumping to center
    map.on('move', function () {
      if (isTouchDevice() && STATE.radarEnabled && !STATE.isLocked && map) {
        const center = map.getCenter();
        STATE.circleCenter = { lat: center.lat, lng: center.lng };
        updateCirclePosition(center.lat, center.lng);
        updateOriginVectorLine();
      } else if (!isMapDragging && !STATE.isLocked && mousePendingPos && map) {
        updateOriginVectorLine();
      }
    });

    map.on('moveend zoomend', function () {
      if (isTouchDevice() && STATE.radarEnabled && !STATE.isLocked && map) {
        const center = map.getCenter();
        STATE.circleCenter = { lat: center.lat, lng: center.lng };
        updateCirclePosition(center.lat, center.lng);
        recalculateRadiusAirports();
      }
    });

    map.on('movestart zoomstart', function () {
      cancelPendingMouseHoverFrame();
      clearAllTransientHoverMarkers();
    });

    // Click map to inspect clicked airport OR move anchored radar center on empty map click
    map.on('click', function (e) {
      if (Date.now() - lastRadarHandleDragEndAt < 150) {
        return;
      }
      // Spatial hit test for canvas airport dots & bubble badge offsets
      const clickedApt = findAirportNearPoint(e.latlng, isTouchDevice() ? 36 : 20);
      if (clickedApt) {
        fetchAirportFuelAndHighlight(clickedApt);
        return;
      }
      if (STATE.radarEnabled) {
        STATE.circleCenter = { lat: e.latlng.lat, lng: e.latlng.lng };
        STATE.isLocked = true;
        updateCirclePosition(e.latlng.lat, e.latlng.lng);
        updateUIControls();
        recalculateRadiusAirports();
      } else if (!STATE.radarEnabled && STATE.selectedAirport) {
        cancelRadarOffHoverFade();
        isSelectedAirportPinned = false;
        STATE.selectedAirport = null;
        updateBestDealHUD(null, []);
        recalculateRadiusAirports();
      }
    });

    // Keyboard shortcuts
    window.addEventListener('keydown', function (e) {
      if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA' || e.target.isContentEditable) {
        if (e.code === 'Escape') {
          e.target.blur();
          const dropdown = document.getElementById('search-dropdown');
          if (dropdown) dropdown.style.display = 'none';
        }
        return;
      }

      if (e.code === 'Escape') {
        let handled = false;
        if (activeAirportPopup && map) {
          map.closePopup(activeAirportPopup);
          activeAirportPopup = null;
          STATE.activePopupIcao = null;
          handled = true;
        }
        const hadOpenModal = Boolean(document.querySelector('.modal-backdrop.open'));
        closeModal();
        closeAuthModal();
        const dsModal = document.getElementById('data-source-modal-backdrop');
        if (dsModal) dsModal.classList.remove('open');
        if (hadOpenModal) handled = true;
        if (!handled) {
          const closeHudBtn = document.getElementById('btn-close-selected') || document.getElementById('btn-close-best-deal');
          if (closeHudBtn) {
            const hudEl = document.getElementById('best-deal-hud');
            if (hudEl && hudEl.style.display !== 'none') {
              closeHudBtn.click();
            }
          }
        }
        return;
      }

      const modalOpen = document.querySelector('.modal-backdrop.open');
      if (!modalOpen && (e.code === 'Space' || e.key === ' ') && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        e.stopPropagation();
        if (e.repeat || !STATE.radarEnabled) return;
        if (document.activeElement && document.activeElement.tagName === 'BUTTON') {
          document.activeElement.blur();
        }
        STATE.isLocked = !STATE.isLocked;
        updateUIControls();
        if (!STATE.isLocked) {
          clearLockedRadarHoverMarker();
          if (mousePendingPos && !animFrameId) {
            animFrameId = requestAnimationFrame(handleMouseMoveFrame);
          }
          showToast('📡 Free Scan ON — press Space to anchor');
        } else {
          recalculateRadiusAirports();
          showToast('📍 Radar anchored');
        }
        return;
      }

      if (modalOpen || e.ctrlKey || e.metaKey || e.altKey) return;

      const keyLower = String(e.key || '').toLowerCase();
      if (e.key === '/') {
        const searchEl = document.getElementById('airport-search');
        if (searchEl) {
          e.preventDefault();
          searchEl.focus();
          searchEl.select();
        }
        return;
      }

      if (e.code === 'KeyR' || keyLower === 'r') {
        e.preventDefault();
        setRadarEnabled(!STATE.radarEnabled);
      } else if (e.code === 'KeyH' || keyLower === 'h') {
        e.preventDefault();
        setHoverInfoEnabled(!STATE.hoverInfoEnabled);
      } else if (e.code === 'KeyU' || keyLower === 'u') {
        e.preventDefault();
        const units = ['mi', 'NM', 'km'];
        const nextUnit = units[(units.indexOf(STATE.radiusUnit) + 1) % units.length];
        document.querySelector(`.unit-btn[data-unit="${nextUnit}"]`)?.click();
      } else if (e.code === 'KeyP' || keyLower === 'p') {
        const btnPlan = document.getElementById('btn-plan-route');
        if (btnPlan && !btnPlan.disabled) {
          e.preventDefault();
          btnPlan.click();
        }
      } else if (e.code === 'KeyX' || keyLower === 'x') {
        const btnClear = document.getElementById('btn-clear-route');
        if (btnClear && btnClear.style.display !== 'none') {
          e.preventDefault();
          btnClear.click();
        }
      } else if (e.code === 'KeyB' || keyLower === 'b') {
        const btnSnap = document.getElementById('btn-snap-origin');
        if (btnSnap && btnSnap.style.display !== 'none') {
          e.preventDefault();
          btnSnap.click();
        }
      } else if (e.code === 'KeyL' || keyLower === 'l') {
        e.preventDefault();
        document.getElementById('sidebar-toggle-btn')?.click();
      } else if (e.code === 'KeyT' || keyLower === 't') {
        e.preventDefault();
        document.getElementById('legend-toggle-btn')?.click();
      } else if (e.code === 'KeyM' || keyLower === 'm') {
        e.preventDefault();
        if (aeroScaleControl && typeof aeroScaleControl.toggle === 'function') {
          aeroScaleControl.toggle();
        }
      } else if (e.code === 'KeyW' || keyLower === 'w') {
        e.preventDefault();
        document.getElementById('btn-nexrad-toggle')?.click();
      } else if (['Digit1', 'Digit2', 'Digit3', 'Digit4', 'Digit5'].includes(e.code) || ['1', '2', '3', '4', '5'].includes(e.key)) {
        if (!STATE.radarEnabled) return;
        const presetVals = ['25', '50', '100', '250', '500'];
        const idx = e.code && e.code.startsWith('Digit') ? parseInt(e.code.slice(5), 10) - 1 : parseInt(e.key, 10) - 1;
        const targetVal = presetVals[idx];
        if (targetVal) {
          e.preventDefault();
          document.querySelector(`.chip-btn[data-val="${targetVal}"]`)?.click();
        }
      } else {
        const hudEl = document.getElementById('best-deal-hud');
        const hudVisible = Boolean(hudEl && hudEl.style.display !== 'none');
        if (!hudVisible) return;
        if (e.code === 'KeyC' || keyLower === 'c') {
          e.preventDefault();
          (document.getElementById('btn-fly-selected') || document.getElementById('btn-fly-lowest'))?.click();
        } else if (e.code === 'KeyS' || keyLower === 's') {
          e.preventDefault();
          (document.getElementById('btn-details-selected') || document.getElementById('btn-details-lowest'))?.click();
        } else if (e.code === 'KeyO' || keyLower === 'o') {
          e.preventDefault();
          (document.getElementById('btn-origin-selected') || document.getElementById('btn-origin-lowest'))?.click();
        }
      }
    });

    window.addEventListener('keyup', function (e) {
      if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA' || e.target.isContentEditable)) {
        return;
      }
      const modalOpen = document.querySelector('.modal-backdrop.open');
      if (!modalOpen && (e.code === 'Space' || e.key === ' ') && !e.ctrlKey && !e.metaKey && !e.altKey) {
        // Prevent focused toolbar <button> elements from firing a duplicate click on Space keyup
        e.preventDefault();
        e.stopPropagation();
      }
    });
  }

  function cancelPendingMouseHoverFrame() {
    if (animFrameId) {
      cancelAnimationFrame(animFrameId);
      animFrameId = null;
    }
    mousePendingPos = null;
    lastMouseClientPos = null;
  }

  function isPointerInsideMarkerElement(icao) {
    if (!icao || !lastMouseClientPos) return false;
    const el = document.getElementById(`marker-${icao}`);
    if (!el || !el.isConnected) return false;
    const { x, y } = lastMouseClientPos;
    const pad = 6;
    const targets = [el.querySelector('.fuel-price-badge'), el.querySelector('.badge-origin-extension')].filter(Boolean);
    if (targets.length === 0) targets.push(el);
    for (let i = 0; i < targets.length; i++) {
      const rect = targets[i].getBoundingClientRect();
      if (rect && (rect.width > 0 || rect.height > 0)) {
        if (x >= rect.left - pad && x <= rect.right + pad && y >= rect.top - pad && y <= rect.bottom + pad) {
          return true;
        }
      }
    }
    return false;
  }

  let hoveredAirportIcao = null;
  let lockedRadarHoverIcao = null;
  let isMouseOverHoverBubble = false;
  let radarOffHoverTimeout = null;
  let radarOffFadeAnimTimeout = null;
  let isMouseOverHud = false;
  let isSelectedAirportPinned = false;

  function cancelRadarOffHoverFade() {
    if (radarOffHoverTimeout) {
      clearTimeout(radarOffHoverTimeout);
      radarOffHoverTimeout = null;
    }
    if (radarOffFadeAnimTimeout) {
      clearTimeout(radarOffFadeAnimTimeout);
      radarOffFadeAnimTimeout = null;
    }
    const hud = document.getElementById('best-deal-hud');
    if (hud) {
      hud.classList.remove('fade-out');
    }
  }

  function scheduleRadarOffHoverFade() {
    cancelRadarOffHoverFade();
    if (STATE.radarEnabled || isSelectedAirportPinned || isMouseOverHud) return;
    const hud = document.getElementById('best-deal-hud');
    if (!hud || hud.style.display === 'none') return;

    radarOffHoverTimeout = setTimeout(() => {
      if (STATE.radarEnabled || isSelectedAirportPinned || isMouseOverHud) return;
      const h = document.getElementById('best-deal-hud');
      if (h && h.style.display !== 'none') {
        h.classList.add('fade-out');
        radarOffFadeAnimTimeout = setTimeout(() => {
          if (STATE.radarEnabled || isSelectedAirportPinned || isMouseOverHud) return;
          h.style.display = 'none';
          h.classList.remove('fade-out');
          document.body.classList.remove('has-active-airport-hud');
          STATE.selectedAirport = null;
        }, 500);
      }
    }, 5000);
  }

  function attachHudHoverListeners() {
    const hud = document.getElementById('best-deal-hud');
    if (!hud || hud._aerofuelHoverListenersAttached) return;
    hud._aerofuelHoverListenersAttached = true;
    hud.addEventListener('mouseenter', () => {
      isMouseOverHud = true;
      cancelRadarOffHoverFade();
    });
    hud.addEventListener('mouseleave', () => {
      isMouseOverHud = false;
      if (!STATE.radarEnabled && !isSelectedAirportPinned && STATE.selectedAirport) {
        scheduleRadarOffHoverFade();
      }
    });
  }

  function renderSingleHoverMarker(apt) {
    if (!apt) return;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const originIcao = STATE.originAirport ? (STATE.originAirport.icao || '').toUpperCase().trim() : null;
    const originFaa = STATE.originAirport ? (STATE.originAirport.faa || '').toUpperCase().trim() : null;
    const isOrigin = Boolean(originIcao && (cleanIcao === originIcao || (cleanFaa && cleanFaa === originFaa)));
    const activePopupIcao = STATE.activePopupIcao ? STATE.activePopupIcao.toUpperCase().trim() : null;
    const isPopupOpen = Boolean(activePopupIcao && (cleanIcao === activePopupIcao || (cleanFaa && cleanFaa === activePopupIcao)));

    const isFetched = hasFetchedPrice(apt);
    const fuelInfo = isFetched ? getEffectiveFuelInfo(apt) : null;
    const tierClass = getMarkerTierClass(apt, fuelInfo, isFetched);
    const hasPriceClass = fuelInfo ? 'has-fuel-price' : 'no-fuel-price';
    const badgeInnerHtml = getBadgeHtml(apt, fuelInfo, isFetched);
    const routeInfo = getRouteStopInfo(apt);
    const isRouteWaypoint = Boolean(routeInfo);
    const originClass = (isOrigin && !isRouteWaypoint) ? 'is-origin' : '';
    const routeClass = isRouteWaypoint ? 'is-route-waypoint' : '';
    const zOffset = isPopupOpen ? 11500 : (isRouteWaypoint ? 11000 : (isOrigin ? 9000 : 1200));

    let markerObj = STATE.markers.get(apt.icao);

    if (!markerObj) {
      const iconHtml = `
        <div class="airport-marker-container ${tierClass} ${hasPriceClass} in-radius ${originClass} ${routeClass} is-hover-bubble" id="marker-${escHtml(apt.icao)}" title="${escHtml(apt.icao)} - ${escHtml(apt.name)} (${escHtml(apt.city)}, ${escHtml(apt.state)})">
          <div class="origin-ribbon" style="${isOrigin && !isRouteWaypoint ? 'display: flex;' : 'display: none;'}">🛫 ORIGIN</div>
          <div class="origin-pulse-ring" style="${isOrigin ? 'display: block;' : 'display: none;'}"></div>
          <div class="route-ribbon" style="${isRouteWaypoint ? 'display: flex;' : 'display: none;'}">${routeInfo ? escHtml(routeInfo.label) : ''}</div>
          <div class="lowest-ribbon" style="display: none;">🏆 LOWEST</div>
          <div class="pulse-ring" style="display: none;"></div>
          <div class="fuel-price-badge ${hasPriceClass} ${tierClass}">
            ${badgeInnerHtml}
          </div>
          <div class="marker-dot"></div>
        </div>
      `;

      const markerIcon = L.divIcon({
        className: 'custom-airport-div-icon',
        html: iconHtml,
        iconSize: [0, 0]
      });

      const marker = L.marker([apt.lat, apt.lon], { icon: markerIcon });
      marker.on('click', function (e) {
        const domEvt = e && e.originalEvent;
        let isOriginClick = Boolean(domEvt && domEvt.target && domEvt.target.closest && domEvt.target.closest('.badge-origin-extension'));
        if (!isOriginClick && domEvt) {
          const markerEl = document.getElementById(`marker-${apt.icao}`);
          const extEl = markerEl ? markerEl.querySelector('.badge-origin-extension') : null;
          if (extEl && extEl.getBoundingClientRect) {
            const rect = extEl.getBoundingClientRect();
            const cx = domEvt.clientX;
            const cy = domEvt.clientY;
            if (cx !== undefined && cy !== undefined && cx >= rect.left && cx <= rect.right && cy >= rect.top && cy <= rect.bottom) {
              isOriginClick = true;
            }
          }
        }
        if (isOriginClick) {
          return;
        }
        if (e) {
          L.DomEvent.stopPropagation(e);
          if (e.originalEvent) {
            L.DomEvent.stopPropagation(e.originalEvent);
          }
        }
        fetchAirportFuelAndHighlight(apt);
      });
      marker.on('add', function () {
        attachMarkerDomListeners(apt.icao, apt);
      });

      marker.addTo(markersLayerGroup);
      markerObj = { marker, apt, tierClass, fuelInfo, isHoverOnly: true };
      STATE.markers.set(apt.icao, markerObj);
      marker.setZIndexOffset(zOffset);
      attachMarkerDomListeners(apt.icao, apt);
    } else {
      markerObj.marker.setZIndexOffset(zOffset);
      const el = document.getElementById(`marker-${apt.icao}`);
      if (el) {
        el.classList.add('in-radius', 'is-hover-bubble');
        updateMarkerBadgeContent(apt);
        attachMarkerDomListeners(apt.icao, apt, el);
      }
    }
  }

  function clearAllTransientHoverMarkers(keepIcao = null) {
    const cleanKeep = keepIcao ? String(keepIcao).toUpperCase().trim() : null;
    if (!cleanKeep || (hoveredAirportIcao && hoveredAirportIcao.toUpperCase().trim() !== cleanKeep)) {
      hoveredAirportIcao = null;
      isMouseOverHoverBubble = false;
    }
    if (!cleanKeep || (lockedRadarHoverIcao && lockedRadarHoverIcao.toUpperCase().trim() !== cleanKeep)) {
      lockedRadarHoverIcao = null;
      isMouseOverHoverBubble = false;
    }

    const originIcao = STATE.originAirport ? (STATE.originAirport.icao || '').toUpperCase().trim() : null;
    const originFaa = STATE.originAirport ? (STATE.originAirport.faa || '').toUpperCase().trim() : null;
    const destIcao = STATE.destinationAirport ? (STATE.destinationAirport.icao || '').toUpperCase().trim() : null;
    const destFaa = STATE.destinationAirport ? (STATE.destinationAirport.faa || '').toUpperCase().trim() : null;
    const activePopupIcao = STATE.activePopupIcao ? STATE.activePopupIcao.toUpperCase().trim() : null;
    const selIcao = (isSelectedAirportPinned && STATE.selectedAirport && STATE.selectedAirport.icao)
      ? String(STATE.selectedAirport.icao).toUpperCase().trim()
      : null;
    const selFaa = (isSelectedAirportPinned && STATE.selectedAirport && STATE.selectedAirport.faa)
      ? String(STATE.selectedAirport.faa).toUpperCase().trim()
      : null;

    let removedAny = false;
    for (const [mIcao, markerObj] of Array.from(STATE.markers.entries())) {
      const cleanM = (mIcao || '').toUpperCase().trim();
      const aptObj = (markerObj && markerObj.apt) || STATE.airportsMap.get(cleanM) || (cleanM.startsWith('K') ? STATE.airportsMap.get(cleanM.slice(1)) : STATE.airportsMap.get('K' + cleanM)) || { icao: cleanM, faa: cleanM };
      const mFaa = (aptObj.faa || '').toUpperCase().trim();

      if (cleanKeep && (cleanM === cleanKeep || (mFaa && mFaa === cleanKeep))) continue;

      const isOrigin = Boolean(originIcao && (cleanM === originIcao || (originFaa && (cleanM === originFaa || mFaa === originFaa))));
      const isDest = Boolean(destIcao && (cleanM === destIcao || (destFaa && (cleanM === destFaa || mFaa === destFaa))));
      const isPopupOpen = Boolean(activePopupIcao && (cleanM === activePopupIcao || (mFaa && mFaa === activePopupIcao)));
      const isRouteWaypoint = Boolean(getRouteStopInfo(aptObj));
      const isPinnedSelected = Boolean(selIcao && (cleanM === selIcao || (selFaa && (cleanM === selFaa || mFaa === selFaa))));

      const isInRadarHighlight = Boolean(
        STATE.radarEnabled &&
        !(markerObj && markerObj.isHoverOnly) &&
        (
          (STATE.prevInRadiusIcaos && STATE.prevInRadiusIcaos.has(mIcao)) ||
          (STATE.activeHighlightedIcaos && (STATE.activeHighlightedIcaos.has(cleanM) || (mFaa && STATE.activeHighlightedIcaos.has(mFaa))))
        )
      );

      if (!isOrigin && !isDest && !isPopupOpen && !isRouteWaypoint && !isPinnedSelected && !isInRadarHighlight) {
        if (markerObj && markerObj.marker && markersLayerGroup) {
          markersLayerGroup.removeLayer(markerObj.marker);
        }
        STATE.markers.delete(mIcao);
        if (!STATE.radarEnabled && STATE.activeHighlightedIcaos) {
          STATE.activeHighlightedIcaos.delete(cleanM);
          if (mFaa) STATE.activeHighlightedIcaos.delete(mFaa);
          if (cleanM.startsWith('K') && cleanM.length === 4) {
            STATE.activeHighlightedIcaos.delete(cleanM.slice(1));
          } else if (cleanM.length === 3) {
            STATE.activeHighlightedIcaos.delete('K' + cleanM);
          }
        }
        removedAny = true;
      } else {
        const el = document.getElementById(`marker-${mIcao}`);
        if (el) {
          el.classList.remove('is-hover-bubble');
        }
      }
    }

    // Belt-and-suspenders sweep: remove any orphaned hover-bubble layers directly from markersLayerGroup
    if (markersLayerGroup && typeof markersLayerGroup.eachLayer === 'function') {
      const trackedLayers = new Set();
      for (const markerObj of STATE.markers.values()) {
        if (markerObj && markerObj.marker) trackedLayers.add(markerObj.marker);
      }
      const orphanLayers = [];
      markersLayerGroup.eachLayer((layer) => {
        if (trackedLayers.has(layer)) return;
        const el = layer && typeof layer.getElement === 'function' ? layer.getElement() : null;
        if (el && el.querySelector && el.querySelector('.is-hover-bubble')) {
          orphanLayers.push(layer);
        }
      });
      for (let i = 0; i < orphanLayers.length; i++) {
        markersLayerGroup.removeLayer(orphanLayers[i]);
        removedAny = true;
      }
    }

    if (removedAny) {
      redrawAirportCanvas();
    }
    return removedAny;
  }

  function clearRadarOffHoverMarker(keepIcao = null) {
    clearAllTransientHoverMarkers(keepIcao);
    if (!STATE.radarEnabled && !isSelectedAirportPinned && STATE.selectedAirport) {
      scheduleRadarOffHoverFade();
    }
  }

  function clearLockedRadarHoverMarker(keepIcao = null) {
    clearAllTransientHoverMarkers(keepIcao);
  }

  function handleRadarOffHover(latlng) {
    if (!STATE.hoverInfoEnabled) {
      clearRadarOffHoverMarker();
      return;
    }
    if (!latlng) {
      if (!isMouseOverHoverBubble || !isPointerInsideMarkerElement(hoveredAirportIcao)) {
        clearRadarOffHoverMarker();
      }
      return;
    }

    if (isMouseOverHoverBubble && hoveredAirportIcao) {
      if (isPointerInsideMarkerElement(hoveredAirportIcao)) {
        cancelRadarOffHoverFade();
        return;
      }
      isMouseOverHoverBubble = false;
    }

    const hoveredApt = findAirportNearPoint(latlng, 20, { includeBadgeHit: false });
    if (!hoveredApt) {
      clearRadarOffHoverMarker();
      return;
    }

    const cleanIcao = (hoveredApt.icao || '').toUpperCase().trim();
    if (hoveredAirportIcao && hoveredAirportIcao.toUpperCase().trim() === cleanIcao) {
      cancelRadarOffHoverFade();
      return; // Already hovering on this airport
    }

    // Switched to another airport
    cancelRadarOffHoverFade();
    isSelectedAirportPinned = false;
    isMouseOverHoverBubble = false;
    clearRadarOffHoverMarker(hoveredApt.icao);
    hoveredAirportIcao = hoveredApt.icao;
    renderSingleHoverMarker(hoveredApt);
    showSelectedAirportHUD(hoveredApt);
  }

  let sidebarAutoCollapsedForRadar = false;

  function setRadarSidebarCollapsed(collapsed) {
    const sidebar = document.getElementById('radar-sidebar');
    const sidebarToggle = document.getElementById('sidebar-toggle-btn');
    if (!sidebar) return;

    if (collapsed) {
      sidebar.classList.add('minimized', 'collapsed');
      sidebar.classList.remove('open');
      document.body.classList.add('sidebar-minimized', 'sidebar-collapsed');
      if (sidebarToggle) {
        sidebarToggle.innerText = '▲';
        sidebarToggle.setAttribute('title', 'Expand Radar Sidebar');
      }
    } else {
      sidebar.classList.remove('minimized', 'collapsed');
      document.body.classList.remove('sidebar-minimized', 'sidebar-collapsed');
      if (sidebarToggle) {
        sidebarToggle.innerText = '▼';
        sidebarToggle.setAttribute('title', 'Minimize Radar Sidebar');
      }
    }
  }

  function setRadarEnabled(enabled, options = {}) {
    const silent = Boolean(options.silent);
    STATE.radarEnabled = Boolean(enabled);
    cancelPendingMouseHoverFrame();
    cancelRadarOffHoverFade();
    isSelectedAirportPinned = false;
    STATE.hoveredAirport = null;
    STATE.hoveredCanvasApt = null;
    clearAllTransientHoverMarkers();

    if (STATE.radarEnabled) {
      STATE.selectedAirport = null;
      if (radiusCircle) {
        radiusCircle.setStyle({ opacity: 0.85, fillOpacity: 0.12 });
      }
      if (centerReticleMarker) {
        centerReticleMarker.setOpacity(1);
      }
      updateOriginVectorLine();
      recalculateRadiusAirports();
      if (sidebarAutoCollapsedForRadar) {
        setRadarSidebarCollapsed(false);
        sidebarAutoCollapsedForRadar = false;
      }
      if (!silent) {
        showToast('📡 Search Radar Enabled');
      }
    } else {
      if (radiusCircle) {
        radiusCircle.setStyle({ opacity: 0, fillOpacity: 0 });
      }
      if (centerReticleMarker) {
        centerReticleMarker.setOpacity(0);
      }
      if (vectorLine) {
        vectorLine.setLatLngs([]);
      }
      updateOriginVectorLine();
      STATE.airportsInRadius = [];
      STATE.lowestAirport = null;
      STATE.prevInRadiusIcaos = new Set();
      STATE.prevLowestIcao = null;

      recalculateRadiusAirports();
      redrawAirportCanvas();
      if (STATE.selectedAirport) {
        showSelectedAirportHUD(STATE.selectedAirport);
      } else {
        updateBestDealHUD(null, []);
      }
      updateSidebarRadarList([], null);

      const sidebar = document.getElementById('radar-sidebar');
      const isMinimized = sidebar && (sidebar.classList.contains('minimized') || sidebar.classList.contains('collapsed'));
      if (!isMinimized) {
        sidebarAutoCollapsedForRadar = true;
      }
      setRadarSidebarCollapsed(true);

      if (!silent) {
        showToast('⚪ Search Radar Disabled');
      }
    }

    updateUIControls();
  }

  function setHoverInfoEnabled(enabled, options = {}) {
    const silent = Boolean(options.silent);
    STATE.hoverInfoEnabled = Boolean(enabled);
    document.body.classList.toggle('hover-info-disabled', !STATE.hoverInfoEnabled);
    try {
      localStorage.setItem('aerofuel_hover_info_enabled', String(STATE.hoverInfoEnabled));
    } catch (e) {}

    if (!STATE.hoverInfoEnabled) {
      cancelPendingMouseHoverFrame();
      cancelRadarOffHoverFade();
      clearAllTransientHoverMarkers();
      hoveredAirportIcao = null;
      isMouseOverHoverBubble = false;
      STATE.hoveredAirport = null;
      STATE.hoveredCanvasApt = null;
      if (STATE.radarEnabled) {
        if (STATE.lowestAirport) {
          updateBestDealHUD(STATE.lowestAirport, STATE.airportsInRadius);
        } else {
          updateBestDealHUD(null, []);
        }
      } else if (!isSelectedAirportPinned) {
        const hud = document.getElementById('best-deal-hud');
        if (hud) {
          hud.style.display = 'none';
          hud.classList.remove('fade-out');
        }
        document.body.classList.remove('has-active-airport-hud');
        STATE.selectedAirport = null;
        setSelectedMarkerHighlight(null);
      }
    }

    updateUIControls();

    if (!silent) {
      showToast(STATE.hoverInfoEnabled ? '🔍 Dynamic Airport Hover Enabled' : '🔒 Dynamic Airport Hover Disabled');
    }
  }

  function handleMouseMoveFrame() {
    animFrameId = null;
    if (isMapDragging) return;
    if (isRadarHandleDragging) return;
    if (map && map._animatingZoom) return;
    if (!mousePendingPos) return;

    if (STATE.radarEnabled) {
      if (!STATE.isLocked) {
        clearLockedRadarHoverMarker();
        STATE.circleCenter = { lat: mousePendingPos.lat, lng: mousePendingPos.lng };
        updateCirclePosition(STATE.circleCenter.lat, STATE.circleCenter.lng);
        recalculateRadiusAirports();
      } else {
        // Radius is locked: keep outside-radar hover tooltip + bottom HUD completely in sync
        if (!STATE.hoverInfoEnabled) return;
        if (isMouseOverHoverBubble && lockedRadarHoverIcao) {
          if (isPointerInsideMarkerElement(lockedRadarHoverIcao)) {
            return;
          }
          isMouseOverHoverBubble = false;
        }

        const hoveredApt = findAirportNearPoint(mousePendingPos, 18, { includeBadgeHit: false });
        if (hoveredApt) {
          const cleanHover = (hoveredApt.icao || '').toUpperCase().trim();
          const existingMarker = STATE.markers.get(hoveredApt.icao);
          if (!existingMarker) {
            clearLockedRadarHoverMarker(hoveredApt.icao);
            lockedRadarHoverIcao = hoveredApt.icao;
            hoveredAirportIcao = hoveredApt.icao;
            renderSingleHoverMarker(hoveredApt);
            redrawAirportCanvas();
          } else {
            if (!existingMarker.isHoverOnly) {
              clearLockedRadarHoverMarker(hoveredApt.icao);
            } else if (!lockedRadarHoverIcao || lockedRadarHoverIcao.toUpperCase().trim() !== cleanHover) {
              clearLockedRadarHoverMarker(hoveredApt.icao);
              lockedRadarHoverIcao = hoveredApt.icao;
            }
            hoveredAirportIcao = hoveredApt.icao;
          }
          STATE.hoveredCanvasApt = hoveredApt;
          STATE.hoveredAirport = hoveredApt;
          showSelectedAirportHUD(hoveredApt);
        } else {
          const hadHover = Boolean(lockedRadarHoverIcao || STATE.hoveredCanvasApt || STATE.hoveredAirport || hoveredAirportIcao);
          clearLockedRadarHoverMarker();
          if (hadHover) {
            STATE.hoveredCanvasApt = null;
            STATE.hoveredAirport = null;
            hoveredAirportIcao = null;
            if (STATE.lowestAirport) {
              updateBestDealHUD(STATE.lowestAirport, STATE.airportsInRadius);
            } else {
              updateBestDealHUD(null, []);
            }
          }
        }
      }
    } else {
      if (!STATE.hoverInfoEnabled) return;
      handleRadarOffHover(mousePendingPos);
    }
  }

  function syncVectorRendererIfZoomStale() {
    if (!map || map._animatingZoom) return;
    const renderer = (radiusCircle && radiusCircle._renderer) || map._renderer;
    if (!renderer) return;
    if (renderer._zoom !== map.getZoom()) {
      if (typeof renderer._reset === 'function') {
        renderer._reset();
      } else if (typeof renderer._update === 'function') {
        renderer._update();
      }
    }
  }

  function computeEastEdgeLatLng(lat, lng, radiusMeters) {
    const cosLat = Math.max(0.15, Math.cos((lat * Math.PI) / 180));
    const dLng = radiusMeters / (111320 * cosLat);
    return [lat, lng + dLng];
  }

  function updateRadiusResizeHandle() {
    if (!radiusResizeMarker) return;
    const show = Boolean(STATE.radarEnabled && STATE.isLocked);
    if (!isResizeHandleDragging) {
      radiusResizeMarker.setLatLng(
        computeEastEdgeLatLng(STATE.circleCenter.lat, STATE.circleCenter.lng, getRadiusInMeters())
      );
    }
    radiusResizeMarker.setOpacity(show ? 1 : 0);
    const el = radiusResizeMarker.getElement ? radiusResizeMarker.getElement() : null;
    if (el) {
      el.style.pointerEvents = show ? 'auto' : 'none';
      const handleEl = el.querySelector('.radar-resize-handle');
      if (handleEl) {
        handleEl.style.pointerEvents = show ? 'auto' : 'none';
        handleEl.textContent = `↔ ${STATE.radiusValue} ${STATE.radiusUnit}`;
      }
    }
    if (radiusResizeMarker.dragging) {
      if (show) radiusResizeMarker.dragging.enable();
      else radiusResizeMarker.dragging.disable();
    }
  }

  function updateCirclePosition(lat, lng) {
    syncVectorRendererIfZoomStale();
    if (radiusCircle) {
      radiusCircle.setLatLng([lat, lng]);
    }
    if (centerReticleMarker) {
      centerReticleMarker.setLatLng([lat, lng]);
    }
    updateRadiusResizeHandle();
    updateOriginVectorLine();
  }

  function updateOriginVectorLine() {
    if (!originVectorLine) return;

    if (!STATE.originAirport || !STATE.radarEnabled) {
      originVectorLine.setLatLngs([]);
      if (originVectorLabel) {
        originVectorLabel.setOpacity(0);
        originVectorLabel.setLatLng([0, 0]);
        const el = originVectorLabel.getElement ? originVectorLabel.getElement() : null;
        if (el) el.style.display = 'none';
      }
      const readoutEl = document.getElementById('origin-vector-readout');
      if (readoutEl) readoutEl.style.display = 'none';
      return;
    }

    const originLat = STATE.originAirport.lat;
    const originLon = STATE.originAirport.lon;
    const centerLat = STATE.circleCenter.lat;
    const centerLon = STATE.circleCenter.lng;

    const originDistMiles = haversineMiles(centerLat, centerLon, originLat, originLon);
    const originIdent = STATE.originAirport.faa || STATE.originAirport.icao;

    // --- Determine the target endpoint ---
    // When a route is active, connect to the nearest stop on the route instead of the origin airport
    let targetLat = originLat;
    let targetLon = originLon;
    let targetIdent = originIdent;
    let targetLabel = `TO ${originIdent}`;

    if (STATE.activeRoute && STATE.activeRoute.stops && STATE.activeRoute.stops.length > 0) {
      let nearestStop = null;
      let nearestDist = Infinity;
      for (const stop of STATE.activeRoute.stops) {
        let sLat = stop.lat;
        let sLon = stop.lon;
        // Resolve coords from local airport map if missing
        if (sLat === null || sLon === null || sLat === undefined || sLon === undefined) {
          const apt = STATE.airportsMap.get(stop.airport_code) || STATE.airportsMap.get('K' + stop.airport_code);
          if (apt) { sLat = apt.lat; sLon = apt.lon; }
        }
        if (sLat === null || sLon === null || isNaN(sLat) || isNaN(sLon)) continue;
        const d = haversineMiles(centerLat, centerLon, sLat, sLon);
        if (d < nearestDist) {
          nearestDist = d;
          nearestStop = { lat: sLat, lon: sLon, code: stop.airport_code };
        }
      }
      if (nearestStop) {
        targetLat = nearestStop.lat;
        targetLon = nearestStop.lon;
        targetIdent = nearestStop.code;
        targetLabel = `TO ${nearestStop.code} (route)`;
      }
    }

    const distMiles = haversineMiles(centerLat, centerLon, targetLat, targetLon);
    const distFormatted = formatDistance(distMiles);

    // Gracefully hide the vector line & label when circle center is directly centered on target (< 0.8 mi)
    if (distMiles < 0.8) {
      originVectorLine.setLatLngs([]);
      if (originVectorLabel) {
        originVectorLabel.setOpacity(0);
        originVectorLabel.setLatLng([0, 0]);
        const el = originVectorLabel.getElement ? originVectorLabel.getElement() : null;
        if (el) el.style.display = 'none';
      }
      const readoutEl = document.getElementById('origin-vector-readout');
      if (readoutEl) {
        readoutEl.style.display = 'flex';
        readoutEl.innerHTML = `<span class="readout-centered">🎯 Centered on ${escHtml(targetIdent)}</span>`;
      }
      return;
    }

    // Connect mouse circle center to the target (origin or nearest route stop)
    originVectorLine.setLatLngs([
      [centerLat, centerLon],
      [targetLat, targetLon]
    ]);
    originVectorLine.setStyle({ opacity: 0.9 });

    const bearing = calculateBearing(centerLat, centerLon, targetLat, targetLon);
    const direction = getCompassDirection(bearing);
    const bearingStr = bearing.toString().padStart(3, '0') + '°';

    // Midpoint position for floating navigational course label
    const midLat = (centerLat + targetLat) / 2;
    const midLon = (centerLon + targetLon) / 2;

    if (originVectorLabel) {
      originVectorLabel.setLatLng([midLat, midLon]);
      originVectorLabel.setOpacity(1);
      const badgeHtml = `
        <div class="origin-vector-badge">
          <span class="vector-bearing">🧭 ${escHtml(bearingStr)} ${escHtml(direction)}</span>
          <span class="vector-sep">•</span>
          <span class="vector-dist">${escHtml(distFormatted)}</span>
          <span class="vector-sep">•</span>
          <span class="vector-target">${escHtml(targetLabel)}</span>
        </div>
      `;
      const el = originVectorLabel.getElement ? originVectorLabel.getElement() : null;
      if (el) {
        el.style.display = 'block';
        el.innerHTML = badgeHtml;
      } else {
        originVectorLabel.setIcon(L.divIcon({
          className: 'custom-vector-label-div-icon',
          html: badgeHtml,
          iconSize: [0, 0]
        }));
      }
    }

    // Dynamic bearing & distance readout inside origin HUD container
    const readoutEl = document.getElementById('origin-vector-readout');
    if (readoutEl) {
      readoutEl.style.display = 'flex';
      readoutEl.innerHTML = `
        <span class="readout-label">🧭 Course to ${STATE.activeRoute ? 'Nearest Stop' : 'Origin'}:</span>
        <span class="readout-val"><strong>${bearingStr} ${direction}</strong> • ${distFormatted}</span>
      `;
    }
  }


  // --- Airport Markers Rendering ---
  function renderAllAirportMarkers() {
    const savedPopupIcao = STATE.activePopupIcao;
    cancelRadarOffHoverFade();
    hoveredAirportIcao = null;
    lockedRadarHoverIcao = null;
    isMouseOverHoverBubble = false;
    STATE.hoveredAirport = null;
    STATE.hoveredCanvasApt = null;
    markersLayerGroup.clearLayers();
    STATE.markers.clear();
    STATE.activeHighlightedIcaos = new Set();
    STATE.prevLowestIcao = null;
    STATE.prevInRadiusIcaos = new Set();
    STATE.prevSidebarSignature = '';
    STATE.prevBestDealSignature = '';
    STATE.prevSelectedHudSignature = '';

    updatePricePercentiles();

    if (!isSelectedAirportPinned && STATE.selectedAirport) {
      const selIcao = (STATE.selectedAirport.icao || '').toUpperCase().trim();
      const selFaa = (STATE.selectedAirport.faa || '').toUpperCase().trim();
      const canonicalSel = (selIcao && STATE.airportsMap.get(selIcao)) ||
        (selFaa && STATE.airportsMap.get(selFaa)) ||
        STATE.selectedAirport;
      const selSearched = hasFetchedPrice(canonicalSel);
      const selFuel = selSearched ? getEffectiveFuelInfo(canonicalSel) : null;
      if (!matchesPriceTier(selFuel, selSearched, canonicalSel)) {
        STATE.selectedAirport = null;
      }
    }

    initAirportCanvas();
    redrawAirportCanvas();

    if (savedPopupIcao) {
      STATE.activePopupIcao = savedPopupIcao;
    }

    // Recalculate radius selection
    recalculateRadiusAirports();
    renderFavoritesWatchlist();

    if (savedPopupIcao) {
      const cleanIcao = savedPopupIcao.toUpperCase().trim();
      const popupApt = STATE.airportsMap.get(cleanIcao) || (cleanIcao.startsWith('K') ? STATE.airportsMap.get(cleanIcao.slice(1)) : STATE.airportsMap.get('K' + cleanIcao)) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
      if (popupApt) {
        openAirportPopup(popupApt, false);
      }
    }
  }

  function calculatePercentile(sortedArr, q) {
    if (!sortedArr || sortedArr.length === 0) return 0;
    if (sortedArr.length === 1) return sortedArr[0];
    const pos = q * (sortedArr.length - 1);
    const base = Math.floor(pos);
    const rest = pos - base;
    if (base + 1 < sortedArr.length) {
      return sortedArr[base] + rest * (sortedArr[base + 1] - sortedArr[base]);
    }
    return sortedArr[base];
  }

  function updatePricePercentiles() {
    // Compute price quintiles across fresh quotes first (falling back to all if <20 fresh)
    const freshPrices = [];
    const allPrices = [];
    for (let i = 0; i < STATE.airports.length; i++) {
      const apt = STATE.airports[i];
      const fuelInfo = getEffectiveFuelInfo(apt);
      if (fuelInfo && typeof fuelInfo.price === 'number' && !isNaN(fuelInfo.price)) {
        allPrices.push(fuelInfo.price);
        if (!isAirportQuoteStale(apt, fuelInfo)) {
          freshPrices.push(fuelInfo.price);
        }
      }
    }
    const quantilePool = (freshPrices.length >= 20 ? freshPrices : allPrices).slice().sort((a, b) => a - b);
    allPrices.sort((a, b) => a - b);
    STATE.cachedPriceValues = allPrices;

    if (quantilePool.length >= 2) {
      STATE.p20 = calculatePercentile(quantilePool, 0.20);
      STATE.p40 = calculatePercentile(quantilePool, 0.40);
      STATE.p60 = calculatePercentile(quantilePool, 0.60);
      STATE.p80 = calculatePercentile(quantilePool, 0.80);
      STATE.p25 = calculatePercentile(quantilePool, 0.25);
      STATE.p75 = calculatePercentile(quantilePool, 0.75);
    } else if (quantilePool.length === 1) {
      const val = quantilePool[0];
      STATE.p20 = val;
      STATE.p40 = val;
      STATE.p60 = val;
      STATE.p80 = val;
      STATE.p25 = val;
      STATE.p75 = val;
    } else {
      STATE.p20 = 5.20;
      STATE.p40 = 5.80;
      STATE.p60 = 6.40;
      STATE.p80 = 7.00;
      STATE.p25 = 5.20;
      STATE.p75 = 6.50;
    }

    updateLegendUI();
  }

  // --- Fast Radius Calculation, Decluttering & Lowest Price Detection ---
  function recalculateRadiusAirports() {
    lockedRadarHoverIcao = null;
    const inRadiusList = [];
    let lowest = null;
    let minPrice = Infinity;
    const centerLat = STATE.circleCenter.lat;
    const centerLon = STATE.circleCenter.lng;

    if (!STATE.radarEnabled) {
      STATE.airportsInRadius = [];
      STATE.lowestAirport = null;
      if (vectorLine) vectorLine.setLatLngs([]);
      updateOriginVectorLine();
      if (STATE.selectedAirport) {
        showSelectedAirportHUD(STATE.selectedAirport);
      } else {
        updateBestDealHUD(null, []);
      }
      updateSidebarRadarList([], null);
      // NOTE: Do not return early. Persistent markers (Origin, Destination, and active Route Stops), and selected airport
      // will still be accepted and rendered below even with radar disabled.
    } else {
      const radiusMilesLimit = getRadiusInMiles();

      // Fast candidate filtering via spatial grid index (< 0.05 ms)
      const candidates = querySpatialCandidates(centerLat, centerLon, radiusMilesLimit);

      for (let i = 0; i < candidates.length; i++) {
        const apt = candidates[i];
        const distMiles = haversineMiles(centerLat, centerLon, apt.lat, apt.lon);

        if (distMiles <= radiusMilesLimit) {
          const isFetched = hasFetchedPrice(apt);
          const fuelInfo = isFetched ? getEffectiveFuelInfo(apt) : null;
          if (!matchesPriceTier(fuelInfo, isFetched, apt)) {
            continue;
          }
          const bearing = calculateBearing(centerLat, centerLon, apt.lat, apt.lon);
          const tripCost = (fuelInfo && fuelInfo.price) ? calculateTripFuelCost(apt, fuelInfo.price) : null;
          const aptWithDist = {
            ...apt,
            distanceMiles: distMiles,
            bearing: bearing,
            direction: getCompassDirection(bearing),
            effectiveFuel: fuelInfo,
            hasFuel: fuelInfo !== null,
            isFetched: isFetched,
            tripCost: tripCost
          };

          inRadiusList.push(aptWithDist);
        }
      }

      // Sort in-radius list:
      // If Starting Airport is configured and sortByTripCost is active (checkbox checked),
      // sort by total trip cost (including return fuel burn).
      // If the checkbox is not checked (or no starting airport), sort by fuel price.
      const shouldSortByTripCost = Boolean(STATE.originAirport && STATE.sortByTripCost);

      const priorityFuelSort = getActivePriorityFuel();
      inRadiusList.sort((a, b) => {
        if (a.hasFuel && b.hasFuel) {
          if (STATE.selectedFuelType === 'all' && priorityFuelSort !== 'none') {
            const aIsPrio = Boolean(a.effectiveFuel && a.effectiveFuel.type === priorityFuelSort);
            const bIsPrio = Boolean(b.effectiveFuel && b.effectiveFuel.type === priorityFuelSort);
            if (aIsPrio !== bIsPrio) {
              return aIsPrio ? -1 : 1;
            }
          }
          if (shouldSortByTripCost) {
            const costA = (a.tripCost && typeof a.tripCost.totalCost === 'number') ? a.tripCost.totalCost : Infinity;
            const costB = (b.tripCost && typeof b.tripCost.totalCost === 'number') ? b.tripCost.totalCost : Infinity;
            const costDiff = costA - costB;
            if (Math.abs(costDiff) > 0.01) {
              return costDiff;
            }
          }
          if (a.effectiveFuel.price !== b.effectiveFuel.price) {
            return a.effectiveFuel.price - b.effectiveFuel.price;
          }
          return a.distanceMiles - b.distanceMiles;
        }
        if (a.hasFuel && !b.hasFuel) return -1;
        if (!a.hasFuel && b.hasFuel) return 1;
        return a.distanceMiles - b.distanceMiles;
      });

      // Select the "best" airport candidate:
      // Prefer fresh (<=30d) quotes whenever at least one exists inside the radius;
      // fall back to lowest stale quote only if every priced airport in radius is outdated.
      const freshPricedInRadius = inRadiusList.filter(a => a.hasFuel && !isAirportQuoteStale(a, a.effectiveFuel));
      lowest = freshPricedInRadius.length > 0
        ? freshPricedInRadius[0]
        : (inRadiusList.find(a => a.hasFuel) || null);

      STATE.airportsInRadius = inRadiusList;
      STATE.lowestAirport = lowest;
    }

    // --- Smart Decluttering & Zoom/Radius Filtering ---
    // Dynamically cap highlighted DOM badges to eliminate screen clutter and DOM overhead
    const zoom = map ? map.getZoom() : 9;
    let tagBudget = 50;
    let minSeparationPx = 30;

    if (zoom <= 5) {
      tagBudget = 12;
      minSeparationPx = 38;
    } else if (zoom <= 7) {
      tagBudget = 22;
      minSeparationPx = 34;
    } else if (zoom <= 9) {
      tagBudget = 38;
      minSeparationPx = 28;
    } else {
      tagBudget = 65;
      minSeparationPx = 20;
    }

    const acceptedHighlightList = [];
    const acceptedScreenPoints = [];

    // #0 Priority: Origin Airport is ALWAYS accepted and rendered (Persistent Origin Marker)
    let originAptCanonical = null;
    const originIcao = STATE.originAirport ? (STATE.originAirport.icao || '').toUpperCase().trim() : null;
    const originFaa = STATE.originAirport ? (STATE.originAirport.faa || '').toUpperCase().trim() : null;

    if (STATE.originAirport && map) {
      originAptCanonical = STATE.airportsMap.get(originIcao) || (originFaa ? STATE.airportsMap.get(originFaa) : null) || STATE.originAirport;
      if (originAptCanonical) {
        const ptOrigin = map.latLngToContainerPoint([originAptCanonical.lat, originAptCanonical.lon]);
        acceptedHighlightList.push(originAptCanonical);
        acceptedScreenPoints.push(ptOrigin);
      }
    }

    // #0.1 Priority: Destination Airport is ALWAYS accepted and rendered
    let destAptCanonical = null;
    const destIcao = STATE.destinationAirport ? (STATE.destinationAirport.icao || '').toUpperCase().trim() : null;
    const destFaa = STATE.destinationAirport ? (STATE.destinationAirport.faa || '').toUpperCase().trim() : null;

    if (STATE.destinationAirport && map) {
      destAptCanonical = STATE.airportsMap.get(destIcao) || (destFaa ? STATE.airportsMap.get(destFaa) : null) || STATE.destinationAirport;
      if (destAptCanonical) {
        if (!acceptedHighlightList.some(a => (a.icao && a.icao.toUpperCase().trim() === destIcao) || (a.faa && a.faa.toUpperCase().trim() === destFaa))) {
          const ptDest = map.latLngToContainerPoint([destAptCanonical.lat, destAptCanonical.lon]);
          acceptedHighlightList.push(destAptCanonical);
          acceptedScreenPoints.push(ptDest);
        }
      }
    }

    // #0.2 Priority: Active Route Stops are ALWAYS accepted and rendered
    if (STATE.activeRoute && STATE.activeRoute.stops && map) {
      for (const stop of STATE.activeRoute.stops) {
        const stopCode = (stop.airport_code || '').toUpperCase().trim();
        let apt = STATE.airportsMap.get(stopCode) || (stopCode.startsWith('K') ? STATE.airportsMap.get(stopCode.slice(1)) : STATE.airportsMap.get('K' + stopCode));
        if (!apt && stop.lat !== undefined && stop.lon !== undefined && !isNaN(stop.lat) && !isNaN(stop.lon)) {
          apt = {
            icao: stopCode,
            faa: stopCode,
            name: stop.airport_name || `${stopCode} Airport`,
            city: stop.location ? stop.location.split(',')[0].trim() : '',
            state: stop.location && stop.location.includes(',') ? stop.location.split(',')[1].trim() : '',
            lat: Number(stop.lat),
            lon: Number(stop.lon),
            best_price: stop.price_num,
            primary_fuel: '100LL'
          };
        }
        if (apt && apt.lat !== undefined && apt.lon !== undefined && !isNaN(apt.lat) && !isNaN(apt.lon)) {
          if (!acceptedHighlightList.some(a => (a.icao && a.icao.toUpperCase().trim() === stopCode) || (a.faa && a.faa.toUpperCase().trim() === stopCode))) {
            const ptRoute = map.latLngToContainerPoint([apt.lat, apt.lon]);
            acceptedHighlightList.push(apt);
            acceptedScreenPoints.push(ptRoute);
          }
        }
      }
    }

    // #0.5 Priority: Active Open Popup Airport is ALWAYS accepted and rendered (Pin Open Popup Marker)
    let popupAptCanonical = null;
    const activePopupIcao = STATE.activePopupIcao ? STATE.activePopupIcao.toUpperCase().trim() : null;
    if (activePopupIcao && map) {
      popupAptCanonical = STATE.airportsMap.get(activePopupIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === activePopupIcao) || (a.faa && a.faa.toUpperCase().trim() === activePopupIcao));
      if (popupAptCanonical) {
        if (!acceptedHighlightList.some(a => (a.icao && a.icao.toUpperCase().trim() === activePopupIcao) || (a.faa && a.faa.toUpperCase().trim() === activePopupIcao))) {
          const ptPopup = map.latLngToContainerPoint([popupAptCanonical.lat, popupAptCanonical.lon]);
          acceptedHighlightList.push(popupAptCanonical);
          acceptedScreenPoints.push(ptPopup);
        }
      }
    }

    // #0.6 Priority: Explicitly Selected Airport is ALWAYS accepted and rendered (Pin Selected Airport Marker when pinned)
    if (isSelectedAirportPinned && STATE.selectedAirport && map) {
      const selIcao = (STATE.selectedAirport.icao || STATE.selectedAirport.faa || '').toUpperCase().trim();
      const selApt = STATE.airportsMap.get(selIcao) || STATE.selectedAirport;
      if (selApt && !acceptedHighlightList.some(a => (a.icao && a.icao.toUpperCase().trim() === selIcao) || (a.faa && a.faa.toUpperCase().trim() === selIcao))) {
        const ptSel = map.latLngToContainerPoint([selApt.lat, selApt.lon]);
        acceptedHighlightList.push(selApt);
        acceptedScreenPoints.push(ptSel);
      }
    }

    // #1 Priority: Lowest price airport in radius is ALWAYS accepted and rendered (only when radar enabled)
    if (STATE.radarEnabled && lowest && map) {
      if (!acceptedHighlightList.some(a => a.icao === lowest.icao)) {
        const ptLowest = map.latLngToContainerPoint([lowest.lat, lowest.lon]);
        acceptedHighlightList.push(lowest);
        acceptedScreenPoints.push(ptLowest);
      }
    }

    // #2 Priority: Remaining in-radius candidates with fetched fuel prices (only when radar enabled)
    if (STATE.radarEnabled && map) {
      for (let i = 0; i < inRadiusList.length; i++) {
        const candidate = inRadiusList[i];
        if (!candidate.hasFuel || !candidate.effectiveFuel) continue;
        if (acceptedHighlightList.some(a => a.icao === candidate.icao)) continue;
        if (acceptedHighlightList.length >= tagBudget) break;

        const pt = map.latLngToContainerPoint([candidate.lat, candidate.lon]);
        let collides = false;

        for (let j = 0; j < acceptedScreenPoints.length; j++) {
          const existingPt = acceptedScreenPoints[j];
          const dx = pt.x - existingPt.x;
          const dy = pt.y - existingPt.y;
          const distSq = dx * dx + dy * dy;
          if (distSq < minSeparationPx * minSeparationPx) {
            collides = true;
            break;
          }
        }

        if (!collides) {
          acceptedHighlightList.push(candidate);
          acceptedScreenPoints.push(pt);
        }
      }
    }

    // #3 Priority: In-radius identifier-only airports (default unfetched presentation, only when radar enabled)
    if (STATE.radarEnabled && map) {
      for (let i = 0; i < inRadiusList.length; i++) {
        const candidate = inRadiusList[i];
        if (candidate.hasFuel && candidate.effectiveFuel) continue; // Already added above
        if (acceptedHighlightList.some(a => a.icao === candidate.icao)) continue;
        if (acceptedHighlightList.length >= tagBudget) break;

        const pt = map.latLngToContainerPoint([candidate.lat, candidate.lon]);
        let collides = false;

        for (let j = 0; j < acceptedScreenPoints.length; j++) {
          const existingPt = acceptedScreenPoints[j];
          const dx = pt.x - existingPt.x;
          const dy = pt.y - existingPt.y;
          const distSq = dx * dx + dy * dy;
          if (distSq < minSeparationPx * minSeparationPx) {
            collides = true;
            break;
          }
        }

        if (!collides) {
          acceptedHighlightList.push(candidate);
          acceptedScreenPoints.push(pt);
        }
      }
    }

    const currentHighlightedIcaos = new Set(acceptedHighlightList.map(a => (a.icao || '').toUpperCase().trim()));
    acceptedHighlightList.forEach(a => {
      if (a.faa) currentHighlightedIcaos.add(a.faa.toUpperCase().trim());
      if (a.icao && a.icao.startsWith('K')) currentHighlightedIcaos.add(a.icao.slice(1).toUpperCase().trim());
      else if (a.icao) currentHighlightedIcaos.add(('K' + a.icao).toUpperCase().trim());
    });
    if (destIcao) {
      currentHighlightedIcaos.add(destIcao);
      if (destFaa) currentHighlightedIcaos.add(destFaa);
      if (destIcao.startsWith('K')) currentHighlightedIcaos.add(destIcao.slice(1));
    }
    if (activePopupIcao) {
      currentHighlightedIcaos.add(activePopupIcao);
    }
    if (STATE.activeRoute && STATE.activeRoute.stops) {
      for (const stop of STATE.activeRoute.stops) {
        const stopCode = (stop.airport_code || '').toUpperCase().trim();
        currentHighlightedIcaos.add(stopCode);
        if (stopCode.startsWith('K')) currentHighlightedIcaos.add(stopCode.slice(1));
        else currentHighlightedIcaos.add('K' + stopCode);
      }
    }
    const currentInRadiusIcaos = new Set(inRadiusList.map(a => a.icao));

    // Remove DOM markers for airports no longer in the active highlighted subset (NEVER remove active popup, destination, or route markers)
    for (const [icao, markerObj] of Array.from(STATE.markers.entries())) {
      const cleanKey = (icao || '').toUpperCase().trim();
      if (activePopupIcao) {
        if (cleanKey === activePopupIcao) continue;
        if (popupAptCanonical && ((popupAptCanonical.icao && popupAptCanonical.icao.toUpperCase().trim() === cleanKey) || (popupAptCanonical.faa && popupAptCanonical.faa.toUpperCase().trim() === cleanKey))) {
          continue;
        }
      }
      if (!currentHighlightedIcaos.has(cleanKey)) {
        if (markerObj && markerObj.marker) {
          markerObj.marker.setZIndexOffset(0);
          markersLayerGroup.removeLayer(markerObj.marker);
        }
        STATE.markers.delete(icao);
      }
    }
    if (hoveredAirportIcao && !STATE.markers.has(hoveredAirportIcao)) {
      hoveredAirportIcao = null;
      isMouseOverHoverBubble = false;
    }

    // Instantiate or update DOM markers for accepted highlighted airports
    const p25 = STATE.p25 || 5.20;
    const p75 = STATE.p75 || 6.50;
    const pinnedSelIcao = (isSelectedAirportPinned && STATE.selectedAirport && STATE.selectedAirport.icao)
      ? String(STATE.selectedAirport.icao).toUpperCase().trim()
      : null;
    const pinnedSelFaa = (isSelectedAirportPinned && STATE.selectedAirport && STATE.selectedAirport.faa)
      ? String(STATE.selectedAirport.faa).toUpperCase().trim()
      : null;

    for (let i = 0; i < acceptedHighlightList.length; i++) {
      const candidateApt = acceptedHighlightList[i];
      const cleanIcao = (candidateApt.icao || '').toUpperCase().trim();
      const cleanFaa = (candidateApt.faa || '').toUpperCase().trim();
      const apt = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || candidateApt;
      const isFetched = hasFetchedPrice(apt);
      const fuelInfo = isFetched ? getEffectiveFuelInfo(apt) : null;
      const tierClass = getMarkerTierClass(apt, fuelInfo, isFetched);
      const hasPriceClass = fuelInfo ? 'has-fuel-price' : 'no-fuel-price';
      const badgeInnerHtml = getBadgeHtml(apt, fuelInfo, isFetched);
      const isInRadius = currentInRadiusIcaos.has(apt.icao);
      const routeInfo = getRouteStopInfo(apt);
      const isRouteWaypoint = Boolean(routeInfo);
      const isOrigin = Boolean(originIcao && (cleanIcao === originIcao || (cleanFaa && cleanFaa === originFaa)));
      const isDest = Boolean(destIcao && (cleanIcao === destIcao || (cleanFaa && cleanFaa === destFaa)));
      const isLowest = lowest && (apt.icao === lowest.icao || cleanIcao === lowest.icao);
      const isPopupOpen = Boolean(activePopupIcao && (cleanIcao === activePopupIcao || (cleanFaa && cleanFaa === activePopupIcao) || (popupAptCanonical && (popupAptCanonical.icao === apt.icao || popupAptCanonical.faa === apt.faa))));
      const isPinnedSelected = Boolean(pinnedSelIcao && (cleanIcao === pinnedSelIcao || (pinnedSelFaa && (cleanIcao === pinnedSelFaa || cleanFaa === pinnedSelFaa))));
      const inRadiusClass = (isInRadius || isOrigin || isDest || isPopupOpen || isRouteWaypoint || isPinnedSelected) ? 'in-radius' : '';
      const originClass = (isOrigin && !isRouteWaypoint) ? 'is-origin' : '';
      const routeClass = isRouteWaypoint ? 'is-route-waypoint' : '';
      const zOffset = isLowest ? 12000 : (isPopupOpen ? 9500 : (isRouteWaypoint ? 11000 : (isOrigin ? 9000 : (isDest ? 8900 : (isPinnedSelected ? 8500 : (isInRadius ? 500 : 0))))));

      let markerObj = STATE.markers.get(apt.icao);

      if (!markerObj) {
        const iconHtml = `
          <div class="airport-marker-container ${tierClass} ${hasPriceClass} ${inRadiusClass} ${originClass} ${routeClass}" id="marker-${escHtml(apt.icao)}" title="${escHtml(apt.icao)} - ${escHtml(apt.name)} (${escHtml(apt.city)}, ${escHtml(apt.state)})">
            <div class="origin-ribbon" style="${isOrigin && !isRouteWaypoint ? 'display: flex;' : 'display: none;'}">🛫 ORIGIN</div>
            <div class="origin-pulse-ring" style="${isOrigin ? 'display: block;' : 'display: none;'}"></div>
            <div class="route-ribbon" style="${isRouteWaypoint ? 'display: flex;' : 'display: none;'}">${routeInfo ? escHtml(routeInfo.label) : ''}</div>
            <div class="lowest-ribbon" style="display: none;">🏆 LOWEST</div>
            <div class="pulse-ring" style="display: none;"></div>
            <div class="fuel-price-badge ${hasPriceClass} ${tierClass}">
              ${badgeInnerHtml}
            </div>
            <div class="marker-dot"></div>
          </div>
        `;

        const markerIcon = L.divIcon({
          className: 'custom-airport-div-icon',
          html: iconHtml,
          iconSize: [0, 0]
        });

        const marker = L.marker([apt.lat, apt.lon], { icon: markerIcon });
        marker.on('click', function (e) {
          const domEvt = e && e.originalEvent;
          let isOriginClick = Boolean(domEvt && domEvt.target && domEvt.target.closest && domEvt.target.closest('.badge-origin-extension'));
          if (!isOriginClick && domEvt) {
            const markerEl = document.getElementById(`marker-${apt.icao}`);
            const extEl = markerEl ? markerEl.querySelector('.badge-origin-extension') : null;
            if (extEl && extEl.getBoundingClientRect) {
              const rect = extEl.getBoundingClientRect();
              const cx = domEvt.clientX;
              const cy = domEvt.clientY;
              if (cx !== undefined && cy !== undefined && cx >= rect.left && cx <= rect.right && cy >= rect.top && cy <= rect.bottom) {
                isOriginClick = true;
              }
            }
          }
          if (isOriginClick) {
            return;
          }
          if (e) {
            L.DomEvent.stopPropagation(e);
            if (e.originalEvent) {
              L.DomEvent.stopPropagation(e.originalEvent);
            }
          }
          fetchAirportFuelAndHighlight(apt);
        });
        marker.on('add', function () {
          attachMarkerDomListeners(apt.icao, apt);
        });

        marker.addTo(markersLayerGroup);
        markerObj = { marker, apt, tierClass, fuelInfo };
        STATE.markers.set(apt.icao, markerObj);
        if (isLowest) {
          markerObj.marker.setZIndexOffset(10000);
        } else if (isPopupOpen) {
          markerObj.marker.setZIndexOffset(9500);
        } else if (isRouteWaypoint) {
          markerObj.marker.setZIndexOffset(11000);
        } else if (isOrigin) {
          markerObj.marker.setZIndexOffset(9000);
        } else if (isDest) {
          markerObj.marker.setZIndexOffset(8900);
        } else if (isPinnedSelected) {
          markerObj.marker.setZIndexOffset(8500);
        } else if (isInRadius) {
          markerObj.marker.setZIndexOffset(500);
        } else {
          markerObj.marker.setZIndexOffset(0);
        }
        attachMarkerDomListeners(apt.icao, apt);
      } else {
        if (isLowest) {
          markerObj.marker.setZIndexOffset(10000);
        } else if (isPopupOpen) {
          markerObj.marker.setZIndexOffset(9500);
        } else if (isRouteWaypoint) {
          markerObj.marker.setZIndexOffset(11000);
        } else if (isOrigin) {
          markerObj.marker.setZIndexOffset(9000);
        } else if (isDest) {
          markerObj.marker.setZIndexOffset(8900);
        } else if (isPinnedSelected) {
          markerObj.marker.setZIndexOffset(8500);
        } else if (isInRadius) {
          markerObj.marker.setZIndexOffset(500);
        } else {
          markerObj.marker.setZIndexOffset(0);
        }
        markerObj.apt = apt;
        markerObj.tierClass = tierClass;
        markerObj.fuelInfo = fuelInfo;
        markerObj.isHoverOnly = false;
        const el = document.getElementById(`marker-${apt.icao}`);
        if (el) {
          el.classList.remove('is-hover-bubble');
          if (isInRadius || isOrigin || isDest || isPopupOpen || isRouteWaypoint || isPinnedSelected) {
            el.classList.add('in-radius');
          } else {
            el.classList.remove('in-radius');
          }
          if (isOrigin && !isRouteWaypoint) {
            el.classList.add('is-origin');
            const oRibbon = el.querySelector('.origin-ribbon');
            const oRing = el.querySelector('.origin-pulse-ring');
            if (oRibbon) oRibbon.style.display = 'flex';
            if (oRing) oRing.style.display = 'block';
          } else {
            el.classList.remove('is-origin');
            const oRibbon = el.querySelector('.origin-ribbon');
            const oRing = el.querySelector('.origin-pulse-ring');
            if (oRibbon) oRibbon.style.display = 'none';
            if (oRing) oRing.style.display = isOrigin ? 'block' : 'none';
          }
          if (isRouteWaypoint) {
            el.classList.add('is-route-waypoint');
            let rRibbon = el.querySelector('.route-ribbon');
            if (!rRibbon) {
              rRibbon = document.createElement('div');
              rRibbon.className = 'route-ribbon';
              el.insertBefore(rRibbon, el.firstChild);
            }
            rRibbon.innerText = routeInfo.label;
            rRibbon.style.display = 'flex';
          } else {
            el.classList.remove('is-route-waypoint');
            const rRibbon = el.querySelector('.route-ribbon');
            if (rRibbon) rRibbon.style.display = 'none';
          }
          if (!el.classList.contains('is-loading')) {
            updateMarkerBadgeContent(apt);
          }
          attachMarkerDomListeners(apt.icao, apt, el);
        }
      }
    }

    // Update lowest marker if changed
    const currentLowestIcao = lowest ? lowest.icao : null;
    if (STATE.prevLowestIcao !== currentLowestIcao) {
      if (STATE.prevLowestIcao && STATE.prevLowestIcao !== currentLowestIcao) {
        const prevMarkerObj = STATE.markers.get(STATE.prevLowestIcao);
        if (prevMarkerObj && prevMarkerObj.marker) {
          const isPrevOrigin = originIcao && (STATE.prevLowestIcao === originIcao || (originFaa && STATE.prevLowestIcao === originFaa));
          const resetZ = isPrevOrigin ? 9000 : (currentInRadiusIcaos.has(STATE.prevLowestIcao) ? 500 : 0);
          prevMarkerObj.marker.setZIndexOffset(resetZ);
        }
        const prevEl = document.getElementById(`marker-${STATE.prevLowestIcao}`);
        if (prevEl) {
          prevEl.classList.remove('is-lowest');
          const ribbon = prevEl.querySelector('.lowest-ribbon');
          const ring = prevEl.querySelector('.pulse-ring');
          if (ribbon) ribbon.style.display = 'none';
          if (ring) ring.style.display = 'none';
        }
      }

      STATE.prevLowestIcao = currentLowestIcao;
    }

    if (currentLowestIcao && lowest) {
      const lowestMarkerObj = STATE.markers.get(currentLowestIcao);
      if (lowestMarkerObj && lowestMarkerObj.marker) {
        lowestMarkerObj.marker.setZIndexOffset(10000);
      }
      const newEl = document.getElementById(`marker-${currentLowestIcao}`);
      if (newEl) {
        newEl.classList.add('is-lowest');
        newEl.classList.add('in-radius');
        const ribbon = newEl.querySelector('.lowest-ribbon');
        const ring = newEl.querySelector('.pulse-ring');
        if (ribbon) {
          ribbon.innerHTML = `🏆 BEST: $${lowest.effectiveFuel.price.toFixed(2)}`;
          ribbon.style.display = 'flex';
        }
        if (ring) ring.style.display = 'block';
      }
    }

    STATE.prevInRadiusIcaos = currentInRadiusIcaos;
    STATE.activeHighlightedIcaos = currentHighlightedIcaos;

    // Redraw canvas dots (skipping active highlighted DOM markers)
    redrawAirportCanvas();

    // Origin vector line connecting circle center back towards Origin Airport
    updateOriginVectorLine();

    // Vector line connecting center to lowest price airport
    if (lowest && vectorLine) {
      vectorLine.setLatLngs([
        [centerLat, centerLon],
        [lowest.lat, lowest.lon]
      ]);
      vectorLine.setStyle({ opacity: 0.9 });
    } else if (vectorLine) {
      vectorLine.setLatLngs([]);
    }

    // Update Bottom Best Deal HUD & Sidebar List
    if (STATE.hoverInfoEnabled && STATE.hoveredAirport) {
      showSelectedAirportHUD(STATE.hoveredAirport);
    } else {
      updateBestDealHUD(lowest, inRadiusList);
    }
    updateSidebarRadarList(inRadiusList, lowest);
  }

  function getMarkerTierClass(apt, fuelInfo, isFetched) {
    if (fuelInfo && typeof fuelInfo.price === 'number' && !isNaN(fuelInfo.price)) {
      if (isAirportQuoteStale(apt, fuelInfo)) {
        return 'tier-stale';
      }
      const p20 = STATE.p20 ?? 5.20;
      const p40 = STATE.p40 ?? 5.80;
      const p60 = STATE.p60 ?? 6.40;
      const p80 = STATE.p80 ?? 7.00;

      if (fuelInfo.price <= p20) return 'tier-ultra-cheap';
      if (fuelInfo.price <= p40) return 'tier-budget';
      if (fuelInfo.price <= p60) return 'tier-avg';
      if (fuelInfo.price <= p80) return 'tier-high';
      return 'tier-exp';
    }
    if (isFetched && (!apt.fbos || apt.fbos.length === 0)) {
      return 'tier-unreported';
    }
    return 'tier-ident';
  }

  function getBadgeHtml(apt, fuelInfo, isFetched) {
    const ident = apt.faa || apt.icao;
    const escIdent = escHtml(ident);
    const escIcao = escHtml(apt.icao);
    const originInfo = getOriginDistanceInfo(apt);
    const routeInfo = getRouteStopInfo(apt);

    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const originIcao = STATE.originAirport ? (STATE.originAirport.icao || '').toUpperCase().trim() : null;
    const originFaa = STATE.originAirport ? (STATE.originAirport.faa || '').toUpperCase().trim() : null;
    const isOrigin = Boolean(originIcao && (cleanIcao === originIcao || (cleanFaa && cleanFaa === originFaa)));

    const extHtml = isOrigin
      ? `<div class="badge-origin-extension is-origin-active" data-icao="${escIcao}" title="Currently set as Origin (Click to clear)">
           <span class="origin-ext-icon">🛫</span><span class="origin-ext-text">Origin • Clear ✕</span>
         </div>`
      : `<div class="badge-origin-extension" data-icao="${escIcao}" title="Set ${escIdent} as Origin Airport">
           <span class="origin-ext-icon">🛫</span><span class="origin-ext-text">Set Origin</span>
         </div>`;

    let mainHtml = '';
    if (fuelInfo) {
      const staleBadgeIcon = isAirportQuoteStale(apt, fuelInfo)
        ? '<span class="badge-stale-icon" title="Fuel quote older than 30 days — click airport to refresh">🕒</span>'
        : '';
      if (originInfo) {
        mainHtml = `
          <span class="badge-code">${escIdent}</span>
          <span class="badge-sep">•</span>
          <span class="badge-dist">${escHtml(originInfo.distFormatted)}</span>
          <span class="badge-sep">•</span>
          <span class="badge-price">$${fuelInfo.price.toFixed(2)}</span>
          <span class="badge-fuel-type">${escHtml(fuelInfo.type)}</span>
          ${staleBadgeIcon}
        `;
      } else {
        mainHtml = `
          <span class="badge-code">${escIdent}</span>
          <span class="badge-sep">•</span>
          <span class="badge-price">$${fuelInfo.price.toFixed(2)}</span>
          <span class="badge-fuel-type">${escHtml(fuelInfo.type)}</span>
          ${staleBadgeIcon}
        `;
      }
    } else if (routeInfo && routeInfo.price && routeInfo.price !== '--') {
      const priceStr = String(routeInfo.price).trim().startsWith('$') ? routeInfo.price : `$${routeInfo.price}`;
      mainHtml = `
        <span class="badge-code">${escIdent}</span>
        <span class="badge-sep">•</span>
        <span class="badge-price">${escHtml(priceStr)}</span>
      `;
    } else if (isFetched && (!apt.fbos || apt.fbos.length === 0)) {
      if (originInfo) {
        mainHtml = `
          <span class="badge-code">${escIdent}</span>
          <span class="badge-sep">•</span>
          <span class="badge-dist">${escHtml(originInfo.distFormatted)}</span>
          <span class="badge-sep">•</span>
          <span class="badge-price-unreported">No Fuel</span>
        `;
      } else {
        mainHtml = `
          <span class="badge-code">${escIdent}</span>
          <span class="badge-sep">•</span>
          <span class="badge-price-unreported">No Fuel</span>
        `;
      }
    } else {
      if (originInfo) {
        mainHtml = `
          <span class="badge-code">${escIdent}</span>
          <span class="badge-sep">•</span>
          <span class="badge-dist">${escHtml(originInfo.distFormatted)}</span>
        `;
      } else {
        mainHtml = `
          <span class="badge-code">${escIdent}</span>
        `;
      }
    }

    return `${mainHtml}${extHtml}`;
  }

  // --- Dynamic DOM Marker Update & On-Demand Fetch Handlers ---
  function setMarkerLoadingState(icao, isLoading) {
    const el = document.getElementById(`marker-${icao}`);
    if (!el) return;
    if (isLoading) {
      el.classList.add('is-loading');
      const badge = el.querySelector('.fuel-price-badge');
      if (badge) {
        badge._lastRenderedHtml = null;
        const apt = STATE.airportsMap.get(icao);
        const ident = apt ? (apt.faa || apt.icao) : icao;
        badge.innerHTML = `
          <span class="badge-code">${escHtml(ident)}</span>
          <span class="badge-loading-spinner">⏳</span>
        `;
      }
    } else {
      el.classList.remove('is-loading');
      const apt = STATE.airportsMap.get(icao);
      if (apt) {
        updateMarkerBadgeContent(apt);
      }
    }
  }

  let lastOriginTouchAt = 0;

  function isAirportCurrentOrigin(apt) {
    if (!STATE.originAirport || !apt) return false;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const originIcao = (STATE.originAirport.icao || '').toUpperCase().trim();
    const originFaa = (STATE.originAirport.faa || '').toUpperCase().trim();
    return Boolean(
      (originIcao && cleanIcao && cleanIcao === originIcao) ||
      (originFaa && cleanFaa && cleanFaa === originFaa)
    );
  }

  function setSelectedMarkerHighlight(icao) {
    const clean = icao ? String(icao).toUpperCase().trim() : null;
    document.querySelectorAll('.airport-marker-container.is-selected').forEach((node) => {
      if (!clean || node.id !== `marker-${clean}`) {
        node.classList.remove('is-selected');
      }
    });
    if (clean) {
      const targetEl = document.getElementById(`marker-${clean}`);
      if (targetEl) targetEl.classList.add('is-selected');
    }
  }

  function toggleOriginForAirport(apt) {
    if (!apt) return;
    if (isAirportCurrentOrigin(apt)) {
      clearOriginAirport();
    } else {
      setOriginAirport(apt);
    }
    if (STATE.selectedAirport) {
      const selIcao = (STATE.selectedAirport.icao || '').toUpperCase().trim();
      const tgtIcao = (apt.icao || '').toUpperCase().trim();
      if (selIcao && selIcao === tgtIcao) {
        showSelectedAirportHUD(apt);
      }
    }
  }

  function bindOriginExtensionBtn(el, apt) {
    if (!el) return;
    const extBtn = el.querySelector('.badge-origin-extension');
    if (extBtn && !extBtn._aerofuelBound) {
      extBtn._aerofuelBound = true;
      if (typeof L !== 'undefined' && L.DomEvent) {
        L.DomEvent.disableClickPropagation(extBtn);
      }
      let touchStartPos = null;
      const stopAll = (e) => {
        if (!e) return;
        if (e.stopPropagation) e.stopPropagation();
        if (e.preventDefault) e.preventDefault();
        if (typeof L !== 'undefined' && L.DomEvent) {
          if (L.DomEvent.stopPropagation) L.DomEvent.stopPropagation(e);
          if (L.DomEvent.preventDefault) L.DomEvent.preventDefault(e);
        }
      };
      extBtn.addEventListener('touchstart', function (e) {
        if (e && e.stopPropagation) e.stopPropagation();
        if (typeof L !== 'undefined' && L.DomEvent && L.DomEvent.stopPropagation) {
          L.DomEvent.stopPropagation(e);
        }
        const t = e && e.touches && e.touches[0];
        touchStartPos = t ? { x: t.clientX, y: t.clientY } : null;
      }, { passive: true });
      extBtn.addEventListener('touchend', function (e) {
        const t = e && e.changedTouches && e.changedTouches[0];
        if (touchStartPos && t) {
          const dx = Math.abs(t.clientX - touchStartPos.x);
          const dy = Math.abs(t.clientY - touchStartPos.y);
          touchStartPos = null;
          if (dx > 14 || dy > 14) return;
        }
        touchStartPos = null;
        stopAll(e);
        lastOriginTouchAt = Date.now();
        toggleOriginForAirport(apt);
      }, { passive: false });
      extBtn.addEventListener('click', function (e) {
        stopAll(e);
        if (Date.now() - lastOriginTouchAt < 450) return;
        toggleOriginForAirport(apt);
      });
    }
  }

  // --- Direct DOM Event Listener Attachment on Marker Badges ---
  function attachMarkerDomListeners(icao, apt, element = null) {
    const el = element || document.getElementById(`marker-${icao}`);
    if (!el) return;
    const badge = el.querySelector('.fuel-price-badge');
    if (badge && !badge._lastRenderedHtml) {
      badge._lastRenderedHtml = badge.innerHTML;
    }
    const selIcao = STATE.selectedAirport ? (STATE.selectedAirport.icao || '').toUpperCase().trim() : null;
    const curIcao = (apt.icao || '').toUpperCase().trim();
    el.classList.toggle('is-selected', Boolean(selIcao && selIcao === curIcao));
    bindOriginExtensionBtn(el, apt);
    if (el._aerofuelListenerAttached) return;
    el._aerofuelListenerAttached = true;

    const handleAirportClick = function (e) {
      let originExt = e && e.target && e.target.closest && e.target.closest('.badge-origin-extension');
      if (!originExt && el && e) {
        const extEl = el.querySelector('.badge-origin-extension');
        if (extEl && extEl.getBoundingClientRect) {
          const rect = extEl.getBoundingClientRect();
          const cx = e.clientX;
          const cy = e.clientY;
          if (cx !== undefined && cy !== undefined && cx >= rect.left && cx <= rect.right && cy >= rect.top && cy <= rect.bottom) {
            originExt = extEl;
          }
        }
      }
      if (originExt) {
        if (e.stopPropagation) e.stopPropagation();
        if (e.preventDefault) e.preventDefault();
        if (typeof L !== 'undefined' && L.DomEvent) {
          if (L.DomEvent.stopPropagation) L.DomEvent.stopPropagation(e);
          if (L.DomEvent.preventDefault) L.DomEvent.preventDefault(e);
        }
        if (Date.now() - lastOriginTouchAt >= 450) {
          toggleOriginForAirport(apt);
        }
        return;
      }

      if (e) {
        if (e.stopPropagation) e.stopPropagation();
        if (e.preventDefault) e.preventDefault();
        if (typeof L !== 'undefined' && L.DomEvent) {
          if (L.DomEvent.stopPropagation) L.DomEvent.stopPropagation(e);
          if (L.DomEvent.preventDefault) L.DomEvent.preventDefault(e);
        }
      }
      fetchAirportFuelAndHighlight(apt);
    };

    const handlePointerDown = function (e) {
      if (e) {
        if (e.stopPropagation) e.stopPropagation();
        if (typeof L !== 'undefined' && L.DomEvent && L.DomEvent.stopPropagation) {
          L.DomEvent.stopPropagation(e);
        }
      }
    };

    el.addEventListener('click', handleAirportClick);
    el.addEventListener('pointerdown', handlePointerDown);
    el.addEventListener('touchstart', handlePointerDown, { passive: true });
    el.addEventListener('mouseenter', function () {
      if (!STATE.hoverInfoEnabled) return;
      const markerObj = STATE.markers.get(apt.icao);
      if (markerObj && markerObj.marker) {
        markerObj._prevZIndex = markerObj.marker.options.zIndexOffset || 0;
        markerObj.marker.setZIndexOffset(20000);
      }
      if (!STATE.radarEnabled) {
        isMouseOverHoverBubble = true;
        cancelRadarOffHoverFade();
        clearRadarOffHoverMarker(apt.icao);
      } else if ((markerObj && markerObj.isHoverOnly) || (lockedRadarHoverIcao && (apt.icao || '').toUpperCase().trim() === lockedRadarHoverIcao.toUpperCase().trim())) {
        lockedRadarHoverIcao = apt.icao;
        isMouseOverHoverBubble = true;
        clearLockedRadarHoverMarker(apt.icao);
      } else {
        clearLockedRadarHoverMarker();
      }
      hoveredAirportIcao = apt.icao;
      STATE.hoveredAirport = apt;
      showSelectedAirportHUD(apt);
    });

    el.addEventListener('mouseleave', function (e) {
      if (!STATE.hoverInfoEnabled) return;
      const markerObj = STATE.markers.get(apt.icao);
      if (markerObj && markerObj.marker) {
        markerObj.marker.setZIndexOffset(markerObj._prevZIndex !== undefined ? markerObj._prevZIndex : 0);
      }
      if (!STATE.radarEnabled) {
        isMouseOverHoverBubble = false;
        const latlng = map ? map.mouseEventToLatLng(e) : null;
        const stillNear = latlng ? findAirportNearPoint(latlng, 20, { includeBadgeHit: false }) : null;
        const stillSame = Boolean(stillNear && (stillNear.icao || '').toUpperCase().trim() === (apt.icao || '').toUpperCase().trim());
        if (!stillSame) {
          clearRadarOffHoverMarker();
        }
      } else if ((markerObj && markerObj.isHoverOnly) || (lockedRadarHoverIcao && (apt.icao || '').toUpperCase().trim() === lockedRadarHoverIcao.toUpperCase().trim())) {
        isMouseOverHoverBubble = false;
        const latlng = map ? map.mouseEventToLatLng(e) : null;
        const stillNear = latlng ? findAirportNearPoint(latlng, 18, { includeBadgeHit: false }) : null;
        const stillSame = Boolean(stillNear && (stillNear.icao || '').toUpperCase().trim() === (apt.icao || '').toUpperCase().trim());
        if (!stillSame) {
          clearLockedRadarHoverMarker();
          hoveredAirportIcao = null;
          STATE.hoveredAirport = null;
          STATE.hoveredCanvasApt = null;
          if (STATE.lowestAirport) {
            updateBestDealHUD(STATE.lowestAirport, STATE.airportsInRadius);
          } else {
            updateBestDealHUD(null, []);
          }
        }
      } else if (hoveredAirportIcao === apt.icao) {
        hoveredAirportIcao = null;
        STATE.hoveredAirport = null;
        if (STATE.lowestAirport) {
          updateBestDealHUD(STATE.lowestAirport, STATE.airportsInRadius);
        } else {
          updateBestDealHUD(null, []);
        }
      }
    });

    if (badge) {
      badge.addEventListener('click', handleAirportClick);
      badge.addEventListener('pointerdown', handlePointerDown);
      badge.addEventListener('touchstart', handlePointerDown, { passive: true });
    }

    const ribbon = el.querySelector('.lowest-ribbon');
    if (ribbon) {
      ribbon.addEventListener('click', handleAirportClick);
      ribbon.addEventListener('pointerdown', handlePointerDown);
      ribbon.addEventListener('touchstart', handlePointerDown, { passive: true });
    }

    const originRibbon = el.querySelector('.origin-ribbon');
    if (originRibbon) {
      originRibbon.addEventListener('click', handleAirportClick);
      originRibbon.addEventListener('pointerdown', handlePointerDown);
      originRibbon.addEventListener('touchstart', handlePointerDown, { passive: true });
    }

    const routeRibbon = el.querySelector('.route-ribbon');
    if (routeRibbon) {
      routeRibbon.addEventListener('click', handleAirportClick);
      routeRibbon.addEventListener('pointerdown', handlePointerDown);
      routeRibbon.addEventListener('touchstart', handlePointerDown, { passive: true });
    }
  }

  function updateMarkerBadgeContent(apt) {
    const el = document.getElementById(`marker-${apt.icao}`);
    if (!el) return;
    const badge = el.querySelector('.fuel-price-badge');
    if (!badge) return;

    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const originIcao = STATE.originAirport ? (STATE.originAirport.icao || '').toUpperCase().trim() : null;
    const originFaa = STATE.originAirport ? (STATE.originAirport.faa || '').toUpperCase().trim() : null;
    const isOrigin = Boolean(originIcao && (cleanIcao === originIcao || (cleanFaa && cleanFaa === originFaa)));

    const isFetched = hasFetchedPrice(apt);
    const fuelInfo = isFetched ? getEffectiveFuelInfo(apt) : null;
    const tierClass = getMarkerTierClass(apt, fuelInfo, isFetched);
    const hasPriceClass = fuelInfo ? 'has-fuel-price' : 'no-fuel-price';
    const routeInfo = getRouteStopInfo(apt);
    const isRouteWaypoint = Boolean(routeInfo);

    // Reset tier and price classes
    el.classList.remove('tier-ultra-cheap', 'tier-budget', 'tier-cheap', 'tier-avg', 'tier-moderate', 'tier-high', 'tier-exp', 'tier-expensive', 'tier-stale', 'tier-unreported', 'tier-ident', 'is-loading', 'has-fuel-price', 'no-fuel-price');
    el.classList.add(tierClass, hasPriceClass);

    if (isOrigin && !isRouteWaypoint) {
      el.classList.add('is-origin');
      const oRibbon = el.querySelector('.origin-ribbon');
      const oRing = el.querySelector('.origin-pulse-ring');
      if (oRibbon) oRibbon.style.display = 'flex';
      if (oRing) oRing.style.display = 'block';
    } else {
      el.classList.remove('is-origin');
      const oRibbon = el.querySelector('.origin-ribbon');
      const oRing = el.querySelector('.origin-pulse-ring');
      if (oRibbon) oRibbon.style.display = 'none';
      if (oRing) oRing.style.display = isOrigin ? 'block' : 'none';
    }

    if (isRouteWaypoint) {
      el.classList.add('is-route-waypoint');
      let rRibbon = el.querySelector('.route-ribbon');
      if (!rRibbon) {
        rRibbon = document.createElement('div');
        rRibbon.className = 'route-ribbon';
        el.insertBefore(rRibbon, el.firstChild);
      }
      rRibbon.innerText = routeInfo.label;
      rRibbon.style.display = 'flex';
    } else {
      el.classList.remove('is-route-waypoint');
      const rRibbon = el.querySelector('.route-ribbon');
      if (rRibbon) rRibbon.style.display = 'none';
    }

    const newClass = `fuel-price-badge ${tierClass} ${hasPriceClass}`;
    if (badge.className !== newClass) {
      badge.className = newClass;
    }
    const newHtml = getBadgeHtml(apt, fuelInfo, isFetched);
    if (badge._lastRenderedHtml !== newHtml) {
      badge._lastRenderedHtml = newHtml;
      badge.innerHTML = newHtml;
      bindOriginExtensionBtn(el, apt);
    }
    attachMarkerDomListeners(apt.icao, apt, el);
  }

  // --- Rich Map Bubble Tooltip / Popup Generator ---
  let activeAirportPopup = null;

  function generateAirportPopupHtml(apt, isLoading = false) {
    if (!apt) return '';
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;

    const identParts = [canonical.icao];
    if (canonical.faa && canonical.faa !== canonical.icao) {
      identParts.push(`/ ${canonical.faa}`);
    }
    if (canonical.iata && canonical.iata !== canonical.faa && canonical.iata !== canonical.icao) {
      identParts.push(`(${canonical.iata})`);
    }
    const identHeader = identParts.join(' ');
    const elev = (canonical.elevation_ft !== undefined && canonical.elevation_ft !== null) ? canonical.elevation_ft : null;
    const elevText = elev !== null ? `${elev.toLocaleString()} ft MSL` : 'Elev N/A';
    const towerStatus = canonical.tower ? '🗼 Towered' : '📻 Non-Towered';
    const facilityBadge = canonical.facility_type === 'military'
      ? '<span class="facility-badge is-military" title="Military airfield — prior permission usually required">🎖️ Military</span>'
      : (canonical.facility_type === 'seaplane'
        ? '<span class="facility-badge is-seaplane" title="Seaplane / waterway base">🌊 Seaplane</span>'
        : '');
    // Frequency specs
    const hasCtaf = Boolean(canonical.ctaf_freq);
    const hasUnicom = Boolean(canonical.unicom_freq);
    const isSingleAdvisory = !hasUnicom || !hasCtaf || Math.abs(canonical.ctaf_freq - canonical.unicom_freq) < 0.001;
    const advisoryVal = hasCtaf ? `${canonical.ctaf_freq.toFixed(2)} MHz` : (hasUnicom ? `${canonical.unicom_freq.toFixed(2)} MHz` : null);
    const weatherVal = canonical.weather_freq ? `${canonical.weather_freq.toFixed(2)} MHz` : null;
    const weatherLabel = canonical.weather_type || 'AWOS/ATIS';
    const appVal = canonical.approach_freq ? `${canonical.approach_freq.toFixed(2)} MHz` : null;

    let freqSpecHtml = '';
    if (!advisoryVal) {
      freqSpecHtml = `
        <div class="popup-spec-pill" title="Airport Radio Advisory Frequencies">
          ${weatherVal ? `<span class="spec-k">🌤️ ${escHtml(weatherLabel)}:</span><span class="spec-v">${escHtml(weatherVal)}</span>` : `<span class="spec-k">📻 CTAF/UNICOM:</span><span class="spec-v" style="color: var(--text-dim);">Not listed</span>`}
          ${appVal ? `<span class="spec-k" ${weatherVal ? 'style="margin-left: 8px;"' : ''}>📡 APP:</span><span class="spec-v">${escHtml(appVal)}</span>` : ''}
        </div>
      `;
    } else if (isSingleAdvisory) {
      freqSpecHtml = `
        <div class="popup-spec-pill" title="CTAF / UNICOM Advisory Radio Frequency">
          <span class="spec-k">📻 CTAF/UNICOM:</span>
          <span class="spec-v">${escHtml(advisoryVal)}</span>
          ${weatherVal ? `<span class="spec-k" style="margin-left: 8px;">🌤️ ${escHtml(weatherLabel)}:</span><span class="spec-v">${escHtml(weatherVal)}</span>` : ''}
          ${(!weatherVal && appVal) ? `<span class="spec-k" style="margin-left: 8px;">📡 APP:</span><span class="spec-v">${escHtml(appVal)}</span>` : ''}
        </div>
      `;
    } else {
      freqSpecHtml = `
        <div class="popup-spec-pill" title="CTAF & UNICOM Radio Frequencies">
          <span class="spec-k">📻 CTAF:</span>
          <span class="spec-v">${canonical.ctaf_freq.toFixed(2)} MHz</span>
          <span class="spec-k" style="margin-left: 8px;">UNICOM:</span>
          <span class="spec-v">${canonical.unicom_freq.toFixed(2)} MHz</span>
          ${weatherVal ? `<span class="spec-k" style="margin-left: 8px;">🌤️ ${escHtml(weatherLabel)}:</span><span class="spec-v">${escHtml(weatherVal)}</span>` : ''}
        </div>
      `;
    }

    // Primary runway specs
    let primaryRunwayText = canonical.facility_type === 'seaplane' ? 'Waterway / Not listed' : 'Not listed';
    if (canonical.runways && canonical.runways.length > 0) {
      const r = canonical.runways[0];
      const rwyLen = r.length ? `${r.length.toLocaleString()} ft` : '';
      const rwySurf = r.surface || 'Paved';
      primaryRunwayText = `${r.id || 'Primary'}: ${rwyLen} (${rwySurf})`;
      if (canonical.runways.length > 1) {
        primaryRunwayText += ` • +${canonical.runways.length - 1} more`;
      }
    }

    // Origin Distance Info (if configured)
    const originInfo = getOriginDistanceInfo(canonical);
    let originSpecHtml = '';
    if (originInfo) {
      originSpecHtml = `
        <div class="popup-spec-pill" title="Distance & Heading from Origin Airport (${escHtml(originInfo.originIdent)})">
          <span class="spec-k">🛫 From Origin (${escHtml(originInfo.originIdent)}):</span>
          <span class="spec-v" style="color: #38bdf8; font-weight: 700;">${escHtml(originInfo.distFormatted)} (${originInfo.bearing}° ${escHtml(originInfo.direction)})</span>
        </div>
      `;
    }

    // Fuel Price Breakdown
    let fuelsHtml = '';
    const popupFbosWithFuels = (canonical.fbos || []).filter(fbo => fbo && fbo.fuels && Object.keys(fbo.fuels).length > 0);
    if (isLoading) {
      fuelsHtml = `
        <div class="popup-loading-box">
          <span class="badge-loading-spinner" style="font-size: 1.1rem; margin-right: 6px;">⏳</span>
          <span style="font-size: 0.82rem; color: #fff;">Fetching live fuel rates for <strong>${escHtml(canonical.icao)}</strong>...</span>
        </div>
      `;
    } else if (popupFbosWithFuels.length > 0) {
      let fboBlocks = '';
      for (let i = 0; i < popupFbosWithFuels.length; i++) {
        const fbo = popupFbosWithFuels[i];
        let fuelRows = '';
        const fuels = fbo.fuels || {};
        for (const [fkey, fobj] of Object.entries(fuels)) {
          if (!fobj || fobj.price === undefined) continue;
          const sLabel = fobj.service === 'Self-Serve' ? 'Self' : (fobj.service === 'Full-Serve' ? 'Full' : (fobj.service || ''));
          fuelRows += `
            <div class="popup-fuel-chip">
              <span class="popup-fuel-type-label">${escHtml(fobj.type || fkey)}</span>
              <span class="popup-fuel-service-label">${escHtml(sLabel)}</span>
              <span class="popup-fuel-price-val">$${Number(fobj.price).toFixed(2)}</span>
            </div>
          `;
        }

        fboBlocks += `
          <div class="popup-fbo-card">
            <div class="popup-fbo-header">
              <span class="popup-fbo-name">🏢 ${escHtml(cleanFboDisplayName(fbo.name))}</span>
              ${fbo.phone ? `<span class="popup-fbo-phone">📞 ${escHtml(fbo.phone)}</span>` : ''}
            </div>
            <div class="popup-fuels-grid">
              ${fuelRows || '<div class="popup-no-fuels">No fuel grades listed</div>'}
            </div>
          </div>
        `;
      }

      const popupDateInfo = getAirportDateInfo(canonical);
      let freshnessBadge = '';
      if (popupDateInfo) {
        freshnessBadge = `<span class="popup-timestamp-badge ${popupDateInfo.isStale ? 'is-stale' : ''}" title="${escHtml(popupDateInfo.title)}">⏱️ ${escHtml(popupDateInfo.prefix || (popupDateInfo.quoteDate ? 'Quote: ' : 'Updated: '))}${escHtml(popupDateInfo.dateStr)}${popupDateInfo.relStr ? ` (${escHtml(popupDateInfo.relStr)})` : ''}</span>`;
      } else if (canonical.last_updated) {
        freshnessBadge = `<span class="popup-timestamp-badge">Updated: ${escHtml(canonical.last_updated)}</span>`;
      } else {
        freshnessBadge = `<span class="popup-timestamp-badge">Live Fuel Feed</span>`;
      }

      fuelsHtml = `
        <div class="popup-fuels-container">
          <div class="popup-fuels-title-bar">
            <span class="popup-fuels-heading">⛽ Fuel Prices & FBO Rates</span>
            ${freshnessBadge}
          </div>
          ${fboBlocks}
        </div>
      `;
    } else if (hasFetchedPrice(canonical)) {
      const popupDateInfo = getAirportDateInfo(canonical);
      let freshnessBadge = '';
      if (popupDateInfo) {
        freshnessBadge = ` • ⏱️ ${escHtml(popupDateInfo.label)}`;
      } else if (canonical.fetched_at) {
        const rel = formatRelativeTime(canonical.fetched_at);
        const isCached = (Date.now() - new Date(canonical.fetched_at).getTime()) < 72 * 60 * 60 * 1000;
        freshnessBadge = ` • ⏱️ ${escHtml(rel)} ${isCached ? '(Cached)' : '(Stale)'}`;
      }
      fuelsHtml = `
        <div class="popup-unreported-notice">
          <span>ℹ️ No active commercial FBO fuel pricing reported${freshnessBadge}</span>
        </div>
      `;
    } else {
      fuelsHtml = `
        <div class="popup-unfetched-notice">
          <span>⚡ Click below to fetch live fuel rates</span>
        </div>
      `;
    }

    const popupDateInfo = getAirportDateInfo(canonical);
    const dateSubtitle = popupDateInfo ? ` • <span class="popup-meta-date ${popupDateInfo.isStale ? 'is-stale' : 'is-fresh'}" title="${escHtml(popupDateInfo.title)}">📅 ${escHtml(popupDateInfo.label)}</span>` : '';
    const confirmTagPopup = (popupDateInfo && popupDateInfo.isConfirmed)
      ? ` <span class="confirm-badge" title="Confirmed accurate by ${Number(popupDateInfo.confirmCount)} pilot${popupDateInfo.confirmCount > 1 ? 's' : ''}">✓${popupDateInfo.confirmCount > 1 ? ' ' + Number(popupDateInfo.confirmCount) : ' Verified'}</span>`
      : '';
    const isFavPopup = isFavoriteAirport(canonical.icao);
    const effectivePopupFuel = getEffectiveFuelInfo(canonical);
    const escCanonIcao = escHtml(canonical.icao);

    return `
      <div class="airport-popup-bubble-content" data-icao="${escCanonIcao}">
        <!-- Airport Header -->
        <div class="popup-header-block">
          <div class="popup-ident-row">
            <span class="popup-ident-main">${escHtml(identHeader)}</span>
            <div style="display: inline-flex; align-items: center; gap: 6px;">
              <button class="btn-fav-star btn-popup-favorite ${isFavPopup ? 'is-fav' : ''}" data-icao="${escCanonIcao}" title="${isFavPopup ? 'Remove from Watchlist' : 'Star Airport to Watchlist'}" style="padding: 1px 6px; font-size: 0.78rem;">${isFavPopup ? '★' : '☆'}</button>
              ${facilityBadge}
              <span class="popup-tower-tag ${canonical.tower ? 'is-towered' : 'is-nontowered'}">${towerStatus}</span>
            </div>
          </div>
          <div class="popup-name-title">${escHtml(canonical.name || `${canonical.icao} Airport`)}</div>
          <div class="popup-meta-subtitle">📍 ${canonical.city ? escHtml(canonical.city) + ', ' : ''}${escHtml(canonical.state || '')} • Elev: ${escHtml(elevText)}${dateSubtitle}${confirmTagPopup}</div>
        </div>

        <!-- Quick Specs -->
        <div class="popup-specs-grid">
          ${originSpecHtml}
          <div class="popup-spec-pill" title="Primary Runway Dimensions and Surface">
            <span class="spec-k">🛫 Runway:</span>
            <span class="spec-v">${escHtml(primaryRunwayText)}</span>
          </div>
          ${freqSpecHtml}
        </div>

        <!-- Fuel Breakdown -->
        ${fuelsHtml}

        <!-- Actions -->
        <div class="popup-action-row">
          <button class="btn-popup-set-origin" id="popup-btn-origin-${escCanonIcao}" data-icao="${escCanonIcao}" title="Set as origin airport for distance reference">
            🛫 Set Origin
          </button>
          ${effectivePopupFuel ? `<button class="btn-popup-confirm-price" id="popup-btn-confirm-${escCanonIcao}" data-icao="${escCanonIcao}" title="Confirm $${Number(effectivePopupFuel.price).toFixed(2)} ${escHtml(effectivePopupFuel.type)} is still accurate">✓ Confirm</button>` : ''}
          <button class="btn-popup-refresh" id="popup-btn-refresh-${escCanonIcao}" data-icao="${escCanonIcao}" title="Fetch fresh live fuel rates (6h refresh cooldown)" ${isLoading ? 'disabled' : ''}>
            🔄 Refresh Live
          </button>
          <button class="btn-popup-open-details" id="popup-btn-details-${escCanonIcao}" data-icao="${escCanonIcao}">
            📋 Open Full Details
          </button>
        </div>
      </div>
    `;
  }

  function getUsablePopupViewport() {
    const mapEl = (map && map.getContainer) ? map.getContainer() : document.getElementById('map');
    const mapRect = mapEl
      ? mapEl.getBoundingClientRect()
      : { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight, width: window.innerWidth, height: window.innerHeight };
    const mapW = Math.max(240, mapRect.width || window.innerWidth);
    const mapH = Math.max(240, mapRect.height || window.innerHeight);
    const isMobile = window.innerWidth <= 860;

    let leftPad = isMobile ? 12 : 20;
    let rightPad = isMobile ? 12 : 20;
    const topPad = isMobile ? 14 : 18;
    let bottomPad = isMobile ? 96 : 20;

    if (!isMobile) {
      const leftPanel = document.getElementById('radius-control-hud');
      if (leftPanel && leftPanel.offsetWidth > 0 && leftPanel.offsetHeight > 0) {
        const r = leftPanel.getBoundingClientRect();
        if (r.width < mapW * 0.45 && r.left < mapRect.left + mapW * 0.4) {
          leftPad = Math.max(leftPad, Math.round((r.right - mapRect.left) + 14));
        }
      }
      const rightPanel = document.getElementById('radar-sidebar') || document.getElementById('radar-airports-hud');
      if (rightPanel && rightPanel.offsetWidth > 0 && rightPanel.offsetHeight > 0) {
        const r = rightPanel.getBoundingClientRect();
        if (r.width < mapW * 0.45 && r.right > mapRect.right - mapW * 0.4) {
          rightPad = Math.max(rightPad, Math.round((mapRect.right - r.left) + 14));
        }
      }
    }

    const bestHud = document.getElementById('best-deal-hud');
    if (bestHud && bestHud.style.display !== 'none' && bestHud.offsetHeight > 0) {
      const r = bestHud.getBoundingClientRect();
      if (r.top > mapRect.top && r.top < mapRect.bottom) {
        bottomPad = Math.max(bottomPad, Math.round((mapRect.bottom - r.top) + 12));
      }
    }

    const safeRightEdge = Math.max(leftPad + 160, mapW - rightPad);
    const safeBottomEdge = Math.max(topPad + 160, mapH - bottomPad);
    return {
      mapRect,
      mapW,
      mapH,
      topPad,
      bottomPad,
      leftPad,
      rightPad,
      centerX: Math.round((leftPad + safeRightEdge) / 2),
      centerY: Math.round((topPad + safeBottomEdge) / 2)
    };
  }

  function getPopupCenteredLatLng(apt, targetZoom, estimatedPopupH = 380) {
    if (!map || !apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') {
      return apt ? [apt.lat, apt.lon] : [0, 0];
    }
    const z = Number.isFinite(targetZoom) ? targetZoom : map.getZoom();
    const vp = getUsablePopupViewport();
    const popupH = Math.max(180, Math.min(Number(estimatedPopupH) || 380, vp.mapH - vp.topPad - 48));

    const targetMarkerScreenX = vp.centerX;
    let targetMarkerScreenY = vp.centerY + 12 + popupH / 2;
    const minMarkerScreenY = vp.topPad + 12 + popupH;
    const maxMarkerScreenY = vp.mapH - 36;
    targetMarkerScreenY = Math.min(maxMarkerScreenY, Math.max(minMarkerScreenY, targetMarkerScreenY));

    const dxFromCenter = targetMarkerScreenX - vp.mapW / 2;
    const dyFromCenter = targetMarkerScreenY - vp.mapH / 2;
    const aptPt = map.project([apt.lat, apt.lon], z);
    const shiftedCenterPt = L.point(aptPt.x - dxFromCenter, aptPt.y - dyFromCenter);
    return map.unproject(shiftedCenterPt, z);
  }

  function centerActivePopupInView(apt, animate = true, opts = {}) {
    if (!map || !activeAirportPopup || !activeAirportPopup.isOpen()) return;
    const onlyIfClipped = Boolean(opts.onlyIfClipped);
    requestAnimationFrame(() => {
      if (!activeAirportPopup || !activeAirportPopup.isOpen()) return;
      const popupEl = activeAirportPopup.getElement ? activeAirportPopup.getElement() : null;
      if (!popupEl) return;

      const vp = getUsablePopupViewport();
      const rect = popupEl.getBoundingClientRect();
      if (!rect || rect.width <= 0 || rect.height <= 0) return;

      const curLeft = rect.left - vp.mapRect.left;
      const curRight = rect.right - vp.mapRect.left;
      const curTop = rect.top - vp.mapRect.top;
      const curBottom = rect.bottom - vp.mapRect.top;
      const curCenterX = (curLeft + curRight) / 2;
      const curCenterY = (curTop + curBottom) / 2;

      const maxBottomAllowed = Math.max(vp.topPad + rect.height, vp.mapH - vp.bottomPad);
      let shiftX = 0;
      let shiftY = 0;

      if (onlyIfClipped) {
        if (curTop < vp.topPad) {
          shiftY = vp.topPad - curTop;
        } else if (curBottom > maxBottomAllowed) {
          shiftY = Math.max(vp.topPad - curTop, maxBottomAllowed - curBottom);
        }
        const minLeft = vp.leftPad;
        const maxRight = Math.max(minLeft + rect.width, vp.mapW - vp.rightPad);
        if (curLeft < minLeft) {
          shiftX = minLeft - curLeft;
        } else if (curRight > maxRight) {
          shiftX = maxRight - curRight;
        }
      } else {
        shiftX = vp.centerX - curCenterX;
        shiftY = vp.centerY - curCenterY;
        const minShiftY = vp.topPad - curTop;
        const maxShiftY = (vp.mapH - 20) - curBottom;
        shiftY = Math.max(minShiftY, Math.min(maxShiftY, shiftY));
        if (curTop + shiftY < vp.topPad) {
          shiftY = vp.topPad - curTop;
        }
      }

      if (STATE._centerPopupOnMoveEnd && apt && ((apt.icao || '').toUpperCase().trim() === STATE._centerPopupOnMoveEnd)) {
        STATE._centerPopupOnMoveEnd = null;
      }

      if (Math.abs(shiftX) > 4 || Math.abs(shiftY) > 4) {
        map.panBy([-shiftX, -shiftY], { animate, duration: 0.3 });
      }
    });
  }

  function flyToAirportForPopup(apt, targetZoom = 11, duration = 1.0) {
    if (!map || !apt || typeof apt.lat !== 'number' || typeof apt.lon !== 'number') return;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const fboCount = Array.isArray(apt.fbos) ? apt.fbos.length : 0;
    const estPopupH = Math.min(460, 210 + Math.min(3, fboCount) * 85);

    STATE._flyingToPopupIcao = cleanIcao;
    STATE._centerPopupOnMoveEnd = cleanIcao;

    const targetCenter = getPopupCenteredLatLng(apt, targetZoom, estPopupH);
    const onMoveEnd = () => {
      if (STATE._flyingToPopupIcao === cleanIcao) {
        STATE._flyingToPopupIcao = null;
      }
      centerActivePopupInView(apt, true, { onlyIfClipped: false });
    };

    map.once('moveend', onMoveEnd);
    map.flyTo(targetCenter, targetZoom, { duration });
  }

  function openAirportPopup(apt, isLoading = false) {
    if (!map || !apt) return;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;

    // Close existing popup if currently open for a different airport
    if (activeAirportPopup && activeAirportPopup.isOpen() && STATE.activePopupIcao && STATE.activePopupIcao !== canonical.icao) {
      map.closePopup(activeAirportPopup);
    }

    STATE.activePopupIcao = canonical.icao;

    let markerObj = STATE.markers.get(cleanIcao) || (cleanFaa ? STATE.markers.get(cleanFaa) : null);
    if (!markerObj) {
      recalculateRadiusAirports();
      markerObj = STATE.markers.get(cleanIcao) || (cleanFaa ? STATE.markers.get(cleanFaa) : null);
    }

    const popupHtml = generateAirportPopupHtml(canonical, isLoading);

    const isMobile = window.innerWidth <= 860;
    const popupMaxWidth = isMobile ? Math.min(350, window.innerWidth - 32) : 380;
    const popupMinWidth = isMobile ? Math.min(260, window.innerWidth - 48) : 290;
    const isFlyingHere = Boolean(STATE._flyingToPopupIcao && (STATE._flyingToPopupIcao === canonical.icao || STATE._flyingToPopupIcao === cleanIcao));

    const popupOptions = {
      className: 'aerofuel-rich-popup',
      maxWidth: popupMaxWidth,
      minWidth: popupMinWidth,
      autoPan: !isFlyingHere,
      autoPanPaddingTopLeft: isMobile ? [12, 20] : [370, 20],
      autoPanPaddingBottomRight: isMobile ? [12, 110] : [380, 165],
      offset: [0, -12],
      closeOnClick: false,
      autoClose: false,
      closeButton: true
    };

    if (markerObj && markerObj.marker) {
      const existingPopup = markerObj.marker.getPopup();
      if (!existingPopup) {
        markerObj.marker.bindPopup(popupHtml, popupOptions);
      } else {
        existingPopup.options.autoPan = popupOptions.autoPan;
        existingPopup.options.autoPanPaddingTopLeft = popupOptions.autoPanPaddingTopLeft;
        existingPopup.options.autoPanPaddingBottomRight = popupOptions.autoPanPaddingBottomRight;
        markerObj.marker.setPopupContent(popupHtml);
      }
      markerObj.marker.openPopup();
      activeAirportPopup = markerObj.marker.getPopup();
    } else {
      activeAirportPopup = L.popup(popupOptions)
        .setLatLng([canonical.lat, canonical.lon])
        .setContent(popupHtml)
        .openOn(map);
    }

    if (!isFlyingHere) {
      if (isMobile && canonical.lat && canonical.lon) {
        const mobileCenter = getPopupCenteredLatLng(canonical, map.getZoom(), 360);
        map.panTo(mobileCenter, { animate: true, duration: 0.35 });
      }
      centerActivePopupInView(canonical, true, { onlyIfClipped: true });
    }

    if (activeAirportPopup) {
      isolatePopupEvents(activeAirportPopup);
    }

    ensureAirportDetails(canonical).then(updatedApt => {
      if (STATE.activePopupIcao === updatedApt.icao) {
        updateActivePopupContent(updatedApt);
      }
    });
  }

  function updateActivePopupContent(apt) {
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
    const markerObj = STATE.markers.get(cleanIcao) || (cleanFaa ? STATE.markers.get(cleanFaa) : null);
    if (markerObj && markerObj.marker && markerObj.marker.getPopup()) {
      markerObj.marker.setPopupContent(generateAirportPopupHtml(canonical, false));
    }
    if (activeAirportPopup && activeAirportPopup.isOpen()) {
      const el = activeAirportPopup.getElement();
      if (!el || el.querySelector(`[data-icao="${cleanIcao}"]`) || (cleanFaa && el.querySelector(`[data-icao="${cleanFaa}"]`))) {
        activeAirportPopup.setContent(generateAirportPopupHtml(canonical, false));
      }
      if (!STATE._flyingToPopupIcao) {
        const shouldCenter = STATE._centerPopupOnMoveEnd === canonical.icao || STATE._centerPopupOnMoveEnd === cleanIcao;
        centerActivePopupInView(canonical, true, { onlyIfClipped: !shouldCenter });
      }
    }
  }

  const inFlightAirportFetches = new Map();

  function recenterAnchoredRadarOnAirport(apt) {
    if (!apt || !STATE.radarEnabled || !STATE.isLocked) return;
    if (typeof apt.lat !== 'number' || typeof apt.lon !== 'number') return;
    const alreadyCentered =
      STATE.circleCenter &&
      Math.abs(STATE.circleCenter.lat - apt.lat) < 0.0005 &&
      Math.abs(STATE.circleCenter.lng - apt.lon) < 0.0005;
    if (alreadyCentered) return;
    STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
    updateCirclePosition(apt.lat, apt.lon);
    updateUIControls();
    recalculateRadiusAirports();
  }

  async function fetchAirportFuelAndHighlight(apt, forceRefresh = false, openModalDirectly = false) {
    if (!apt) return;
    cancelRadarOffHoverFade();
    isSelectedAirportPinned = true;
    const icao = apt.icao;
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    const ident = apt.faa || apt.icao;

    // Retrieve or establish canonical master airport object
    let targetApt = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;

    if (!forceRefresh) {
      recenterAnchoredRadarOnAirport(targetApt);
    }

    // Ensure fetched_at is synchronized across object references and customPrices
    if (!targetApt.fetched_at) {
      targetApt.fetched_at = apt.fetched_at ||
        (STATE.customPrices[cleanIcao] && STATE.customPrices[cleanIcao].fetched_at) ||
        (cleanFaa && STATE.customPrices[cleanFaa] && STATE.customPrices[cleanFaa].fetched_at) ||
        null;
    }
    if (!apt.fetched_at && targetApt.fetched_at) {
      apt.fetched_at = targetApt.fetched_at;
    }

    // Check 72-hour cache window (matching server AIRNAV_CACHE_TTL):
    // If airport has a fresh fetched_at timestamp (including confirmed no-fuel airports),
    // skip network request completely and open the popup with 0ms latency.
    const hasFuelData = (targetApt.fbos && targetApt.fbos.length > 0) || (targetApt.best_price !== null && targetApt.best_price !== undefined) || hasFetchedPrice(targetApt);
    let isFresh = false;
    if (targetApt.fetched_at) {
      const fetchedTime = new Date(targetApt.fetched_at).getTime();
      if (!isNaN(fetchedTime)) {
        const ageMs = Date.now() - fetchedTime;
        if (ageMs >= 0 && ageMs < 72 * 60 * 60 * 1000) {
          isFresh = true;
        }
      }
    }

    if (!forceRefresh && isFresh && (hasFuelData || targetApt.no_fuel_reported)) {
      // 0ms latency instant cache hit: open rich popup attached to marker
      openAirportPopup(targetApt, false);
      if (openModalDirectly) {
        openAirportModal(targetApt, false);
      }
      updateMarkerBadgeContent(targetApt);
      if (!STATE.radarEnabled || window.innerWidth <= 860) {
        showSelectedAirportHUD(targetApt);
      }
      return targetApt;
    }

    // Deduplicate concurrent rapid clicks on the same airport
    const flightKey = `${cleanIcao}:${forceRefresh ? '1' : '0'}`;
    if (inFlightAirportFetches.has(flightKey)) {
      return inFlightAirportFetches.get(flightKey);
    }

    // 1. Show sleek loading indicator directly on clicked bubble tag
    setMarkerLoadingState(icao, true);
    setMarkerLoadingState(cleanIcao, true);

    // 2. Open rich Leaflet popup attached to marker with loading state
    openAirportPopup(targetApt, true);
    if (!STATE.radarEnabled || window.innerWidth <= 860) {
      showSelectedAirportHUD(targetApt);
    }

    // 3. Open modal directly only if explicitly requested (e.g. from popup button or direct trigger)
    if (openModalDirectly) {
      openAirportModal(targetApt, true);
    }

    const fetchPromise = (async () => {
    try {
      let fetchUrl = `/api/airnav?icao=${encodeURIComponent(cleanIcao)}`;
      if (forceRefresh) {
        fetchUrl += '&refresh=1';
      }

      const res = await fetch(fetchUrl);
      let jsonRes = null;
      try {
        jsonRes = await res.json();
      } catch (_parseErr) {
        jsonRes = null;
      }

      if (res.ok && jsonRes) {
        if (jsonRes.status === 'ok') {
          const returnedAirports = (Array.isArray(jsonRes.airports) && jsonRes.airports.length > 0) ? jsonRes.airports.slice() : (jsonRes.data ? [jsonRes.data] : []);
          const targetObj = jsonRes.target || jsonRes.data;
          if (targetObj && targetObj.icao && !returnedAirports.some(a => a && ((a.icao || '').toUpperCase().trim() === targetObj.icao.toUpperCase().trim()))) {
            returnedAirports.unshift(targetObj);
          }
          const fetchedTimestamp = jsonRes.fetched_at || (jsonRes.data && jsonRes.data.fetched_at) || new Date().toISOString();

          if (returnedAirports.length > 0) {
            for (let i = 0; i < returnedAirports.length; i++) {
              const d = returnedAirports[i];
              if (!d || !d.icao) continue;

              const itemIcao = (d.icao || '').toUpperCase().trim();
              const itemFaa = (d.faa || itemIcao).toUpperCase().trim();

              let itemApt = STATE.airportsMap.get(itemIcao) || (itemFaa ? STATE.airportsMap.get(itemFaa) : null);
              if (!itemApt) {
                if (itemIcao.startsWith('K') && itemIcao.length === 4) {
                  itemApt = STATE.airportsMap.get(itemIcao.slice(1));
                } else if (itemIcao.length === 3) {
                  itemApt = STATE.airportsMap.get('K' + itemIcao);
                }
              }

              if (!itemApt) {
                itemApt = {
                  icao: itemIcao,
                  faa: itemFaa,
                  iata: d.iata || '',
                  name: d.name || `${itemIcao} Airport`,
                  city: d.city || '',
                  state: d.state || '',
                  country: d.country || 'US',
                  lat: d.lat || 0.0,
                  lon: d.lon || 0.0,
                  elevation_ft: (d.elevation_ft !== undefined && d.elevation_ft !== null) ? d.elevation_ft : null,
                  facility_type: d.facility_type || 'public',
                  ctaf_freq: d.ctaf_freq || null,
                  unicom_freq: d.unicom_freq || null,
                  runways: d.runways || [],
                  fbos: d.fbos || [],
                  best_price: d.best_price !== undefined ? d.best_price : null,
                  primary_fuel: d.primary_fuel || (d.best_price ? '100LL' : 'None'),
                  fuels_available: d.fuels_available || [],
                  last_updated: d.last_updated || new Date().toISOString().split('T')[0],
                  fetched_at: d.fetched_at || fetchedTimestamp,
                  source: d.source || "Live Fuel Feed"
                };
                STATE.airports.push(itemApt);
                STATE.airportsMap.set(itemIcao, itemApt);
                if (itemFaa) STATE.airportsMap.set(itemFaa, itemApt);
              } else {
                if (d.fbos && d.fbos.length > 0) {
                  itemApt.fbos = d.fbos;
                  itemApt.best_price = d.best_price;
                  itemApt.primary_fuel = d.primary_fuel || "100LL";
                  itemApt.fuels_available = d.fuels_available || [];
                  itemApt.no_fuel_reported = false;
                } else {
                  if (d.no_fuel_reported) {
                    itemApt.fbos = [];
                    itemApt.best_price = null;
                    itemApt.fuels_available = [];
                    itemApt.primary_fuel = d.primary_fuel || "None";
                  } else if (d.best_price !== undefined) {
                    itemApt.best_price = d.best_price;
                    itemApt.primary_fuel = d.primary_fuel || itemApt.primary_fuel || "None";
                  }
                  itemApt.no_fuel_reported = Boolean(d.no_fuel_reported);
                }
                itemApt.last_updated = d.last_updated || new Date().toISOString().split('T')[0];
                itemApt.fetched_at = d.fetched_at || fetchedTimestamp;
                itemApt.source = d.source || itemApt.source || "Live Fuel Feed";
                if (d.ctaf_freq) itemApt.ctaf_freq = d.ctaf_freq;
                if (d.unicom_freq) itemApt.unicom_freq = d.unicom_freq;
                if (d.name && (!itemApt.name || itemApt.name.includes("Airport"))) itemApt.name = d.name;
              }

              // Persist in session state across both ICAO and FAA keys
              STATE.fetchedAirports.add(itemIcao);
              if (itemFaa) STATE.fetchedAirports.add(itemFaa);
              if (itemApt.icao) STATE.fetchedAirports.add(itemApt.icao.toUpperCase().trim());
              if (itemApt.faa) STATE.fetchedAirports.add(itemApt.faa.toUpperCase().trim());

              // Ensure both ICAO and FAA are in STATE.airportsMap
              STATE.airportsMap.set(itemIcao, itemApt);
              if (itemFaa) STATE.airportsMap.set(itemFaa, itemApt);
              if (itemApt.icao) STATE.airportsMap.set(itemApt.icao.toUpperCase().trim(), itemApt);
              if (itemApt.faa) STATE.airportsMap.set(itemApt.faa.toUpperCase().trim(), itemApt);

              const keysToSet = new Set([itemIcao]);
              if (itemFaa) keysToSet.add(itemFaa);
              if (itemApt.icao) keysToSet.add(itemApt.icao.toUpperCase().trim());
              if (itemApt.faa) keysToSet.add(itemApt.faa.toUpperCase().trim());

              keysToSet.forEach(k => {
                if (!STATE.customPrices[k]) {
                  STATE.customPrices[k] = {};
                }
                STATE.customPrices[k].fetched_at = itemApt.fetched_at;
              });

              if (d.fbos && d.fbos.length > 0) {
                for (const fbo of d.fbos) {
                  for (const [fkey, fval] of Object.entries(fbo.fuels || {})) {
                    if (fval && fval.price !== undefined) {
                      keysToSet.forEach(k => {
                        STATE.customPrices[k][fkey] = fval.price;
                      });
                    }
                  }
                }
              }
            }

            // Batch save all updated airports to localStorage
            savePersistedAirportsBatchToStorage(returnedAirports);

            // Re-establish targetApt reference for the clicked airport
            targetApt = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || targetApt;
            apt.fetched_at = targetApt.fetched_at;
            Object.assign(apt, targetApt);

            // Synchronize spatial index, percentiles, radius markers, and canvas dots
            buildSpatialGridIndex();
            updatePricePercentiles();
            recalculateRadiusAirports();
            renderAllAirportMarkers();
            redrawAirportCanvas();
            updateMarkerBadgeContent(targetApt);
            openAirportPopup(targetApt, false);
            updateActivePopupContent(targetApt);

            // Update badge content on any instantiated markers in returned batch
            for (let i = 0; i < returnedAirports.length; i++) {
              const ret = returnedAirports[i];
              if (ret && ret.icao) {
                const retApt = STATE.airportsMap.get(ret.icao.toUpperCase().trim());
                if (retApt) {
                  updateMarkerBadgeContent(retApt);
                }
              }
            }

            if (STATE.activeAirportModal && (STATE.activeAirportModal.icao === cleanIcao || STATE.activeAirportModal.faa === cleanFaa)) {
              openAirportModal(targetApt, false);
            }

            const isFallback = Boolean(jsonRes.fallback || (returnedAirports.length === 1 && jsonRes.radius_miles === 0));
            const radiusMiles = jsonRes.radius_miles !== undefined ? jsonRes.radius_miles : 45;

            if (jsonRes.refresh_cooldown_seconds > 0) {
              const waitLabel = formatDurationHuman(jsonRes.refresh_cooldown_seconds);
              showToast(`⏱️ ${ident} was recently updated — showing cached prices (live refresh available in ~${waitLabel})`);
            } else if (jsonRes.queued_refresh) {
              const effective = getEffectiveFuelInfo(targetApt);
              const priceStr = effective ? ` ($${effective.price.toFixed(2)}/gal)` : (targetApt.best_price ? ` ($${targetApt.best_price.toFixed(2)}/gal)` : '');
              showToast(`⛽ Showing cached rates for ${ident}${priceStr} — background refresh queued`);
            } else if (jsonRes.stale_fallback) {
              showToast(`ℹ️ Live fuel feed temporarily busy — showing cached prices for ${ident}`);
            } else if (jsonRes.from_cache) {
              const effective = getEffectiveFuelInfo(targetApt);
              const priceStr = effective ? `$${effective.price.toFixed(2)}/gal` : (targetApt.best_price ? `$${targetApt.best_price.toFixed(2)}/gal` : '');
              if (priceStr) {
                showToast(`⛽ Cached rates for ${ident} (${priceStr})`);
              }
            } else if (returnedAirports.length > 1 && !isFallback) {
              showToast(`⚡ Updated ${returnedAirports.length} airports within ${radiusMiles} miles of ${ident}!`);
            } else if (returnedAirports.length === 1 && !isFallback && radiusMiles > 0) {
              showToast(`⚡ Updated 1 airport within ${radiusMiles} miles of ${ident}!`);
            } else {
              const effective = getEffectiveFuelInfo(targetApt);
              const priceStr = effective ? `$${effective.price.toFixed(2)}/gal` : (targetApt.best_price ? `$${targetApt.best_price.toFixed(2)}/gal` : '');
              showToast(`⚡ Updated fuel rates for ${ident}${priceStr ? ' (' + priceStr + ')' : ''}`);
            }
            return targetApt;
          } else {
            STATE.fetchedAirports.add(icao);
            STATE.fetchedAirports.add(cleanIcao);
            if (cleanFaa) STATE.fetchedAirports.add(cleanFaa);

            targetApt.fbos = [];
            targetApt.best_price = null;
            targetApt.primary_fuel = "None";
            targetApt.fuels_available = [];
            targetApt.no_fuel_reported = true;
            targetApt.last_updated = new Date().toISOString().split('T')[0];
            targetApt.fetched_at = fetchedTimestamp;
            targetApt.source = "Live Fuel Feed";
            apt.no_fuel_reported = true;
            apt.fetched_at = fetchedTimestamp;
            Object.assign(apt, targetApt);

            if (!STATE.customPrices[icao]) {
              STATE.customPrices[icao] = {};
            }
            STATE.customPrices[icao].fetched_at = fetchedTimestamp;
            if (!STATE.customPrices[cleanIcao]) {
              STATE.customPrices[cleanIcao] = {};
            }
            STATE.customPrices[cleanIcao].fetched_at = fetchedTimestamp;
            if (cleanFaa) {
              if (!STATE.customPrices[cleanFaa]) {
                STATE.customPrices[cleanFaa] = {};
              }
              STATE.customPrices[cleanFaa].fetched_at = fetchedTimestamp;
            }

            savePersistedAirportToStorage(targetApt);
            savePersistedAirportToStorage(apt);

            buildSpatialGridIndex();
            recalculateRadiusAirports();
            redrawAirportCanvas();
            updateMarkerBadgeContent(targetApt);
            updateActivePopupContent(targetApt);

            if (STATE.activeAirportModal && (STATE.activeAirportModal.icao === cleanIcao || STATE.activeAirportModal.faa === cleanFaa)) {
              openAirportModal(targetApt, false);
            }
            showToast(`ℹ️ No active retail FBO pricing reported for ${ident}`);
            return targetApt;
          }
        } else {
          showToast(`⚠️ Fuel lookup response: ${jsonRes.message || 'No data'}`);
        }
      } else {
        const retrySecs = Number(jsonRes && jsonRes.retry_after);
        const waitLabel = Number.isFinite(retrySecs) && retrySecs > 0 ? ` — try again in ${formatDurationHuman(retrySecs)}` : '';
        if (res.status === 503 || (jsonRes && jsonRes.rate_limited)) {
          showToast(`⏱️ High demand — ${ident} is queued for live fuel lookup${waitLabel}`);
        } else {
          const errMsg = (jsonRes && jsonRes.message) ? jsonRes.message : `Fuel lookup service returned HTTP ${res.status}`;
          showToast(`⚠️ ${errMsg}${waitLabel}`);
        }
      }
    } catch (err) {
      showToast(`⚠️ Live fuel lookup failed (${err.message}).`);
    } finally {
      inFlightAirportFetches.delete(flightKey);
      setMarkerLoadingState(icao, false);
      setMarkerLoadingState(cleanIcao, false);
      updateActivePopupContent(targetApt);
      if (!STATE.radarEnabled || window.innerWidth <= 860) {
        showSelectedAirportHUD(targetApt);
      }
      if (STATE.activeAirportModal && (STATE.activeAirportModal.icao === cleanIcao || STATE.activeAirportModal.faa === cleanFaa)) {
        openAirportModal(targetApt, false);
      }
    }
    })();

    inFlightAirportFetches.set(flightKey, fetchPromise);
    return fetchPromise;
  }

  // --- UI Update Functions ---
  function escapeHtmlAttr(val) {
    return escHtml(val);
  }

  function renderHudTicker(html, extraClass = '', titleAttr = '', isTrustedHtml = false) {
    const cls = extraClass ? `hud-ticker ${extraClass}` : 'hud-ticker';
    const titleStr = titleAttr ? ` title="${escHtml(titleAttr)}"` : '';
    const inner = isTrustedHtml ? String(html ?? '') : escHtml(html);
    return `<span class="${cls}"${titleStr}><span class="hud-ticker-track">${inner}</span></span>`;
  }

  function activateHudTickers(container) {
    if (!container) return;
    container.querySelectorAll('.hud-ticker').forEach((el) => {
      const track = el.querySelector('.hud-ticker-track');
      if (!track) return;
      el.classList.remove('is-overflowing');
      el.style.removeProperty('--ticker-overflow');
      el.style.removeProperty('--ticker-duration');
      const availWidth = el.clientWidth;
      const contentWidth = track.scrollWidth;
      const overflow = contentWidth - availWidth;
      if (availWidth > 0 && overflow > 2) {
        const px = Math.ceil(overflow) + 6;
        const durationSec = Math.max(5.5, Math.min(18, 2.8 + overflow / 28)).toFixed(2);
        el.style.setProperty('--ticker-overflow', `${px}px`);
        el.style.setProperty('--ticker-duration', `${durationSec}s`);
        el.classList.add('is-overflowing');
      }
    });
  }

  function updateBestDealHUD(lowest, inRadiusList) {
    const hud = document.getElementById('best-deal-hud');
    if (!hud) return;

    if (!lowest) {
      hud.style.display = 'none';
      hud.classList.remove('fade-out');
      document.body.classList.remove('has-active-airport-hud');
      STATE.prevBestDealSignature = '';
      STATE.prevSelectedHudSignature = '';
      return;
    }

    cancelRadarOffHoverFade();
    attachHudHoverListeners();
    hud.style.display = 'flex';
    hud.classList.remove('fade-out');
    document.body.classList.add('has-active-airport-hud');

    // Calculate average price in radius for savings calculation (only among priced airports)
    const pricedInRadius = inRadiusList.filter(a => a.hasFuel);
    const avgPrice = pricedInRadius.reduce((acc, a) => acc + a.effectiveFuel.price, 0) / (pricedInRadius.length || 1);
    const savingsPerGal = Math.max(0, avgPrice - lowest.effectiveFuel.price);
    const savings50Gal = savingsPerGal * 50;

    const isTripCostBest = Boolean(STATE.originAirport && STATE.sortByTripCost && lowest.tripCost);
    const isLowestStale = isAirportQuoteStale(lowest, lowest.effectiveFuel);
    const badgeTitle = isLowestStale
      ? '🕒 Lowest (>30d)'
      : (isTripCostBest ? '🏆 Best Deal' : '🏆 Lowest');

    const signature = `${STATE.radiusUnit}:${lowest.icao}:${lowest.effectiveFuel.price}:${isTripCostBest ? 'cost' : 'price'}:${lowest.tripCost ? lowest.tripCost.totalCost.toFixed(2) : 'nocost'}:${lowest.distanceMiles.toFixed(1)}:${inRadiusList.length}:${avgPrice.toFixed(2)}:${isLowestStale ? '1' : '0'}`;
    if (STATE.prevBestDealSignature === signature) return;
    STATE.prevBestDealSignature = signature;
    STATE.prevSelectedHudSignature = '';

    const dateInfo = getAirportDateInfo(lowest, lowest.effectiveFuel);

    const tripCost = (lowest.effectiveFuel && typeof lowest.effectiveFuel.price === 'number')
      ? calculateTripFuelCost(lowest, lowest.effectiveFuel.price)
      : null;

    let tripCostHtml = '<div class="best-deal-trip-calc is-empty">&nbsp;</div>';
    if (tripCost) {
      const originIdent = (STATE.originAirport.faa || STATE.originAirport.icao);
      const tripText = tripCost.isOriginItself
        ? `🛫 Home Base (${originIdent}) • $${tripCost.fuelCost.toFixed(2)} for ${tripCost.gallons} gal (0 gal burn)`
        : `💰 Trip Total: $${tripCost.totalCost.toFixed(2)} (${tripCost.gallons} gal + ${tripCost.usedToReturnGal.toFixed(1)} gal burn back to ${originIdent})`;
      tripCostHtml = `<div class="best-deal-trip-calc">${renderHudTicker(tripText, '', tripText)}</div>`;
    }

    let savingsLine = '';
    if (isTripCostBest) {
      const originIdent = escHtml(STATE.originAirport.faa || STATE.originAirport.icao);
      if (lowest.tripCost.isOriginItself) {
        savingsLine = `🛫 Home base airfield (${originIdent}) • No return ferry fuel burn`;
      } else {
        savingsLine = `💰 Lowest overall flight cost factoring <strong>${lowest.tripCost.usedToReturnGal.toFixed(1)} gal burn</strong> back to ${originIdent}`;
      }
    } else {
      savingsLine = savingsPerGal > 0.05
        ? `💰 Saves <strong>$${savingsPerGal.toFixed(2)}/gal</strong> ($${savings50Gal.toFixed(2)} on 50 gal) vs radius avg ($${avgPrice.toFixed(2)})`
        : `⭐ Lowest rate among ${pricedInRadius.length} reporting fuel in area`;
    }

    const fuelLabel = lowest.effectiveFuel.label || lowest.effectiveFuel.type;
    const cityStateStr = [lowest.city, lowest.state].filter(Boolean).join(', ') || 'Airport Location';
    const distStr = `📍 ${formatDistance(lowest.distanceMiles)} (${lowest.bearing}° ${lowest.direction})`;
    const fboStr = lowest.effectiveFuel.fboName || 'FBO';
    const dateSlotHtml = dateInfo
      ? `<span class="best-deal-date ${dateInfo.isStale ? 'is-stale' : 'is-fresh'}" title="${escHtml(dateInfo.title)}">${escHtml(dateInfo.dateStr)}</span>`
      : `<span class="best-deal-date is-empty" aria-hidden="true">--</span>`;

    hud.innerHTML = `
      <div class="best-deal-badge">
        <span class="best-deal-badge-title" title="${escHtml(badgeTitle)}">${escHtml(badgeTitle)}</span>
        <span class="best-deal-price">$${lowest.effectiveFuel.price.toFixed(2)}</span>
        ${renderHudTicker(fuelLabel, 'best-deal-fuel-type', fuelLabel)}
      </div>
      <div class="best-deal-info">
        <div class="best-deal-header">
          <span class="best-deal-icao">${escHtml(lowest.icao)}</span>
          ${renderHudTicker(lowest.name || lowest.icao, 'best-deal-name', lowest.name || lowest.icao)}
          ${dateSlotHtml}
        </div>
        <div class="best-deal-sub">
          ${renderHudTicker(cityStateStr, 'best-deal-city', cityStateStr)}
          ${renderHudTicker(distStr, 'best-deal-dist', distStr)}
          ${renderHudTicker(fboStr, 'best-deal-fbo', fboStr)}
        </div>
        <div class="best-deal-savings">
          ${renderHudTicker(savingsLine, '', '', true)}
        </div>
        ${tripCostHtml}
      </div>
      <div class="best-deal-actions">
        <button class="btn-hud btn-hud-primary" id="btn-fly-lowest" title="Focus map (and anchored radar) on this airport (Shortcut: C)">
          <span>🎯 Focus</span>
          <kbd class="ui-kbd">C</kbd>
        </button>
        <button class="btn-hud" id="btn-details-lowest" title="Open airport specs & fuel modal (Shortcut: S)">
          <span>📋 Specs</span>
          <kbd class="ui-kbd">S</kbd>
        </button>
        <button class="btn-hud btn-hud-origin ${isAirportCurrentOrigin(lowest) ? 'is-origin-active' : ''}" id="btn-origin-lowest" title="${isAirportCurrentOrigin(lowest) ? 'Clear Starting Airport Origin (Shortcut: O)' : 'Set as Starting Airport Origin (Shortcut: O)'}">
          <span>${isAirportCurrentOrigin(lowest) ? '✓ Origin ✕' : '🛫 Origin'}</span>
          <kbd class="ui-kbd">O</kbd>
        </button>
        <button class="btn-hud btn-hud-close" id="btn-close-best-deal" title="Dismiss (Shortcut: Esc)" aria-label="Dismiss">
          <span>✕</span>
          <kbd class="ui-kbd">Esc</kbd>
        </button>
      </div>
    `;

    activateHudTickers(hud);
    requestAnimationFrame(() => activateHudTickers(hud));

    document.getElementById('btn-fly-lowest').addEventListener('click', () => {
      recenterAnchoredRadarOnAirport(lowest);
      if (map) {
        map.flyTo([lowest.lat, lowest.lon], Math.max(map.getZoom(), 10), { duration: 0.9 });
      }
      openAirportPopup(lowest, false);
    });

    document.getElementById('btn-details-lowest').addEventListener('click', () => {
      openAirportModal(lowest);
    });

    const originLowestBtn = document.getElementById('btn-origin-lowest');
    if (originLowestBtn) {
      originLowestBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleOriginForAirport(lowest);
        updateBestDealHUD(lowest, STATE.airportsInRadius || []);
      });
    }

    const closeBtn = document.getElementById('btn-close-best-deal');
    if (closeBtn) {
      closeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        hud.style.display = 'none';
        document.body.classList.remove('has-active-airport-hud');
        STATE.prevBestDealSignature = '';
        STATE.prevSelectedHudSignature = '';
      });
    }
  }

  function showSelectedAirportHUD(apt) {
    const hud = document.getElementById('best-deal-hud');
    if (!hud || !apt) return;

    cancelRadarOffHoverFade();
    attachHudHoverListeners();
    STATE.selectedAirport = apt;
    STATE.prevBestDealSignature = '';
    hud.style.display = 'flex';
    hud.classList.remove('fade-out');
    document.body.classList.add('has-active-airport-hud');

    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || cleanIcao).toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
    setSelectedMarkerHighlight(canonical.icao);

    const isFetched = hasFetchedPrice(canonical);
    const fuelInfo = isFetched ? getEffectiveFuelInfo(canonical) : null;
    const dateInfo = getAirportDateInfo(canonical, fuelInfo);

    // Distance calculation from Origin or Circle Center
    let distStr = '-- mi';
    const refPoint = STATE.originAirport || STATE.circleCenter;
    if (refPoint && canonical.lat && canonical.lon) {
      const distMiles = haversineMiles(refPoint.lat, refPoint.lon || refPoint.lng, canonical.lat, canonical.lon);
      const bearing = calculateBearing(refPoint.lat, refPoint.lon || refPoint.lng, canonical.lat, canonical.lon);
      const dir = getCompassDirection(bearing);
      distStr = `📍 ${formatDistance(distMiles)} (${bearing}° ${dir})`;
    }

    // Price badge display
    let badgeClass = 'best-deal-badge';
    let badgeTitle = '📍 Airport Info';
    let priceDisplay = '--';
    let fuelTypeDisplay = 'Avgas';

    if (fuelInfo && typeof fuelInfo.price === 'number') {
      badgeTitle = '⛽ Avgas Rate';
      priceDisplay = `$${fuelInfo.price.toFixed(2)}`;
      fuelTypeDisplay = fuelInfo.label || fuelInfo.type || '100LL';
      badgeClass += ' has-price';
    } else if (canonical.best_price !== null && canonical.best_price !== undefined) {
      badgeTitle = '⛽ Best Price';
      priceDisplay = `$${Number(canonical.best_price).toFixed(2)}`;
      fuelTypeDisplay = 'Avgas';
      badgeClass += ' has-price';
    } else if (isFetched) {
      badgeTitle = '⛽ No Fuel';
      priceDisplay = 'No Avgas';
      fuelTypeDisplay = 'Commercial';
      badgeClass += ' no-fuel';
    } else {
      badgeTitle = '📍 Unsearched';
      priceDisplay = 'Click Rates';
      fuelTypeDisplay = 'Live Lookup';
      badgeClass += ' unsearched';
    }

    const fboName = (fuelInfo && fuelInfo.fboName) || (canonical.fbos && canonical.fbos[0] && canonical.fbos[0].name) || 'Airport';

    // Specs line: runways, CTAF, elevation
    const elev = (canonical.elevation_ft !== undefined && canonical.elevation_ft !== null) ? `${canonical.elevation_ft} ft elev` : '';
    const freq = (canonical.ctaf_freq || canonical.unicom_freq) ? `CTAF ${canonical.ctaf_freq || canonical.unicom_freq} MHz` : '';
    const rwy = (canonical.runways && canonical.runways.length > 0) ? `${canonical.runways.length} Rwy${canonical.runways.length > 1 ? 's' : ''}` : '';
    const specsLine = [elev, freq, rwy].filter(Boolean).join(' • ') || 'Aviation Fuel & Facilities';

    let savingsLine = escHtml(specsLine);
    if (STATE.radarEnabled && STATE.lowestAirport) {
      const lowestCanonical = STATE.lowestAirport;
      const lowestPrice = (lowestCanonical.effectiveFuel && typeof lowestCanonical.effectiveFuel.price === 'number')
        ? lowestCanonical.effectiveFuel.price
        : null;

      if (lowestPrice !== null && fuelInfo && typeof fuelInfo.price === 'number') {
        const isLowestApt = (cleanIcao === (lowestCanonical.icao || '').toUpperCase().trim()) || (cleanFaa && cleanFaa === (lowestCanonical.faa || '').toUpperCase().trim());
        if (isLowestApt) {
          badgeTitle = '🏆 Lowest';
          const pricedInRadius = (STATE.airportsInRadius || []).filter(a => a.hasFuel && a.effectiveFuel);
          const avgPrice = pricedInRadius.reduce((acc, a) => acc + a.effectiveFuel.price, 0) / (pricedInRadius.length || 1);
          const savingsPerGal = Math.max(0, avgPrice - lowestPrice);
          const savings50Gal = savingsPerGal * 50;
          savingsLine = savingsPerGal > 0.05
            ? `💰 Saves <strong>$${savingsPerGal.toFixed(2)}/gal</strong> ($${savings50Gal.toFixed(2)} on 50 gal) vs radius avg ($${avgPrice.toFixed(2)})`
            : `⭐ Lowest rate among ${pricedInRadius.length} reporting fuel in area`;
        } else {
          const diff = fuelInfo.price - lowestPrice;
          const lowestIdent = escHtml(lowestCanonical.faa || lowestCanonical.icao);
          const diffStr = diff > 0.005 ? `+$${diff.toFixed(2)}/gal vs lowest ($${lowestPrice.toFixed(2)} at ${lowestIdent})` : `Matches lowest ($${lowestPrice.toFixed(2)} at ${lowestIdent})`;
          savingsLine = `<span>${diffStr}</span> • <span>${escHtml(specsLine)}</span>`;
        }
      }
    }

    const tripCost = (fuelInfo && typeof fuelInfo.price === 'number')
      ? calculateTripFuelCost(canonical, fuelInfo.price)
      : null;

    let tripCostHtml = '<div class="best-deal-trip-calc is-empty">&nbsp;</div>';
    let tripSig = 'notrip';
    if (tripCost) {
      const originIdent = (STATE.originAirport.faa || STATE.originAirport.icao);
      const tripText = tripCost.isOriginItself
        ? `🛫 Home Base (${originIdent}) • $${tripCost.fuelCost.toFixed(2)} for ${tripCost.gallons} gal (0 gal burn)`
        : `💰 Trip Total: $${tripCost.totalCost.toFixed(2)} (${tripCost.gallons} gal + ${tripCost.usedToReturnGal.toFixed(1)} gal burn back to ${originIdent})`;
      tripCostHtml = `<div class="best-deal-trip-calc">${renderHudTicker(tripText, '', tripText)}</div>`;
      tripSig = `${originIdent}:${tripCost.totalCost.toFixed(2)}:${tripCost.gallons}`;
    }

    const isOrigin = isAirportCurrentOrigin(canonical);
    const cityStateStr = [canonical.city, canonical.state].filter(Boolean).join(', ') || 'Airport Location';
    const selectedSig = `${STATE.radiusUnit}:${canonical.icao || canonical.faa}:${priceDisplay}:${fuelTypeDisplay}:${badgeTitle}:${distStr}:${dateInfo ? dateInfo.dateStr : 'nodate'}:${fboName}:${savingsLine}:${tripSig}:${isOrigin ? '1' : '0'}:${STATE.radarEnabled ? '1' : '0'}`;
    if (STATE.prevSelectedHudSignature === selectedSig) return;
    STATE.prevSelectedHudSignature = selectedSig;

    const dateSlotHtml = dateInfo
      ? `<span class="best-deal-date ${dateInfo.isStale ? 'is-stale' : 'is-fresh'}" title="${escHtml(dateInfo.title)}">${escHtml(dateInfo.dateStr)}</span>`
      : `<span class="best-deal-date is-empty" aria-hidden="true">--</span>`;
    const identLabel = canonical.icao || canonical.faa;
    const airportNameLabel = canonical.name || identLabel;

    hud.innerHTML = `
      <div class="${badgeClass}">
        <span class="best-deal-badge-title" title="${escHtml(badgeTitle)}">${escHtml(badgeTitle)}</span>
        <span class="best-deal-price">${escHtml(priceDisplay)}</span>
        ${renderHudTicker(fuelTypeDisplay, 'best-deal-fuel-type', fuelTypeDisplay)}
      </div>
      <div class="best-deal-info">
        <div class="best-deal-header">
          <span class="best-deal-icao">${escHtml(identLabel)}</span>
          ${renderHudTicker(airportNameLabel, 'best-deal-name', airportNameLabel)}
          ${dateSlotHtml}
        </div>
        <div class="best-deal-sub">
          ${renderHudTicker(cityStateStr, 'best-deal-city', cityStateStr)}
          ${renderHudTicker(distStr, 'best-deal-dist', distStr)}
          ${renderHudTicker(fboName, 'best-deal-fbo', fboName)}
        </div>
        <div class="best-deal-savings">
          ${renderHudTicker(savingsLine, '', '', true)}
        </div>
        ${tripCostHtml}
      </div>
      <div class="best-deal-actions">
        <button class="btn-hud btn-hud-primary" id="btn-fly-selected" title="Center map on airport (Shortcut: C)">
          <span>🎯 Center</span>
          <kbd class="ui-kbd">C</kbd>
        </button>
        <button class="btn-hud" id="btn-details-selected" title="Open airport specs & fuel modal (Shortcut: S)">
          <span>📋 Specs</span>
          <kbd class="ui-kbd">S</kbd>
        </button>
        <button class="btn-hud btn-hud-origin ${isOrigin ? 'is-origin-active' : ''}" id="btn-origin-selected" title="${isOrigin ? 'Clear Starting Airport Origin (Shortcut: O)' : 'Set as Starting Airport Origin (Shortcut: O)'}">
          <span>${isOrigin ? '✓ Origin ✕' : '🛫 Origin'}</span>
          <kbd class="ui-kbd">O</kbd>
        </button>
        <button class="btn-hud btn-hud-close" id="btn-close-selected" title="Dismiss (Shortcut: Esc)" aria-label="Dismiss">
          <span>✕</span>
          <kbd class="ui-kbd">Esc</kbd>
        </button>
      </div>
    `;

    activateHudTickers(hud);
    requestAnimationFrame(() => activateHudTickers(hud));

    document.getElementById('btn-fly-selected').addEventListener('click', () => {
      map.flyTo([canonical.lat, canonical.lon], Math.max(map.getZoom(), 11), { duration: 1.0 });
      if (STATE.radarEnabled) {
        STATE.circleCenter = { lat: canonical.lat, lng: canonical.lon };
        STATE.isLocked = true;
        updateCirclePosition(canonical.lat, canonical.lon);
        updateUIControls();
        recalculateRadiusAirports();
      }
    });

    document.getElementById('btn-details-selected').addEventListener('click', () => {
      openAirportModal(canonical);
    });

    const originSelectedBtn = document.getElementById('btn-origin-selected');
    if (originSelectedBtn) {
      originSelectedBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleOriginForAirport(canonical);
        showSelectedAirportHUD(canonical);
      });
    }

    const closeBtn = document.getElementById('btn-close-selected');
    if (closeBtn) {
      closeBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        cancelRadarOffHoverFade();
        isSelectedAirportPinned = false;
        STATE.selectedAirport = null;
        STATE.prevSelectedHudSignature = '';
        setSelectedMarkerHighlight(null);
        hud.style.display = 'none';
        hud.classList.remove('fade-out');
        document.body.classList.remove('has-active-airport-hud');
        recalculateRadiusAirports();
      });
    }
  }

  function updateSidebarRadarList(inRadiusList, lowest) {
    const countEl = document.getElementById('stat-airports-count');
    const minPriceEl = document.getElementById('stat-min-price');
    const avgPriceEl = document.getElementById('stat-avg-price');
    const listContainer = document.getElementById('radar-airports-list');
    const headerBadge = document.getElementById('sidebar-header-badge');

    if (!STATE.radarEnabled) {
      if (countEl) {
        countEl.innerText = '0';
        countEl.title = 'Search Radar is currently turned off';
      }
      if (headerBadge) {
        headerBadge.innerText = 'OFF';
        headerBadge.title = 'Search Radar is turned off';
      }
      const mobileBadge = document.getElementById('mobile-airports-badge');
      if (mobileBadge) {
        mobileBadge.innerText = 'OFF';
      }
      if (minPriceEl) minPriceEl.innerText = '--';
      if (avgPriceEl) avgPriceEl.innerText = '--';

      if (listContainer) {
        if (STATE.prevSidebarSignature !== 'radar-off') {
          STATE.prevSidebarSignature = 'radar-off';
          listContainer.innerHTML = `
            <div style="text-align: center; padding: 32px 16px; color: var(--text-dim); font-size: 0.85rem;">
              <div style="font-size: 2.2rem; margin-bottom: 10px; opacity: 0.6;">📡</div>
              <p style="font-weight: 700; color: var(--text-bright); margin-bottom: 6px;">Radar Is Turned Off</p>
              <p style="font-size: 0.75rem; color: var(--text-muted); line-height: 1.4;">Turn on the Search Radar in the top-left pane to scan for nearby airports and live fuel deals.</p>
              <button id="btn-sidebar-enable-radar" class="btn-hud btn-hud-primary" style="margin-top: 14px; width: 100%; justify-content: center;">
                <span>📡 Turn Radar ON</span>
              </button>
            </div>
          `;
          const enableBtn = document.getElementById('btn-sidebar-enable-radar');
          if (enableBtn) {
            enableBtn.addEventListener('click', () => {
              setRadarEnabled(true);
            });
          }
        }
      }
      return;
    }

    const priced = inRadiusList.filter(a => a.hasFuel && a.effectiveFuel);
    const unfetched = inRadiusList.filter(a => !a.isFetched);
    const confirmedNoFuel = inRadiusList.filter(a => a.isFetched && !a.hasFuel);

    if (countEl) {
      countEl.innerText = priced.length;
      if (unfetched.length > 0 || confirmedNoFuel.length > 0) {
        countEl.title = `${priced.length} reporting fuel (${inRadiusList.length} total airfields in radius; ${unfetched.length} unfetched)`;
      } else {
        countEl.title = `${priced.length} airports reporting fuel`;
      }
    }

    if (headerBadge) {
      headerBadge.innerText = priced.length;
      headerBadge.title = `${priced.length} reporting fuel (${inRadiusList.length} total in radius)`;
    }
    const mobileBadge = document.getElementById('mobile-airports-badge');
    if (mobileBadge) {
      mobileBadge.innerText = priced.length;
    }

    if (priced.length > 0) {
      let summaryPool = priced;
      const priorityFuelSummary = getActivePriorityFuel();
      if (STATE.selectedFuelType === 'all' && priorityFuelSummary !== 'none') {
        const prioPriced = priced.filter(a => a.effectiveFuel && a.effectiveFuel.type === priorityFuelSummary);
        if (prioPriced.length > 0) {
          summaryPool = prioPriced;
        }
      }
      const prices = summaryPool.map(a => a.effectiveFuel.price);
      const minP = Math.min(...prices);
      const avgP = prices.reduce((a, b) => a + b, 0) / prices.length;
      if (minPriceEl) minPriceEl.innerText = `$${minP.toFixed(2)}`;
      if (avgPriceEl) avgPriceEl.innerText = `$${avgP.toFixed(2)}`;
    } else {
      if (minPriceEl) minPriceEl.innerText = '--';
      if (avgPriceEl) avgPriceEl.innerText = '--';
    }

    if (!listContainer) return;

    if (inRadiusList.length === 0) {
      if (STATE.prevSidebarSignature !== 'empty') {
        STATE.prevSidebarSignature = 'empty';
        listContainer.innerHTML = `
          <div style="text-align: center; padding: 30px 16px; color: var(--text-dim); font-size: 0.85rem;">
            <div style="font-size: 2rem; margin-bottom: 8px;">📡</div>
            <p>No airports found in current ${STATE.radiusValue} ${STATE.radiusUnit} radius circle.</p>
            <p style="font-size: 0.75rem; margin-top: 6px; color: var(--text-muted);">Increase the radius slider or move your mouse over other flight regions.</p>
          </div>
        `;
      }
      return;
    }

    // Create signature to avoid destroying DOM and losing scroll position
    const originKey = STATE.originAirport ? STATE.originAirport.icao : 'no-origin';
    const sortModeKey = STATE.sortByTripCost ? 'cost' : 'price';
    const paramsKey = `${STATE.flightGallons}:${STATE.flightGph}:${STATE.flightSpeed}`;
    const signature = `${originKey}:${sortModeKey}:${paramsKey}:${STATE.radiusUnit}:` + inRadiusList.map(a => `${a.icao}:${a.hasFuel ? a.effectiveFuel.price.toFixed(2) : (a.isFetched ? 'nofuel' : 'unfetched')}:${a.distanceMiles.toFixed(1)}`).join('|');
    if (STATE.prevSidebarSignature === signature) {
      return;
    }
    STATE.prevSidebarSignature = signature;

    let html = '';
    let pricedRank = 1;

    // 1. Primary Section: Active reporting fuel prices
    const originCanonicalForSave = STATE.originAirport
      ? (STATE.airportsMap.get((STATE.originAirport.icao || '').toUpperCase().trim()) || STATE.originAirport)
      : null;
    const originEffectiveFuelForSave = originCanonicalForSave ? getEffectiveFuelInfo(originCanonicalForSave) : null;
    const originPricePerGal = (originEffectiveFuelForSave && typeof originEffectiveFuelForSave.price === 'number')
      ? originEffectiveFuelForSave.price
      : null;

    if (priced.length > 0) {
      priced.forEach((apt) => {
        const isLowest = lowest && apt.icao === lowest.icao;
        const rankBadge = isLowest ? '🏆' : `#${pricedRank++}`;
        let tierCardClass = 'tier-avg';
        if (apt.effectiveFuel) {
          tierCardClass = getMarkerTierClass(apt, apt.effectiveFuel, true);
        }
        const cardClass = isLowest
          ? `radar-airport-card is-lowest-card has-fuel-card has-fuel-price ${tierCardClass}`
          : `radar-airport-card has-fuel-card has-fuel-price ${tierCardClass}`;
        const originInfo = getOriginDistanceInfo(apt);
        const originTag = originInfo ? `<span class="card-dot">•</span> <span class="card-origin-dist" title="Distance from Origin ${escHtml(originInfo.originIdent)}">🛫 ${escHtml(originInfo.distFormatted)}</span>` : '';

        const tripCost = (apt.effectiveFuel && typeof apt.effectiveFuel.price === 'number')
          ? calculateTripFuelCost(apt, apt.effectiveFuel.price)
          : null;

        let tripCostMarkup = '';
        if (tripCost) {
          const galLabel = (tripCost.gallons % 1 === 0) ? tripCost.gallons.toFixed(0) : tripCost.gallons.toFixed(1);
          if (tripCost.isOriginItself) {
            tripCostMarkup = `
              <div class="card-trip-row origin-base" title="Total fuel cost for ${galLabel} gal at home base">
                <div class="card-trip-pill">
                  <span class="trip-pill-icon">🛫</span>
                  <span class="trip-pill-label">Home Base:</span>
                  <span class="card-trip-cost">$${tripCost.fuelCost.toFixed(2)}</span>
                </div>
                <div class="card-burn-detail">${galLabel} gal • 0 gal burn</div>
              </div>
            `;
          } else {
            tripCostMarkup = `
              <div class="card-trip-row" title="Total trip cost (${galLabel} gal + ${tripCost.usedToReturnGal.toFixed(1)} gal burn back to starting airport)">
                <div class="card-trip-pill">
                  <span class="trip-pill-icon">💰</span>
                  <span class="trip-pill-label">Total Cost:</span>
                  <span class="card-trip-cost">$${tripCost.totalCost.toFixed(2)}</span>
                </div>
                <div class="card-burn-detail">${galLabel} gal + ${tripCost.usedToReturnGal.toFixed(1)} gal burn</div>
              </div>
            `;
          }
        }

        const isFavCard = isFavoriteAirport(apt.icao);
        const cardDateInfo = getAirportDateInfo(apt, apt.effectiveFuel);
        const cardConfirmBadge = (cardDateInfo && cardDateInfo.isConfirmed)
          ? `<span class="card-confirm-tag" title="Confirmed accurate by ${Number(cardDateInfo.confirmCount)} pilot${cardDateInfo.confirmCount > 1 ? 's' : ''}">✓${cardDateInfo.confirmCount > 1 ? Number(cardDateInfo.confirmCount) : ''}</span>`
          : '';
        const isOriginCard = Boolean(originInfo && originInfo.isOriginItself);
        const savePerGal = (!isOriginCard && originPricePerGal !== null && apt.effectiveFuel && typeof apt.effectiveFuel.price === 'number')
          ? (originPricePerGal - apt.effectiveFuel.price)
          : 0;
        const cardSaveTag = savePerGal >= 0.05
          ? `<span class="card-save-tag" title="Saves $${savePerGal.toFixed(2)}/gal vs Starting Airport ($${originPricePerGal.toFixed(2)})">Save $${savePerGal.toFixed(2)}/gal</span>`
          : '';
        const escAptIcao = escHtml(apt.icao);

        html += `
          <div class="${cardClass}" data-icao="${escAptIcao}" title="Click to view specs and highlight ${escAptIcao}">
            <div class="card-top-row">
              <div class="card-rank">${rankBadge}</div>
              <div class="card-main">
                <div class="card-title-row">
                  <span class="card-icao">${escHtml(apt.faa || apt.icao)}</span>
                  <span class="card-name" title="${escHtml(apt.name)}">${escHtml(apt.name)}</span>
                  <button type="button" class="card-fav-btn ${isFavCard ? 'is-fav' : ''}" data-fav-icao="${escAptIcao}" title="${isFavCard ? 'Remove from Watchlist' : 'Star to Watchlist'}">${isFavCard ? '★' : '☆'}</button>
                </div>
                <div class="card-sub-row">
                  <span class="card-city">${escHtml(apt.city)}, ${escHtml(apt.state)}</span>
                  <span class="card-dot">•</span>
                  <span class="card-dist-val">📍 ${escHtml(formatDistance(apt.distanceMiles))}</span>
                  ${originTag}
                </div>
                <div class="card-meta-row">
                  <span>${escHtml(apt.effectiveFuel.service)}</span>
                  ${cardDateInfo ? `<span class="card-dot">•</span> <span class="card-date-tag ${cardDateInfo.isStale ? 'is-stale' : 'is-fresh'}" title="${escHtml(cardDateInfo.title)}">${cardDateInfo.isStale ? '🕒' : '📅'} ${escHtml(cardDateInfo.label)}</span>` : ''}
                  ${cardConfirmBadge}
                  ${cardSaveTag}
                </div>
              </div>
              <div class="card-price-section">
                <div class="card-price">$${apt.effectiveFuel.price.toFixed(2)}</div>
                <div class="card-fuel-label">${escHtml(apt.effectiveFuel.type)}</div>
              </div>
            </div>
            ${tripCostMarkup}
          </div>
        `;
      });
    }

    // 2. Secondary Section: In Radius Unfetched Airfields (Click to Fetch AirNav Live Rate)
    if (unfetched.length > 0) {
      html += `
        <div class="sidebar-section-divider">
          <span>In Radius • Click to Fetch Live Fuel Rates (${unfetched.length})</span>
        </div>
      `;
      unfetched.forEach((apt) => {
        const originInfo = getOriginDistanceInfo(apt);
        const originTag = originInfo ? `<span class="card-dot">•</span> <span class="card-origin-dist" title="Distance from Origin ${escHtml(originInfo.originIdent)}">🛫 ${escHtml(originInfo.distFormatted)}</span>` : '';
        const escAptIcao = escHtml(apt.icao);

        html += `
          <div class="radar-airport-card is-unfetched-card" data-icao="${escAptIcao}" title="Click to fetch live fuel pricing for ${escAptIcao}">
            <div class="card-top-row">
              <div class="card-rank" style="color: var(--accent-cyan); font-size: 0.85rem;">⚡</div>
              <div class="card-main">
                <div class="card-title-row">
                  <span class="card-icao" style="color: var(--accent-cyan);">${escHtml(apt.faa || apt.icao)}</span>
                  <span class="card-name" title="${escHtml(apt.name)}">${escHtml(apt.name)}</span>
                </div>
                <div class="card-sub-row">
                  <span class="card-city">${escHtml(apt.city)}, ${escHtml(apt.state)}</span>
                  <span class="card-dot">•</span>
                  <span class="card-dist-val">📍 ${escHtml(formatDistance(apt.distanceMiles))}</span>
                  ${originTag}
                </div>
                <div class="card-meta-row">
                  <span style="color: var(--text-muted);">On-Demand Lookup</span>
                </div>
              </div>
              <div class="card-price-section">
                <div class="card-price-fetch">⚡ Fetch Rate</div>
              </div>
            </div>
          </div>
        `;
      });
    }

    // 3. Tertiary Section: Confirmed No Retail Fuel
    if (confirmedNoFuel.length > 0) {
      html += `
        <div class="sidebar-section-divider">
          <span>No Retail Fuel Reported (${confirmedNoFuel.length})</span>
        </div>
      `;
      confirmedNoFuel.forEach((apt) => {
        const originInfo = getOriginDistanceInfo(apt);
        const originTag = originInfo ? `<span class="card-dot">•</span> <span class="card-origin-dist" title="Distance from Origin ${escHtml(originInfo.originIdent)}">🛫 ${escHtml(originInfo.distFormatted)}</span>` : '';
        const escAptIcao = escHtml(apt.icao);

        html += `
          <div class="radar-airport-card is-unreported-card" data-icao="${escAptIcao}" title="No retail fuel pricing reported for ${escAptIcao}">
            <div class="card-top-row">
              <div class="card-rank" style="color: var(--text-dim);">—</div>
              <div class="card-main">
                <div class="card-title-row">
                  <span class="card-icao" style="color: var(--text-muted);">${escHtml(apt.faa || apt.icao)}</span>
                  <span class="card-name" title="${escHtml(apt.name)}">${escHtml(apt.name)}</span>
                </div>
                <div class="card-sub-row">
                  <span class="card-city">${escHtml(apt.city)}, ${escHtml(apt.state)}</span>
                  <span class="card-dot">•</span>
                  <span class="card-dist-val">📍 ${escHtml(formatDistance(apt.distanceMiles))}</span>
                  ${originTag}
                </div>
                <div class="card-meta-row">
                  <span style="color: var(--text-dim);">No Fuel</span>
                </div>
              </div>
              <div class="card-price-section">
                <div class="card-price-unreported">No Fuel</div>
                <div class="card-type-unreported">Unreported</div>
              </div>
            </div>
          </div>
        `;
      });
    }

    listContainer.innerHTML = html;

    // Attach click listeners to cards
    listContainer.querySelectorAll('.card-fav-btn').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const favIcao = btn.getAttribute('data-fav-icao');
        const apt = STATE.airportsMap.get(favIcao);
        if (apt) {
          toggleFavoriteAirport(apt);
        }
      });
    });

    listContainer.querySelectorAll('.radar-airport-card').forEach(card => {
      card.addEventListener('click', () => {
        const icao = card.getAttribute('data-icao');
        const apt = STATE.airportsMap.get(icao);
        if (apt) {
          flyToAirportForPopup(apt, 11, 1);
          fetchAirportFuelAndHighlight(apt);
        }
      });
    });
  }

  function updateUIControls() {
    const hud = document.getElementById('radius-control-hud');
    const radarPowerBtn = document.getElementById('btn-radar-power');
    const slider = document.getElementById('radius-slider');
    const displayNum = document.getElementById('radius-display-num');
    const displayUnit = document.getElementById('radius-display-unit');
    const lockBtn = document.getElementById('btn-lock-toggle');
    const lockBadge = document.getElementById('lock-status-badge');

    if (hud) {
      if (STATE.radarEnabled) {
        hud.classList.remove('radar-off');
      } else {
        hud.classList.add('radar-off');
      }
    }

    if (radarPowerBtn) {
      if (STATE.radarEnabled) {
        radarPowerBtn.className = 'btn-radar-power active';
        radarPowerBtn.innerHTML = '<span class="power-dot"></span><span class="power-label">Radar</span><kbd class="power-kbd">R</kbd>';
        radarPowerBtn.setAttribute('aria-pressed', 'true');
        radarPowerBtn.setAttribute('title', 'Turn Radar OFF (Shortcut: R)');
      } else {
        radarPowerBtn.className = 'btn-radar-power off';
        radarPowerBtn.innerHTML = '<span class="power-dot"></span><span class="power-label">Radar</span><kbd class="power-kbd">R</kbd>';
        radarPowerBtn.setAttribute('aria-pressed', 'false');
        radarPowerBtn.setAttribute('title', 'Turn Radar ON (Shortcut: R)');
      }
    }

    const hoverPowerBtn = document.getElementById('btn-hover-power');
    document.body.classList.toggle('hover-info-disabled', !STATE.hoverInfoEnabled);
    if (hoverPowerBtn) {
      if (STATE.hoverInfoEnabled) {
        hoverPowerBtn.className = 'btn-radar-power active';
        hoverPowerBtn.innerHTML = '<span class="power-dot"></span><span class="power-label">Hover</span><kbd class="power-kbd">H</kbd>';
        hoverPowerBtn.setAttribute('aria-pressed', 'true');
        hoverPowerBtn.setAttribute('title', 'Turn Dynamic Airport Hover OFF (Shortcut: H)');
      } else {
        hoverPowerBtn.className = 'btn-radar-power off';
        hoverPowerBtn.innerHTML = '<span class="power-dot"></span><span class="power-label">Hover</span><kbd class="power-kbd">H</kbd>';
        hoverPowerBtn.setAttribute('aria-pressed', 'false');
        hoverPowerBtn.setAttribute('title', 'Turn Dynamic Airport Hover ON (Shortcut: H)');
      }
    }

    const mobileRadarBtn = document.getElementById('mobile-btn-radar');
    if (mobileRadarBtn) {
      if (STATE.radarEnabled) {
        mobileRadarBtn.className = 'mobile-bar-btn active';
        mobileRadarBtn.innerHTML = '<span class="bar-icon">📡</span><span class="bar-label">Radar ON</span>';
        mobileRadarBtn.setAttribute('title', 'Turn Radar OFF');
      } else {
        mobileRadarBtn.className = 'mobile-bar-btn off';
        mobileRadarBtn.innerHTML = '<span class="bar-icon">⚪</span><span class="bar-label">Radar OFF</span>';
        mobileRadarBtn.setAttribute('title', 'Turn Radar ON');
      }
    }

    if (slider) {
      slider.value = STATE.radiusValue;
      slider.disabled = !STATE.radarEnabled;
    }
    if (displayNum) displayNum.innerText = STATE.radiusValue;
    if (displayUnit) displayUnit.innerText = STATE.radiusUnit;

    if (lockBtn) {
      lockBtn.innerHTML = STATE.isLocked
        ? '<span>📡 Free Scan</span><kbd class="ui-kbd">Space</kbd>'
        : '<span>📍 Anchor Here</span><kbd class="ui-kbd">Space</kbd>';
      lockBtn.title = STATE.isLocked
        ? 'Switch to Free Scan (circle follows mouse) (Shortcut: Space)'
        : 'Anchor radar circle in place (Shortcut: Space)';
      if (STATE.isLocked) {
        lockBtn.classList.add('active');
      } else {
        lockBtn.classList.remove('active');
      }
      lockBtn.disabled = !STATE.radarEnabled;
    }

    if (lockBadge) {
      if (!STATE.radarEnabled) {
        lockBadge.className = 'lock-status-badge disabled';
        lockBadge.innerHTML = '<span>⚪ Radar Disabled</span>';
      } else if (STATE.isLocked) {
        lockBadge.className = 'lock-status-badge locked';
        lockBadge.innerHTML = '<span>📍 Anchored</span>';
      } else {
        lockBadge.className = 'lock-status-badge following';
        lockBadge.innerHTML = '<span>📡 Live Scan</span>';
      }
    }

    const snapOriginBtn = document.getElementById('btn-snap-origin');
    if (snapOriginBtn) {
      let showSnap = false;
      if (STATE.originAirport && STATE.radarEnabled) {
        const distFromOrigin = haversineMiles(
          STATE.circleCenter.lat,
          STATE.circleCenter.lng,
          STATE.originAirport.lat,
          STATE.originAirport.lon
        );
        if (distFromOrigin >= 1.0) {
          showSnap = true;
        }
      }
      snapOriginBtn.style.display = showSnap ? 'inline-flex' : 'none';
      if (STATE.originAirport) {
        const ident = STATE.originAirport.faa || STATE.originAirport.icao;
        snapOriginBtn.title = `Snap radar back to Starting Airport (${ident}) (Shortcut: B)`;
      }
    }

    // Radius circle size & visibility
    if (radiusCircle) {
      radiusCircle.setRadius(getRadiusInMeters());
      if (STATE.radarEnabled) {
        radiusCircle.setStyle({ opacity: 0.85, fillOpacity: 0.12 });
      } else {
        radiusCircle.setStyle({ opacity: 0, fillOpacity: 0 });
      }
    }

    if (centerReticleMarker) {
      centerReticleMarker.setOpacity(STATE.radarEnabled ? 1 : 0);
      const reticleInteractive = Boolean(STATE.radarEnabled && STATE.isLocked);
      const reticleEl = centerReticleMarker.getElement ? centerReticleMarker.getElement() : null;
      if (reticleEl) {
        reticleEl.style.pointerEvents = reticleInteractive ? 'auto' : 'none';
        const handleEl = reticleEl.querySelector('.radar-center-handle');
        if (handleEl) {
          handleEl.style.pointerEvents = reticleInteractive ? 'auto' : 'none';
          handleEl.style.cursor = reticleInteractive ? 'grab' : 'default';
        }
      }
      if (centerReticleMarker.dragging) {
        if (reticleInteractive) centerReticleMarker.dragging.enable();
        else centerReticleMarker.dragging.disable();
      }
    }

    updateRadiusResizeHandle();

    // Unit toggle buttons
    document.querySelectorAll('.unit-btn').forEach(btn => {
      if (btn.getAttribute('data-unit') === STATE.radiusUnit) {
        btn.classList.add('active');
      } else {
        btn.classList.remove('active');
      }
    });

    // Preset chip buttons
    document.querySelectorAll('.chip-btn').forEach(btn => {
      const val = parseInt(btn.getAttribute('data-val'), 10);
      if (val === STATE.radiusValue) {
        btn.classList.add('active');
      } else {
        btn.classList.remove('active');
      }
      btn.disabled = !STATE.radarEnabled;
    });
  }

  function ensureAirportDetails(apt) {
    if (!apt) return Promise.resolve(apt);
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
    if (canonical._detailsLoaded || (canonical.runways && canonical.runways.length > 0 && canonical.frequencies && canonical.frequencies.length > 0)) {
      canonical._detailsLoaded = true;
      return Promise.resolve(canonical);
    }
    if (canonical._detailsPromise) {
      return canonical._detailsPromise;
    }

    canonical._detailsPromise = fetch(`/api/airport/${encodeURIComponent(cleanIcao)}`)
      .then(res => res.json())
      .then(data => {
        if (data && data.status === 'ok' && data.airport) {
          Object.assign(canonical, data.airport);
          canonical._detailsLoaded = true;
        }
        return canonical;
      })
      .catch(() => canonical)
      .finally(() => {
        canonical._detailsPromise = null;
      });

    return canonical._detailsPromise;
  }

  // --- Starred / Favorite Airports Watchlist ---
  function saveFavoritesToStorage() {
    try {
      localStorage.setItem(FAVORITES_STORAGE_KEY, JSON.stringify(Array.from(STATE.favoriteIcaos || [])));
    } catch (e) {}
  }

  function isFavoriteAirport(icao) {
    if (!icao || !STATE.favoriteIcaos) return false;
    return STATE.favoriteIcaos.has(String(icao).toUpperCase().trim());
  }

  function toggleFavoriteAirport(apt) {
    if (!apt || !apt.icao) return false;
    const cleanIcao = String(apt.icao).toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || apt;
    const canonCode = String(canonical.icao || cleanIcao).toUpperCase().trim();
    let nowFav = false;
    if (STATE.favoriteIcaos.has(canonCode)) {
      STATE.favoriteIcaos.delete(canonCode);
      nowFav = false;
      showToast(`☆ Removed ${canonCode} from Watchlist`);
    } else {
      STATE.favoriteIcaos.add(canonCode);
      nowFav = true;
      showToast(`★ Starred ${canonCode} to Watchlist`);
    }
    saveFavoritesToStorage();
    STATE.prevSidebarSignature = '';
    renderFavoritesWatchlist();
    recalculateRadiusAirports();
    updateActivePopupContent(canonical);
    if (STATE.activeAirportModal && String(STATE.activeAirportModal.icao || '').toUpperCase().trim() === canonCode) {
      renderModalContent(canonical, false);
    }
    return nowFav;
  }

  function renderFavoritesWatchlist() {
    const panel = document.getElementById('favorites-watchlist-panel');
    if (!panel) return;
    if (!STATE.favoriteIcaos || STATE.favoriteIcaos.size === 0) {
      panel.style.display = 'none';
      panel.innerHTML = '';
      return;
    }

    const favEntries = [];
    for (const code of STATE.favoriteIcaos) {
      const apt = STATE.airportsMap.get(code) || STATE.airportsMap.get('K' + code);
      if (!apt) continue;
      const fuelInfo = hasFetchedPrice(apt) ? getEffectiveFuelInfo(apt) : null;
      const dateInfo = fuelInfo ? getAirportDateInfo(apt, fuelInfo) : null;
      favEntries.push({ apt, fuelInfo, dateInfo });
    }

    if (favEntries.length === 0) {
      panel.style.display = 'none';
      panel.innerHTML = '';
      return;
    }

    const priorityFuelFav = getActivePriorityFuel();
    favEntries.sort((a, b) => {
      const ap = a.fuelInfo && typeof a.fuelInfo.price === 'number' ? a.fuelInfo.price : Infinity;
      const bp = b.fuelInfo && typeof b.fuelInfo.price === 'number' ? b.fuelInfo.price : Infinity;
      const aPrio = Boolean(priorityFuelFav !== 'none' && a.fuelInfo && a.fuelInfo.type === priorityFuelFav);
      const bPrio = Boolean(priorityFuelFav !== 'none' && b.fuelInfo && b.fuelInfo.type === priorityFuelFav);
      if (STATE.selectedFuelType === 'all' && priorityFuelFav !== 'none' && aPrio !== bPrio && ap !== Infinity && bp !== Infinity) {
        return aPrio ? -1 : 1;
      }
      return ap - bp;
    });

    const cheapestFav = favEntries.find(item => item.fuelInfo && typeof item.fuelInfo.price === 'number');
    const cheapestPill = cheapestFav
      ? `<span class="fav-cheapest-pill" title="Lowest starred airport">🏆 ${escHtml(cheapestFav.apt.faa || cheapestFav.apt.icao)} $${cheapestFav.fuelInfo.price.toFixed(2)}</span>`
      : '';

    const rowsHtml = STATE.favoritesCollapsed ? '' : `
      <div class="fav-rows">
        ${favEntries.map(({ apt, fuelInfo, dateInfo }) => {
          const codeLabel = apt.faa || apt.icao;
          const priceText = fuelInfo ? `$${fuelInfo.price.toFixed(2)} ${fuelInfo.type}` : 'Unfetched';
          const confMark = (dateInfo && dateInfo.isConfirmed) ? ' ✓' : '';
          const escIcao = escHtml(apt.icao);
          return `
            <div class="fav-row" data-fav-row-icao="${escIcao}" title="${escHtml(apt.name)} — Click to view">
              <span class="fav-row-code">${escHtml(codeLabel)}</span>
              <span class="fav-row-name">${escHtml(apt.city || apt.name || '')}</span>
              <span class="fav-row-price">${escHtml(priceText)}${confMark}</span>
              <button type="button" class="fav-row-remove" data-fav-remove="${escIcao}" title="Remove from Watchlist">&times;</button>
            </div>
          `;
        }).join('')}
      </div>
    `;

    panel.style.display = 'block';
    panel.innerHTML = `
      <div class="fav-panel-header" id="fav-panel-toggle" title="Click to expand/collapse starred airports">
        <span class="fav-panel-title">⭐ Watchlist (${favEntries.length})</span>
        <div style="display: inline-flex; align-items: center; gap: 6px;">
          ${cheapestPill}
          <span style="font-size: 0.72rem; color: var(--text-dim);">${STATE.favoritesCollapsed ? '▶' : '▼'}</span>
        </div>
      </div>
      ${rowsHtml}
    `;

    const toggleEl = document.getElementById('fav-panel-toggle');
    if (toggleEl) {
      toggleEl.addEventListener('click', () => {
        STATE.favoritesCollapsed = !STATE.favoritesCollapsed;
        renderFavoritesWatchlist();
      });
    }

    panel.querySelectorAll('.fav-row').forEach(row => {
      row.addEventListener('click', (e) => {
        if (e.target && e.target.closest && e.target.closest('.fav-row-remove')) return;
        const icao = row.getAttribute('data-fav-row-icao');
        const target = STATE.airportsMap.get(icao);
        if (target && map) {
          flyToAirportForPopup(target, 10, 0.9);
          fetchAirportFuelAndHighlight(target);
        }
      });
    });

    panel.querySelectorAll('.fav-row-remove').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const icao = btn.getAttribute('data-fav-remove');
        const target = STATE.airportsMap.get(icao) || { icao };
        toggleFavoriteAirport(target);
      });
    });
  }

  // --- Historical Fuel Price Sparkline & 1-Click Confirm ---
  function renderPriceHistorySparklineHtml(data, selectedFuel = null) {
    const availableFuels = (data && Array.isArray(data.available_fuels)) ? data.available_fuels : [];
    const seriesMap = (data && data.series && typeof data.series === 'object') ? data.series : {};
    const activeFuel = (selectedFuel && seriesMap[selectedFuel])
      ? selectedFuel
      : ((data && data.fuel_type) || availableFuels[0] || '100LL');
    const activeSeries = seriesMap[activeFuel] || data;

    const tabsHtml = availableFuels.length > 1 ? `
      <div class="history-fuel-tabs" role="tablist" aria-label="Fuel grade price trends">
        ${availableFuels.map(grade => {
          const s = seriesMap[grade];
          const pText = (s && typeof s.current_price === 'number') ? ` $${s.current_price.toFixed(2)}` : '';
          const isAct = grade === activeFuel;
          return `<button type="button" class="history-fuel-tab${isAct ? ' active' : ''}" data-history-fuel="${escHtml(grade)}" role="tab" aria-selected="${isAct ? 'true' : 'false'}">${escHtml(grade)}<span class="history-tab-price">${escHtml(pText)}</span></button>`;
        }).join('')}
      </div>
    ` : '';

    if (!activeSeries || !Array.isArray(activeSeries.points) || activeSeries.points.length === 0) {
      return `
        <div class="price-history-header">
          <div class="section-heading" style="margin-bottom: 0;">📈 90-Day Price Trend (${escHtml(activeFuel)})</div>
          <span class="trend-pill is-flat">No History Logged Yet</span>
        </div>
        ${tabsHtml}
        <div style="font-size: 0.76rem; color: var(--text-dim); padding: 4px 0;">
          Fetch a live quote or confirm a pump price below to start tracking historical trends for ${escHtml(activeFuel)}.
        </div>
      `;
    }

    const pts = activeSeries.points;
    const minP = typeof activeSeries.min_90d === 'number' ? activeSeries.min_90d : pts[0].price;
    const maxP = typeof activeSeries.max_90d === 'number' ? activeSeries.max_90d : pts[0].price;
    const curP = typeof activeSeries.current_price === 'number' ? activeSeries.current_price : pts[pts.length - 1].price;
    const avg30 = typeof activeSeries.avg_30d === 'number' ? activeSeries.avg_30d : curP;
    const delta = typeof activeSeries.delta_vs_30d === 'number' ? activeSeries.delta_vs_30d : null;

    let trendBadge = '<span class="trend-pill is-flat">Baseline Logged</span>';
    if (delta !== null) {
      if (delta <= -0.05) {
        trendBadge = `<span class="trend-pill is-down">▼ $${Math.abs(delta).toFixed(2)} vs 30d avg</span>`;
      } else if (delta >= 0.05) {
        trendBadge = `<span class="trend-pill is-up">▲ $${Math.abs(delta).toFixed(2)} vs 30d avg</span>`;
      } else {
        trendBadge = `<span class="trend-pill is-flat">● Flat vs 30d avg</span>`;
      }
    }

    const w = 280;
    const h = 52;
    const padX = 8;
    const padY = 8;
    const spanY = Math.max(0.10, maxP - minP);
    const coords = pts.map((p, idx) => {
      const x = pts.length === 1 ? w / 2 : padX + (idx / (pts.length - 1)) * (w - padX * 2);
      const y = pts.length === 1 ? h / 2 : (h - padY) - ((p.price - minP) / spanY) * (h - padY * 2);
      return { x: Number(x.toFixed(1)), y: Number(y.toFixed(1)), pt: p };
    });

    const strokeColor = activeSeries.trend === 'down' ? '#34d399' : (activeSeries.trend === 'up' ? '#fb7185' : '#38bdf8');
    const polyPoints = coords.length === 1
      ? `${padX},${coords[0].y} ${w - padX},${coords[0].y}`
      : coords.map(c => `${c.x},${c.y}`).join(' ');
    const areaPoints = coords.length === 1
      ? `${padX},${h - 2} ${padX},${coords[0].y} ${w - padX},${coords[0].y} ${w - padX},${h - 2}`
      : `${coords[0].x},${h - 2} ${polyPoints} ${coords[coords.length - 1].x},${h - 2}`;

    const circlesSvg = coords.map((c, idx) => {
      const isLast = idx === coords.length - 1;
      const r = isLast ? 3.5 : 2.3;
      const srcLabel = c.pt.source === 'airnav' ? 'Market Quote' : (c.pt.source === 'pilot' ? 'Pilot Report' : (c.pt.source === 'confirmed' ? 'Confirmed' : c.pt.source));
      return `<circle cx="${c.x}" cy="${c.y}" r="${r}" fill="${strokeColor}" stroke="#0f172a" stroke-width="1"><title>${escHtml(c.pt.date)}: $${Number(c.pt.price).toFixed(2)} (${escHtml(srcLabel)})</title></circle>`;
    }).join('');

    return `
      <div class="price-history-header">
        <div class="section-heading" style="margin-bottom: 0;">📈 90-Day Price Trend (${escHtml(activeFuel)} • ${pts.length} pt${pts.length > 1 ? 's' : ''})</div>
        ${trendBadge}
      </div>
      ${tabsHtml}
      <div class="sparkline-wrap">
        <svg class="sparkline-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-label="90 day fuel price trend">
          <polygon points="${areaPoints}" fill="${strokeColor}" fill-opacity="0.16"></polygon>
          <polyline points="${polyPoints}" fill="none" stroke="${strokeColor}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"></polyline>
          ${circlesSvg}
        </svg>
      </div>
      <div class="price-history-stats">
        <div class="history-stat-cell">
          <div class="history-stat-label">Current</div>
          <div class="history-stat-val">$${curP.toFixed(2)}</div>
        </div>
        <div class="history-stat-cell">
          <div class="history-stat-label">30d Avg</div>
          <div class="history-stat-val">$${avg30.toFixed(2)}</div>
        </div>
        <div class="history-stat-cell">
          <div class="history-stat-label">90d Low</div>
          <div class="history-stat-val" style="color: #34d399;">$${minP.toFixed(2)}</div>
        </div>
        <div class="history-stat-cell">
          <div class="history-stat-label">90d High</div>
          <div class="history-stat-val" style="color: #fbbf24;">$${maxP.toFixed(2)}</div>
        </div>
      </div>
    `;
  }

  function bindPriceHistoryTabEvents(container, data, reqIcao) {
    if (!container || !data) return;
    container.querySelectorAll('.history-fuel-tab').forEach(btn => {
      btn.addEventListener('click', () => {
        if (!STATE.activeAirportModal || String(STATE.activeAirportModal.icao || '').toUpperCase().trim() !== reqIcao) {
          return;
        }
        const grade = btn.getAttribute('data-history-fuel');
        container.innerHTML = renderPriceHistorySparklineHtml(data, grade);
        bindPriceHistoryTabEvents(container, data, reqIcao);
      });
    });
  }

  async function loadAndRenderPriceHistory(apt) {
    const container = document.getElementById('modal-price-history-section');
    if (!container || !apt || !apt.icao) return;
    const reqIcao = String(apt.icao).toUpperCase().trim();
    const fuelFilter = STATE.selectedFuelType || 'all';
    try {
      const res = await fetch(`/api/airports/${encodeURIComponent(reqIcao)}/history?days=90&fuel_type=${encodeURIComponent(fuelFilter)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const targetEl = document.getElementById('modal-price-history-section');
      if (!targetEl || !STATE.activeAirportModal || String(STATE.activeAirportModal.icao || '').toUpperCase().trim() !== reqIcao) {
        return;
      }
      const pfSpark = getActivePriorityFuel();
      const preferredSparkFuel = (STATE.selectedFuelType && STATE.selectedFuelType !== 'all')
        ? STATE.selectedFuelType
        : (pfSpark !== 'none' ? pfSpark : null);
      targetEl.innerHTML = renderPriceHistorySparklineHtml(data, preferredSparkFuel);
      bindPriceHistoryTabEvents(targetEl, data, reqIcao);
    } catch (err) {
      const targetEl = document.getElementById('modal-price-history-section');
      if (targetEl) {
        targetEl.innerHTML = `<div style="font-size: 0.76rem; color: var(--text-dim);">📈 Price trend unavailable (${escHtml(err.message)}).</div>`;
      }
    }
  }

  async function confirmAirportPrice(apt, fuelInfo = null, triggerBtn = null) {
    if (!apt || !apt.icao) return;
    const cleanIcao = String(apt.icao).toUpperCase().trim();
    const targetApt = STATE.airportsMap.get(cleanIcao) || apt;
    const effFuel = fuelInfo || getEffectiveFuelInfo(targetApt);
    if (!effFuel || typeof effFuel.price !== 'number') {
      showToast(`⚠️ No active fuel price to confirm for ${cleanIcao}. Use Report Price instead.`);
      return;
    }

    const origHtml = triggerBtn ? triggerBtn.innerHTML : null;
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.innerHTML = '<span>⏳ Confirming...</span>';
    }

    try {
      const res = await fetch(`/api/airports/${encodeURIComponent(cleanIcao)}/confirm-price`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest'
        },
        body: JSON.stringify({
          fuel_type: effFuel.type || '100LL',
          service_type: effFuel.service || 'Self-Serve',
          price: effFuel.price
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.status !== 'ok') {
        const waitText = data.retry_after ? ` (${formatDurationHuman(data.retry_after)} remaining)` : '';
        showToast(`${res.status === 429 ? '⏱️' : '⚠️'} ${data.message || 'Could not confirm price'}${waitText}`);
        return;
      }

      if (data.airport) {
        Object.assign(targetApt, data.airport);
        STATE.airportsMap.set(cleanIcao, targetApt);
        if (targetApt.faa) STATE.airportsMap.set(targetApt.faa.toUpperCase().trim(), targetApt);
      } else if (data.confirmation) {
        targetApt.confirm_count = Number(data.confirmation.confirm_count || 1);
        targetApt.last_confirmed_at = data.confirmation.last_confirmed_at;
      }

      STATE.prevSidebarSignature = '';
      renderAllAirportMarkers();
      updateActivePopupContent(targetApt);
      if (!STATE.radarEnabled || window.innerWidth <= 860) {
        showSelectedAirportHUD(targetApt);
      }
      if (STATE.activeAirportModal && String(STATE.activeAirportModal.icao || '').toUpperCase().trim() === cleanIcao) {
        renderModalContent(targetApt, false);
      }
      showToast(`✓ Confirmed $${effFuel.price.toFixed(2)}/gal ${effFuel.type} is accurate at ${cleanIcao}!`);
    } catch (err) {
      showToast(`⚠️ Confirmation failed (${err.message}).`);
    } finally {
      if (triggerBtn && triggerBtn.isConnected) {
        triggerBtn.disabled = false;
        if (origHtml !== null) triggerBtn.innerHTML = origHtml;
      }
    }
  }

  // --- Airport Detail Modal ---
  function openAirportModal(apt, isLoading = false) {
    if (!apt) return;
    // Save any currently open mobile drawer so closing the modal restores it seamlessly
    STATE._savedMobileDrawerEl = document.querySelector('.mobile-open');
    STATE._savedMobileTabBtn = document.querySelector('.mobile-bar-btn.active-tab');
    if (typeof window.closeAllMobileDrawers === 'function') {
      window.closeAllMobileDrawers();
    }
    if (activeAirportPopup && map) {
      map.closePopup(activeAirportPopup);
      activeAirportPopup = null;
      STATE.activePopupIcao = null;
    }
    const cleanIcao = (apt.icao || '').toUpperCase().trim();
    const cleanFaa = (apt.faa || '').toUpperCase().trim();
    const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
    apt = canonical;
    STATE.activeAirportModal = apt;

    // Asynchronously ensure full details (runways, frequencies, FBOs) are loaded and update modal
    ensureAirportDetails(canonical).then(updatedApt => {
      if (STATE.activeAirportModal === updatedApt) {
        renderModalContent(updatedApt, isLoading);
      }
    });

    renderModalContent(canonical, isLoading);
  }

  function buildCompactModalFrequencies(apt) {
    if (!apt) return '';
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
      const pushIfValid = (type, mhz, description = '') => {
        const num = parseFloat(mhz);
        if (!isNaN(num)) rawList.push({ type, mhz: num, description });
      };
      if (apt.weather_freq) pushIfValid((apt.weather_type || 'AWOS').toUpperCase(), apt.weather_freq, apt.weather_desc || '');
      if (apt.clearance_freq) pushIfValid('CLNC', apt.clearance_freq, apt.clearance_desc || '');
      if (apt.ground_freq) pushIfValid('GND', apt.ground_freq, apt.ground_desc || '');
      if (apt.tower_freq) pushIfValid('TWR', apt.tower_freq, '');
      if (apt.ctaf_freq) pushIfValid('CTAF', apt.ctaf_freq, '');
      if (apt.unicom_freq) pushIfValid('UNICOM', apt.unicom_freq, '');
      if (apt.approach_freq) pushIfValid('APP', apt.approach_freq, apt.approach_desc || '');
      if (apt.departure_freq) pushIfValid('DEP', apt.departure_freq, apt.departure_desc || '');
    }

    const byMhz = new Map();
    for (const item of rawList) {
      if (isNaN(item.mhz) || item.mhz < 108.0 || item.mhz > 137.0) continue;
      const key = item.mhz.toFixed(3);
      let normType = item.type || 'RADIO';
      const upperDesc = item.description.toUpperCase();
      if (normType === 'UNIC' && upperDesc.includes('CTAF/UNICOM')) {
        normType = 'CTAF/UNICOM';
      } else if (normType === 'UNIC') {
        normType = 'UNICOM';
      } else if (normType === 'CLD') {
        normType = 'CLNC';
      }

      if (!byMhz.has(key)) {
        byMhz.set(key, {
          mhz: item.mhz,
          types: [normType],
          rawDescs: item.description ? [item.description] : []
        });
      } else {
        const entry = byMhz.get(key);
        for (const part of normType.split('/')) {
          if (part && !entry.types.includes(part)) {
            entry.types.push(part);
          }
        }
        if (item.description && !entry.rawDescs.includes(item.description)) {
          entry.rawDescs.push(item.description);
        }
      }
    }

    if (byMhz.size === 0) return '';

    const rankType = (types) => {
      const joined = types.join('/');
      if (/ATIS|AWOS|ASOS|WX/.test(joined)) return 1;
      if (/CLNC|CLD/.test(joined)) return 2;
      if (/GND/.test(joined)) return 3;
      if (/TWR|CTAF/.test(joined)) return 4;
      if (/UNICOM|UNIC/.test(joined)) return 5;
      if (/APP|DEP|A\/D/.test(joined)) return 6;
      return 7;
    };

    const entries = Array.from(byMhz.values()).sort((a, b) => {
      const ra = rankType(a.types);
      const rb = rankType(b.types);
      if (ra !== rb) return ra - rb;
      return a.mhz - b.mhz;
    });

    const redundantDescSet = new Set([
      'ATIS', 'AWOS', 'ASOS', 'GND', 'TWR', 'CTAF', 'UNIC', 'UNICOM',
      'CTAF/UNICOM', 'APP', 'DEP', 'APP/DEP', 'A/D', 'CLNC', 'CLNC DEL',
      'CLEARANCE DELIVERY', 'RADIO'
    ]);

    const freqChips = entries.map(entry => {
      let typeLabel = entry.types.join('/');
      if (entry.types.includes('CTAF') && entry.types.includes('UNICOM') && entry.types.length === 2) {
        typeLabel = 'CTAF/UNICOM';
      } else if (entry.types.includes('APP') && entry.types.includes('DEP') && entry.types.length === 2) {
        typeLabel = 'A/D';
      }

      const fullDesc = entry.rawDescs.join(' / ');
      let shortDesc = '';
      if (fullDesc) {
        let cleaned = fullDesc
          .replace(/\b(CTAF\/UNICOM|APP\/DEP|CLNC DEL|ATIS|AWOS|ASOS|CTAF|UNICOM|UNIC|GND|TWR|APP|DEP)\b/gi, '')
          .replace(/[()\/\-]+/g, ' ')
          .replace(/\s+/g, ' ')
          .trim();
        if (cleaned && !redundantDescSet.has(cleaned.toUpperCase()) && !entry.types.includes(cleaned.toUpperCase())) {
          shortDesc = cleaned;
        }
      }

      const tooltip = fullDesc ? `${typeLabel} ${entry.mhz.toFixed(2)} MHz — ${fullDesc}` : `${typeLabel} ${entry.mhz.toFixed(2)} MHz`;
      return `
        <div class="freq-chip" title="${escHtml(tooltip)}">
          <span class="freq-type">${escHtml(typeLabel)}</span>
          <span class="freq-mhz">${entry.mhz.toFixed(2)}</span>
          ${shortDesc ? `<span class="freq-desc">${escHtml(shortDesc)}</span>` : ''}
        </div>
      `;
    }).join('');

    return `
      <div>
        <div class="section-heading">📻 Radio Communications (MHz)</div>
        <div class="freq-chips-bar">
          ${freqChips}
        </div>
      </div>
    `;
  }

  function renderModalContent(apt, isLoading = false) {
    const modalBackdrop = document.getElementById('airport-modal-backdrop');
    if (!modalBackdrop) return;

    // Runways text
    const runwayEmptyText = apt.facility_type === 'seaplane'
      ? 'Waterway / Not listed in FAA/OurAirports'
      : 'Not listed in FAA/OurAirports';
    const runwaysList = (apt.runways || []).map(r => `<strong>${escHtml(r.id)}</strong>: ${Number(r.length || 0).toLocaleString()} ft (${escHtml(r.surface)})`).join(' • ') || runwayEmptyText;

    const modalDateInfo = getAirportDateInfo(apt);

    // FBO Cards HTML
    const modalFbosWithFuels = (apt.fbos || []).filter(fbo => fbo && fbo.fuels && Object.keys(fbo.fuels).length > 0);
    let fbosHtml = '';
    if (isLoading) {
      fbosHtml = `
        <div class="fbo-card" style="text-align: center; padding: 24px 16px; border: 1.5px dashed var(--accent-cyan); background: rgba(2, 132, 199, 0.12);">
          <div class="badge-loading-spinner" style="font-size: 1.6rem; margin-bottom: 8px;">⏳</div>
          <div style="font-weight: 700; color: #fff; font-size: 0.95rem; margin-bottom: 4px;">Fetching Live Fuel Rates...</div>
          <p style="font-size: 0.78rem; color: var(--text-muted); line-height: 1.4;">
            Fetching real-time retail FBO fuel pricing for <strong>${escHtml(apt.icao)}</strong>...
          </p>
        </div>
      `;
    } else if (modalFbosWithFuels.length > 0) {
      modalFbosWithFuels.forEach(fbo => {
        let fuelsRows = '';
        for (const [key, f] of Object.entries(fbo.fuels || {})) {
          const fuelDisplayLabel = f.label || (f.type ? `${f.type}${f.service ? ` (${f.service})` : ''}` : key);
          fuelsRows += `
            <tr>
              <td><strong>${escHtml(fuelDisplayLabel)}</strong></td>
              <td class="service-cell">${escHtml(f.service || 'Standard')}</td>
              <td class="price-cell">$${Number(f.price).toFixed(2)}/gal</td>
            </tr>
          `;
        }

        const isPilotCard = Boolean(fbo.pilot_reported);
        const pilotBadge = isPilotCard ? `<span class="pilot-reported-badge">🧑‍✈️ Pilot Reported</span>` : '';
        const displayNotes = formatFboNotesForDisplay(fbo, modalDateInfo);

        fbosHtml += `
          <div class="fbo-card${isPilotCard ? ' is-pilot-reported' : ''}">
            <div class="fbo-header">
              <span class="fbo-name">🏢 ${escHtml(cleanFboDisplayName(fbo.name))} ${pilotBadge}</span>
              <span class="fbo-phone">📞 ${escHtml(fbo.phone || 'N/A')}</span>
            </div>
            ${displayNotes ? `<p style="font-size: 0.76rem; color: var(--text-muted); margin-bottom: 6px;">ℹ️ ${escHtml(displayNotes)}</p>` : ''}
            <table class="fuels-table">
              <thead>
                <tr>
                  <th>Fuel Grade</th>
                  <th>Service</th>
                  <th>Price</th>
                </tr>
              </thead>
              <tbody>
                ${fuelsRows}
              </tbody>
            </table>
          </div>
        `;
      });
    } else {
      fbosHtml = `
        <div class="fbo-unreported-notice">
          <div style="font-size: 1.3rem; margin-bottom: 6px;">ℹ️</div>
          <div style="font-weight: 700; color: #fff; font-size: 0.9rem; margin-bottom: 4px;">No Commercial Fuel Rates Reported</div>
          <p style="font-size: 0.8rem; color: var(--text-muted); line-height: 1.4;">
            No active retail FBO fuel pricing is currently reported for this airfield.
            ${apt.ctaf_freq
              ? `Contact the local airport sponsor or monitor CTAF <strong>${apt.ctaf_freq.toFixed(2)} MHz</strong> for local fuel availability.`
              : 'Check local airport sponsor or advisory frequencies for local fuel availability.'}
          </p>
        </div>
      `;
    }

    const identParts = [apt.icao];
    if (apt.faa && apt.faa !== apt.icao) {
      identParts.push(`/ ${apt.faa}`);
    }
    if (apt.iata && apt.iata !== apt.faa && apt.iata !== apt.icao) {
      identParts.push(`• IATA: ${apt.iata}`);
    }
    const identHeader = identParts.join(' ');

    const originInfo = getOriginDistanceInfo(apt);
    let originSpecModal = '';
    if (originInfo) {
      originSpecModal = `
        <div class="spec-item" style="border-color: rgba(56, 189, 248, 0.4); background: rgba(2, 132, 199, 0.15);">
          <div class="spec-title" style="color: #38bdf8;">Distance from Origin (${escHtml(originInfo.originIdent)})</div>
          <div class="spec-val" style="color: #fff; font-weight: 700;">🛫 ${escHtml(originInfo.distFormatted)} (${originInfo.bearing}° ${escHtml(originInfo.direction)})</div>
        </div>
      `;
    }

    let freshnessBadgeModal = '';
    if (modalDateInfo) {
      freshnessBadgeModal = `<span class="modal-freshness-badge ${modalDateInfo.isStale ? 'is-stale' : ''}" title="${escHtml(modalDateInfo.title)}">⏱️ ${escHtml(modalDateInfo.prefix || (modalDateInfo.quoteDate ? 'Quote: ' : 'Updated: '))}${escHtml(modalDateInfo.dateStr)}${modalDateInfo.relStr ? ` (${escHtml(modalDateInfo.relStr)})` : ''}</span>`;
    } else if (apt.fetched_at) {
      const rel = formatRelativeTime(apt.fetched_at);
      const isCached = (Date.now() - new Date(apt.fetched_at).getTime()) < 72 * 60 * 60 * 1000;
      freshnessBadgeModal = `<span class="modal-freshness-badge" title="Fetched at: ${escHtml(apt.fetched_at)}">⏱️ Quote: ${escHtml(rel)} ${isCached ? '(Cached)' : '(Stale)'}</span>`;
    }

    const frequenciesHtml = buildCompactModalFrequencies(apt);

    const isFavModal = isFavoriteAirport(apt.icao);
    const modalEffectiveFuel = !isLoading ? getEffectiveFuelInfo(apt) : null;
    const modalConfirmBadge = (modalDateInfo && modalDateInfo.isConfirmed)
      ? `<span class="confirm-badge" title="Confirmed accurate by ${Number(modalDateInfo.confirmCount)} pilot${modalDateInfo.confirmCount > 1 ? 's' : ''}">✓ Confirmed${modalDateInfo.confirmCount > 1 ? ' ×' + Number(modalDateInfo.confirmCount) : ''}</span>`
      : '';
    const defaultReportFboName = ((apt.fbos || []).find(f => !f.pilot_reported && f.name) || {}).name || '';
    const encodedIcaoUrl = encodeURIComponent(apt.icao || '');
    const safeLat = Number(apt.lat);
    const safeLon = Number(apt.lon);

    modalBackdrop.innerHTML = `
      <div class="modal-card">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h2>✈️ ${escHtml(apt.name)} (${escHtml(identHeader)})</h2>
            <div class="modal-subtitle">📍 ${escHtml(apt.city)}, ${escHtml(apt.state)}, USA${(apt.elevation_ft !== undefined && apt.elevation_ft !== null) ? ` • Elev: ${apt.elevation_ft.toLocaleString()} ft MSL` : ''}${apt.facility_type === 'military' ? ' • <span class="facility-badge is-military">🎖️ Military</span>' : (apt.facility_type === 'seaplane' ? ' • <span class="facility-badge is-seaplane">🌊 Seaplane</span>' : '')}${modalDateInfo ? ` • <span class="modal-meta-date ${modalDateInfo.isStale ? 'is-stale' : 'is-fresh'}" title="${escHtml(modalDateInfo.title)}">📅 ${escHtml(modalDateInfo.label)}</span>` : ''}</div>
          </div>
          <div class="modal-header-actions">
            <button type="button" class="btn-fav-star ${isFavModal ? 'is-fav' : ''}" id="btn-modal-favorite" title="${isFavModal ? 'Remove from Watchlist' : 'Star Airport to Watchlist'}">${isFavModal ? '★ Starred' : '☆ Star'}</button>
            <button class="modal-close-btn" id="modal-close-x">&times;</button>
          </div>
        </div>
        <div class="modal-body">
          <!-- Quick Specs Grid -->
          <div class="specs-grid">
            ${originSpecModal}
            <div class="spec-item">
              <div class="spec-title">Tower / Control</div>
              <div class="spec-val">${apt.tower ? '🗼 Towered' : '📻 Non-Towered'}</div>
            </div>
            <div class="spec-item">
              <div class="spec-title">Coordinates</div>
              <div class="spec-val">${safeLat.toFixed(4)}°, ${safeLon.toFixed(4)}°</div>
            </div>
          </div>

          <!-- Runways -->
          <div>
            <div class="section-heading">🛫 Runways</div>
            <div style="background: rgba(30, 41, 59, 0.4); border: 1px solid var(--card-border); border-radius: var(--radius-md); padding: 10px; font-size: 0.85rem;">
              ${runwaysList}
            </div>
          </div>

          <!-- Compact Radio Communications -->
          ${frequenciesHtml}

          <!-- Price Trend & History Sparkline -->
          <div id="modal-price-history-section" class="price-history-card">
            <div class="price-history-header">
              <div class="section-heading" style="margin-bottom: 0;">📈 90-Day Price Trend</div>
              <span class="trend-pill is-flat">⏳ Loading...</span>
            </div>
          </div>

          <!-- FBO & Fuel Rates -->
          <div>
            <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px; flex-wrap: wrap; gap: 4px;">
              <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
                <div class="section-heading" style="margin-bottom: 0;">⛽ FBO Directory & Fuel Rates</div>
                ${freshnessBadgeModal}
                ${modalConfirmBadge}
              </div>
              <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
                ${modalEffectiveFuel ? `<button class="btn-hud btn-confirm-price" id="btn-confirm-price" style="font-size: 0.74rem; padding: 4px 10px;" title="Confirm $${Number(modalEffectiveFuel.price).toFixed(2)}/gal ${escHtml(modalEffectiveFuel.type)} is still accurate"><span>✓ Confirm Price</span></button>` : ''}
                <button class="btn-hud" id="btn-toggle-report-price" style="font-size: 0.74rem; padding: 4px 10px;" title="Submit a recent pump price observed at this airport">
                  <span>📝 Report Price</span>
                </button>
                <button class="btn-hud btn-hud-airnav" id="btn-fetch-live-airnav" style="font-size: 0.74rem; padding: 4px 10px;" title="Fetch Live Fuel Price • Respects 6h cooldown" ${isLoading ? 'disabled' : ''}>
                  <span>${isLoading ? '⏳ Fetching...' : (hasFetchedPrice(apt) ? '🔄 Refresh Live' : '⚡ Fetch Live Price')}</span>
                </button>
              </div>
            </div>
            <form id="pilot-report-form" class="pilot-report-panel" style="display: none;">
              <div id="pilot-report-auth-hint" class="pilot-report-auth-hint">
                ${STATE.authUser ? `🧑‍✈️ Submitting as <strong>${escHtml(STATE.authUser.email)}</strong>` : '🔒 Sign in with a verified email to submit price updates.'}
              </div>
              <div class="pilot-report-grid">
                <div>
                  <label class="pilot-report-label" for="pilot-report-fuel">Fuel Grade</label>
                  <select id="pilot-report-fuel" class="hud-select" style="width: 100%;">
                    ${['100LL', '94UL', '100UL', '100R', 'Mogas', 'Jet-A', 'SAF'].map((grade) => {
                      const pfDefault = getActivePriorityFuel();
                      const selectedAttr = (pfDefault !== 'none' && pfDefault === grade) ? ' selected' : '';
                      return `<option value="${grade}"${selectedAttr}>${grade}</option>`;
                    }).join('')}
                  </select>
                </div>
                <div>
                  <label class="pilot-report-label" for="pilot-report-service">Service</label>
                  <select id="pilot-report-service" class="hud-select" style="width: 100%;">
                    <option value="Self-Serve">Self-Serve</option>
                    <option value="Full-Serve">Full-Serve</option>
                  </select>
                </div>
                <div>
                  <label class="pilot-report-label" for="pilot-report-price">Price ($/gal)</label>
                  <input type="number" id="pilot-report-price" class="hud-number-input" min="2.00" max="20.00" step="0.01" placeholder="6.25" required style="width: 100%;" />
                </div>
                <div>
                  <label class="pilot-report-label" for="pilot-report-fbo">FBO / Pump (optional)</label>
                  <input type="text" id="pilot-report-fbo" class="hud-number-input" maxlength="80" placeholder="Self-Serve Island" value="${escHtml(defaultReportFboName)}" style="width: 100%;" />
                </div>
              </div>
              <div class="pilot-report-actions">
                <input type="text" id="pilot-report-notes" class="hud-number-input" maxlength="160" placeholder="Optional note (e.g. card reader working, cash discount)" style="flex: 1;" />
                <input type="text" id="pilot-report-website" name="website" autocomplete="off" tabindex="-1" style="position: absolute; left: -9999px; width: 1px; height: 1px;" aria-hidden="true" />
                <button type="submit" class="btn-hud btn-hud-primary" id="btn-submit-pilot-report" style="font-size: 0.74rem; padding: 5px 12px;">
                  <span>✅ Submit Report</span>
                </button>
              </div>
            </form>
            ${fbosHtml}
          </div>
        </div>
        <div class="modal-footer">
          <div class="external-links">
            <a href="https://www.airnav.com/airport/${encodedIcaoUrl}" target="_blank" rel="noopener noreferrer" class="link-pill">🌐 AirNav</a>
            <a href="https://skyvector.com/?ll=${safeLat},${safeLon}&chart=301&zoom=2" target="_blank" rel="noopener noreferrer" class="link-pill">🗺️ SkyVector Chart</a>
            <a href="https://flightaware.com/live/airport/${encodedIcaoUrl}" target="_blank" rel="noopener noreferrer" class="link-pill">📡 FlightAware</a>
          </div>
          <button class="btn-hud" id="btn-modal-set-origin" title="Set as origin airport for distance calculation">
            <span>🛫 Set as Origin</span>
          </button>
          <button class="btn-hud btn-hud-primary" id="btn-modal-set-center">
            <span>🎯 Set Radar Center Here</span>
          </button>
        </div>
      </div>
    `;

    modalBackdrop.classList.add('open');

    // Close listeners
    document.getElementById('modal-close-x').addEventListener('click', closeModal);
    modalBackdrop.addEventListener('click', function (e) {
      if (e.target === modalBackdrop) closeModal();
    });

    const btnModalFav = document.getElementById('btn-modal-favorite');
    if (btnModalFav) {
      btnModalFav.addEventListener('click', () => {
        toggleFavoriteAirport(apt);
      });
    }

    const btnConfirmPrice = document.getElementById('btn-confirm-price');
    if (btnConfirmPrice) {
      btnConfirmPrice.addEventListener('click', () => {
        confirmAirportPrice(apt, modalEffectiveFuel, btnConfirmPrice);
      });
    }

    loadAndRenderPriceHistory(apt);

    // Set Origin Button Listener
    const btnSetOrigin = document.getElementById('btn-modal-set-origin');
    if (btnSetOrigin) {
      btnSetOrigin.addEventListener('click', () => {
        setOriginAirport(apt);
        closeModal();
      });
    }

    // AirNav Live Fetch Button Listener
    const btnAirNav = document.getElementById('btn-fetch-live-airnav');
    if (btnAirNav) {
      btnAirNav.addEventListener('click', async function () {
        this.disabled = true;
        this.innerHTML = '<span>⏳ Fetching Live Rates...</span>';
        try {
          await fetchAirportFuelAndHighlight(apt, true);
        } catch (err) {
          showToast(`⚠️ Live fuel fetch failed (${err.message}).`);
        } finally {
          const btn = document.getElementById('btn-fetch-live-airnav');
          if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<span>🔄 Refresh Live</span>';
          }
        }
      });
    }

    // Pilot Price Report Toggle & Submission
    const btnToggleReport = document.getElementById('btn-toggle-report-price');
    const pilotReportForm = document.getElementById('pilot-report-form');
    if (btnToggleReport && pilotReportForm) {
      btnToggleReport.addEventListener('click', () => {
        if (!STATE.authUser) {
          openAuthModal({
            reason: 'Sign in with a verified email to report or update fuel prices.',
            onSuccess: () => {
              const formNow = document.getElementById('pilot-report-form');
              const hintNow = document.getElementById('pilot-report-auth-hint');
              if (hintNow && STATE.authUser) {
                hintNow.innerHTML = `🧑‍✈️ Submitting as <strong>${escapeHtmlAttr(STATE.authUser.email)}</strong>`;
              }
              if (formNow) {
                formNow.style.display = 'block';
                const priceInput = document.getElementById('pilot-report-price');
                if (priceInput) priceInput.focus();
              }
            }
          });
          return;
        }
        const isHidden = pilotReportForm.style.display === 'none';
        pilotReportForm.style.display = isHidden ? 'block' : 'none';
        if (isHidden) {
          const hintNow = document.getElementById('pilot-report-auth-hint');
          if (hintNow && STATE.authUser) {
            hintNow.innerHTML = `🧑‍✈️ Submitting as <strong>${escapeHtmlAttr(STATE.authUser.email)}</strong>`;
          }
          const priceInput = document.getElementById('pilot-report-price');
          if (priceInput) priceInput.focus();
        }
      });

      pilotReportForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const submitBtn = document.getElementById('btn-submit-pilot-report');
        const fuelVal = document.getElementById('pilot-report-fuel')?.value || '100LL';
        const svcVal = document.getElementById('pilot-report-service')?.value || 'Self-Serve';
        const priceVal = parseFloat(document.getElementById('pilot-report-price')?.value || '');
        const fboVal = document.getElementById('pilot-report-fbo')?.value || '';
        const notesVal = document.getElementById('pilot-report-notes')?.value || '';
        const honeypotVal = document.getElementById('pilot-report-website')?.value || '';

        if (isNaN(priceVal) || priceVal < 2.0 || priceVal > 20.0) {
          showToast('⚠️ Price must be between $2.00 and $20.00/gal.');
          return;
        }

        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.innerHTML = '<span>⏳ Saving...</span>';
        }

        try {
          const res = await fetch(`/api/airports/${encodeURIComponent(apt.icao)}/report-price`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'X-Requested-With': 'XMLHttpRequest'
            },
            body: JSON.stringify({
              fuel_type: fuelVal,
              service_type: svcVal,
              price: priceVal,
              fbo_name: fboVal,
              notes: notesVal,
              website: honeypotVal
            })
          });
          const data = await res.json().catch(() => ({}));
          if (res.status === 401 && data.auth_required) {
            STATE.authUser = null;
            updateAuthNavButton();
            syncPriorityFuelFromAuthUser(true);
            showToast('🔒 Please sign in with a verified email to update fuel prices.');
            openAuthModal({
              reason: data.message || 'Sign in with a verified email to update fuel prices.',
              onSuccess: () => {
                const hintNow = document.getElementById('pilot-report-auth-hint');
                if (hintNow && STATE.authUser) {
                  hintNow.innerHTML = `🧑‍✈️ Submitting as <strong>${escapeHtmlAttr(STATE.authUser.email)}</strong>`;
                }
              }
            });
            return;
          }
          if (!res.ok || data.status !== 'ok') {
            showToast(`${res.status === 429 ? '⏱️' : '⚠️'} ${data.message || 'Failed to save pilot price report'}`);
            return;
          }

          if (data.airport) {
            const cleanIcao = (data.airport.icao || apt.icao).toUpperCase().trim();
            const targetApt = STATE.airportsMap.get(cleanIcao) || apt;
            Object.assign(targetApt, data.airport);
            Object.assign(apt, data.airport);
            STATE.airportsMap.set(cleanIcao, targetApt);
            if (targetApt.faa) STATE.airportsMap.set(targetApt.faa.toUpperCase().trim(), targetApt);
            STATE.fetchedAirports.add(cleanIcao);

            buildSpatialGridIndex();
            updatePricePercentiles();
            recalculateRadiusAirports();
            renderAllAirportMarkers();
            redrawAirportCanvas();
            updateMarkerBadgeContent(targetApt);
            updateActivePopupContent(targetApt);
            if (!STATE.radarEnabled || window.innerWidth <= 860) {
              showSelectedAirportHUD(targetApt);
            }
            openAirportModal(targetApt, false);
          }

          showToast(`🧑‍✈️ Thanks! Reported $${priceVal.toFixed(2)}/gal ${fuelVal} for ${apt.icao}.`);
        } catch (err) {
          showToast(`⚠️ Failed to submit pilot report (${err.message}).`);
        } finally {
          const btnNow = document.getElementById('btn-submit-pilot-report');
          if (btnNow) {
            btnNow.disabled = false;
            btnNow.innerHTML = '<span>✅ Submit Report</span>';
          }
        }
      });
    }

    document.getElementById('btn-modal-set-center').addEventListener('click', () => {
      STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
      STATE.isLocked = true;
      updateCirclePosition(apt.lat, apt.lon);
      map.flyTo([apt.lat, apt.lon], 10, { duration: 1 });
      updateUIControls();
      recalculateRadiusAirports();
      closeModal();
      showToast(`📍 Search circle centered on ${apt.icao} (${apt.name})`);
    });
  }

  function closeModal() {
    const modalBackdrop = document.getElementById('airport-modal-backdrop');
    if (modalBackdrop) modalBackdrop.classList.remove('open');
    STATE.activeAirportModal = null;
    if (STATE._savedMobileDrawerEl && window.innerWidth <= 860) {
      STATE._savedMobileDrawerEl.classList.add('mobile-open');
      if (STATE._savedMobileTabBtn) STATE._savedMobileTabBtn.classList.add('active-tab');
      const backdrop = document.getElementById('mobile-drawer-backdrop');
      if (backdrop && STATE._savedMobileDrawerEl.id !== 'map-legend') {
        backdrop.classList.add('active');
      }
    }
    STATE._savedMobileDrawerEl = null;
    STATE._savedMobileTabBtn = null;
    recalculateRadiusAirports();
  }

  // --- Search Autocomplete ---
  function setupSearch() {
    const searchInput = document.getElementById('airport-search');
    const dropdown = document.getElementById('search-dropdown');
    if (!searchInput || !dropdown) return;

    searchInput.addEventListener('input', function () {
      const q = this.value.trim().toLowerCase();
      if (q.length < 1) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }

      const matches = STATE.airports.filter(a => {
        return (
          a.icao.toLowerCase().includes(q) ||
          (a.faa && a.faa.toLowerCase().includes(q)) ||
          (a.iata && a.iata.toLowerCase().includes(q)) ||
          a.name.toLowerCase().includes(q) ||
          a.city.toLowerCase().includes(q) ||
          a.state.toLowerCase().includes(q)
        );
      }).slice(0, 8);

      if (matches.length === 0) {
        dropdown.innerHTML = `<div style="padding: 10px; font-size: 0.8rem; color: var(--text-dim);">No matching airports found</div>`;
        dropdown.style.display = 'block';
        return;
      }

      let html = '';
      matches.forEach(apt => {
        const fuel = getEffectiveFuelInfo(apt);
        const priceStr = fuel ? `$${fuel.price.toFixed(2)}` : (hasFetchedPrice(apt) ? 'No Fuel Data' : '⚡ On-Demand');
        html += `
          <div class="search-item" data-icao="${escHtml(apt.icao)}">
            <span class="search-item-code">${escHtml(apt.faa || apt.icao)}</span>
            <div class="search-item-info">
              <div><strong>${escHtml(apt.name)}</strong></div>
              <div>${escHtml(apt.city)}, ${escHtml(apt.state)}</div>
            </div>
            <span class="search-item-price ${fuel ? '' : 'search-item-unreported'}">${escHtml(priceStr)}</span>
          </div>
        `;
      });

      dropdown.innerHTML = html;
      dropdown.style.display = 'block';

      dropdown.querySelectorAll('.search-item').forEach(item => {
        item.addEventListener('click', function () {
          const icao = this.getAttribute('data-icao');
          const apt = STATE.airportsMap.get(icao);
          if (apt) {
            searchInput.value = `${apt.icao} - ${apt.name}`;
            dropdown.style.display = 'none';
            flyToAirportForPopup(apt, 11, 1.2);
            STATE.circleCenter = { lat: apt.lat, lng: apt.lon };
            STATE.isLocked = true;
            updateCirclePosition(apt.lat, apt.lon);
            updateUIControls();
            recalculateRadiusAirports();
            fetchAirportFuelAndHighlight(apt);
          }
        });
      });
    });

    document.addEventListener('click', function (e) {
      if (!searchInput.contains(e.target) && !dropdown.contains(e.target)) {
        dropdown.style.display = 'none';
      }
    });
  }

  // --- Origin Airport Autocomplete & Input Setup ---
  function setupOriginSearch() {
    const input = document.getElementById('origin-airport-input');
    const dropdown = document.getElementById('origin-search-dropdown');
    const clearBtn = document.getElementById('btn-clear-origin');
    if (!input || !dropdown) return;

    input.addEventListener('input', function () {
      const q = this.value.trim().toLowerCase();
      if (q.length < 1) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }

      const matches = STATE.airports.filter(a => {
        return (
          a.icao.toLowerCase().includes(q) ||
          (a.faa && a.faa.toLowerCase().includes(q)) ||
          (a.iata && a.iata.toLowerCase().includes(q)) ||
          a.name.toLowerCase().includes(q) ||
          a.city.toLowerCase().includes(q) ||
          a.state.toLowerCase().includes(q)
        );
      }).slice(0, 8);

      if (matches.length === 0) {
        dropdown.innerHTML = `<div style="padding: 10px; font-size: 0.8rem; color: var(--text-dim);">No matching airports found</div>`;
        dropdown.style.display = 'block';
        return;
      }

      let html = '';
      matches.forEach(apt => {
        const ident = apt.faa || apt.icao;
        html += `
          <div class="search-item origin-search-item" data-icao="${escHtml(apt.icao)}">
            <span class="search-item-code">${escHtml(ident)}</span>
            <div class="search-item-info">
              <div><strong>${escHtml(apt.name)}</strong></div>
              <div>${escHtml(apt.city)}, ${escHtml(apt.state)}</div>
            </div>
            <span class="search-item-price" style="font-size: 0.72rem; color: var(--accent-cyan);">Set Origin</span>
          </div>
        `;
      });

      dropdown.innerHTML = html;
      dropdown.style.display = 'block';

      dropdown.querySelectorAll('.origin-search-item').forEach(item => {
        item.addEventListener('click', function () {
          const icao = this.getAttribute('data-icao');
          const apt = STATE.airportsMap.get(icao);
          if (apt) {
            setOriginAirport(apt);
            dropdown.style.display = 'none';
          }
        });
      });
    });

    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') {
        const q = this.value.trim();
        if (q) {
          setOriginAirport(q);
          dropdown.style.display = 'none';
          input.blur();
        } else {
          clearOriginAirport();
          dropdown.style.display = 'none';
          input.blur();
        }
      } else if (e.key === 'Escape') {
        dropdown.style.display = 'none';
      }
    });

    input.addEventListener('change', function () {
      if (!this.value.trim()) {
        clearOriginAirport();
      }
    });

    if (clearBtn) {
      clearBtn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        clearOriginAirport();
      });
    }

    document.addEventListener('click', function (e) {
      if (!input.contains(e.target) && !dropdown.contains(e.target)) {
        dropdown.style.display = 'none';
      }
    });

    // --- Flight Burn Parameter Inputs (Gallons, GPH, Cruise Speed, and Sort Toggle) ---
    function saveFlightParamsToStorage() {
      try {
        localStorage.setItem(FLIGHT_PARAMS_STORAGE_KEY, JSON.stringify({
          gallons: STATE.flightGallons,
          gph: STATE.flightGph,
          speed: STATE.flightSpeed,
          sortByTripCost: STATE.sortByTripCost
        }));
      } catch (err) {
        console.warn('Failed to save flight params to localStorage:', err);
      }
    }

    const inputGallons = document.getElementById('input-gallons');
    if (inputGallons) {
      inputGallons.addEventListener('input', function () {
        const val = parseFloat(this.value);
        if (!isNaN(val) && val >= 0) {
          STATE.flightGallons = val;
          saveFlightParamsToStorage();
          recalculateRadiusAirports();
          renderAllAirportMarkers();
        }
      });
    }

    const inputGph = document.getElementById('input-fuel-flow');
    if (inputGph) {
      inputGph.addEventListener('input', function () {
        const val = parseFloat(this.value);
        if (!isNaN(val) && val > 0) {
          STATE.flightGph = val;
          saveFlightParamsToStorage();
          recalculateRadiusAirports();
          renderAllAirportMarkers();
        }
      });
    }

    const inputSpeed = document.getElementById('input-speed');
    if (inputSpeed) {
      inputSpeed.addEventListener('input', function () {
        const val = parseFloat(this.value);
        if (!isNaN(val) && val > 0) {
          STATE.flightSpeed = val;
          saveFlightParamsToStorage();
          recalculateRadiusAirports();
          renderAllAirportMarkers();
        }
      });
    }

    const chkSortCost = document.getElementById('chk-sort-by-total-cost');
    if (chkSortCost) {
      chkSortCost.addEventListener('change', function () {
        STATE.sortByTripCost = this.checked;
        saveFlightParamsToStorage();
        recalculateRadiusAirports();
        renderAllAirportMarkers();
      });
    }
  }

  // --- Destination Airport Autocomplete & Input Setup ---
  function setupDestinationSearch() {
    const input = document.getElementById('destination-airport-input');
    const dropdown = document.getElementById('destination-search-dropdown');
    const clearBtn = document.getElementById('btn-clear-destination');
    if (!input || !dropdown) return;

    input.addEventListener('input', function () {
      const q = this.value.trim().toLowerCase();
      if (q.length < 1) {
        dropdown.style.display = 'none';
        dropdown.innerHTML = '';
        return;
      }

      const matches = STATE.airports.filter(a => {
        return (
          a.icao.toLowerCase().includes(q) ||
          (a.faa && a.faa.toLowerCase().includes(q)) ||
          (a.iata && a.iata.toLowerCase().includes(q)) ||
          a.name.toLowerCase().includes(q) ||
          a.city.toLowerCase().includes(q) ||
          a.state.toLowerCase().includes(q)
        );
      }).slice(0, 8);

      if (matches.length === 0) {
        dropdown.innerHTML = `<div style="padding: 10px; font-size: 0.8rem; color: var(--text-dim);">No matching airports found</div>`;
        dropdown.style.display = 'block';
        return;
      }

      let html = '';
      matches.forEach(apt => {
        const ident = apt.faa || apt.icao;
        html += `
          <div class="search-item destination-search-item" data-icao="${escHtml(apt.icao)}">
            <span class="search-item-code">${escHtml(ident)}</span>
            <div class="search-item-info">
              <div><strong>${escHtml(apt.name)}</strong></div>
              <div>${escHtml(apt.city)}, ${escHtml(apt.state)}</div>
            </div>
            <span class="search-item-price" style="font-size: 0.72rem; color: #38bdf8;">Set Destination</span>
          </div>
        `;
      });

      dropdown.innerHTML = html;
      dropdown.style.display = 'block';

      dropdown.querySelectorAll('.destination-search-item').forEach(item => {
        item.addEventListener('click', function () {
          const icao = this.getAttribute('data-icao');
          const apt = STATE.airportsMap.get(icao);
          if (apt) {
            setDestinationAirport(apt);
            dropdown.style.display = 'none';
          }
        });
      });
    });

    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') {
        const q = this.value.trim();
        if (q) {
          setDestinationAirport(q);
          dropdown.style.display = 'none';
          input.blur();
        } else {
          clearDestinationAirport();
          dropdown.style.display = 'none';
          input.blur();
        }
      } else if (e.key === 'Escape') {
        dropdown.style.display = 'none';
      }
    });

    input.addEventListener('change', function () {
      if (!this.value.trim()) {
        clearDestinationAirport();
      }
    });

    if (clearBtn) {
      clearBtn.addEventListener('click', function (e) {
        e.preventDefault();
        e.stopPropagation();
        clearDestinationAirport();
      });
    }

    document.addEventListener('click', function (e) {
      if (!input.contains(e.target) && !dropdown.contains(e.target)) {
        dropdown.style.display = 'none';
      }
    });
  }

  // --- Route Planner Controls Setup ---
  function setupRoutePlanner() {
    const btnPlan = document.getElementById('btn-plan-route');
    const btnClear = document.getElementById('btn-clear-route');

    if (btnPlan) {
      btnPlan.addEventListener('click', function (e) {
        e.preventDefault();
        planFuelRoute();
      });
    }

    if (btnClear) {
      btnClear.addEventListener('click', function (e) {
        e.preventDefault();
        clearFuelRoute();
      });
    }
  }

  // --- Pilot Email Verification & Account Modal ---
  let pendingAuthSuccessCallback = null;

  function updateAuthNavButton() {
    const btn = document.getElementById('btn-auth-account');
    if (!btn) return;
    if (STATE.authUser && STATE.authUser.email) {
      const isAdmin = Boolean(STATE.authUser.is_admin);
      btn.classList.add('is-signed-in');
      btn.classList.toggle('is-admin-user', isAdmin);
      btn.setAttribute(
        'title',
        isAdmin
          ? `Signed in as ${STATE.authUser.email} (Admin — click to manage account)`
          : `Signed in as ${STATE.authUser.email} (click to manage account)`
      );
      const icon = isAdmin ? '🛡️' : '🧑‍✈️';
      btn.innerHTML = `<span class="auth-btn-label">${icon} ${escapeHtmlAttr(STATE.authUser.email)}</span>`;
    } else {
      btn.classList.remove('is-signed-in');
      btn.classList.remove('is-admin-user');
      btn.setAttribute('title', 'Sign in with your email to update fuel prices');
      btn.innerHTML = '<span class="auth-btn-label">👤 Sign In</span>';
    }
  }

  async function loadAuthStatus() {
    try {
      const res = await fetch('/api/auth/me', { credentials: 'same-origin' });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.status === 'ok') {
        STATE.authUser = data.authenticated ? (data.user || null) : null;
        STATE.smtpConfigured = Boolean(data.smtp_configured);
      } else {
        STATE.authUser = null;
      }
    } catch (_err) {
      STATE.authUser = null;
    }
    updateAuthNavButton();
    syncPriorityFuelFromAuthUser(Boolean(STATE.airportsMap && STATE.airportsMap.size > 0));
    return STATE.authUser;
  }

  function closeAuthModal() {
    const backdrop = document.getElementById('auth-modal-backdrop');
    if (backdrop) backdrop.classList.remove('open');
    pendingAuthSuccessCallback = null;
  }

  function openAuthModal(options = {}) {
    const modalBackdrop = document.getElementById('auth-modal-backdrop');
    if (!modalBackdrop) return;
    pendingAuthSuccessCallback = typeof options.onSuccess === 'function' ? options.onSuccess : null;
    const reason = options.reason || 'Sign in or create a verified pilot account to report fuel price updates. Confirming existing prices remains open to everyone.';

    if (STATE.authUser && STATE.authUser.email) {
      renderProfileModal(modalBackdrop);
      return;
    }

    modalBackdrop.innerHTML = `
      <div class="modal-card auth-modal-card" role="dialog" aria-modal="true" aria-labelledby="auth-modal-title">
        <div class="modal-header">
          <div class="modal-title-group">
            <div class="modal-title-row">
              <h2 id="auth-modal-title">✈️ Pilot Account</h2>
            </div>
            <div class="modal-subtitle">Email + password with 6-digit email verification</div>
          </div>
          <button class="modal-close-btn" id="auth-modal-close-x" aria-label="Close">&times;</button>
        </div>
        <div class="modal-body">
          <p class="auth-step-note">${escapeHtmlAttr(reason)}</p>
          <div class="auth-tabs" id="auth-mode-tabs" role="tablist">
            <button type="button" class="auth-tab-btn active" id="auth-tab-signin" data-auth-tab="signin" role="tab" aria-selected="true">Sign In</button>
            <button type="button" class="auth-tab-btn" id="auth-tab-register" data-auth-tab="register" role="tab" aria-selected="false">Create Account</button>
          </div>
          <div id="auth-status-banner" class="auth-status-banner" style="display: none;"></div>

          <form id="auth-login-form" class="auth-step-form">
            <label class="pilot-report-label" for="auth-login-email">Email Address</label>
            <input type="email" id="auth-login-email" class="hud-number-input auth-text-input" placeholder="pilot@example.com" autocomplete="email" required maxlength="254" />
            <label class="pilot-report-label" for="auth-login-password">Password</label>
            <input type="password" id="auth-login-password" class="hud-number-input auth-text-input" placeholder="Enter your password" autocomplete="current-password" required maxlength="128" />
            <input type="text" id="auth-login-website" name="website" autocomplete="off" tabindex="-1" style="position: absolute; left: -9999px; width: 1px; height: 1px;" aria-hidden="true" />
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-login-submit" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>✈️ Sign In</span>
              </button>
            </div>
            <div class="auth-secondary-links">
              <button type="button" class="auth-link-btn" id="btn-auth-forgot">Forgot password?</button>
              <button type="button" class="auth-link-btn" id="btn-auth-goto-verify">Have a verification code?</button>
            </div>
          </form>

          <form id="auth-register-form" class="auth-step-form" style="display: none;">
            <label class="pilot-report-label" for="auth-reg-email">Email Address</label>
            <input type="email" id="auth-reg-email" class="hud-number-input auth-text-input" placeholder="pilot@example.com" autocomplete="email" required maxlength="254" />
            <label class="pilot-report-label" for="auth-reg-password">Password</label>
            <input type="password" id="auth-reg-password" class="hud-number-input auth-text-input" placeholder="8+ chars with a letter &amp; number" autocomplete="new-password" required minlength="8" maxlength="128" />
            <label class="pilot-report-label" for="auth-reg-password-confirm">Confirm Password</label>
            <input type="password" id="auth-reg-password-confirm" class="hud-number-input auth-text-input" placeholder="Re-enter password" autocomplete="new-password" required minlength="8" maxlength="128" />
            <input type="text" id="auth-reg-website" name="website" autocomplete="off" tabindex="-1" style="position: absolute; left: -9999px; width: 1px; height: 1px;" aria-hidden="true" />
            <div class="auth-password-hint">Requires 8+ characters, at least 1 letter and 1 number. We’ll email a 6-digit code to verify your address.</div>
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-reg-submit" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>✉️ Create Account &amp; Send Code</span>
              </button>
            </div>
          </form>

          <form id="auth-code-form" class="auth-step-form" style="display: none;">
            <div class="auth-code-sent-to">
              Enter the 6-digit verification code sent to <strong id="auth-code-email-display"></strong>
            </div>
            <label class="pilot-report-label" for="auth-code-email-edit" id="auth-code-email-wrap" style="display: none;">Email Address</label>
            <input type="email" id="auth-code-email-edit" class="hud-number-input auth-text-input" placeholder="pilot@example.com" autocomplete="email" maxlength="254" style="display: none;" />
            <label class="pilot-report-label" for="auth-code-input">6-Digit Verification Code</label>
            <input type="text" id="auth-code-input" class="hud-number-input auth-code-input" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="000000" autocomplete="one-time-code" required />
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-verify-code" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>✅ Verify Email &amp; Sign In</span>
              </button>
            </div>
            <div class="auth-secondary-links">
              <button type="button" class="auth-link-btn" id="btn-auth-resend-code">Resend code</button>
              <button type="button" class="auth-link-btn" id="btn-auth-change-email">Back to Sign In</button>
            </div>
          </form>

          <form id="auth-forgot-form" class="auth-step-form" style="display: none;">
            <div class="auth-code-sent-to">Enter your account email and we’ll send a 6-digit password reset code.</div>
            <label class="pilot-report-label" for="auth-forgot-email">Account Email</label>
            <input type="email" id="auth-forgot-email" class="hud-number-input auth-text-input" placeholder="pilot@example.com" autocomplete="email" required maxlength="254" />
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-forgot-submit" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>✉️ Send Reset Code</span>
              </button>
            </div>
            <div class="auth-secondary-links">
              <button type="button" class="auth-link-btn" id="btn-auth-forgot-back">Back to Sign In</button>
            </div>
          </form>

          <form id="auth-reset-form" class="auth-step-form" style="display: none;">
            <div class="auth-code-sent-to">
              Resetting password for <strong id="auth-reset-email-display"></strong>
            </div>
            <label class="pilot-report-label" for="auth-reset-code">6-Digit Reset Code</label>
            <input type="text" id="auth-reset-code" class="hud-number-input auth-code-input" inputmode="numeric" pattern="[0-9]{6}" maxlength="6" placeholder="000000" autocomplete="one-time-code" required />
            <label class="pilot-report-label" for="auth-reset-password">New Password</label>
            <input type="password" id="auth-reset-password" class="hud-number-input auth-text-input" placeholder="8+ chars with a letter &amp; number" autocomplete="new-password" required minlength="8" maxlength="128" />
            <label class="pilot-report-label" for="auth-reset-password-confirm">Confirm New Password</label>
            <input type="password" id="auth-reset-password-confirm" class="hud-number-input auth-text-input" placeholder="Re-enter new password" autocomplete="new-password" required minlength="8" maxlength="128" />
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-auth-reset-submit" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>🔐 Reset Password &amp; Sign In</span>
              </button>
            </div>
            <div class="auth-secondary-links">
              <button type="button" class="auth-link-btn" id="btn-auth-reset-resend">Resend reset code</button>
              <button type="button" class="auth-link-btn" id="btn-auth-reset-back">Back to Sign In</button>
            </div>
          </form>
        </div>
        <div class="modal-footer">
          <span class="auth-footer-hint">Confirming existing prices stays open to everyone</span>
          <button type="button" class="btn-hud" id="auth-modal-cancel">Cancel</button>
        </div>
      </div>
    `;
    modalBackdrop.classList.add('open');

    const closeBtn = document.getElementById('auth-modal-close-x');
    const cancelBtn = document.getElementById('auth-modal-cancel');
    if (closeBtn) closeBtn.addEventListener('click', closeAuthModal);
    if (cancelBtn) cancelBtn.addEventListener('click', closeAuthModal);
    modalBackdrop.onclick = (e) => { if (e.target === modalBackdrop) closeAuthModal(); };

    const tabsEl = document.getElementById('auth-mode-tabs');
    const tabSignin = document.getElementById('auth-tab-signin');
    const tabRegister = document.getElementById('auth-tab-register');
    const loginForm = document.getElementById('auth-login-form');
    const regForm = document.getElementById('auth-register-form');
    const codeForm = document.getElementById('auth-code-form');
    const forgotForm = document.getElementById('auth-forgot-form');
    const resetForm = document.getElementById('auth-reset-form');
    const statusBanner = document.getElementById('auth-status-banner');
    let pendingEmail = '';
    let resetEmail = '';

    const setBanner = (msg, kind = 'info') => {
      if (!statusBanner) return;
      if (!msg) {
        statusBanner.style.display = 'none';
        statusBanner.textContent = '';
        statusBanner.className = 'auth-status-banner';
        return;
      }
      statusBanner.style.display = 'block';
      statusBanner.className = `auth-status-banner is-${kind}`;
      statusBanner.textContent = msg;
    };

    const showAuthView = (view, clearBanner = true) => {
      if (clearBanner) setBanner('');
      const forms = {
        signin: loginForm,
        register: regForm,
        verify: codeForm,
        forgot: forgotForm,
        reset: resetForm
      };
      Object.entries(forms).forEach(([k, el]) => {
        if (el) el.style.display = k === view ? 'flex' : 'none';
      });
      if (tabsEl) {
        tabsEl.style.display = (view === 'signin' || view === 'register') ? 'grid' : 'none';
      }
      if (tabSignin) {
        tabSignin.classList.toggle('active', view === 'signin');
        tabSignin.setAttribute('aria-selected', view === 'signin' ? 'true' : 'false');
      }
      if (tabRegister) {
        tabRegister.classList.toggle('active', view === 'register');
        tabRegister.setAttribute('aria-selected', view === 'register' ? 'true' : 'false');
      }
    };

    const enterVerifyView = (emailVal, message, kind = 'success', allowEmailEdit = false) => {
      pendingEmail = (emailVal || '').trim().toLowerCase();
      const emailLabel = document.getElementById('auth-code-email-display');
      const emailEditLabel = document.getElementById('auth-code-email-wrap');
      const emailEditInput = document.getElementById('auth-code-email-edit');
      if (emailLabel) emailLabel.textContent = pendingEmail || 'your email';
      if (emailEditLabel) emailEditLabel.style.display = allowEmailEdit ? 'block' : 'none';
      if (emailEditInput) {
        emailEditInput.style.display = allowEmailEdit ? 'block' : 'none';
        emailEditInput.value = pendingEmail;
      }
      showAuthView('verify', false);
      if (message) setBanner(message, kind);
      const codeInput = document.getElementById('auth-code-input');
      if (codeInput) {
        codeInput.value = '';
        setTimeout(() => (allowEmailEdit && !pendingEmail ? emailEditInput : codeInput)?.focus(), 30);
      }
    };

    const completeAuthSuccess = (user, toastMsg) => {
      STATE.authUser = user;
      updateAuthNavButton();
      syncPriorityFuelFromAuthUser(true);
      const cb = pendingAuthSuccessCallback;
      closeAuthModal();
      showToast(toastMsg || `✅ Signed in as ${user.email}`);
      if (typeof cb === 'function') cb(user);
    };

    if (tabSignin) {
      tabSignin.addEventListener('click', () => {
        showAuthView('signin');
        document.getElementById('auth-login-email')?.focus();
      });
    }
    if (tabRegister) {
      tabRegister.addEventListener('click', () => {
        showAuthView('register');
        document.getElementById('auth-reg-email')?.focus();
      });
    }

    if (loginForm) {
      loginForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const emailVal = (document.getElementById('auth-login-email')?.value || '').trim();
        const pwVal = document.getElementById('auth-login-password')?.value || '';
        const honeypot = document.getElementById('auth-login-website')?.value || '';
        const btn = document.getElementById('btn-auth-login-submit');
        if (!emailVal || !pwVal) {
          setBanner('Please enter both your email and password.', 'error');
          return;
        }
        if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Signing in...</span>'; }
        setBanner('');
        try {
          const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
            body: JSON.stringify({ email: emailVal, password: pwVal, website: honeypot })
          });
          const data = await res.json().catch(() => ({}));
          if (res.status === 403 && data.verification_required) {
            enterVerifyView(data.email || emailVal, data.message || 'Please verify your email with the 6-digit code.', 'warn', false);
            return;
          }
          if (!res.ok || data.status !== 'ok' || !data.user) {
            setBanner(data.message || 'Sign in failed.', 'error');
            return;
          }
          completeAuthSuccess(data.user, `✅ Signed in as ${data.user.email}`);
        } catch (err) {
          setBanner(`Network error: ${err.message}`, 'error');
        } finally {
          const b = document.getElementById('btn-auth-login-submit');
          if (b) { b.disabled = false; b.innerHTML = '<span>✈️ Sign In</span>'; }
        }
      });
    }

    if (regForm) {
      regForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const emailVal = (document.getElementById('auth-reg-email')?.value || '').trim();
        const pwVal = document.getElementById('auth-reg-password')?.value || '';
        const pwConfirm = document.getElementById('auth-reg-password-confirm')?.value || '';
        const honeypot = document.getElementById('auth-reg-website')?.value || '';
        if (pwVal !== pwConfirm) {
          setBanner('Passwords do not match.', 'error');
          return;
        }
        const btn = document.getElementById('btn-auth-reg-submit');
        if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Creating account...</span>'; }
        setBanner('');
        try {
          const res = await fetch('/api/auth/register', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
            body: JSON.stringify({ email: emailVal, password: pwVal, website: honeypot })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || data.status !== 'ok') {
            setBanner(data.message || 'Unable to create account.', 'error');
            return;
          }
          enterVerifyView(
            data.email || emailVal,
            data.message || 'Verification code sent! Check your email inbox.',
            data.dev_log_only ? 'warn' : 'success',
            false
          );
        } catch (err) {
          setBanner(`Network error: ${err.message}`, 'error');
        } finally {
          const b = document.getElementById('btn-auth-reg-submit');
          if (b) { b.disabled = false; b.innerHTML = '<span>✉️ Create Account &amp; Send Code</span>'; }
        }
      });
    }

    if (codeForm) {
      codeForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const editedEmail = (document.getElementById('auth-code-email-edit')?.value || '').trim();
        const emailToVerify = editedEmail || pendingEmail;
        const codeVal = (document.getElementById('auth-code-input')?.value || '').replace(/\s+/g, '');
        if (!emailToVerify) {
          setBanner('Please enter your email address.', 'error');
          return;
        }
        if (!/^\d{6}$/.test(codeVal)) {
          setBanner('Please enter the 6-digit verification code.', 'error');
          return;
        }
        const verifyBtn = document.getElementById('btn-auth-verify-code');
        if (verifyBtn) { verifyBtn.disabled = true; verifyBtn.innerHTML = '<span>⏳ Verifying...</span>'; }
        setBanner('');
        try {
          const res = await fetch('/api/auth/verify-code', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
            body: JSON.stringify({ email: emailToVerify, code: codeVal })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || data.status !== 'ok' || !data.user) {
            setBanner(data.message || 'Invalid verification code.', 'error');
            return;
          }
          completeAuthSuccess(data.user, `✅ Email verified! Signed in as ${data.user.email}`);
        } catch (err) {
          setBanner(`Verification failed: ${err.message}`, 'error');
        } finally {
          const vBtn = document.getElementById('btn-auth-verify-code');
          if (vBtn) { vBtn.disabled = false; vBtn.innerHTML = '<span>✅ Verify Email &amp; Sign In</span>'; }
        }
      });
    }

    const resendVerificationCode = async () => {
      const editedEmail = (document.getElementById('auth-code-email-edit')?.value || '').trim();
      const targetEmail = editedEmail || pendingEmail;
      if (!targetEmail) {
        setBanner('Enter your email address to resend a code.', 'error');
        return;
      }
      const btn = document.getElementById('btn-auth-resend-code');
      if (btn) btn.disabled = true;
      setBanner('');
      try {
        const res = await fetch('/api/auth/request-code', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          credentials: 'same-origin',
          body: JSON.stringify({ email: targetEmail })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setBanner(data.message || 'Unable to resend code.', 'error');
          return;
        }
        pendingEmail = data.email || targetEmail;
        const emailLabel = document.getElementById('auth-code-email-display');
        if (emailLabel) emailLabel.textContent = pendingEmail;
        setBanner(data.message || 'Fresh verification code sent!', data.dev_log_only ? 'warn' : 'success');
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        if (btn) btn.disabled = false;
      }
    };

    const sendResetCode = async (emailVal) => {
      const btn = document.getElementById('btn-auth-forgot-submit');
      if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Sending...</span>'; }
      setBanner('');
      try {
        const res = await fetch('/api/auth/forgot-password', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          credentials: 'same-origin',
          body: JSON.stringify({ email: emailVal })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setBanner(data.message || 'Unable to send reset code.', 'error');
          return;
        }
        resetEmail = data.email || emailVal.trim().toLowerCase();
        const resetLabel = document.getElementById('auth-reset-email-display');
        if (resetLabel) resetLabel.textContent = resetEmail;
        showAuthView('reset', false);
        setBanner(data.message || 'Reset code sent! Check your email inbox.', data.dev_log_only ? 'warn' : 'success');
        document.getElementById('auth-reset-code')?.focus();
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        const b = document.getElementById('btn-auth-forgot-submit');
        if (b) { b.disabled = false; b.innerHTML = '<span>✉️ Send Reset Code</span>'; }
      }
    };

    if (forgotForm) {
      forgotForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const emailVal = (document.getElementById('auth-forgot-email')?.value || '').trim();
        if (!emailVal) {
          setBanner('Please enter your account email address.', 'error');
          return;
        }
        await sendResetCode(emailVal);
      });
    }

    if (resetForm) {
      resetForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const codeVal = (document.getElementById('auth-reset-code')?.value || '').replace(/\s+/g, '');
        const pwVal = document.getElementById('auth-reset-password')?.value || '';
        const pwConfirm = document.getElementById('auth-reset-password-confirm')?.value || '';
        if (!/^\d{6}$/.test(codeVal)) {
          setBanner('Please enter the 6-digit reset code.', 'error');
          return;
        }
        if (pwVal !== pwConfirm) {
          setBanner('Passwords do not match.', 'error');
          return;
        }
        const btn = document.getElementById('btn-auth-reset-submit');
        if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Updating...</span>'; }
        setBanner('');
        try {
          const res = await fetch('/api/auth/reset-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
            credentials: 'same-origin',
            body: JSON.stringify({ email: resetEmail, code: codeVal, password: pwVal })
          });
          const data = await res.json().catch(() => ({}));
          if (!res.ok || data.status !== 'ok' || !data.user) {
            setBanner(data.message || 'Unable to reset password.', 'error');
            return;
          }
          completeAuthSuccess(data.user, '✅ Password updated! You are signed in.');
        } catch (err) {
          setBanner(`Network error: ${err.message}`, 'error');
        } finally {
          const b = document.getElementById('btn-auth-reset-submit');
          if (b) { b.disabled = false; b.innerHTML = '<span>🔐 Reset Password &amp; Sign In</span>'; }
        }
      });
    }

    document.getElementById('btn-auth-resend-code')?.addEventListener('click', resendVerificationCode);
    document.getElementById('btn-auth-change-email')?.addEventListener('click', () => showAuthView('signin'));
    document.getElementById('btn-auth-forgot')?.addEventListener('click', () => {
      const loginEmail = (document.getElementById('auth-login-email')?.value || '').trim();
      const forgotEmailInput = document.getElementById('auth-forgot-email');
      if (forgotEmailInput && loginEmail) forgotEmailInput.value = loginEmail;
      showAuthView('forgot');
      forgotEmailInput?.focus();
    });
    document.getElementById('btn-auth-goto-verify')?.addEventListener('click', () => {
      const loginEmail = (document.getElementById('auth-login-email')?.value || '').trim();
      enterVerifyView(loginEmail, '', 'info', true);
    });
    document.getElementById('btn-auth-forgot-back')?.addEventListener('click', () => showAuthView('signin'));
    document.getElementById('btn-auth-reset-back')?.addEventListener('click', () => showAuthView('signin'));
    document.getElementById('btn-auth-reset-resend')?.addEventListener('click', () => {
      if (resetEmail) sendResetCode(resetEmail);
    });

    if (options.initialTab === 'register') {
      showAuthView('register');
      setTimeout(() => document.getElementById('auth-reg-email')?.focus(), 40);
    } else {
      showAuthView('signin');
      setTimeout(() => document.getElementById('auth-login-email')?.focus(), 40);
    }
  }

  function renderProfileModal(modalBackdrop) {
    const user = STATE.authUser;
    if (!modalBackdrop || !user) return;
    const hasPassword = Boolean(user.has_password);
    const isAdmin = Boolean(user.is_admin);

    modalBackdrop.innerHTML = `
      <div class="modal-card auth-modal-card auth-profile-card" role="dialog" aria-modal="true" aria-labelledby="auth-modal-title">
        <div class="modal-header">
          <div class="modal-title-group">
            <div class="modal-title-row">
              <h2 id="auth-modal-title">${isAdmin ? '🛡️ Admin Account' : '🧑‍✈️ Pilot Profile'}</h2>
              <span class="auth-verified-pill">✓ Verified Email</span>
              ${isAdmin ? '<span class="auth-admin-pill">🛡️ Admin</span>' : ''}
            </div>
            <div class="modal-subtitle">${escapeHtmlAttr(user.email)}</div>
          </div>
          <button class="modal-close-btn" id="auth-modal-close-x" aria-label="Close">&times;</button>
        </div>
        <div class="modal-body">
          <div class="auth-tabs profile-tabs" role="tablist">
            <button type="button" class="auth-tab-btn active" id="profile-tab-btn-activity" data-profile-tab="activity" role="tab" aria-selected="true">My Activity</button>
            <button type="button" class="auth-tab-btn" id="profile-tab-btn-preferences" data-profile-tab="preferences" role="tab" aria-selected="false">Preferences</button>
            <button type="button" class="auth-tab-btn" id="profile-tab-btn-password" data-profile-tab="password" role="tab" aria-selected="false">Password</button>
            <button type="button" class="auth-tab-btn is-danger-tab" id="profile-tab-btn-delete" data-profile-tab="delete" role="tab" aria-selected="false">Delete Profile</button>
          </div>
          <div id="profile-status-banner" class="auth-status-banner" style="display: none;"></div>

          <div id="profile-pane-activity" class="profile-tab-pane">
            ${isAdmin ? `
              <div class="profile-admin-bar">
                <span class="profile-admin-label">Administrator Tools</span>
                <a href="/admin/fbos" class="btn-hud btn-hud-primary profile-admin-link">⛽ FBO Directory Console</a>
              </div>
            ` : ''}
            <div class="profile-stats-grid" id="profile-stats-grid">
              <div class="profile-stat-card">
                <div class="profile-stat-val" id="profile-stat-reports">${Number(user.report_count || 0)}</div>
                <div class="profile-stat-lbl">Price Reports</div>
              </div>
              <div class="profile-stat-card">
                <div class="profile-stat-val" id="profile-stat-confirms">—</div>
                <div class="profile-stat-lbl">Confirmations</div>
              </div>
              <div class="profile-stat-card">
                <div class="profile-stat-val" id="profile-stat-airports">—</div>
                <div class="profile-stat-lbl">Airports</div>
              </div>
            </div>
            <div id="profile-activity-content" class="profile-activity-content">
              <div class="profile-empty-note">Loading airport history...</div>
            </div>
          </div>

          <form id="profile-pane-preferences" class="auth-step-form profile-tab-pane" style="display: none;">
            <label class="pilot-report-label" for="profile-priority-fuel">Priority Fuel Grade</label>
            <select id="profile-priority-fuel" class="hud-select auth-text-input">
              ${[
                ['100LL', '100LL — Low Lead Avgas (Default)'],
                ['94UL', '94UL / UL94 — Unleaded Avgas'],
                ['100UL', '100UL / G100UL — Unleaded Avgas'],
                ['100R', '100R — Swift Unleaded Avgas'],
                ['Mogas', 'Mogas — Ethanol-Free Auto Fuel'],
                ['Jet-A', 'Jet-A — Turbine / Jet Fuel'],
                ['SAF', 'SAF — Sustainable Aviation Fuel'],
                ['none', 'Lowest Price — Any Avgas (No Priority)']
              ].map(([val, label]) => {
                const selectedAttr = ((user.priority_fuel || '100LL') === val) ? ' selected' : '';
                return `<option value="${val}"${selectedAttr}>${label}</option>`;
              }).join('')}
            </select>
            <div class="auth-password-hint">
              When the map fuel filter is set to <strong>All Avgas / Fuels</strong>, airports carrying your priority fuel display and rank that grade first (falling back to other available grades if they don’t carry it).
            </div>
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-profile-save-prefs" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>💾 Save Preferences</span>
              </button>
            </div>
          </form>

          <form id="profile-pane-password" class="auth-step-form profile-tab-pane" style="display: none;">
            ${hasPassword ? `
              <label class="pilot-report-label" for="profile-pw-current">Current Password</label>
              <input type="password" id="profile-pw-current" class="hud-number-input auth-text-input" autocomplete="current-password" required maxlength="128" />
            ` : '<div class="auth-step-note" style="margin-bottom:4px;">Your account was created without a password. Set one now so you can sign in anytime with email &amp; password.</div>'}
            <label class="pilot-report-label" for="profile-pw-new">New Password</label>
            <input type="password" id="profile-pw-new" class="hud-number-input auth-text-input" placeholder="8+ chars with a letter &amp; number" autocomplete="new-password" required minlength="8" maxlength="128" />
            <label class="pilot-report-label" for="profile-pw-confirm">Confirm New Password</label>
            <input type="password" id="profile-pw-confirm" class="hud-number-input auth-text-input" placeholder="Re-enter new password" autocomplete="new-password" required minlength="8" maxlength="128" />
            <div class="auth-password-hint">Requires 8+ characters, at least 1 letter and 1 number.</div>
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-primary" id="btn-profile-save-pw" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>🔐 Update Password</span>
              </button>
            </div>
          </form>

          <form id="profile-pane-delete" class="auth-step-form profile-tab-pane" style="display: none;">
            <div class="profile-danger-box">
              <div class="profile-danger-title">⚠️ Permanently Delete Profile</div>
              <p class="profile-danger-copy">
                This permanently removes your account, login credentials, and email history from AeroFuel IQ. Existing community fuel price entries will remain anonymized with your email detached.
              </p>
            </div>
            ${hasPassword ? `
              <label class="pilot-report-label" for="profile-delete-password">Current Password</label>
              <input type="password" id="profile-delete-password" class="hud-number-input auth-text-input" autocomplete="current-password" required maxlength="128" />
            ` : ''}
            <label class="pilot-report-label" for="profile-delete-confirm">Type <code>DELETE</code> to confirm</label>
            <input type="text" id="profile-delete-confirm" class="hud-number-input auth-text-input" placeholder="DELETE" autocomplete="off" required maxlength="16" />
            <div class="auth-form-actions">
              <button type="submit" class="btn-hud btn-hud-danger" id="btn-profile-delete-account" style="width: 100%; justify-content: center; padding: 8px 14px;">
                <span>🗑️ Permanently Delete My Account</span>
              </button>
            </div>
          </form>
        </div>
        <div class="modal-footer">
          <button type="button" class="btn-hud" id="btn-auth-logout" style="color: #fda4af; border-color: rgba(244, 63, 94, 0.45);">
            <span>Sign Out</span>
          </button>
          <button type="button" class="btn-hud btn-hud-primary" id="auth-modal-done">
            <span>Done</span>
          </button>
        </div>
      </div>
    `;
    modalBackdrop.classList.add('open');

    document.getElementById('auth-modal-close-x')?.addEventListener('click', closeAuthModal);
    document.getElementById('auth-modal-done')?.addEventListener('click', closeAuthModal);
    modalBackdrop.onclick = (e) => { if (e.target === modalBackdrop) closeAuthModal(); };

    const statusBanner = document.getElementById('profile-status-banner');
    const setBanner = (msg, kind = 'info') => {
      if (!statusBanner) return;
      if (!msg) {
        statusBanner.style.display = 'none';
        statusBanner.textContent = '';
        statusBanner.className = 'auth-status-banner';
        return;
      }
      statusBanner.style.display = 'block';
      statusBanner.className = `auth-status-banner is-${kind}`;
      statusBanner.textContent = msg;
    };

    const panes = {
      activity: document.getElementById('profile-pane-activity'),
      preferences: document.getElementById('profile-pane-preferences'),
      password: document.getElementById('profile-pane-password'),
      delete: document.getElementById('profile-pane-delete')
    };
    const tabButtons = modalBackdrop.querySelectorAll('[data-profile-tab]');
    tabButtons.forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.getAttribute('data-profile-tab');
        setBanner('');
        tabButtons.forEach((b) => {
          const active = b.getAttribute('data-profile-tab') === target;
          b.classList.toggle('active', active);
          b.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        Object.entries(panes).forEach(([k, pane]) => {
          if (pane) pane.style.display = k === target ? (k === 'activity' ? 'block' : 'flex') : 'none';
        });
      });
    });

    const navigateToIcao = (icao) => {
      const clean = (icao || '').toUpperCase().trim();
      const apt = STATE.airportsMap.get(clean) || STATE.airportsMap.get('K' + clean);
      closeAuthModal();
      if (apt) {
        if (STATE.map && apt.lat && apt.lon) {
          STATE.map.setView([apt.lat, apt.lon], Math.max(STATE.map.getZoom(), 9));
        }
        openAirportModal(apt, false);
      } else {
        showToast(`Airport ${clean} not in loaded catalog.`);
      }
    };

    const renderActivityList = (activity) => {
      const repTotal = Number(activity?.reports_total ?? 0);
      const confTotal = Number(activity?.confirmations_total ?? 0);
      const uniqTotal = Number(activity?.unique_airports_count ?? 0);
      const repEl = document.getElementById('profile-stat-reports');
      const confEl = document.getElementById('profile-stat-confirms');
      const uniqEl = document.getElementById('profile-stat-airports');
      if (repEl) repEl.textContent = String(repTotal);
      if (confEl) confEl.textContent = String(confTotal);
      if (uniqEl) uniqEl.textContent = String(uniqTotal);

      const contentEl = document.getElementById('profile-activity-content');
      if (!contentEl) return;
      const reports = Array.isArray(activity?.reports) ? activity.reports : [];
      const confirms = Array.isArray(activity?.confirmations) ? activity.confirmations : [];

      if (reports.length === 0 && confirms.length === 0) {
        contentEl.innerHTML = '<div class="profile-empty-note">No price reports or confirmations recorded yet. Click any airport on the map to confirm or report a fuel rate.</div>';
        return;
      }

      const renderRows = (items, kind) => items.map((item) => {
        const icao = escapeHtmlAttr(item.icao || '????');
        const tsIso = kind === 'report' ? item.created_iso : item.confirmed_iso;
        const tsLabel = escapeHtmlAttr(formatRelativeTime(tsIso) || tsIso || '');
        const priceStr = Number.isFinite(Number(item.price)) ? `$${Number(item.price).toFixed(2)}` : '—';
        const fuelMeta = escapeHtmlAttr(`${item.fuel_type || '100LL'} • ${item.service_type || 'Self-Serve'}${item.fbo_name ? ` • ${item.fbo_name}` : ''}`);
        return `
          <button type="button" class="profile-activity-row" data-jump-icao="${icao}">
            <span class="profile-activity-icao">${icao}</span>
            <span class="profile-activity-meta">
              <span class="profile-activity-price">${priceStr}</span>
              <span class="profile-activity-desc">${fuelMeta}</span>
            </span>
            <span class="profile-activity-time">${tsLabel}</span>
          </button>
        `;
      }).join('');

      let html = '';
      if (reports.length > 0) {
        html += `<div class="profile-section-heading">📝 Prices Reported (${repTotal})</div><div class="profile-activity-list">${renderRows(reports, 'report')}</div>`;
      }
      if (confirms.length > 0) {
        html += `<div class="profile-section-heading">👍 Prices Confirmed (${confTotal})</div><div class="profile-activity-list">${renderRows(confirms, 'confirm')}</div>`;
      }
      contentEl.innerHTML = html;
      contentEl.querySelectorAll('[data-jump-icao]').forEach((btn) => {
        btn.addEventListener('click', () => navigateToIcao(btn.getAttribute('data-jump-icao')));
      });
    };

    fetch('/api/account/profile', { credentials: 'same-origin' })
      .then((res) => res.json().catch(() => ({})))
      .then((data) => {
        if (data && data.status === 'ok') {
          if (data.user) {
            STATE.authUser = data.user;
            updateAuthNavButton();
            syncPriorityFuelFromAuthUser(true);
            const prefSelect = document.getElementById('profile-priority-fuel');
            if (prefSelect && data.user.priority_fuel) {
              prefSelect.value = data.user.priority_fuel;
            }
          }
          renderActivityList(data.activity);
        } else {
          const contentEl = document.getElementById('profile-activity-content');
          if (contentEl) contentEl.innerHTML = `<div class="profile-empty-note">${escapeHtmlAttr(data?.message || 'Unable to load profile activity.')}</div>`;
        }
      })
      .catch((err) => {
        const contentEl = document.getElementById('profile-activity-content');
        if (contentEl) contentEl.innerHTML = `<div class="profile-empty-note">Failed to load activity: ${escapeHtmlAttr(err.message)}</div>`;
      });

    panes.preferences?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const selectedPf = document.getElementById('profile-priority-fuel')?.value || '100LL';
      const btn = document.getElementById('btn-profile-save-prefs');
      if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Saving...</span>'; }
      setBanner('');
      try {
        const res = await fetch('/api/account/preferences', {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          credentials: 'same-origin',
          body: JSON.stringify({ priority_fuel: selectedPf })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setBanner(data.message || 'Unable to save preferences.', 'error');
          return;
        }
        if (data.user) {
          STATE.authUser = data.user;
        } else if (STATE.authUser) {
          STATE.authUser.priority_fuel = selectedPf;
        }
        const appliedPf = applyPriorityFuelSetting(
          (STATE.authUser && STATE.authUser.priority_fuel) || selectedPf,
          { refreshUI: true }
        );
        setBanner(`Priority fuel updated to ${appliedPf === 'none' ? 'Lowest Price (Any Avgas)' : appliedPf}.`, 'success');
        showToast(`⛽ Priority fuel set to ${appliedPf === 'none' ? 'Lowest Price' : appliedPf}`);
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        const b = document.getElementById('btn-profile-save-prefs');
        if (b) { b.disabled = false; b.innerHTML = '<span>💾 Save Preferences</span>'; }
      }
    });

    panes.password?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const currentPassword = document.getElementById('profile-pw-current')?.value || '';
      const newPassword = document.getElementById('profile-pw-new')?.value || '';
      const confirmPassword = document.getElementById('profile-pw-confirm')?.value || '';
      if (newPassword !== confirmPassword) {
        setBanner('New passwords do not match.', 'error');
        return;
      }
      const btn = document.getElementById('btn-profile-save-pw');
      if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Updating...</span>'; }
      setBanner('');
      try {
        const res = await fetch('/api/account/password', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          credentials: 'same-origin',
          body: JSON.stringify({ currentPassword, newPassword })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setBanner(data.message || 'Unable to update password.', 'error');
          return;
        }
        if (data.user) {
          STATE.authUser = data.user;
          syncPriorityFuelFromAuthUser(true);
        }
        panes.password.reset();
        setBanner(data.message || 'Password updated successfully.', 'success');
        showToast('✅ Password updated');
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        const b = document.getElementById('btn-profile-save-pw');
        if (b) { b.disabled = false; b.innerHTML = '<span>🔐 Update Password</span>'; }
      }
    });

    panes.delete?.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const confirmVal = (document.getElementById('profile-delete-confirm')?.value || '').trim();
      const currentPassword = document.getElementById('profile-delete-password')?.value || '';
      if (confirmVal.toUpperCase() !== 'DELETE') {
        setBanner('Type DELETE in the confirmation box to permanently delete your profile.', 'error');
        return;
      }
      const btn = document.getElementById('btn-profile-delete-account');
      if (btn) { btn.disabled = true; btn.innerHTML = '<span>⏳ Deleting...</span>'; }
      setBanner('');
      try {
        const res = await fetch('/api/account', {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
          credentials: 'same-origin',
          body: JSON.stringify({ confirm: confirmVal, currentPassword })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.status !== 'ok') {
          setBanner(data.message || 'Unable to delete account.', 'error');
          return;
        }
        STATE.authUser = null;
        updateAuthNavButton();
        syncPriorityFuelFromAuthUser(true);
        closeAuthModal();
        const hintEl = document.getElementById('pilot-report-auth-hint');
        if (hintEl) {
          hintEl.textContent = '🔒 Sign in with a verified account to submit price updates.';
        }
        showToast('Account permanently deleted.');
      } catch (err) {
        setBanner(`Network error: ${err.message}`, 'error');
      } finally {
        const b = document.getElementById('btn-profile-delete-account');
        if (b) { b.disabled = false; b.innerHTML = '<span>🗑️ Permanently Delete My Account</span>'; }
      }
    });

    document.getElementById('btn-auth-logout')?.addEventListener('click', async () => {
      try {
        await fetch('/api/auth/logout', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'X-Requested-With': 'XMLHttpRequest' }
        });
      } catch (_e) {}
      STATE.authUser = null;
      updateAuthNavButton();
      syncPriorityFuelFromAuthUser(true);
      closeAuthModal();
      const hintEl = document.getElementById('pilot-report-auth-hint');
      if (hintEl) {
        hintEl.textContent = '🔒 Sign in with a verified account to submit price updates.';
      }
      showToast('Signed out.');
    });
  }

  function setupAuthModal() {
    const btnAuth = document.getElementById('btn-auth-account');
    if (btnAuth) {
      btnAuth.addEventListener('click', () => {
        openAuthModal();
      });
    }
    updateAuthNavButton();
  }

  // --- Load Latest Fuel Prices / Data Source Modal ---
  function setupDataSourceModal() {
    const btnLoadPrices = document.getElementById('btn-load-prices');
    const modalBackdrop = document.getElementById('data-source-modal-backdrop');
    if (!btnLoadPrices || !modalBackdrop) return;

    btnLoadPrices.addEventListener('click', () => {
      openDataSourceModal();
    });
  }

  function openDataSourceModal() {
    if (typeof window.closeAllMobileDrawers === 'function') {
      window.closeAllMobileDrawers();
    }
    const modalBackdrop = document.getElementById('data-source-modal-backdrop');
    if (!modalBackdrop) return;

    modalBackdrop.innerHTML = `
      <div class="modal-card" style="max-width: 540px;">
        <div class="modal-header">
          <div class="modal-title-wrap">
            <h2>⛭ Settings & Data Status</h2>
            <div class="modal-subtitle">Authoritative aviation directory, automated fuel feeds & export</div>
          </div>
          <button class="modal-close-btn" id="ds-modal-close">&times;</button>
        </div>
        <div class="modal-body">
          <!-- Card 1: FAA 28-Day NASR Directory -->
          <div class="fbo-card" style="background: rgba(16, 185, 129, 0.12); border: 1.5px solid rgba(16, 185, 129, 0.50); box-shadow: 0 0 14px rgba(16, 185, 129, 0.12);">
            <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 6px; flex-wrap: wrap;">
              <h4 style="color: #fff; font-size: 0.95rem; margin: 0;">🛫 FAA 28-Day NASR Directory</h4>
              <span class="badge-recommended" style="background: #059669; border-color: #34d399;">AUTO-SYNCED</span>
            </div>
            <p style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 8px; line-height: 1.4;">
              Airport locations, tower status, runways, elevations, and civil VHF frequencies sync automatically from the official FAA 28-day NASR AIRAC cycle.
            </p>
            <div id="faa-nasr-status-line" style="font-size: 0.73rem; color: #a7f3d0; font-family: var(--font-mono);">
              Checking FAA 28-day cycle status...
            </div>
          </div>

          <!-- Card 2: Automated Fuel Prices & Pilot Reports -->
          <div class="fbo-card" style="background: rgba(2, 132, 199, 0.14); border: 1.5px solid rgba(56, 189, 248, 0.50); box-shadow: 0 0 14px rgba(2, 132, 199, 0.12);">
            <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 6px; flex-wrap: wrap;">
              <h4 style="color: #fff; font-size: 0.95rem; margin: 0;">⛽ Automated Fuel Prices & Pilot Reports</h4>
              <span class="badge-recommended">LIVE FEED</span>
            </div>
            <p style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 8px; line-height: 1.4;">
              Fuel prices refresh automatically in the background via regional feed updates and direct pilot price confirmations/reports on this site. Quotes older than 30 days are shown muted until refreshed.
            </p>
            <div id="fuel-feed-status-line" style="font-size: 0.73rem; color: var(--accent-cyan); font-family: var(--font-mono);">
              Checking background fuel feed status...
            </div>
          </div>

          <!-- Card 3: Export Current Filtered Radius -->
          <div class="fbo-card">
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px;">
              <div>
                <h4 style="color: #fff; font-size: 0.95rem; margin-bottom: 4px;">💾 Export Current Radius (${STATE.airportsInRadius.length} Airports)</h4>
                <p style="font-size: 0.76rem; color: var(--text-muted); margin: 0;">Download ranked fuel prices in your active radar as CSV or JSON.</p>
              </div>
              <div style="display: flex; gap: 6px; flex-shrink: 0;">
                <button class="btn-hud" id="btn-export-csv">CSV</button>
                <button class="btn-hud" id="btn-export-json">JSON</button>
              </div>
            </div>
          </div>
        </div>
        <div class="modal-footer" style="justify-content: flex-end;">
          <button class="btn-hud" id="ds-modal-done">Close</button>
        </div>
      </div>
    `;

    modalBackdrop.classList.add('open');

    const closeDs = () => modalBackdrop.classList.remove('open');
    document.getElementById('ds-modal-close').addEventListener('click', closeDs);
    document.getElementById('ds-modal-done').addEventListener('click', closeDs);
    modalBackdrop.onclick = function (e) {
      if (e.target === modalBackdrop) closeDs();
    };

    const nasrLine = document.getElementById('faa-nasr-status-line');
    const fuelLine = document.getElementById('fuel-feed-status-line');

    fetch('/api/ourairports/status')
      .then(r => r.json())
      .then(data => {
        if (!nasrLine || !data || data.status !== 'ok') return;
        const cycleLabel = data.nasr_effective_date || 'Offline bundle';
        const countLabel = data.total_airports ? `${data.total_airports.toLocaleString()} US Public Airports` : '';
        const checkHrs = data.nasr_check_interval_hours ? `Auto-checks every ${Math.round(data.nasr_check_interval_hours)}h` : 'Auto-checks daily';
        nasrLine.innerText = [
          `AIRAC Cycle: ${cycleLabel}`,
          countLabel,
          checkHrs
        ].filter(Boolean).join(' • ');
      })
      .catch(() => {
        if (nasrLine) nasrLine.innerText = 'FAA NASR catalog active';
      });

    fetch('/api/airnav/health')
      .then(r => r.json())
      .then(data => {
        if (!fuelLine || !data || data.status !== 'ok') return;
        const cachedCount = data.cached_airports !== undefined ? `${Number(data.cached_airports).toLocaleString()} cached airports` : '';
        const warmer = data.warmer || {};
        const intervalMin = warmer.interval_seconds ? Math.round(warmer.interval_seconds / 60) : 10;
        const cadence = warmer.enabled !== false ? `Background refresh every ~${intervalMin} min (randomized)` : 'Background warmer paused';
        fuelLine.innerText = [cachedCount, cadence].filter(Boolean).join(' • ');
      })
      .catch(() => {
        if (fuelLine) fuelLine.innerText = 'Automated regional fuel feed active';
      });

    document.getElementById('btn-export-csv').addEventListener('click', () => {
      exportRadiusCSV();
    });

    document.getElementById('btn-export-json').addEventListener('click', () => {
      exportRadiusJSON();
    });
  }

  function csvSafeCell(val) {
    let s = String(val ?? '');
    if (/^[=+\-@\t\r]/.test(s)) {
      s = "'" + s;
    }
    return `"${s.replace(/"/g, '""')}"`;
  }

  function exportRadiusCSV() {
    let csv = 'ICAO,FAA,Name,City,State,Lat,Lon,Distance_Miles,Fuel_Type,Service,Price_Per_Gal,FBO\n';
    STATE.airportsInRadius.forEach(a => {
      const priceVal = a.hasFuel ? a.effectiveFuel.price.toFixed(2) : 'Unreported';
      const fuelType = a.hasFuel ? (a.effectiveFuel.type || 'N/A') : 'N/A';
      const service = a.hasFuel ? (a.effectiveFuel.service || 'N/A') : 'N/A';
      const fbo = a.hasFuel ? (a.effectiveFuel.fboName || 'N/A') : 'N/A';
      csv += `${csvSafeCell(a.icao)},${csvSafeCell(a.faa || '')},${csvSafeCell(a.name || '')},${csvSafeCell(a.city || '')},${csvSafeCell(a.state || '')},${Number(a.lat)},${Number(a.lon)},${a.distanceMiles.toFixed(1)},${csvSafeCell(fuelType)},${csvSafeCell(service)},${priceVal},${csvSafeCell(fbo)}\n`;
    });
    downloadBlob(csv, `aerofuel_radius_${STATE.radiusValue}${STATE.radiusUnit}.csv`, 'text/csv');
  }

  function exportRadiusJSON() {
    const data = JSON.stringify(STATE.airportsInRadius, null, 2);
    downloadBlob(data, `aerofuel_radius_${STATE.radiusValue}${STATE.radiusUnit}.json`, 'application/json');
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

  // --- Toast Notification Helper ---
  function showToast(msg) {
    const container = document.getElementById('toast-container');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = 'hud-toast';
    toast.innerText = msg;
    container.appendChild(toast);
    setTimeout(() => {
      toast.style.opacity = '0';
      toast.style.transform = 'translateX(100%)';
      toast.style.transition = 'all 0.3s ease';
      setTimeout(() => toast.remove(), 300);
    }, 3200);
  }

  // --- Mobile Drawer Architecture & Floating Navigation Bar ---
  function setupMobileInterface() {
    const backdrop = document.getElementById('mobile-drawer-backdrop');
    const btnRadar = document.getElementById('mobile-btn-radar');
    const btnControls = document.getElementById('mobile-btn-controls');
    const btnFilters = document.getElementById('mobile-btn-filters');
    const btnAirports = document.getElementById('mobile-btn-airports');
    const btnLegend = document.getElementById('mobile-btn-legend');

    const topNav = document.getElementById('top-nav');
    const mapWrapper = document.getElementById('map-wrapper');
    const navControls = document.getElementById('nav-controls');
    const radiusHud = document.getElementById('radius-control-hud');
    const sidebar = document.getElementById('radar-sidebar');
    const legendHud = document.getElementById('fuel-legend-hud');

    const closeFilters = document.getElementById('btn-close-mobile-filters');
    const closeRadius = document.getElementById('btn-close-mobile-radius');
    const closeSidebar = document.getElementById('btn-close-mobile-sidebar');

    function syncNavControlsPlacement() {
      if (window.innerWidth <= 860) {
        if (navControls && mapWrapper && navControls.parentElement !== mapWrapper) {
          navControls.classList.add('mobile-drawer');
          mapWrapper.appendChild(navControls);
        }
      } else {
        if (navControls && topNav && navControls.parentElement !== topNav) {
          navControls.classList.remove('mobile-drawer', 'mobile-open');
          topNav.appendChild(navControls);
        }
      }
    }

    syncNavControlsPlacement();

    function closeAllDrawers() {
      if (radiusHud) radiusHud.classList.remove('mobile-open');
      if (navControls) navControls.classList.remove('mobile-open');
      if (sidebar) sidebar.classList.remove('mobile-open');
      if (legendHud) legendHud.classList.remove('mobile-open');
      if (backdrop) backdrop.classList.remove('active');

      [btnControls, btnFilters, btnAirports, btnLegend].forEach(b => {
        if (b) b.classList.remove('active-tab');
      });
    }

    window.closeAllMobileDrawers = closeAllDrawers;

    function toggleDrawer(targetDrawer, triggerBtn) {
      if (!targetDrawer) return;
      syncNavControlsPlacement();
      const isOpen = targetDrawer.classList.contains('mobile-open');
      closeAllDrawers();

      if (!isOpen) {
        targetDrawer.classList.add('mobile-open');
        if (triggerBtn) triggerBtn.classList.add('active-tab');
        if (backdrop && targetDrawer !== legendHud) {
          backdrop.classList.add('active');
        }
      }
    }

    if (btnRadar) {
      btnRadar.addEventListener('click', (e) => {
        e.stopPropagation();
        setRadarEnabled(!STATE.radarEnabled);
      });
    }

    if (btnControls) {
      btnControls.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleDrawer(radiusHud, btnControls);
      });
    }

    if (btnFilters) {
      btnFilters.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleDrawer(navControls, btnFilters);
      });
    }

    if (btnAirports) {
      btnAirports.addEventListener('click', (e) => {
        e.stopPropagation();
        if (sidebar) {
          sidebar.classList.remove('minimized', 'collapsed');
        }
        toggleDrawer(sidebar, btnAirports);
      });
    }

    if (btnLegend) {
      btnLegend.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleDrawer(legendHud, btnLegend);
      });
    }

    [closeFilters, closeRadius, closeSidebar].forEach(btn => {
      if (btn) {
        btn.addEventListener('click', (e) => {
          e.stopPropagation();
          closeAllDrawers();
        });
      }
    });

    if (backdrop) {
      backdrop.addEventListener('click', () => {
        closeAllDrawers();
      });
    }

    const airportsList = document.getElementById('radar-airports-list');
    if (airportsList) {
      airportsList.addEventListener('click', (e) => {
        const card = e.target.closest('.airport-card');
        if (card && window.innerWidth <= 860) {
          setTimeout(closeAllDrawers, 180);
        }
      });
    }

    if (map) {
      map.on('click', () => {
        if (window.innerWidth <= 860) {
          closeAllDrawers();
        }
      });
    }

    window.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && window.innerWidth <= 860) {
        closeAllDrawers();
      }
    });

    window.addEventListener('resize', () => {
      syncNavControlsPlacement();
      if (window.innerWidth > 860) {
        closeAllDrawers();
      }
    });
  }

  // --- Event Setup for Filters & Controls ---
  function setupControls() {
    setupMobileInterface();

    // Radius Slider
    const slider = document.getElementById('radius-slider');
    if (slider) {
      slider.addEventListener('input', function () {
        STATE.radiusValue = parseInt(this.value, 10);
        updateUIControls();
        recalculateRadiusAirports();
      });
    }

    // Radius Preset Chips
    document.querySelectorAll('.chip-btn').forEach(btn => {
      btn.addEventListener('click', function () {
        STATE.radiusValue = parseInt(this.getAttribute('data-val'), 10);
        updateUIControls();
        recalculateRadiusAirports();
      });
    });

    // Unit Toggle Buttons
    document.querySelectorAll('.unit-btn').forEach(btn => {
      btn.addEventListener('click', function () {
        STATE.radiusUnit = this.getAttribute('data-unit');
        updateUIControls();
        updateOriginUI();
        recalculateRadiusAirports();
        renderAllAirportMarkers();
      });
    });

    // Radar Power Toggle Button
    const btnRadarPower = document.getElementById('btn-radar-power');
    if (btnRadarPower) {
      btnRadarPower.addEventListener('click', function () {
        setRadarEnabled(!STATE.radarEnabled);
      });
    }

    // Dynamic Airport Hover Power Toggle Button
    const btnHoverPower = document.getElementById('btn-hover-power');
    if (btnHoverPower) {
      btnHoverPower.addEventListener('click', function () {
        setHoverInfoEnabled(!STATE.hoverInfoEnabled);
      });
    }

    // Lock / Free Scan Toggle Button
    const btnLock = document.getElementById('btn-lock-toggle');
    if (btnLock) {
      btnLock.addEventListener('click', function () {
        STATE.isLocked = !STATE.isLocked;
        this.blur();
        updateUIControls();
        recalculateRadiusAirports();
        showToast(STATE.isLocked ? '📍 Radar anchored at current position' : '📡 Free Scan ON — press Space to anchor');
      });
    }

    // Snap Radar Back to Starting Airport Button
    const btnSnapOrigin = document.getElementById('btn-snap-origin');
    if (btnSnapOrigin) {
      btnSnapOrigin.addEventListener('click', function () {
        if (!STATE.originAirport) return;
        const lat = STATE.originAirport.lat;
        const lon = STATE.originAirport.lon;
        const ident = STATE.originAirport.faa || STATE.originAirport.icao;
        STATE.circleCenter = { lat, lng: lon };
        STATE.isLocked = true;
        updateCirclePosition(lat, lon);
        updateUIControls();
        recalculateRadiusAirports();
        if (map) {
          map.flyTo([lat, lon], Math.max(map.getZoom(), 9), { duration: 0.7 });
        }
        showToast(`🎯 Radar anchored on ${ident}`);
      });
    }

    // Fuel Type Filter Select
    const fuelSelect = document.getElementById('fuel-type-select');
    if (fuelSelect) {
      fuelSelect.addEventListener('change', function () {
        STATE.selectedFuelType = this.value;
        renderAllAirportMarkers();
      });
    }

    // Price Tier / Quantile Filter Select
    const priceTierSelect = document.getElementById('price-tier-select');
    if (priceTierSelect) {
      priceTierSelect.addEventListener('change', function () {
        setPriceTierFilter(this.value);
      });
    }

    // Service Filter Select
    const serviceSelect = document.getElementById('service-type-select');
    if (serviceSelect) {
      serviceSelect.addEventListener('change', function () {
        STATE.selectedService = this.value;
        renderAllAirportMarkers();
      });
    }

    // Quote Freshness / Staleness Filter Select
    const freshnessSelect = document.getElementById('freshness-select');
    if (freshnessSelect) {
      freshnessSelect.addEventListener('change', function () {
        const parsed = parseInt(this.value, 10);
        STATE.selectedMaxAgeDays = isNaN(parsed) || parsed < 0 ? 0 : parsed;
        renderAllAirportMarkers();
      });
    }

    // Sidebar Minimizable & Expandable Toggle
    const sidebar = document.getElementById('radar-sidebar');
    const sidebarHeaderToggle = document.getElementById('sidebar-header-toggle');
    const sidebarToggle = document.getElementById('sidebar-toggle-btn');

    function toggleSidebarMinimize(e) {
      if (e && e.target && e.target.tagName === 'BUTTON' && e.target.id !== 'sidebar-toggle-btn') {
        return;
      }
      if (!sidebar) return;

      sidebarAutoCollapsedForRadar = false;
      const isCurrentlyMinimized = sidebar.classList.contains('minimized') || sidebar.classList.contains('collapsed');
      setRadarSidebarCollapsed(!isCurrentlyMinimized);
    }

    if (sidebarHeaderToggle) {
      sidebarHeaderToggle.addEventListener('click', toggleSidebarMinimize);
    }
    if (sidebarToggle) {
      sidebarToggle.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleSidebarMinimize(e);
      });
    }
  }

  // --- Data Fetching ---
  async function loadFuelData() {
    // 1. Fetch public airport directory from /api/airports (assembled in real-time from OurAirports CSVs)
    try {
      const url = '/api/airports';
      const res = await fetch(url);
      if (res.ok) {
        const data = await res.json();
        STATE.airports = data.airports || (Array.isArray(data) ? data : []);
        STATE.airportsMap.clear();
        STATE.airports.forEach(a => {
          const cleanIcao = (a.icao || '').toUpperCase().trim();
          const cleanFaa = (a.faa || '').toUpperCase().trim();
          if (cleanIcao) STATE.airportsMap.set(cleanIcao, a);
          if (cleanFaa && cleanFaa !== cleanIcao) STATE.airportsMap.set(cleanFaa, a);
          if (cleanIcao && cleanIcao.startsWith('K') && cleanIcao.length === 4) {
            const faaFromIcao = cleanIcao.slice(1);
            if (!STATE.airportsMap.has(faaFromIcao)) {
              STATE.airportsMap.set(faaFromIcao, a);
            }
          }

          // Hydrate server-cached fuel data from .airnav_cache into session state
          if ((a.fbos && a.fbos.length > 0) || (a.best_price !== null && a.best_price !== undefined) || a.fetched_at) {
            if (cleanIcao) STATE.fetchedAirports.add(cleanIcao);
            if (cleanFaa) STATE.fetchedAirports.add(cleanFaa);

            if (cleanIcao) {
              if (!STATE.customPrices[cleanIcao]) STATE.customPrices[cleanIcao] = {};
              if (a.fetched_at) STATE.customPrices[cleanIcao].fetched_at = a.fetched_at;
            }
            if (cleanFaa) {
              if (!STATE.customPrices[cleanFaa]) STATE.customPrices[cleanFaa] = {};
              if (a.fetched_at) STATE.customPrices[cleanFaa].fetched_at = a.fetched_at;
            }

            if (a.fbos && a.fbos.length > 0) {
              for (let f = 0; f < a.fbos.length; f++) {
                const fbo = a.fbos[f];
                for (const [fkey, fval] of Object.entries(fbo.fuels || {})) {
                  if (fval && fval.price !== undefined) {
                    if (cleanIcao) STATE.customPrices[cleanIcao][fkey] = fval.price;
                    if (cleanFaa) STATE.customPrices[cleanFaa][fkey] = fval.price;
                  }
                }
              }
            }
          }
        });
        STATE.lastUpdated = data.last_synced_human || data.updated_at || new Date().toISOString();
        STATE.dataSource = data.source || STATE.dataSource;
      }
    } catch (err) {
      console.warn('Could not fetch /api/airports:', err);
    }

    // 2. Apply client-side persisted airport updates from localStorage
    applyPersistedAirportsFromStorage();

    // 3. Apply persisted origin airport reference from localStorage
    applyPersistedOriginAirportFromStorage();
  }

  // --- Floating Fuel Price Color Legend HUD ---
  const LEGEND_COLLAPSED_STORAGE_KEY = 'AEROFUEL_LEGEND_COLLAPSED';

  function initLegendHUD() {
    const legendHud = document.getElementById('fuel-legend-hud');
    const headerToggle = document.getElementById('legend-header-toggle');
    const toggleBtn = document.getElementById('legend-toggle-btn');
    if (!legendHud) return;

    try {
      const isCollapsed = localStorage.getItem(LEGEND_COLLAPSED_STORAGE_KEY) === 'true';
      if (isCollapsed) {
        legendHud.classList.add('collapsed');
      }
    } catch (e) {}

    const toggleCollapse = (e) => {
      if (e) e.stopPropagation();
      legendHud.classList.toggle('collapsed');
      const isNowCollapsed = legendHud.classList.contains('collapsed');
      try {
        localStorage.setItem(LEGEND_COLLAPSED_STORAGE_KEY, isNowCollapsed ? 'true' : 'false');
      } catch (e) {}
    };

    if (headerToggle) {
      headerToggle.addEventListener('click', toggleCollapse);
    }
    if (toggleBtn) {
      toggleBtn.addEventListener('click', toggleCollapse);
    }

    // Interactive click on tier rows to filter by that quantile (or toggle back to all)
    document.querySelectorAll('.legend-tier-row').forEach(row => {
      row.addEventListener('click', function (e) {
        e.stopPropagation();
        const tier = this.getAttribute('data-tier');
        if (!tier) return;
        if (STATE.selectedPriceTier === tier) {
          setPriceTierFilter('all');
        } else {
          setPriceTierFilter(tier);
        }
      });
    });

    updateLegendUI();
  }

  function setPriceTierFilter(tier, notify = true) {
    STATE.selectedPriceTier = tier || 'all';
    const priceTierSelect = document.getElementById('price-tier-select');
    if (priceTierSelect && priceTierSelect.value !== STATE.selectedPriceTier) {
      priceTierSelect.value = STATE.selectedPriceTier;
    }
    updatePriceTierSelectStyle();
    renderAllAirportMarkers();

    if (notify) {
      const labels = {
        'all': 'Showing all price tiers',
        'ultra-cheap': 'Filtered: Lowest 20% (Ultra-Cheap) 🟢',
        'budget': 'Filtered: 20%–40% (Budget) 🔵',
        'avg': 'Filtered: 40%–60% (Moderate) 🔷',
        'high': 'Filtered: 60%–80% (High) 🟠',
        'exp': 'Filtered: Top 20% (Expensive) 🔴',
        'priced-only': 'Filtered: All priced airports ⛽',
        'stale': 'Filtered: Outdated (>30d) quotes 🕒',
        'unpriced': 'Filtered: Unsearched / No price ⚪',
        'no-fuel': 'Filtered: Confirmed no commercial fuel'
      };
      if (labels[STATE.selectedPriceTier]) {
        showToast(`🏷️ ${labels[STATE.selectedPriceTier]}`);
      }
    }
  }

  function updatePriceTierSelectStyle() {
    const priceTierSelect = document.getElementById('price-tier-select');
    const tier = STATE.selectedPriceTier || 'all';
    if (priceTierSelect) {
      priceTierSelect.className = 'hud-select';
      if (tier !== 'all') {
        priceTierSelect.classList.add(`tier-active-${tier}`);
      }
    }

    // Update active highlight on legend HUD rows
    document.querySelectorAll('.legend-tier-row').forEach(row => {
      if (row.getAttribute('data-tier') === tier) {
        row.classList.add('active-tier');
      } else {
        row.classList.remove('active-tier');
      }
    });
  }

  function formatLegendRange(low, high) {
    if (high <= low) {
      return `$${high.toFixed(2)}`;
    }
    const start = low + 0.01;
    if (start >= high) {
      return `$${high.toFixed(2)}`;
    }
    return `$${start.toFixed(2)}–$${high.toFixed(2)}`;
  }

  function updateLegendUI() {
    const elUltra = document.getElementById('legend-range-ultra-cheap');
    const elBudget = document.getElementById('legend-range-budget');
    const elAvg = document.getElementById('legend-range-avg');
    const elHigh = document.getElementById('legend-range-high');
    const elExp = document.getElementById('legend-range-exp');

    const p20 = STATE.p20 ?? 5.20;
    const p40 = STATE.p40 ?? 5.80;
    const p60 = STATE.p60 ?? 6.40;
    const p80 = STATE.p80 ?? 7.00;

    const strUltra = `≤ $${p20.toFixed(2)}`;
    const strBudget = p20 === p80 ? `$${p20.toFixed(2)}` : formatLegendRange(p20, p40);
    const strAvg = p20 === p80 ? `$${p20.toFixed(2)}` : formatLegendRange(p40, p60);
    const strHigh = p20 === p80 ? `$${p20.toFixed(2)}` : formatLegendRange(p60, p80);
    const strExp = `> $${p80.toFixed(2)}`;

    if (elUltra) elUltra.innerText = strUltra;
    if (elBudget) elBudget.innerText = strBudget;
    if (elAvg) elAvg.innerText = strAvg;
    if (elHigh) elHigh.innerText = strHigh;
    if (elExp) elExp.innerText = strExp;

    // Calculate total airports with fuel reported and per-tier counts
    let totalFuelReported = 0;
    const tierCounts = {
      'ultra-cheap': 0,
      'budget': 0,
      'avg': 0,
      'high': 0,
      'exp': 0,
      'stale': 0,
      'no-fuel': 0,
      'unpriced': 0
    };

    if (STATE.airports && STATE.airports.length > 0) {
      for (let i = 0; i < STATE.airports.length; i++) {
        const apt = STATE.airports[i];
        const fuelInfo = getEffectiveFuelInfo(apt);
        const isFetched = hasFetchedPrice(apt);

        if (fuelInfo && typeof fuelInfo.price === 'number' && !isNaN(fuelInfo.price)) {
          totalFuelReported++;
          if (isAirportQuoteStale(apt, fuelInfo)) {
            tierCounts['stale']++;
          } else {
            const tInfo = getFuelTierInfo(fuelInfo.price);
            if (tInfo && tierCounts[tInfo.tier] !== undefined) {
              tierCounts[tInfo.tier]++;
            }
          }
        } else if (isFetched) {
          tierCounts['no-fuel']++;
        } else {
          tierCounts['unpriced']++;
        }
      }
    }

    // Update Top Header Bar Stat
    const headerFuelCountEl = document.getElementById('header-fuel-count');
    if (headerFuelCountEl) {
      headerFuelCountEl.textContent = totalFuelReported.toLocaleString();
    }

    // Update Per-Tier Counts in Legend HUD
    const countUltra = document.getElementById('legend-count-ultra-cheap');
    const countBudget = document.getElementById('legend-count-budget');
    const countAvg = document.getElementById('legend-count-avg');
    const countHigh = document.getElementById('legend-count-high');
    const countExp = document.getElementById('legend-count-exp');
    const countStale = document.getElementById('legend-count-stale');
    const countNoFuel = document.getElementById('legend-count-no-fuel');
    const countUnpriced = document.getElementById('legend-count-unpriced');

    if (countUltra) countUltra.innerText = `(${tierCounts['ultra-cheap'].toLocaleString()})`;
    if (countBudget) countBudget.innerText = `(${tierCounts['budget'].toLocaleString()})`;
    if (countAvg) countAvg.innerText = `(${tierCounts['avg'].toLocaleString()})`;
    if (countHigh) countHigh.innerText = `(${tierCounts['high'].toLocaleString()})`;
    if (countExp) countExp.innerText = `(${tierCounts['exp'].toLocaleString()})`;
    if (countStale) countStale.innerText = `(${tierCounts['stale'].toLocaleString()})`;
    if (countNoFuel) countNoFuel.innerText = `(${tierCounts['no-fuel'].toLocaleString()})`;
    if (countUnpriced) countUnpriced.innerText = `(${tierCounts['unpriced'].toLocaleString()})`;

    // Update options in #price-tier-select dropdown dynamically
    const priceTierSelect = document.getElementById('price-tier-select');
    if (priceTierSelect) {
      const optUltra = priceTierSelect.querySelector('option[value="ultra-cheap"]');
      const optBudget = priceTierSelect.querySelector('option[value="budget"]');
      const optAvg = priceTierSelect.querySelector('option[value="avg"]');
      const optHigh = priceTierSelect.querySelector('option[value="high"]');
      const optExp = priceTierSelect.querySelector('option[value="exp"]');

      if (optUltra) optUltra.textContent = `🟢 Lowest 20% (${strUltra})`;
      if (optBudget) optBudget.textContent = `🔵 20%–40% (${strBudget})`;
      if (optAvg) optAvg.textContent = `🔷 40%–60% (${strAvg})`;
      if (optHigh) optHigh.textContent = `🟠 60%–80% (${strHigh})`;
      if (optExp) optExp.textContent = `🔴 Top 20% (${strExp})`;
    }

    updatePriceTierSelectStyle();
  }

  // --- App Initialization ---
  async function init() {
    try {
      initMap();
    } catch (e) {
      console.error('Error initializing map:', e);
    }
    try {
      setupControls();
    } catch (e) {
      console.error('Error setting up controls:', e);
    }
    try {
      setupSearch();
      setupOriginSearch();
      setupDestinationSearch();
      setupRoutePlanner();
      setupDataSourceModal();
      setupAuthModal();
      initLegendHUD();
      loadAuthStatus();
    } catch (e) {
      console.error('Error setting up UI components:', e);
    }

    try {
      await loadFuelData();
    } catch (e) {
      console.error('Error loading fuel data:', e);
    }

    try {
      buildSpatialGridIndex();
      renderAllAirportMarkers();
      updateUIControls();
      updateOriginUI();
      updateDestinationUI();
    } catch (e) {
      console.error('Error rendering airport data:', e);
    }

    // Global Click Delegation for Popup Buttons
    document.addEventListener('click', function (e) {
      const btnDetails = e.target.closest('.btn-popup-open-details');
      if (btnDetails) {
        e.preventDefault();
        e.stopPropagation();
        const icao = btnDetails.getAttribute('data-icao');
        const cleanIcao = (icao || '').toUpperCase().trim();
        const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
        if (targetApt) {
          openAirportModal(targetApt, false);
        }
        return;
      }

      const btnRefresh = e.target.closest('.btn-popup-refresh');
      if (btnRefresh) {
        e.preventDefault();
        e.stopPropagation();
        const icao = btnRefresh.getAttribute('data-icao');
        const cleanIcao = (icao || '').toUpperCase().trim();
        const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
        if (targetApt) {
          fetchAirportFuelAndHighlight(targetApt, true);
        }
        return;
      }

      const btnOrigin = e.target.closest('.btn-popup-set-origin');
      if (btnOrigin) {
        e.preventDefault();
        e.stopPropagation();
        const icao = btnOrigin.getAttribute('data-icao');
        const cleanIcao = (icao || '').toUpperCase().trim();
        const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
        if (targetApt) {
          setOriginAirport(targetApt);
        }
        return;
      }

      const btnConfirm = e.target.closest('.btn-popup-confirm-price');
      if (btnConfirm) {
        e.preventDefault();
        e.stopPropagation();
        const icao = btnConfirm.getAttribute('data-icao');
        const cleanIcao = (icao || '').toUpperCase().trim();
        const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
        if (targetApt) {
          confirmAirportPrice(targetApt, getEffectiveFuelInfo(targetApt), btnConfirm);
        }
        return;
      }

      const btnFav = e.target.closest('.btn-popup-favorite');
      if (btnFav) {
        e.preventDefault();
        e.stopPropagation();
        const icao = btnFav.getAttribute('data-icao');
        const cleanIcao = (icao || '').toUpperCase().trim();
        const targetApt = STATE.airportsMap.get(cleanIcao) || STATE.airportsMap.get('K' + cleanIcao) || STATE.airports.find(a => (a.icao && a.icao.toUpperCase().trim() === cleanIcao) || (a.faa && a.faa.toUpperCase().trim() === cleanIcao));
        if (targetApt) {
          toggleFavoriteAirport(targetApt);
        }
      }
    });

    // Expose global interface for testing and external integrations
    window.AeroFuelApp = {
      openModalForIcao: (icao) => {
        const cleanIcao = (icao || '').toUpperCase().trim();
        const apt = STATE.airportsMap.get(cleanIcao);
        if (apt) openAirportModal(apt, false);
      },
      fetchAirport: fetchAirportFuelAndHighlight,
      openPopup: openAirportPopup,
      flyToAirportForPopup: flyToAirportForPopup,
      getPopupCenteredLatLng: getPopupCenteredLatLng,
      centerActivePopupInView: centerActivePopupInView,
      getActivePopupIcao: () => STATE.activePopupIcao,
      getActiveAirportPopup: () => activeAirportPopup,
      isolatePopupEvents: isolatePopupEvents,
      handlePopupButtonClick: handlePopupButtonClick,
      closeModal: closeModal,
      recalculateRadiusAirports: recalculateRadiusAirports,
      generateAirportPopupHtml: generateAirportPopupHtml,
      formatRelativeTime: formatRelativeTime,
      formatDurationHuman: formatDurationHuman,
      setOriginAirport: setOriginAirport,
      clearOriginAirport: clearOriginAirport,
      getOriginAirport: () => STATE.originAirport,
      setDestinationAirport: setDestinationAirport,
      clearDestinationAirport: clearDestinationAirport,
      getDestinationAirport: () => STATE.destinationAirport,
      planFuelRoute: planFuelRoute,
      clearFuelRoute: clearFuelRoute,
      getRouteStopInfo: getRouteStopInfo,
      getOriginDistanceInfo: getOriginDistanceInfo,
      calculateTripFuelCost: calculateTripFuelCost,
      getOriginVectorLine: () => originVectorLine,
      getOriginVectorLabel: () => originVectorLabel,
      updateOriginVectorLine: updateOriginVectorLine,
      getBadgeHtml: getBadgeHtml,
      findAirportNearPoint: findAirportNearPoint,
      attachMarkerDomListeners: attachMarkerDomListeners,
      getMarkerTierClass: getMarkerTierClass,
      getFuelTierInfo: getFuelTierInfo,
      updatePricePercentiles: updatePricePercentiles,
      updateLegendUI: updateLegendUI,
      initLegendHUD: initLegendHUD,
      setRadarEnabled: setRadarEnabled,
      setRadarSidebarCollapsed: setRadarSidebarCollapsed,
      isRadarEnabled: () => STATE.radarEnabled,
      setHoverInfoEnabled: setHoverInfoEnabled,
      isHoverInfoEnabled: () => STATE.hoverInfoEnabled,
      getHoveredAirportIcao: () => hoveredAirportIcao,
      handleRadarOffHover: handleRadarOffHover,
      clearRadarOffHoverMarker: clearRadarOffHoverMarker,
      scheduleRadarOffHoverFade: scheduleRadarOffHoverFade,
      cancelRadarOffHoverFade: cancelRadarOffHoverFade,
      getNiceScaleNumber: getNiceScaleNumber,
      calculateMetersPerPixel: (lat, zoom) => (40075016.68557849 * Math.cos(lat * Math.PI / 180)) / (256 * Math.pow(2, zoom)),
      getMap: () => map,
      getRadiusCircle: () => radiusCircle,
      getCenterReticle: () => centerReticleMarker,
      getRadiusResizeMarker: () => radiusResizeMarker,
      toggleFavoriteAirport: toggleFavoriteAirport,
      confirmAirportPrice: confirmAirportPrice,
      getAirportQuoteAgeDays: getAirportQuoteAgeDays,
      isNexradEnabled: () => isNexradEnabled,
      openAuthModal: openAuthModal,
      closeAuthModal: closeAuthModal,
      loadAuthStatus: loadAuthStatus,
      getState: () => STATE
    };

    // Welcome Toast
    setTimeout(() => {
      showToast('✈️ Click map or drag crosshair to move radar • Drag ring handle to resize • Press Space to toggle Free Scan');
    }, 600);
  }

  // Start app on DOM ready
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
