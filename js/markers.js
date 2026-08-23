/**
 * markers.js - Interactive airport marker generation, price badges, smart decluttering, and popups.
 */

import { CONFIG, STATE } from "./config.js";
import { haversineDistance, querySpatialGrid, getOriginDistanceInfo } from "./spatial.js";
import { formatPrice, formatDist, formatRelativeTime, getPriceTier, extractBestPrice, hasFetchedPrice } from "./utils.js";
import { map, setActiveAirportPopup } from "./map.js";

export const airportMarkersMap = new Map();

/**
 * Creates custom HTML marker icon for an airport.
 */
export function createAirportIcon(apt, isBestPrice = false) {
  const price = extractBestPrice(apt);
  const tier = getPriceTier(price);
  const isOrigin = STATE.originAirport && (STATE.originAirport.icao === apt.icao || STATE.originAirport.faa === apt.faa);
  const isDest = STATE.destinationAirport && (STATE.destinationAirport.icao === apt.icao || STATE.destinationAirport.faa === apt.faa);

  let badgeClass = `airport-badge tier-${tier}`;
  if (isBestPrice) badgeClass += " is-lowest-price";
  if (isOrigin) badgeClass += " is-origin-airport";
  if (isDest) badgeClass += " is-dest-airport";

  const ident = apt.icao || apt.faa || "APT";
  const priceFormatted = formatPrice(price);

  let iconHtml = `
    <div class="${badgeClass}" data-icao="${apt.icao}">
      ${isOrigin ? `<span class="badge-role-tag">🛫 ORIGIN</span>` : ""}
      ${isDest ? `<span class="badge-role-tag" style="background:#10b981;">🛬 DEST</span>` : ""}
      <div class="badge-row-top">
        <span class="badge-ident">${ident}</span>
        ${apt.tower ? `<span class="badge-tower" title="Control Tower Active">🗼</span>` : ""}
      </div>
      <div class="badge-price">${priceFormatted}</div>
      ${isBestPrice ? `<div class="badge-lowest-tag">BEST DEAL</div>` : ""}
    </div>
  `;

  return L.divIcon({
    className: "custom-airport-leaflet-marker",
    html: iconHtml,
    iconSize: [64, 38],
    iconAnchor: [32, 19]
  });
}

/**
 * Builds HTML content for airport popup bubble.
 */
export function buildAirportPopupHtml(apt) {
  const price = extractBestPrice(apt);
  const tier = getPriceTier(price);
  const originInfo = getOriginDistanceInfo(apt);

  const ident = apt.icao || apt.faa || "APT";
  const faaTag = (apt.faa && apt.faa !== apt.icao) ? ` / ${apt.faa}` : "";

  let originRow = "";
  if (originInfo) {
    originRow = `
      <div class="popup-origin-vector">
        🛫 <strong>${originInfo.distFormatted}</strong> from ${originInfo.originIdent} (${originInfo.bearing}° ${originInfo.direction})
      </div>
    `;
  }

  let freshnessTag = "";
  if (apt.fetched_at) {
    const rel = formatRelativeTime(apt.fetched_at);
    freshnessTag = `<span class="popup-freshness">⏱️ AirNav: ${rel}</span>`;
  }

  let priceRows = "";
  if (apt.fbos && apt.fbos.length > 0) {
    for (const fbo of apt.fbos) {
      if (!fbo.fuels) continue;
      for (const [k, f] of Object.entries(fbo.fuels)) {
        priceRows += `
          <div class="popup-fuel-row">
            <span class="popup-fuel-label">${f.label || k}</span>
            <span class="popup-fuel-service">${f.service || "Standard"}</span>
            <span class="popup-fuel-price">$${f.price.toFixed(2)}</span>
          </div>
        `;
      }
    }
  }

  if (!priceRows) {
    priceRows = `
      <div class="popup-unreported">
        No active retail quotes reported. Click below to inspect frequencies or fetch live rates.
      </div>
    `;
  }

  return `
    <div class="airport-popup-card">
      <div class="popup-header">
        <div>
          <div class="popup-title">✈️ ${apt.name} (${ident}${faaTag})</div>
          <div class="popup-location">📍 ${apt.city || ""}, ${apt.state || ""} • Elev: ${apt.elevation_ft || 0} ft</div>
        </div>
        <button class="popup-open-modal-btn" data-icao="${apt.icao}" title="Open Full Details">🔍</button>
      </div>
      ${originRow}
      <div class="popup-fuels-box">
        <div class="popup-fuels-header">
          <span>Fuel Rates</span>
          ${freshnessTag}
        </div>
        ${priceRows}
      </div>
      <div class="popup-actions">
        <button class="btn-popup-action btn-set-origin" data-icao="${apt.icao}">🛫 Set Origin</button>
        <button class="btn-popup-action btn-set-dest" data-icao="${apt.icao}">🛬 Set Dest</button>
        <button class="btn-popup-action btn-inspect-modal" data-icao="${apt.icao}">Details & Freqs</button>
      </div>
    </div>
  `;
}

