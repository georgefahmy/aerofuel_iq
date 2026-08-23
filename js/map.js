/**
 * map.js - Leaflet Map initialization, tri-unit scale control, canvas background dot layer, and smooth zoom.
 */

import { CONFIG, STATE } from "./config.js";
import { getPriceTier, getTierColor, extractBestPrice } from "./utils.js";

export let map = null;
export let radiusCircle = null;
export let canvasLayer = null;
export let routeLayerGroup = null;
export let activeAirportPopup = null;

export function setActiveAirportPopup(p) {
  activeAirportPopup = p;
}

/**
 * Custom Tri-Unit Scale Control for Leaflet.
 */
function createTriUnitScaleControl() {
  if (typeof L === "undefined" || !L.Control) return null;

  const TriUnitScale = L.Control.extend({
    options: {
      position: "bottomleft",
      maxWidth: 160
    },

    onAdd: function (mapInstance) {
      this._map = mapInstance;
      const container = L.DomUtil.create("div", "leaflet-control-tri-scale");
      this._container = container;

      this._miBar = L.DomUtil.create("div", "tri-scale-line tri-scale-mi", container);
      this._nmBar = L.DomUtil.create("div", "tri-scale-line tri-scale-nm", container);
      this._kmBar = L.DomUtil.create("div", "tri-scale-line tri-scale-km", container);

      mapInstance.on("moveend zoomend", this._update, this);
      this._update();
      return container;
    },

    onRemove: function (mapInstance) {
      mapInstance.off("moveend zoomend", this._update, this);
    },

    _update: function () {
      if (!this._map) return;
      const bounds = this._map.getBounds();
      const centerLat = (bounds.getSouth() + bounds.getNorth()) / 2;
      const p1 = this._map.latLngToLayerPoint([centerLat, bounds.getWest()]);
      const p2 = this._map.latLngToLayerPoint([centerLat, bounds.getEast()]);
      const metersPerPixel = this._map.distance([centerLat, bounds.getWest()], [centerLat, bounds.getEast()]) / Math.abs(p2.x - p1.x);

      if (isNaN(metersPerPixel) || metersPerPixel <= 0) return;

      const maxMeters = metersPerPixel * this.options.maxWidth;
      const maxMiles = maxMeters / 1609.34;
      const maxNM = maxMeters / 1852.0;
      const maxKm = maxMeters / 1000.0;

      const miRound = this._getRoundNum(maxMiles);
      const nmRound = this._getRoundNum(maxNM);
      const kmRound = this._getRoundNum(maxKm);

      const miPx = (miRound * 1609.34) / metersPerPixel;
      const nmPx = (nmRound * 1852.0) / metersPerPixel;
      const kmPx = (kmRound * 1000.0) / metersPerPixel;

      this._miBar.style.width = `${Math.round(miPx)}px`;
      this._miBar.innerText = `${miRound} mi`;

      this._nmBar.style.width = `${Math.round(nmPx)}px`;
      this._nmBar.innerText = `${nmRound} NM`;

      this._kmBar.style.width = `${Math.round(kmPx)}px`;
      this._kmBar.innerText = `${kmRound} km`;
    },

    _getRoundNum: function (val) {
      if (val >= 100) return Math.floor(val / 50) * 50 || 50;
      if (val >= 20) return Math.floor(val / 10) * 10 || 10;
      if (val >= 5) return Math.floor(val / 5) * 5 || 5;
      if (val >= 1) return Math.floor(val) || 1;
      return Number(val.toFixed(1));
    }
  });

  return new TriUnitScale();
}

/**
 * Initializes the Canvas background layer for rendering background airport dots without DOM elements.
 */
