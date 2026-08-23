/**
 * modals.js - Airport Detail Modal (with Radio Frequencies) & Data Source / Sync Modal.
 */

import { STATE, STORAGE_KEYS, savePersistedAirport } from "./config.js";
import { formatPrice, formatRelativeTime, showToast, hasFetchedPrice } from "./utils.js";
import { getOriginDistanceInfo } from "./spatial.js";
import { map, activeAirportPopup, setActiveAirportPopup } from "./map.js";

/**
 * Opens detailed Airport modal popup.
 */
export function openAirportModal(apt, isLoading = false, onSetOriginCallback, onSetDestCallback, onFetchLivePriceCallback) {
  if (!apt) return;
  if (activeAirportPopup && map) {
    map.closePopup(activeAirportPopup);
    setActiveAirportPopup(null);
    STATE.activePopupIcao = null;
  }

  const cleanIcao = (apt.icao || "").toUpperCase().trim();
  const cleanFaa = (apt.faa || "").toUpperCase().trim();
  const canonical = STATE.airportsMap.get(cleanIcao) || (cleanFaa ? STATE.airportsMap.get(cleanFaa) : null) || apt;
  apt = canonical;
  STATE.activeAirportModal = apt;

  const modalBackdrop = document.getElementById("airport-modal-backdrop");
  if (!modalBackdrop) return;

  const runwaysList = (apt.runways || []).map(r => `<strong>${r.id}</strong>: ${r.length.toLocaleString()} ft (${r.surface})`).join(" • ") || "Runway data pending";

  // Radio Frequencies Grid
  let frequenciesHtml = "";
  if (apt.frequencies && apt.frequencies.length > 0) {
    const chips = apt.frequencies.map(f => {
      const mhz = f.frequency_mhz;
      const formattedMhz = (typeof mhz === "number") ? mhz.toFixed(mhz % 1 === 0 ? 1 : (mhz * 10 % 1 === 0 ? 2 : 3)) : mhz;
      return `
        <div class="freq-chip">
          <span class="freq-type">${f.type}</span>
          <span class="freq-mhz">${formattedMhz} MHz</span>
          ${f.description && f.description !== f.type ? `<span class="freq-desc">${f.description}</span>` : ""}
        </div>
      `;
    }).join("");

    frequenciesHtml = `
      <div>
        <div class="section-heading">📻 Radio & Airspace Frequencies (${apt.frequencies.length})</div>
        <div class="frequencies-grid" style="display: flex; flex-wrap: wrap; gap: 6px; background: rgba(30, 41, 59, 0.4); border: 1px solid var(--card-border); border-radius: var(--radius-md); padding: 8px;">
          ${chips}
        </div>
      </div>
    `;
  }

  // FBO Cards HTML
  let fbosHtml = "";
  if (isLoading) {
    fbosHtml = `
      <div class="fbo-card" style="text-align: center; padding: 24px 16px; border: 1.5px dashed var(--accent-cyan); background: rgba(2, 132, 199, 0.12);">
        <div class="badge-loading-spinner" style="font-size: 1.6rem; margin-bottom: 8px;">⏳</div>
        <div style="font-weight: 700; color: #fff; font-size: 0.95rem; margin-bottom: 4px;">Fetching Live AirNav Fuel Rates...</div>
        <p style="font-size: 0.78rem; color: var(--text-muted); line-height: 1.4;">
          Connecting to AirNav real-time retail FBO pricing feed for <strong>${apt.icao}</strong>...
        </p>
      </div>
    `;
  } else if (apt.fbos && apt.fbos.length > 0) {
    apt.fbos.forEach(fbo => {
      let fuelsRows = "";
      for (const [key, f] of Object.entries(fbo.fuels || {})) {
        fuelsRows += `
          <tr>
            <td><strong>${f.label || key}</strong></td>
            <td class="service-cell">${f.service || "Standard"}</td>
            <td class="price-cell">$${Number(f.price).toFixed(2)}/gal</td>
          </tr>
        `;
      }

      fbosHtml += `
        <div class="fbo-card">
          <div class="fbo-header">
            <span class="fbo-name">🏢 ${fbo.name}</span>
            <span class="fbo-phone">📞 ${fbo.phone || ""}</span>
          </div>
          ${fbo.notes ? `<p style="font-size: 0.76rem; color: var(--text-muted); margin-bottom: 6px;">ℹ️ ${fbo.notes}</p>` : ""}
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
          AirNav reported no active retail FBO fuel pricing logged for this airfield.
          Contact the airport sponsor or monitor CTAF <strong>${apt.ctaf_freq ? apt.ctaf_freq.toFixed(2) + " MHz" : "122.80 MHz"}</strong> for local fuel availability.
        </p>
      </div>
    `;
  }

  const identParts = [apt.icao];
  if (apt.faa && apt.faa !== apt.icao) identParts.push(`/ ${apt.faa}`);
  if (apt.iata && apt.iata !== apt.faa && apt.iata !== apt.icao) identParts.push(`• IATA: ${apt.iata}`);
  const identHeader = identParts.join(" ");

  const originInfo = getOriginDistanceInfo(apt);
  let originSpecModal = "";
  if (originInfo) {
    originSpecModal = `
      <div class="spec-item" style="border-color: rgba(56, 189, 248, 0.4); background: rgba(2, 132, 199, 0.15);">
        <div class="spec-title" style="color: #38bdf8;">Distance from Origin (${originInfo.originIdent})</div>
        <div class="spec-val" style="color: #fff; font-weight: 700;">🛫 ${originInfo.distFormatted} (${originInfo.bearing}° ${originInfo.direction})</div>
      </div>
    `;
  }

  let freshnessBadgeModal = "";
  if (apt.fetched_at) {
    const rel = formatRelativeTime(apt.fetched_at);
    freshnessBadgeModal = `<span class="modal-freshness-badge">⏱️ AirNav Quote: ${rel}</span>`;
  }

  modalBackdrop.innerHTML = `
    <div class="modal-card">
      <div class="modal-header">
        <div class="modal-title-wrap">
          <h2>✈️ ${apt.name} (${identHeader})</h2>
          <div class="modal-subtitle">📍 ${apt.city || ""}, ${apt.state || ""}, USA • Elev: ${apt.elevation_ft || 0} ft MSL</div>
        </div>
        <button class="modal-close-btn" id="modal-close-x">&times;</button>
      </div>
      <div class="modal-body">
        <div class="specs-grid">
          ${originSpecModal}
          <div class="spec-item">
            <div class="spec-title">Tower / Control</div>
            <div class="spec-val">${apt.tower ? "🗼 Towered" : "📻 Non-Towered"}</div>
          </div>
          <div class="spec-item">
            <div class="spec-title">CTAF Frequency</div>
            <div class="spec-val">${apt.ctaf_freq ? apt.ctaf_freq.toFixed(2) + " MHz" : "122.80 MHz"}</div>
          </div>
          <div class="spec-item">
            <div class="spec-title">UNICOM / Radio</div>
            <div class="spec-val">${apt.unicom_freq ? apt.unicom_freq.toFixed(2) + " MHz" : "122.95 MHz"}</div>
          </div>
          <div class="spec-item">
            <div class="spec-title">Coordinates</div>
            <div class="spec-val">${apt.lat ? apt.lat.toFixed(4) : "0.0000"}°, ${apt.lon ? apt.lon.toFixed(4) : "0.0000"}°</div>
          </div>
        </div>

        ${frequenciesHtml}

        <div>
          <div class="section-heading">🛫 Runways</div>
          <div style="background: rgba(30, 41, 59, 0.4); border: 1px solid var(--card-border); border-radius: var(--radius-md); padding: 10px; font-size: 0.85rem;">
            ${runwaysList}
          </div>
        </div>

        <div>
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px; flex-wrap: wrap; gap: 4px;">
            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
              <div class="section-heading" style="margin-bottom: 0;">⛽ FBO Directory & Fuel Rates</div>
              ${freshnessBadgeModal}
            </div>
            <button class="btn-hud btn-hud-airnav" id="btn-fetch-live-airnav" style="font-size: 0.74rem; padding: 4px 10px;" ${isLoading ? "disabled" : ""}>
              <span>${isLoading ? "⏳ Fetching..." : (hasFetchedPrice(apt) ? "🔄 Refresh Live" : "⚡ Fetch Live AirNav Price")}</span>
            </button>
          </div>
          ${fbosHtml}
        </div>
      </div>
      <div class="modal-footer">
        <div style="display: flex; gap: 8px;">
          <button class="btn-hud" id="modal-btn-set-origin">🛫 Set as Origin</button>
          <button class="btn-hud" id="modal-btn-set-dest">🛬 Set as Destination</button>
        </div>
        <button class="btn-hud" id="modal-btn-done">Done</button>
      </div>
    </div>
  `;

  modalBackdrop.classList.add("open");

  const closeModal = () => modalBackdrop.classList.remove("open");
  document.getElementById("modal-close-x").addEventListener("click", closeModal);
  document.getElementById("modal-btn-done").addEventListener("click", closeModal);
  modalBackdrop.addEventListener("click", (e) => {
    if (e.target === modalBackdrop) closeModal();
  });

  const btnOrigin = document.getElementById("modal-btn-set-origin");
  if (btnOrigin && onSetOriginCallback) {
    btnOrigin.addEventListener("click", () => {
      onSetOriginCallback(apt);
      closeModal();
    });
  }

  const btnDest = document.getElementById("modal-btn-set-dest");
  if (btnDest && onSetDestCallback) {
    btnDest.addEventListener("click", () => {
      onSetDestCallback(apt);
      closeModal();
    });
  }

  const btnFetch = document.getElementById("btn-fetch-live-airnav");
  if (btnFetch && onFetchLivePriceCallback) {
    btnFetch.addEventListener("click", () => {
      onFetchLivePriceCallback(apt);
    });
  }
}

/**
 * Opens Data Source / Master Synchronization Modal.
 */
export function openDataSourceModal(onReloadCatalogCallback) {
  const modalBackdrop = document.getElementById("data-source-modal-backdrop");
  if (!modalBackdrop) return;

  const savedParsebotKey = localStorage.getItem(STORAGE_KEYS.PARSEBOT_API_KEY) || "";

  modalBackdrop.innerHTML = `
    <div class="modal-card" style="max-width: 580px;">
      <div class="modal-header">
        <div class="modal-title-wrap">
          <h2>⚡ Fuel Price Feeds & Data Sources</h2>
          <div class="modal-subtitle">Sync, update, or import latest national aviation fuel rates</div>
        </div>
        <button class="modal-close-btn" id="ds-modal-close">&times;</button>
      </div>
      <div class="modal-body">
        <!-- Option 0: Authoritative OurAirports Directory & Frequencies Sync -->
        <div class="fbo-card" style="background: rgba(16, 185, 129, 0.14); border: 1.5px solid rgba(16, 185, 129, 0.55); box-shadow: 0 0 15px rgba(16, 185, 129, 0.15);">
          <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; flex-wrap: wrap;">
            <div style="flex: 1; min-width: 260px;">
              <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 4px;">
                <h4 style="color: #fff; font-size: 0.96rem; margin: 0;">🌐 OurAirports Master Directory & Frequencies</h4>
                <span class="badge-recommended" style="background: #059669; border-color: #34d399;">SOURCE OF TRUTH</span>
              </div>
              <p style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 6px; line-height: 1.35;">
                Syncs <code>airports.csv</code> and <code>airport-frequencies.csv</code> directly from <a href="https://ourairports.com/data/" target="_blank" rel="noopener" style="color: #34d399; text-decoration: underline;">OurAirports.com/data/</a> to refresh all US public airports, coordinates, runways, and communication frequencies (Tower, CTAF, UNICOM, Ground, ATIS).
              </p>
              <div id="ourairports-sync-meta" style="font-size: 0.73rem; color: #a7f3d0; margin-top: 4px; font-family: var(--font-mono);">
                📅 Last Downloaded: <span id="ourairports-last-updated-text">Checking status...</span>
              </div>
            </div>
            <button class="btn-hud" id="btn-sync-ourairports" style="margin-top: 4px; white-space: nowrap; border-color: rgba(16, 185, 129, 0.6); background: rgba(16, 185, 129, 0.25); color: #6ee7b7;">
              <span>⬇️ Update from OurAirports</span>
            </button>
          </div>
        </div>

        <!-- Option 1: Primary AirNav Live Sync with Parse.bot Support -->
        <div class="fbo-card" style="background: rgba(2, 132, 199, 0.18); border: 1.5px solid rgba(56, 189, 248, 0.6); box-shadow: 0 0 15px rgba(2, 132, 199, 0.15);">
          <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;">
            <div style="flex: 1;">
              <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 4px;">
                <h4 style="color: #fff; font-size: 0.96rem; margin: 0;">📡 AirNav Live Sync</h4>
                <span class="badge-recommended">PRIMARY FUEL SOURCE</span>
              </div>
              <p style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 8px;">
                Fetches real-time retail 100LL (Self/Full), UL94, 100UL, 100R, Mogas, and Jet-A prices directly from AirNav for airports in your active search radar (${STATE.airportsInRadius.length} airports).
              </p>

              <div class="parsebot-config-box" style="margin-top: 6px; padding: 10px; background: rgba(15, 23, 42, 0.65); border: 1px solid rgba(56, 189, 248, 0.3); border-radius: var(--radius-sm);">
                <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; flex-wrap: wrap; gap: 4px;">
                  <label for="input-parsebot-key" style="font-size: 0.76rem; font-weight: 700; color: #fff;">
                    🔑 Parse.bot AirNav API Key (Optional)
                  </label>
                  <a href="https://parse.bot/marketplace/208de514-ca12-4c51-923b-18380d9c6978/airnav-com-api" target="_blank" rel="noopener" class="link-pill" style="font-size: 0.68rem; padding: 2px 8px;">
                    🔗 Get Key on Parse.bot Marketplace
                  </a>
                </div>
                <div style="display: flex; gap: 6px;">
                  <input type="password" id="input-parsebot-key" class="hud-input" placeholder="pb_live_... (stored locally)" value="${savedParsebotKey}" style="flex: 1; font-size: 0.76rem; padding: 6px 10px; background: rgba(30, 41, 59, 0.85); border: 1px solid var(--card-border); border-radius: var(--radius-sm); color: #fff;" />
                  <button class="btn-hud" id="btn-save-parsebot-key" style="font-size: 0.72rem; padding: 4px 10px;">
                    <span>Save</span>
                  </button>
                </div>
              </div>
            </div>
            <button class="btn-hud btn-hud-primary" id="btn-sync-airnav" style="margin-top: 4px; white-space: nowrap;">
              <span>⚡ Sync AirNav Live</span>
            </button>
          </div>
        </div>

        <!-- Option 2: Baseline Catalog Reload -->
        <div class="fbo-card">
          <div style="display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;">
            <div>
              <h4 style="color: #fff; font-size: 0.95rem; margin-bottom: 4px;">📂 Baseline National Catalog Feed</h4>
              <p style="font-size: 0.78rem; color: var(--text-muted);">
                Reloads the public-use airport directory (${STATE.airports.length.toLocaleString()} airports).
              </p>
            </div>
            <button class="btn-hud" id="btn-sync-feed" style="margin-top: 4px;">
              <span>🔄 Reload Catalog</span>
            </button>
          </div>
        </div>

        <!-- Option 3: Custom CSV / JSON Import -->
        <div class="fbo-card">
          <h4 style="color: #fff; font-size: 0.95rem; margin-bottom: 4px;">📁 Import Custom Fuel Prices (CSV / JSON)</h4>
          <p style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 8px;">
            Upload your flying club or personal FBO price spreadsheet.
          </p>
          <input type="file" id="fuel-file-input" accept=".json,.csv" style="font-size: 0.8rem; color: var(--text-muted);" />
        </div>
      </div>
      <div class="modal-footer" style="justify-content: flex-end;">
        <button class="btn-hud" id="ds-modal-done">Close</button>
      </div>
    </div>
  `;

  modalBackdrop.classList.add("open");

  const closeDs = () => modalBackdrop.classList.remove("open");
  document.getElementById("ds-modal-close").addEventListener("click", closeDs);
  document.getElementById("ds-modal-done").addEventListener("click", closeDs);
  modalBackdrop.addEventListener("click", (e) => {
    if (e.target === modalBackdrop) closeDs();
  });

  // OurAirports Status & Sync Trigger
  const btnSyncOurAirports = document.getElementById("btn-sync-ourairports");
  const updateText = document.getElementById("ourairports-last-updated-text");

  fetch("/api/ourairports/status")
    .then(r => r.json())
    .then(data => {
      if (data && data.status === "ok" && updateText) {
        updateText.innerText = `${data.last_synced_human || "Never"} • ${data.total_airports ? data.total_airports.toLocaleString() + " airports" : ""}`;
      }
    })
    .catch(() => {
      if (updateText) updateText.innerText = "Offline / Local bundle active";
    });

  if (btnSyncOurAirports) {
    btnSyncOurAirports.addEventListener("click", async function () {
      const btn = this;
      btn.disabled = true;
      btn.innerHTML = "<span>⏳ Downloading & Rebuilding...</span>";
      showToast("⬇️ Downloading latest OurAirports CSVs & rebuilding database...");
      try {
        const resp = await fetch("/api/ourairports/sync", { method: "POST" });
        const resData = await resp.json();
        if (resData.status === "ok") {
          if (updateText) {
            updateText.innerText = `${resData.last_synced_human} • ${resData.total_airports.toLocaleString()} airports`;
          }
          if (onReloadCatalogCallback) await onReloadCatalogCallback();
          showToast(`✅ Database updated! ${resData.total_airports.toLocaleString()} airports synchronized.`);
        } else {
          showToast(`⚠️ Sync error: ${resData.message || "Failed to sync OurAirports"}`);
        }
      } catch (e) {
        showToast(`⚠️ Could not reach server: ${e.message}`);
      } finally {
        btn.disabled = false;
        btn.innerHTML = "<span>⬇️ Update from OurAirports</span>";
      }
    });
  }

  // Parse.bot Key Save
  const keyInput = document.getElementById("input-parsebot-key");
  const saveKeyBtn = document.getElementById("btn-save-parsebot-key");
  if (saveKeyBtn && keyInput) {
    saveKeyBtn.addEventListener("click", () => {
      const val = keyInput.value.trim();
      if (val) {
        localStorage.setItem(STORAGE_KEYS.PARSEBOT_API_KEY, val);
        showToast("🔑 Parse.bot AirNav API Key saved in browser storage!");
      } else {
        localStorage.removeItem(STORAGE_KEYS.PARSEBOT_API_KEY);
        showToast("🔑 Parse.bot AirNav API Key cleared.");
      }
    });
  }

  const btnReloadFeed = document.getElementById("btn-sync-feed");
  if (btnReloadFeed && onReloadCatalogCallback) {
    btnReloadFeed.addEventListener("click", async () => {
      await onReloadCatalogCallback();
      showToast("🔄 Airport catalog reloaded.");
    });
  }
}
