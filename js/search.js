/**
 * search.js - Autocomplete engines for origin, destination, and top navigation airport search.
 */

import { CONFIG, STATE, persistOriginAirport, persistDestinationAirport } from "./config.js";
import { formatDist, showToast } from "./utils.js";
import { haversineDistance } from "./spatial.js";
import { map } from "./map.js";

/**
 * Filters master airport dataset for search query (ICAO, FAA, City, Name).
 */
export function queryAirports(query, limit = CONFIG.SEARCH_RESULT_LIMIT) {
  if (!query) return [];
  const q = query.trim().toUpperCase();
  if (q.length === 0) return [];

  const exactMatches = [];
  const startsWithMatches = [];
  const containsMatches = [];

  for (let i = 0; i < STATE.airports.length; i++) {
    const apt = STATE.airports[i];
    const icao = (apt.icao || "").toUpperCase();
    const faa = (apt.faa || "").toUpperCase();
    const iata = (apt.iata || "").toUpperCase();
    const name = (apt.name || "").toUpperCase();
    const city = (apt.city || "").toUpperCase();

    if (icao === q || faa === q || iata === q) {
      exactMatches.push(apt);
    } else if (icao.startsWith(q) || faa.startsWith(q) || iata.startsWith(q)) {
      startsWithMatches.push(apt);
    } else if (name.includes(q) || city.includes(q)) {
      containsMatches.push(apt);
    }

    if (exactMatches.length + startsWithMatches.length >= limit) break;
  }

  const results = [...exactMatches, ...startsWithMatches, ...containsMatches];
  return results.slice(0, limit);
}

/**
 * Sets the active Origin airport.
 */
export function setOriginAirport(apt, onOriginChangedCallback) {
  if (!apt) return;
  STATE.originAirport = apt;
  persistOriginAirport(apt);

  const input = document.getElementById("origin-airport-input");
  const clearBtn = document.getElementById("btn-clear-origin");
  const readout = document.getElementById("origin-vector-readout");

  if (input) input.value = `${apt.icao || apt.faa} - ${apt.name}`;
  if (clearBtn) clearBtn.style.display = "block";
  if (readout) {
    readout.style.display = "block";
    readout.innerHTML = `🛫 Set: <strong>${apt.icao}</strong> (${apt.city || ""}, ${apt.state || ""})`;
  }

  showToast(`🛫 Origin set to ${apt.icao || apt.faa} (${apt.name})`);
  if (onOriginChangedCallback) onOriginChangedCallback(apt);
}

/**
 * Clears the active Origin airport.
 */
export function clearOriginAirport(onOriginChangedCallback) {
  STATE.originAirport = null;
  persistOriginAirport(null);

  const input = document.getElementById("origin-airport-input");
  const clearBtn = document.getElementById("btn-clear-origin");
  const readout = document.getElementById("origin-vector-readout");

  if (input) input.value = "";
  if (clearBtn) clearBtn.style.display = "none";
  if (readout) {
    readout.style.display = "none";
    readout.innerHTML = "";
  }

  showToast("Origin airport cleared.");
  if (onOriginChangedCallback) onOriginChangedCallback(null);
}

/**
 * Sets the active Destination airport.
 */
export function setDestinationAirport(apt, onDestChangedCallback) {
  if (!apt) return;
  STATE.destinationAirport = apt;
  persistDestinationAirport(apt);

  const input = document.getElementById("destination-airport-input");
  const clearBtn = document.getElementById("btn-clear-destination");

  if (input) input.value = `${apt.icao || apt.faa} - ${apt.name}`;
  if (clearBtn) clearBtn.style.display = "block";

  showToast(`🛬 Destination set to ${apt.icao || apt.faa} (${apt.name})`);
  if (onDestChangedCallback) onDestChangedCallback(apt);
}

/**
 * Clears the active Destination airport.
 */
export function clearDestinationAirport(onDestChangedCallback) {
  STATE.destinationAirport = null;
  persistDestinationAirport(null);

  const input = document.getElementById("destination-airport-input");
  const clearBtn = document.getElementById("btn-clear-destination");

  if (input) input.value = "";
  if (clearBtn) clearBtn.style.display = "none";

  showToast("Destination airport cleared.");
  if (onDestChangedCallback) onDestChangedCallback(null);
}

/**
 * Sets up Autocomplete event listeners on search inputs.
 */
