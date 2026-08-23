/**
 * config.js - Global configuration, application state, and persistence helpers.
 */

export const CONFIG = {
  DEFAULT_LAT: 37.7749,
  DEFAULT_LON: -122.4194,
  DEFAULT_ZOOM: 8,
  DEFAULT_RADIUS_MILES: 50,
  MIN_RADIUS_MILES: 10,
  MAX_RADIUS_MILES: 500,
  SEARCH_RESULT_LIMIT: 8,
  SPATIAL_GRID_SIZE_DEG: 0.5,
  CLUSTER_THRESHOLD_ZOOM: 6,
  ANIMATION_DURATION_MS: 300,
  POPUP_AUTO_PAN_PADDING: [30, 30],
  PRICE_TIERS: {
    ULTRA_CHEAP: 5.20,
    BUDGET: 5.80,
    MODERATE: 6.40,
    EXPENSIVE: 7.00
  }
};

export const STORAGE_KEYS = {
  PERSISTED_AIRPORTS: "AEROFUEL_PERSISTED_AIRPORTS_V2",
  LEGACY_PERSISTED_AIRPORTS: "AEROFUEL_PERSISTED_AIRPORTS",
  ORIGIN_AIRPORT: "AEROFUEL_ORIGIN_AIRPORT",
  DESTINATION_AIRPORT: "AEROFUEL_DESTINATION_AIRPORT",
  SAVED_RANGE: "AEROFUEL_AIRCRAFT_RANGE",
  PARSEBOT_API_KEY: "aerofuel_parsebot_api_key",
  SAVED_RADIUS: "aerofuel_search_radius_mi",
  SAVED_UNIT: "aerofuel_search_unit"
};

export const STATE = {
  airports: [],
  airportsMap: new Map(),
  airportsFaaMap: new Map(),
  airportsInRadius: [],
  bestPriceAirport: null,
  spatialGrid: new Map(),
  
  // Radius Radar State
  centerLat: CONFIG.DEFAULT_LAT,
  centerLon: CONFIG.DEFAULT_LON,
  radiusMiles: CONFIG.DEFAULT_RADIUS_MILES,
  displayUnit: "mi", // "mi", "NM", "km"
  isPositionLocked: false,
  lockedLat: null,
  lockedLon: null,
  
  // Navigation & Origin/Destination
  originAirport: null,
  destinationAirport: null,
  aircraftRangeNM: 400,
  activeRoute: null,
  
  // Filters & Options
  selectedFuelType: "all",
  selectedServiceMode: "any",
  dataSource: "Static Catalog (FAA/OurAirports)",
  
  // Active UI & Modals
  activeAirportModal: null,
  activePopupIcao: null,
  isLoadingLivePrice: false
};

// --- Storage Persistence Helpers ---

export function cleanLegacyStorage() {
  try {
    if (localStorage.getItem(STORAGE_KEYS.LEGACY_PERSISTED_AIRPORTS)) {
      localStorage.removeItem(STORAGE_KEYS.LEGACY_PERSISTED_AIRPORTS);
    }
  } catch (e) {
    // Ignore storage errors
  }
}

export function savePersistedAirport(apt) {
  if (!apt || !apt.icao) return;
  try {
    const raw = localStorage.getItem(STORAGE_KEYS.PERSISTED_AIRPORTS);
    const store = raw ? JSON.parse(raw) : {};
    store[apt.icao.toUpperCase()] = {
      fbos: apt.fbos || [],
      best_price: apt.best_price,
      primary_fuel: apt.primary_fuel,
      fuels_available: apt.fuels_available || [],
      last_updated: apt.last_updated,
      fetched_at: apt.fetched_at || new Date().toISOString()
    };
    localStorage.setItem(STORAGE_KEYS.PERSISTED_AIRPORTS, JSON.stringify(store));
  } catch (e) {
    console.warn("Could not persist airport to localStorage:", e);
  }
}

export function loadPersistedAirports() {
  cleanLegacyStorage();
  try {
    const raw = localStorage.getItem(STORAGE_KEYS.PERSISTED_AIRPORTS);
    return raw ? JSON.parse(raw) : {};
  } catch (e) {
    console.warn("Could not load persisted airports:", e);
    return {};
  }
}

export function persistOriginAirport(apt) {
  try {
    if (apt && apt.icao) {
      localStorage.setItem(STORAGE_KEYS.ORIGIN_AIRPORT, JSON.stringify({
        icao: apt.icao,
        faa: apt.faa || "",
        name: apt.name || "",
        lat: apt.lat,
        lon: apt.lon
      }));
    } else {
      localStorage.removeItem(STORAGE_KEYS.ORIGIN_AIRPORT);
    }
  } catch (e) {
    console.warn("Could not persist origin airport:", e);
  }
}

export function loadSavedOriginAirport() {
  try {
    const raw = localStorage.getItem(STORAGE_KEYS.ORIGIN_AIRPORT);
    return raw ? JSON.parse(raw) : null;
  } catch (e) {
    return null;
  }
}

export function persistDestinationAirport(apt) {
  try {
    if (apt && apt.icao) {
      localStorage.setItem(STORAGE_KEYS.DESTINATION_AIRPORT, JSON.stringify({
        icao: apt.icao,
        faa: apt.faa || "",
        name: apt.name || "",
        lat: apt.lat,
        lon: apt.lon
      }));
    } else {
      localStorage.removeItem(STORAGE_KEYS.DESTINATION_AIRPORT);
    }
  } catch (e) {
    console.warn("Could not persist destination airport:", e);
  }
}

export function loadSavedDestinationAirport() {
  try {
    const raw = localStorage.getItem(STORAGE_KEYS.DESTINATION_AIRPORT);
    return raw ? JSON.parse(raw) : null;
  } catch (e) {
    return null;
  }
}

export function persistRangeValue(val) {
  try {
    localStorage.setItem(STORAGE_KEYS.SAVED_RANGE, String(val));
  } catch (e) {}
}

export function loadSavedRangeValue() {
  try {
    const v = localStorage.getItem(STORAGE_KEYS.SAVED_RANGE);
    return v ? parseInt(v, 10) : 400;
  } catch (e) {
    return 400;
  }
}
