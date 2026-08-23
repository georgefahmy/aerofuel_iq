/**
 * spatial.js - Geographic and spatial calculations, Haversine formulas, and spatial grid indexing.
 */

import { CONFIG, STATE } from "./config.js";

const EARTH_RADIUS_MILES = 3958.8;
const EARTH_RADIUS_NM = 3440.065;
const EARTH_RADIUS_KM = 6371.0;

export function toRadians(degrees) {
  return degrees * (Math.PI / 180);
}

export function toDegrees(radians) {
  return radians * (180 / Math.PI);
}

/**
 * Calculates Great-Circle distance using the Haversine formula.
 * @param {number} lat1 
 * @param {number} lon1 
 * @param {number} lat2 
 * @param {number} lon2 
 * @param {string} unit "mi" | "NM" | "km"
 * @returns {number} distance
 */
export function haversineDistance(lat1, lon1, lat2, lon2, unit = "mi") {
  const dLat = toRadians(lat2 - lat1);
  const dLon = toRadians(lon2 - lon1);
  const a =
    Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos(toRadians(lat1)) *
      Math.cos(toRadians(lat2)) *
      Math.sin(dLon / 2) *
      Math.sin(dLon / 2);
  const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));

  let r = EARTH_RADIUS_MILES;
  if (unit === "NM") r = EARTH_RADIUS_NM;
  else if (unit === "km") r = EARTH_RADIUS_KM;

  return r * c;
}

/**
 * Calculates initial true course bearing between two coordinates in degrees (0-359°).
 */
export function calculateBearing(lat1, lon1, lat2, lon2) {
  const y = Math.sin(toRadians(lon2 - lon1)) * Math.cos(toRadians(lat2));
  const x =
    Math.cos(toRadians(lat1)) * Math.sin(toRadians(lat2)) -
    Math.sin(toRadians(lat1)) *
      Math.cos(toRadians(lat2)) *
      Math.cos(toRadians(lon2 - lon1));
  const b = toDegrees(Math.atan2(y, x));
  return (b + 360) % 360;
}

/**
 * Converts degree bearing into 16-wind cardinal direction.
 */
export function getCardinalDirection(bearing) {
  const directions = [
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"
  ];
  const index = Math.round(bearing / 22.5) % 16;
  return directions[index];
}

/**
 * Builds in-memory 2D spatial grid hash for ultra-fast radius querying.
 */
export function buildSpatialGridIndex(airports = STATE.airports, gridSize = CONFIG.SPATIAL_GRID_SIZE_DEG) {
  STATE.spatialGrid.clear();
  for (const apt of airports) {
    if (typeof apt.lat !== "number" || typeof apt.lon !== "number") continue;
    const gridX = Math.floor(apt.lat / gridSize);
    const gridY = Math.floor(apt.lon / gridSize);
    const key = `${gridX}:${gridY}`;
    if (!STATE.spatialGrid.has(key)) {
      STATE.spatialGrid.set(key, []);
    }
    STATE.spatialGrid.get(key).push(apt);
  }
}

/**
 * Queries the spatial grid to quickly return candidate airports within bounding box.
 */
export function querySpatialGrid(centerLat, centerLon, radiusMiles) {
  const gridSize = CONFIG.SPATIAL_GRID_SIZE_DEG;
  const latDelta = radiusMiles / 69.0;
  const lonDelta = radiusMiles / (69.0 * Math.cos(toRadians(centerLat)) || 1);

  const minLat = centerLat - latDelta;
  const maxLat = centerLat + latDelta;
  const minLon = centerLon - lonDelta;
  const maxLon = centerLon + lonDelta;

  const minGridX = Math.floor(minLat / gridSize);
  const maxGridX = Math.floor(maxLat / gridSize);
  const minGridY = Math.floor(minLon / gridSize);
  const maxGridY = Math.floor(maxLon / gridSize);

  const candidates = [];
  for (let x = minGridX; x <= maxGridX; x++) {
    for (let y = minGridY; y <= maxGridY; y++) {
      const cell = STATE.spatialGrid.get(`${x}:${y}`);
      if (cell) {
        for (let i = 0; i < cell.length; i++) {
          candidates.push(cell[i]);
        }
      }
    }
  }
  return candidates;
}

/**
 * Computes distance and vector from origin airport to a target airport.
 */
export function getOriginDistanceInfo(apt, origin = STATE.originAirport, unit = STATE.displayUnit) {
  if (!origin || !apt) return null;
  const dist = haversineDistance(origin.lat, origin.lon, apt.lat, apt.lon, unit);
  const bearing = calculateBearing(origin.lat, origin.lon, apt.lat, apt.lon);
  const dir = getCardinalDirection(bearing);
  return {
    distance: dist,
    distFormatted: `${Math.round(dist).toLocaleString()} ${unit}`,
    bearing: Math.round(bearing),
    direction: dir,
    originIdent: origin.icao || origin.faa || "Origin"
  };
}