/**
 * Recalculates airports within active search radius and updates sidebar and HUD.
 */
export function recalculateRadiusAirports(onOpenModalCallback, onSetOriginCallback, onSetDestCallback) {
  if (!map || STATE.airports.length === 0) return;

  const centerLat = STATE.isPositionLocked ? STATE.lockedLat : STATE.centerLat;
  const centerLon = STATE.isPositionLocked ? STATE.lockedLon : STATE.centerLon;

  const candidates = querySpatialGrid(centerLat, centerLon, STATE.radiusMiles);
  const inRadius = [];
  let minPrice = Infinity;
  let bestApt = null;
  let totalPrice = 0;
  let priceCount = 0;

  for (let i = 0; i < candidates.length; i++) {
    const apt = candidates[i];
    const dist = haversineDistance(centerLat, centerLon, apt.lat, apt.lon, STATE.displayUnit);
    const distMiles = (STATE.displayUnit === "mi") ? dist : (STATE.displayUnit === "NM" ? dist * 1.15078 : dist * 0.621371);

    if (distMiles <= STATE.radiusMiles) {
      const p = extractBestPrice(apt);
      const aptWithDist = { ...apt, _dist: dist, _distMiles: distMiles, _effectivePrice: p };
      inRadius.push(aptWithDist);

      if (p !== null && p > 0) {
        totalPrice += p;
        priceCount++;
        if (p < minPrice) {
          minPrice = p;
          bestApt = aptWithDist;
        }
      }
    }
  }

  // Sort ascending by price, then distance
  inRadius.sort((a, b) => {
    if (a._effectivePrice !== null && b._effectivePrice !== null) {
      return a._effectivePrice - b._effectivePrice;
    }
    if (a._effectivePrice !== null) return -1;
    if (b._effectivePrice !== null) return 1;
    return a._dist - b._dist;
  });

  STATE.airportsInRadius = inRadius;
  STATE.bestPriceAirport = bestApt;

  // Update UI Stats & Sidebar
  updateSidebarStats(inRadius.length, minPrice !== Infinity ? minPrice : null, priceCount > 0 ? (totalPrice / priceCount) : null);
  updateSidebarList(inRadius, onOpenModalCallback);
  updateBestDealHud(bestApt, onOpenModalCallback);
  renderRadiusAirportMarkers(inRadius, bestApt, onOpenModalCallback, onSetOriginCallback, onSetDestCallback);
}

/**
 * Updates DOM markers for in-radius airports with decluttering.
 */
function renderRadiusAirportMarkers(inRadius, bestApt, onOpenModalCallback, onSetOriginCallback, onSetDestCallback) {
  const currentZoom = map.getZoom();
  const visibleLimit = currentZoom >= 10 ? 80 : currentZoom >= 8 ? 40 : 25;

  const activeIcaos = new Set();
  const airportsToRender = inRadius.slice(0, visibleLimit);

  // Always include origin and destination if set
  if (STATE.originAirport) airportsToRender.push(STATE.originAirport);
  if (STATE.destinationAirport) airportsToRender.push(STATE.destinationAirport);

  for (const apt of airportsToRender) {
    activeIcaos.add(apt.icao);
    const isBest = bestApt && (bestApt.icao === apt.icao);

    if (airportMarkersMap.has(apt.icao)) {
      const existing = airportMarkersMap.get(apt.icao);
      existing.setIcon(createAirportIcon(apt, isBest));
    } else {
      const marker = L.marker([apt.lat, apt.lon], {
        icon: createAirportIcon(apt, isBest),
        zIndexOffset: isBest ? 1000 : 100
      }).addTo(map);

      marker.bindPopup(buildAirportPopupHtml(apt), {
        maxWidth: 320,
        className: "custom-leaflet-popup"
      });

      marker.on("popupopen", (e) => {
        setActiveAirportPopup(e.popup);
        STATE.activePopupIcao = apt.icao;
        attachPopupEventListeners(apt, onOpenModalCallback, onSetOriginCallback, onSetDestCallback);
      });

      airportMarkersMap.set(apt.icao, marker);
    }
  }

  // Remove markers no longer active
  for (const [icao, marker] of airportMarkersMap.entries()) {
    if (!activeIcaos.has(icao)) {
      map.removeLayer(marker);
      airportMarkersMap.delete(icao);
    }
  }
}

