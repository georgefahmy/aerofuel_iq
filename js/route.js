/**
 * route.js - AirNav fuel route planning, polyline rendering, waypoint badges, and itinerary breakdown.
 */

import { STATE, persistRangeValue } from "./config.js";
import { formatPrice, showToast } from "./utils.js";
import { map, routeLayerGroup } from "./map.js";

/**
 * Executes multi-stop route planning API request.
 */
export async function planFuelRoute(origin, destination, rangeNM = STATE.aircraftRangeNM, onOpenModalCallback) {
  if (!origin || !destination) {
    showToast("⚠️ Please select both an Origin and Destination airport first.");
    return null;
  }

  const originIdent = origin.icao || origin.faa;
  const destIdent = destination.icao || destination.faa;

  showToast(`✈️ Calculating optimal fuel route from ${originIdent} to ${destIdent}...`);
  const btnPlan = document.getElementById("btn-plan-route");
  if (btnPlan) {
    btnPlan.disabled = true;
    btnPlan.innerHTML = `<span>⏳ Planning Route...</span>`;
  }

  try {
    const url = `/api/airnav/route?origin=${encodeURIComponent(originIdent)}&destination=${encodeURIComponent(destIdent)}&range=${encodeURIComponent(rangeNM)}&selected=0`;
    const resp = await fetch(url);
    const data = await resp.json();

    if (data.status === "ok" && data.route) {
      STATE.activeRoute = data.route;
      renderRouteOnMap(data.route, onOpenModalCallback);
      renderRouteItinerary(data.route, onOpenModalCallback);
      showToast(`✅ Route computed! ${data.route.stops ? data.route.stops.length : 0} fuel stops planned.`);
      return data.route;
    } else {
      showToast(`⚠️ Route plan notice: ${data.message || "No routing solution found."}`);
      return null;
    }
  } catch (err) {
    showToast(`⚠️ Could not reach route calculation service: ${err.message}`);
    return null;
  } finally {
    if (btnPlan) {
      btnPlan.disabled = false;
      btnPlan.innerHTML = `<span>✈️ Plan Route</span>`;
    }
  }
}

/**
 * Clears the active flight route from map and UI.
 */
export function clearActiveRoute() {
  STATE.activeRoute = null;
  if (routeLayerGroup) {
    routeLayerGroup.clearLayers();
  }
  const itin = document.getElementById("route-itinerary-hud");
  if (itin) {
    itin.style.display = "none";
    itin.innerHTML = "";
  }
  const btnClear = document.getElementById("btn-clear-route");
  if (btnClear) btnClear.style.display = "none";
  showToast("Flight route cleared.");
}

/**
 * Renders flight route path and waypoint markers on Leaflet map.
 */
export function renderRouteOnMap(routeData, onOpenModalCallback) {
  if (!map || !routeLayerGroup || !routeData || !routeData.stops) return;

  routeLayerGroup.clearLayers();

  const stops = routeData.stops;
  const latlngs = stops.map(s => [s.lat, s.lon]);

  if (latlngs.length < 2) return;

  // Outer glowing line
  L.polyline(latlngs, {
    color: "#38bdf8",
    weight: 6,
    opacity: 0.45,
    lineCap: "round"
  }).addTo(routeLayerGroup);

  // Core animated flight route vector
  L.polyline(latlngs, {
    color: "#0284c7",
    weight: 3.5,
    opacity: 0.95,
    dashArray: "8, 6"
  }).addTo(routeLayerGroup);

  // Waypoint Badges
  stops.forEach((s, idx) => {
    const isOrigin = (idx === 0);
    const isDest = (idx === stops.length - 1);
    const isStop = !isOrigin && !isDest;

    const badgeHtml = `
      <div class="route-waypoint-badge ${isStop ? "is-fuel-stop" : ""}">
        <span class="route-waypoint-idx">${idx + 1}</span>
        <span class="route-waypoint-code">${s.ident || s.icao}</span>
        ${s.fuel_price ? `<span class="route-waypoint-price">${formatPrice(s.fuel_price)}</span>` : ""}
      </div>
      <div class="route-waypoint-dot"></div>
    `;

    const icon = L.divIcon({
      className: "route-waypoint-marker",
      html: badgeHtml,
      iconSize: [80, 42],
      iconAnchor: [40, 42]
    });

    const marker = L.marker([s.lat, s.lon], { icon, zIndexOffset: 2000 }).addTo(routeLayerGroup);

    marker.on("click", () => {
      const canonical = STATE.airportsMap.get(s.ident) || STATE.airportsMap.get(s.icao);
      if (canonical && onOpenModalCallback) {
        onOpenModalCallback(canonical);
      }
    });
  });

  // Zoom map to fit entire route
  const bounds = L.latLngBounds(latlngs);
  map.fitBounds(bounds, { padding: [60, 60], maxZoom: 11 });

  const btnClear = document.getElementById("btn-clear-route");
  if (btnClear) btnClear.style.display = "block";
}

