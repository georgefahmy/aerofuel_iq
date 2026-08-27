# 🛩️ AeroFuel IQ — Aviation Fuel Radar & Operations Dashboard

[![Radar Version](https://img.shields.io/badge/Radar-v2.5.29-sky_blue.svg)](README.md)
[![Python Version](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](server/server.py)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-232%20Passing-brightgreen.svg)](tests/)

**AeroFuel IQ Radar** is a real-time aviation fuel intelligence, flight route planning, and operations dashboard built for pilots, fleet operators, and general aviation (GA) aircraft owners. It provides instantaneous nationwide fuel price radar coverage, dynamic 5-tier price quantile filtering, comprehensive FBO retail fuel grade breakdowns (100LL Self/Full, UL94, 100UL, 100R, Mogas, SAF, Jet-A), authoritative runway dimensions, harmonized communication frequencies (CTAF/UNICOM, Tower, AWOS/ATIS, Approach/Radar, Ground, Departure), and multi-unit distance vector tracking across statutory miles (`mi`), nautical miles (`NM`), and kilometers (`km`).

<p align="center">
  <img src="docs/images/dashboard_overview.png" alt="AeroFuel IQ Radar Dashboard Overview" width="100%" />
</p>

---

## 📋 Table of Contents

- [Key Features](#-key-features)
- [Visual Showcase & Screenshots](#-visual-showcase--screenshots)
  - [1. Interactive Dashboard & Top Navigation](#1-interactive-dashboard--top-navigation)
  - [2. Cross-Country Flight Route Planning](#2-cross-country-flight-route-planning)
  - [3. Nationwide Fuel Radar Coverage](#3-nationwide-fuel-radar-coverage)
  - [4. Ranked Radar Sidebar & Price Tiers](#4-ranked-radar-sidebar--price-tiers)
  - [5. Airport Intelligence Modal & Live Savings Banner](#5-airport-intelligence-modal--live-savings-banner)
- [Quick Start](#-quick-start)
- [User Guide](#-user-guide)
  - [1. Searching Airports](#1-searching-airports)
  - [2. Price Quantile Filtering](#2-price-quantile-filtering)
  - [3. Setting Origin & Radius Controls](#3-setting-origin--radius-controls)
  - [4. Cross-Country Route Planner](#4-cross-country-route-planner)
  - [5. Fuel Price Tiers & Color Hierarchy](#5-fuel-price-tiers--color-hierarchy)
  - [6. Minimizable Radar Sidebar](#6-minimizable-radar-sidebar)
  - [7. Harmonized Radio Frequencies & Modal Directory](#7-harmonized-radio-frequencies--modal-directory)
  - [8. Single Source of Truth & Data Sync](#8-single-source-of-truth--data-sync)
- [API Reference](#-api-reference)
- [Project Architecture](#-project-architecture)
- [Automated Testing](#-automated-testing)
- [License](#-license)

---

## ⚡ Key Features

- **🏷️ Real-Time Price Quantile Filtering**: Instant dropdown filter positioned beside fuel types with dynamic dollar boundaries and color coding (Lowest 20% Ultra-Cheap, 20%–40% Budget, 40%–60% Moderate, 60%–80% High, Top 20% Expensive, All Priced Only, Unsearched).
- **📻 Harmonized Radio Frequencies & Directory**: Singular `CTAF / UNICOM` advisory display, dedicated `AWOS / ATIS` weather, `Approach / Radar`, `Ground Control`, and an **All Radio Communications** directory parsed from authoritative FAA/OurAirports feeds.
- **🗺️ Cross-Country Flight Route Planning**: Intelligent multi-stop fuel routing connecting any Origin to Destination (e.g. `KSQL` to `KDEN` or `KWVI` to `KJFK`) with customizable aircraft fuel range limits (`NM`), waypoint fuel rate evaluations, and leg distance breakdowns.
- **🎯 Radius Search & Distance Radar**: Instant radius scanning centered on any origin airport, configurable from 5 to 500+ miles with dynamic distance units (`mi`, `NM`, `km`).
- **💰 Lowest in Radius Savings Calculator**: Instant banner computing per-gallon savings and total tank fuel savings (e.g. on 50 gal fill-ups) against regional radius averages.
- **⛽ Multi-Grade FBO Retail Pricing**: Direct AirNav scraping for 100LL (Self & Full-Serve), UL94, 100UL, 100R, Mogas, SAF, and Jet-A with automatic 3-day local caching.
- **📁 Single Source of Truth (`/data/` & `.airnav_cache/`)**: All cached fuel quotes and baseline CSVs (`airports.csv`, `airport-frequencies.csv`, `runways.csv`) are stored centrally and stream dynamically across all browsers and ports.
- **⚡ Ultra-Fast Memory Footprint**: Pre-encoded byte catalog (`airports_summary.json`) streams in 2ms with hardware-accelerated GPU map canvas and 10x faster continuous wheel zooming.
- **📊 Ranked Radar Sidebar**: Minimizable and expandable radar list showing cheapest fuel, price averages, and mileage.

---

## 📸 Visual Showcase & Screenshots

### 1. Interactive Dashboard & Top Navigation
The main dashboard integrates quick airport search, piston fuel type selection, the **Price Quantile** filter, service mode filters, search radius HUD, interactive GPU canvas map, and the ranked radar sidebar.

<p align="center">
  <img src="docs/images/dashboard_overview.png" alt="AeroFuel IQ Radar Dashboard Overview" width="100%" />
</p>

---

### 2. Cross-Country Flight Route Planning
Plan long-distance flights with automated fuel stop recommendations based on your aircraft's max nautical range. Features step-by-step waypoint itinerary breakdown, detour penalty metrics, and fuel rate comparisons at every intermediate airport.

<p align="center">
  <img src="docs/images/flight_route_planner.png" alt="Cross-Country Flight Route Planner" width="100%" />
</p>

---

### 3. Nationwide Fuel Radar Coverage
Explore 5,000+ public-use airports with instantaneous visual density, price tier color-coding, and confirmed fuel availability across the entire United States.

<p align="center">
  <img src="docs/images/nationwide_radar_map.png" alt="Nationwide Aviation Fuel Radar Map" width="100%" />
</p>

---

### 4. Ranked Radar Sidebar & Price Tiers
<table>
  <tr>
    <td width="50%" align="center"><b>📊 Ranked Radar Airports Sidebar</b></td>
    <td width="50%" align="center"><b>🏷️ Fuel Price Tiers & Legend</b></td>
  </tr>
  <tr>
    <td valign="top">
      <img src="docs/images/radar_airports_sidebar.png" alt="Radar Airports Ranked Sidebar" width="100%" />
      <p align="left"><i>Real-time list of all candidate airports in the search radius, showing lowest price, average price, distances, and fuel grades.</i></p>
    </td>
    <td valign="top">
      <img src="docs/images/fuel_price_tiers_legend.png" alt="Fuel Price Tiers Legend" width="100%" />
      <p align="left"><i>Dynamic 5-tier quintile color scale, distinct magenta pink for premium fuel, red outline for confirmed no-avgas fields, and interactive click-to-filter support.</i></p>
    </td>
  </tr>
</table>

---

### 5. Airport Intelligence Modal & Live Savings Banner
<table>
  <tr>
    <td width="55%" align="center"><b>✈️ Airport Specifications & Radio Directory</b></td>
    <td width="45%" align="center"><b>💰 Lowest-in-Radius Savings HUD</b></td>
  </tr>
  <tr>
    <td valign="top">
      <img src="docs/images/airport_details_modal.png" alt="Airport Details Modal" width="100%" />
      <p align="left"><i>Displays singular CTAF/UNICOM, AWOS/ATIS Weather, Approach Radar, runways, FBO retail pricing, and the <b>All Radio Communications</b> directory.</i></p>
    </td>
    <td valign="top">
      <img src="docs/images/lowest_price_banner.png" alt="Lowest in Radius Savings Banner" width="100%" />
      <p align="left"><i>Floating HUD highlight calculating per-gallon savings and total tank savings relative to radius averages.</i></p>
    </td>
  </tr>
</table>

---

## 🚀 Quick Start

### 1. Requirements
- Python 3.9 or higher
- Modern web browser (Chrome, Firefox, Safari, Edge)

### 2. Start Local Server
Run the included startup script:
```bash
./start_server.sh 8080
```

The server will perform environment checks, verify data files, and launch the application:
```text
======================================================================
 🛩️  AeroFuel IQ Radar v2.5.29 - Aviation Fuel Operations Dashboard
======================================================================
🏷️  Radar Version       : v2.5.29
🐍 Python Environment   : Python 3.x
----------------------------------------------------------------------
📂 Authoritative Data Files:
   • airports.csv           : Present (~85940 rows)
   • airport-frequencies.csv: Present (~30341 rows)
   • runways.csv            : Present (~48188 rows)
   • airports_summary.json  : Ready (2.1M fast catalog)
----------------------------------------------------------------------
🚀 Starting AeroFuel IQ Radar Server v2.5.29 on port 8080...
🌐 Dashboard Web UI       : http://localhost:8080
📡 Server Health Endpoint : http://localhost:8080/api/health
```

Open **`http://localhost:8080`** in your browser.

---

## 📖 User Guide

### 1. Searching Airports
- Type any airport **ICAO** (e.g. `KSQL`, `KBOI`), **FAA LID** (e.g. `SQL`, `E16`, `6P7`), city name, or facility title into the top search bar.
- Instant autocomplete suggestions display city, state, elevation, and lowest fuel quote.
- Select an airport to automatically center the map and view its detail modal.

### 2. Price Quantile Filtering
- Next to the **"All Avgas"** fuel type dropdown, use the **Price Tier** selector to filter by network quantiles:
  - 🟢 **Lowest 20% (Ultra-Cheap)** — Focuses on the most economical fuel stops.
  - 🔵 **20%–40% (Budget)** — Below-average affordable rates.
  - 🔷 **40%–60% (Moderate)** — Typical median regional rates.
  - 🟠 **60%–80% (High)** — Above-average fuel rates.
  - 🔴 **Top 20% (Expensive)** — Highest rates in network.
  - ⛽ **All Priced Only** — Restricts map to airfields with verified live fuel rates.
- Clicking any row in the **Fuel Legend HUD** (bottom-left) instantly toggles that quantile filter!

### 3. Setting Origin & Radius Controls
- Click **"Set as Radar Center"** in any airport popup or detail view.
- Adjust the **Radar Radius** slider (10 mi to 500 mi) or click the preset chips (`25`, `50`, `100`, `250`, `500`).
- Toggle distance units between **Statute Miles (`mi`)**, **Nautical Miles (`NM`)**, and **Kilometers (`km`)**.
- The map draws an interactive radar ring and distance vector lines pointing to nearby airports.

### 4. Cross-Country Route Planner
- Enter an **Origin Airport** and a **Destination Airport** (e.g., `KSQL` to `KDEN`).
- Set your aircraft's max comfortable fuel range (e.g., `400 NM`).
- Click **"Plan Route"** to plot optimized fuel stop waypoints and review total flight distance and fuel pricing along the flight corridor.

### 5. Fuel Price Tiers & Color Hierarchy
- **🟢 Ultra-Cheap (Best Value)**: Bottom 20% lowest prices in network (Emerald Green).
- **🔵 Budget (Cheap)**: 20%–40% percentile (Cyan / Teal).
- **🔷 Moderate (Average)**: 40%–60% median price range (Sky Blue).
- **🟡 High (Above Avg)**: 60%–80% percentile (Amber / Orange).
- **🌸 Expensive (Premium)**: Top 20% highest rates (Vivid Magenta / Fuchsia Pink).
- **⭕ No Fuel Confirmed**: Searched on AirNav and confirmed no commercial piston fuel available (Rose-Red Ring).
- **⚪ Unsearched / On-Demand**: Neutral slate dot indicating price lookup is available on-demand.

### 6. Minimizable Radar Sidebar
- Located on the right side of the dashboard.
- Lists all candidate airports within your current radar radius sorted by lowest fuel price or distance.
- Click the **Minimize/Expand Toggle (`▼`)** in the sidebar header to collapse the list into a compact header bar when you need full map visibility.

### 7. Harmonized Radio Frequencies & Modal Directory
Clicking an airport marker opens the full intelligence modal:
- **Harmonized CTAF / UNICOM**: Non-towered airfields display a singular advisory card (e.g. `CTAF / UNICOM: 123.00 MHz` for `6P7`), avoiding conflicting duplicate frequencies.
- **AWOS / ATIS Weather**: Real-time automated weather frequency.
- **Approach / Radar**: Approach control and radar advisory frequencies.
- **Runway Dimensions & Surface**: e.g., `12/30: 2,600 ft (Asphalt)`.
- **📻 All Radio Communications**: Full directory of all frequencies published for that facility.
- **FBO Fuel Breakdown**: Full breakdown of all FBO operators, phone numbers, notes, and individual fuel grade prices.

### 8. Single Source of Truth & Data Sync
- All cached fuel rates (`.airnav_cache/`) and baseline OurAirports CSVs (`airports.csv`, `airport-frequencies.csv`, `runways.csv`) are stored centrally in the **[`/data`](data)** folder.
- Dynamic `/api/airports` streaming serves cached fuel rates to any browser, client, or port with zero client-side caching dependency.
- Run `python3 server/fetch_fuel_data.py --sync-ourairports` to update CSVs directly into `/data` at any time.

---

## 🔌 API Reference

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/airports` | `GET` | Streams the compact nationwide catalog summary (`airports_summary.json`) with real-time cached fuel rates. |
| `/api/airport/<ICAO>` | `GET` | Retrieves full details (runways, harmonized frequencies, FBO prices) for a single airport. |
| `/api/airnav?icao=<ICAO>` | `GET` | Fetches live AirNav fuel pricing and regional survey data for an ICAO (cached for 3 days). |
| `/api/airnav/route` | `GET` | Computes multi-stop fuel flight routing between origin and destination with range constraints. |
| `/api/airnav/sync` | `POST` | Triggers batch live fuel synchronization for specified airport ICAOs. |
| `/api/ourairports/sync` | `GET` | Downloads fresh OurAirports CSVs into `/data/` and rebuilds the database. |
| `/api/health` | `GET` | Returns server health status and version metadata. |

---

## 🏗️ Project Architecture

```
aerofuel_iq/
├── index.html                    # Main single-page radar dashboard UI
├── css/
│   └── style.css                 # Dark-mode responsive HUD styles & color-coded tiers
├── js/
│   └── app.js                    # Leaflet map engine, GPU canvas, radar & state logic
├── docs/
│   └── images/                   # Dashboard screenshots & documentation visual assets
├── server/
│   ├── server.py                 # Fast HTTP server, real-time catalog streamer & REST API
│   ├── airnav_client.py          # AirNav parser & 3-day multi-tier file cache
│   ├── build_airport_database.py # OurAirports CSV compiler & catalog generator
│   └── fetch_fuel_data.py        # Data ingestion, sync CLI & price fetcher
├── data/
│   ├── airports.csv              # Authoritative airport locations
│   ├── airport-frequencies.csv   # Communication frequencies
│   ├── runways.csv               # Runway dimensions and surface types
│   └── airports_summary.json     # Pre-encoded fast catalog feed (2.1MB)
├── .airnav_cache/                # Cached individual airport AirNav JSON records
├── tests/
│   └── test_fuel_lookup.py       # Automated unit test suite (232 tests)
├── start_server.sh               # Executable startup script
└── README.md                     # Documentation & User Guide
```

---

## 🧪 Automated Testing

AeroFuel IQ includes a comprehensive 232-test suite covering HTML parsing, OurAirports CSV compilation, frequency harmonization, price quantile filtering, spatial calculations, caching, and REST endpoints.

Run the test suite via:
```bash
python3 -m unittest discover -s tests
```

---

## 📜 License

This project is open source and available under the [MIT License](LICENSE).