export function setupSearchAutocomplete(onSelectAirportCallback, onSetOriginCallback, onSetDestCallback) {
  // 1. Top HUD General Search
  const searchInput = document.getElementById("airport-search");
  const searchDropdown = document.getElementById("search-dropdown");

  if (searchInput && searchDropdown) {
    searchInput.addEventListener("input", (e) => {
      const q = e.target.value;
      const matches = queryAirports(q);
      if (matches.length === 0) {
        searchDropdown.style.display = "none";
        return;
      }

      searchDropdown.innerHTML = matches.map(a => `
        <div class="search-item" data-icao="${a.icao}">
          <div class="search-item-ident">${a.icao} ${a.faa && a.faa !== a.icao ? `<span style="color:var(--text-muted);">/${a.faa}</span>` : ""}</div>
          <div class="search-item-name">${a.name} • ${a.city || ""}, ${a.state || ""}</div>
        </div>
      `).join("");
      searchDropdown.style.display = "block";

      searchDropdown.querySelectorAll(".search-item").forEach(item => {
        item.addEventListener("click", () => {
          const icao = item.getAttribute("data-icao");
          const apt = STATE.airportsMap.get(icao);
          if (apt) {
            map.panTo([apt.lat, apt.lon]);
            if (onSelectAirportCallback) onSelectAirportCallback(apt);
          }
          searchDropdown.style.display = "none";
          searchInput.value = "";
        });
      });
    });

    document.addEventListener("click", (e) => {
      if (!searchInput.contains(e.target) && !searchDropdown.contains(e.target)) {
        searchDropdown.style.display = "none";
      }
    });
  }

  // 2. Origin Input Autocomplete
  const originInput = document.getElementById("origin-airport-input");
  const originDropdown = document.getElementById("origin-search-dropdown");
  const originClearBtn = document.getElementById("btn-clear-origin");

  if (originInput && originDropdown) {
    originInput.addEventListener("input", (e) => {
      const q = e.target.value;
      const matches = queryAirports(q);
      if (matches.length === 0) {
        originDropdown.style.display = "none";
        return;
      }

      originDropdown.innerHTML = matches.map(a => `
        <div class="search-item" data-icao="${a.icao}">
          <div class="search-item-ident">${a.icao} ${a.faa && a.faa !== a.icao ? `/${a.faa}` : ""}</div>
          <div class="search-item-name">${a.name}</div>
        </div>
      `).join("");
      originDropdown.style.display = "block";

      originDropdown.querySelectorAll(".search-item").forEach(item => {
        item.addEventListener("click", () => {
          const icao = item.getAttribute("data-icao");
          const apt = STATE.airportsMap.get(icao);
          if (apt) {
            setOriginAirport(apt, onSetOriginCallback);
          }
          originDropdown.style.display = "none";
        });
      });
    });

    if (originClearBtn) {
      originClearBtn.addEventListener("click", () => {
        clearOriginAirport(onSetOriginCallback);
      });
    }

    document.addEventListener("click", (e) => {
      if (!originInput.contains(e.target) && !originDropdown.contains(e.target)) {
        originDropdown.style.display = "none";
      }
    });
  }

  // 3. Destination Input Autocomplete
  const destInput = document.getElementById("destination-airport-input");
  const destDropdown = document.getElementById("destination-search-dropdown");
  const destClearBtn = document.getElementById("btn-clear-destination");

  if (destInput && destDropdown) {
    destInput.addEventListener("input", (e) => {
      const q = e.target.value;
      const matches = queryAirports(q);
      if (matches.length === 0) {
        destDropdown.style.display = "none";
        return;
      }

      destDropdown.innerHTML = matches.map(a => `
        <div class="search-item" data-icao="${a.icao}">
          <div class="search-item-ident">${a.icao} ${a.faa && a.faa !== a.icao ? `/${a.faa}` : ""}</div>
          <div class="search-item-name">${a.name}</div>
        </div>
      `).join("");
      destDropdown.style.display = "block";

      destDropdown.querySelectorAll(".search-item").forEach(item => {
        item.addEventListener("click", () => {
          const icao = item.getAttribute("data-icao");
          const apt = STATE.airportsMap.get(icao);
          if (apt) {
            setDestinationAirport(apt, onSetDestCallback);
          }
          destDropdown.style.display = "none";
        });
      });
    });

    if (destClearBtn) {
      destClearBtn.addEventListener("click", () => {
        clearDestinationAirport(onSetDestCallback);
      });
    }

    document.addEventListener("click", (e) => {
      if (!destInput.contains(e.target) && !destDropdown.contains(e.target)) {
        destDropdown.style.display = "none";
      }
    });
  }
}