function attachPopupEventListeners(apt, onOpenModal, onSetOrigin, onSetDest) {
  setTimeout(() => {
    const inspectBtns = document.querySelectorAll(`.btn-inspect-modal[data-icao="${apt.icao}"], .popup-open-modal-btn[data-icao="${apt.icao}"]`);
    inspectBtns.forEach(btn => {
      btn.addEventListener("click", () => {
        if (onOpenModal) onOpenModal(apt);
      });
    });

    const originBtn = document.querySelector(`.btn-set-origin[data-icao="${apt.icao}"]`);
    if (originBtn) {
      originBtn.addEventListener("click", () => {
        if (onSetOrigin) onSetOrigin(apt);
      });
    }

    const destBtn = document.querySelector(`.btn-set-dest[data-icao="${apt.icao}"]`);
    if (destBtn) {
      destBtn.addEventListener("click", () => {
        if (onSetDest) onSetDest(apt);
      });
    }
  }, 50);
}

function updateSidebarStats(count, minPrice, avgPrice) {
  const countEl = document.getElementById("stat-airports-count");
  const minEl = document.getElementById("stat-min-price");
  const avgEl = document.getElementById("stat-avg-price");

  if (countEl) countEl.innerText = count.toLocaleString();
  if (minEl) minEl.innerText = formatPrice(minPrice);
  if (avgEl) avgEl.innerText = formatPrice(avgPrice);
}

function updateSidebarList(inRadius, onOpenModalCallback) {
  const listEl = document.getElementById("radar-airports-list");
  if (!listEl) return;

  if (inRadius.length === 0) {
    listEl.innerHTML = `<div class="sidebar-empty-notice">No airports detected within active search radar. Move map or increase search radius.</div>`;
    return;
  }

  const items = inRadius.map(apt => {
    const price = apt._effectivePrice;
    const tier = getPriceTier(price);
    const distText = formatDist(apt._dist, STATE.displayUnit);
    return `
      <div class="sidebar-airport-card" data-icao="${apt.icao}">
        <div class="card-left">
          <div class="card-ident-row">
            <span class="card-ident">${apt.icao}</span>
            ${apt.faa && apt.faa !== apt.icao ? `<span class="card-faa">${apt.faa}</span>` : ""}
            <span class="card-dist">🛫 ${distText}</span>
          </div>
          <div class="card-name">${apt.name}</div>
        </div>
        <div class="card-right">
          <div class="card-price tier-${tier}">${formatPrice(price)}</div>
        </div>
      </div>
    `;
  }).join("");

  listEl.innerHTML = items;

  listEl.querySelectorAll(".sidebar-airport-card").forEach(card => {
    card.addEventListener("click", () => {
      const icao = card.getAttribute("data-icao");
      const apt = STATE.airportsMap.get(icao);
      if (apt) {
        map.panTo([apt.lat, apt.lon]);
        if (onOpenModalCallback) onOpenModalCallback(apt);
      }
    });
  });
}

function updateBestDealHud(bestApt, onOpenModalCallback) {
  const hud = document.getElementById("best-deal-hud");
  if (!hud) return;

  if (!bestApt || bestApt._effectivePrice === null) {
    hud.style.display = "none";
    return;
  }

  const distText = formatDist(bestApt._dist, STATE.displayUnit);
  hud.innerHTML = `
    <div class="best-deal-content">
      <div class="best-deal-badge">🌟 LOWEST IN RADIUS</div>
      <div class="best-deal-info">
        <span class="best-deal-ident">${bestApt.icao}</span>
        <span class="best-deal-name">${bestApt.name}</span>
        <span class="best-deal-dist">🛫 ${distText}</span>
      </div>
      <div class="best-deal-price">${formatPrice(bestApt._effectivePrice)}/gal</div>
      <button class="btn-hud btn-best-deal-view" data-icao="${bestApt.icao}">View</button>
    </div>
  `;
  hud.style.display = "flex";

  const btn = hud.querySelector(".btn-best-deal-view");
  if (btn) {
    btn.addEventListener("click", () => {
      map.panTo([bestApt.lat, bestApt.lon]);
      if (onOpenModalCallback) onOpenModalCallback(bestApt);
    });
  }
}
