/**
 * utils.js - Formatting utilities, price tier classifications, and toast notifications.
 */

import { CONFIG, STATE } from "./config.js";

/**
 * Formats dollar fuel price (e.g. $5.49).
 */
export function formatPrice(price) {
  if (price === null || price === undefined || isNaN(price)) return "--";
  return `$${Number(price).toFixed(2)}`;
}

/**
 * Formats distance with unit tag.
 */
export function formatDist(dist, unit = STATE.displayUnit) {
  if (dist === null || dist === undefined || isNaN(dist)) return "--";
  return `${Math.round(dist).toLocaleString()} ${unit}`;
}

/**
 * Formats human-readable relative time (e.g. "5m ago", "2h ago", "3d ago").
 */
export function formatRelativeTime(dateInput) {
  if (!dateInput) return "";
  const now = Date.now();
  const time = new Date(dateInput).getTime();
  if (isNaN(time)) return "";
  const diffSec = Math.floor((now - time) / 1000);

  if (diffSec < 60) return "just now";
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHrs = Math.floor(diffMin / 60);
  if (diffHrs < 24) return `${diffHrs}h ago`;
  const diffDays = Math.floor(diffHrs / 24);
  return `${diffDays}d ago`;
}

/**
 * Determines price tier category ("ultra-cheap", "budget", "avg", "high", "exp", "unpriced").
 */
export function getPriceTier(price) {
  if (price === null || price === undefined || isNaN(price)) return "unpriced";
  const p = Number(price);
  if (p <= CONFIG.PRICE_TIERS.ULTRA_CHEAP) return "ultra-cheap";
  if (p <= CONFIG.PRICE_TIERS.BUDGET) return "budget";
  if (p <= CONFIG.PRICE_TIERS.MODERATE) return "avg";
  if (p <= CONFIG.PRICE_TIERS.EXPENSIVE) return "high";
  return "exp";
}

/**
 * Returns hexadecimal brand color for a given price tier.
 */
export function getTierColor(tier) {
  switch (tier) {
    case "ultra-cheap": return "#10b981"; // Emerald
    case "budget": return "#06b6d4";      // Cyan
    case "avg": return "#38bdf8";         // Sky blue
    case "high": return "#f59e0b";        // Amber
    case "exp": return "#ef4444";         // Rose red
    default: return "#64748b";            // Slate unpriced
  }
}

/**
 * Checks if airport has a fetched live price quote.
 */
export function hasFetchedPrice(apt) {
  if (!apt) return false;
  if (apt.best_price !== null && apt.best_price !== undefined) return true;
  if (apt.fbos && apt.fbos.length > 0) {
    for (const fbo of apt.fbos) {
      if (fbo.fuels && Object.keys(fbo.fuels).length > 0) return true;
    }
  }
  return false;
}

/**
 * Extracts lowest matching price for an airport given fuel type and service mode filters.
 */
export function extractBestPrice(apt, fuelType = STATE.selectedFuelType, serviceMode = STATE.selectedServiceMode) {
  if (!apt || !apt.fbos || apt.fbos.length === 0) {
    if (fuelType === "all" && serviceMode === "any" && apt.best_price !== null) {
      return apt.best_price;
    }
    return null;
  }

  let minPrice = Infinity;
  let foundMatch = false;

  for (const fbo of apt.fbos) {
    if (!fbo.fuels) continue;
    for (const [fKey, fData] of Object.entries(fbo.fuels)) {
      if (!fData || typeof fData.price !== "number" || fData.price <= 0) continue;

      // Filter by fuel type
      if (fuelType !== "all") {
        const targetType = fuelType.toLowerCase();
        const fKeyLower = fKey.toLowerCase();
        const fLabelLower = (fData.label || "").toLowerCase();
        if (!fKeyLower.includes(targetType) && !fLabelLower.includes(targetType)) {
          continue;
        }
      }

      // Filter by service mode
      if (serviceMode !== "any") {
        const sLower = (fData.service || "").toLowerCase();
        if (serviceMode === "self" && !sLower.includes("self")) continue;
        if (serviceMode === "full" && !sLower.includes("full")) continue;
      }

      if (fData.price < minPrice) {
        minPrice = fData.price;
        foundMatch = true;
      }
    }
  }

  return foundMatch ? minPrice : null;
}

/**
 * Displays floating toast notification.
 */
export function showToast(message, durationMs = 3200) {
  const container = document.getElementById("toast-container");
  if (!container) return;

  const toast = document.createElement("div");
  toast.className = "toast-message";
  toast.innerHTML = message;

  container.appendChild(toast);
  requestAnimationFrame(() => {
    toast.classList.add("visible");
  });

  setTimeout(() => {
    toast.classList.remove("visible");
    setTimeout(() => {
      if (toast.parentNode === container) {
        container.removeChild(toast);
      }
    }, 300);
  }, durationMs);
}