/**
 * Renders the route itinerary list card in the HUD.
 */
export function renderRouteItinerary(routeData, onOpenModalCallback) {
  const itin = document.getElementById("route-itinerary-hud");
  if (!itin || !routeData || !routeData.stops) return;

  const stops = routeData.stops;
  let rows = "";

  stops.forEach((s, idx) => {
    const isOrigin = (idx === 0);
    const isDest = (idx === stops.length - 1);
    const label = isOrigin ? "🛫 Origin" : isDest ? "🛬 Destination" : `⛽ Stop ${idx}`;

    rows += `
      <div class="itinerary-stop-row" data-ident="${s.ident || s.icao}">
        <div class="itinerary-stop-left">
          <span class="itinerary-stop-idx">${idx + 1}</span>
          <div class="itinerary-stop-meta">
            <div class="itinerary-stop-ident">${s.ident || s.icao} <span class="itinerary-role-tag">${label}</span></div>
            <div class="itinerary-stop-name">${s.name || ""}</div>
          </div>
        </div>
        <div class="itinerary-stop-right">
          ${s.leg_nm ? `<span class="itinerary-leg-dist">+${Math.round(s.leg_nm)} NM</span>` : ""}
          <span class="itinerary-stop-price">${s.fuel_price ? formatPrice(s.fuel_price) : "--"}</span>
        </div>
      </div>
    `;
  });

  itin.innerHTML = `
    <div class="itinerary-header">
      <span>✈️ Planned Flight Itinerary (${stops.length} Points)</span>
      <span class="itinerary-total-dist">${routeData.total_nm ? Math.round(routeData.total_nm) + " NM Total" : ""}</span>
    </div>
    <div class="itinerary-stops-list">
      ${rows}
    </div>
  `;
  itin.style.display = "block";

  itin.querySelectorAll(".itinerary-stop-row").forEach(row => {
    row.addEventListener("click", () => {
      const ident = row.getAttribute("data-ident");
      const canonical = STATE.airportsMap.get(ident);
      if (canonical) {
        map.panTo([canonical.lat, canonical.lon]);
        if (onOpenModalCallback) onOpenModalCallback(canonical);
      }
    });
  });
}

export function setupRoutePlanner(onOpenModalCallback) {
  const btnPlan = document.getElementById("btn-plan-route");
  const btnClear = document.getElementById("btn-clear-route");
  const rangeInput = document.getElementById("route-range-input");

  if (rangeInput) {
    rangeInput.value = STATE.aircraftRangeNM;
    rangeInput.addEventListener("change", () => {
      const v = parseInt(rangeInput.value, 10);
      if (!isNaN(v) && v >= 50 && v <= 3000) {
        STATE.aircraftRangeNM = v;
        persistRangeValue(v);
      }
    });
  }

  if (btnPlan) {
    btnPlan.addEventListener("click", () => {
      planFuelRoute(STATE.originAirport, STATE.destinationAirport, STATE.aircraftRangeNM, onOpenModalCallback);
    });
  }

  if (btnClear) {
    btnClear.addEventListener("click", () => {
      clearActiveRoute();
    });
  }
}