function initCanvasDotLayer(mapInstance) {
  if (typeof L === "undefined") return null;

  const CanvasLayer = L.Layer.extend({
    onAdd: function (m) {
      this._map = m;
      this._canvas = L.DomUtil.create("canvas", "leaflet-airport-canvas-layer");
      this._canvas.style.position = "absolute";
      this._canvas.style.left = "0";
      this._canvas.style.top = "0";
      this._canvas.style.pointerEvents = "none";
      this._canvas.style.zIndex = "350";

      const pane = m.getPane("overlayPane");
      pane.appendChild(this._canvas);

      m.on("move zoom resize moveend zoomend", this._render, this);
      this._render();
    },

    onRemove: function (m) {
      m.off("move zoom resize moveend zoomend", this._render, this);
      if (this._canvas && this._canvas.parentNode) {
        this._canvas.parentNode.removeChild(this._canvas);
      }
    },

    _render: function () {
      if (!this._map || !this._canvas) return;
      const size = this._map.getSize();
      const bounds = this._map.getBounds();
      const origin = this._map.latLngToLayerPoint(bounds.getNorthWest());

      this._canvas.width = size.x;
      this._canvas.height = size.y;
      L.DomUtil.setPosition(this._canvas, origin);

      const ctx = this._canvas.getContext("2d");
      ctx.clearRect(0, 0, size.x, size.y);

      const currentZoom = this._map.getZoom();
      if (currentZoom < 5) return;

      const dotRadius = currentZoom <= 6 ? 2.0 : currentZoom <= 8 ? 2.8 : 3.5;
      const bNorth = bounds.getNorth();
      const bSouth = bounds.getSouth();
      const bEast = bounds.getEast();
      const bWest = bounds.getWest();

      for (let i = 0; i < STATE.airports.length; i++) {
        const apt = STATE.airports[i];
        if (apt.lat < bSouth || apt.lat > bNorth || apt.lon < bWest || apt.lon > bEast) {
          continue;
        }

        const point = this._map.latLngToContainerPoint([apt.lat, apt.lon]);
        const price = extractBestPrice(apt);
        const tier = getPriceTier(price);
        const color = getTierColor(tier);

        ctx.beginPath();
        ctx.arc(point.x, point.y, dotRadius, 0, 2 * Math.PI, false);
        ctx.fillStyle = color;
        ctx.fill();
        ctx.lineWidth = 0.8;
        ctx.strokeStyle = "rgba(15, 23, 42, 0.7)";
        ctx.stroke();
      }
    }
  });

  return new CanvasLayer();
}

/**
 * Initializes Leaflet Map instance.
 */
export function initMap() {
  if (typeof L === "undefined") {
    console.error("Leaflet library not loaded.");
    return null;
  }

  map = L.map("map", {
    center: [CONFIG.DEFAULT_LAT, CONFIG.DEFAULT_LON],
    zoom: CONFIG.DEFAULT_ZOOM,
    zoomControl: false,
    attributionControl: false
  });

  // Dark Theme Basemap Tiles (CartoDB Dark Matter)
  L.tileLayer("https://{s}.basemaps.cartocdn.com/rastertiles/dark_all/{z}/{x}/{y}{r}.png", {
    maxZoom: 19,
    subdomains: "abcd"
  }).addTo(map);

  // Zoom control top right
  L.control.zoom({ position: "topright" }).addTo(map);

  // Tri-Unit Scale Control bottom left
  const scale = createTriUnitScaleControl();
  if (scale) scale.addTo(map);

  // Search Radar Circle (meters: 1 mile = 1609.34 meters)
  const radiusMeters = CONFIG.DEFAULT_RADIUS_MILES * 1609.34;
  radiusCircle = L.circle([CONFIG.DEFAULT_LAT, CONFIG.DEFAULT_LON], {
    radius: radiusMeters,
    color: "#06b6d4",
    weight: 1.8,
    opacity: 0.8,
    fillColor: "#0891b2",
    fillOpacity: 0.1,
    dashArray: "6, 6",
    interactive: false
  }).addTo(map);

  // Route layer group
  routeLayerGroup = L.layerGroup().addTo(map);

  // Background Canvas Dot Layer
  canvasLayer = initCanvasDotLayer(map);
  if (canvasLayer) canvasLayer.addTo(map);

  return map;
}

/**
 * Updates radius radar circle position and size on the map.
 */
export function updateRadiusCircle(lat = STATE.centerLat, lon = STATE.centerLon, radiusMiles = STATE.radiusMiles) {
  if (!radiusCircle) return;
  const meters = radiusMiles * 1609.34;
  radiusCircle.setLatLng([lat, lon]);
  radiusCircle.setRadius(meters);
}
