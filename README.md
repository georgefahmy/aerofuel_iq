# 🛩️ AeroFuel IQ — Aviation Fuel Radar & Operations Dashboard

[![Radar Version](https://img.shields.io/badge/Radar-v2.5.27-sky_blue.svg)](file:///Users/GFahmy/Documents/projects/aerofuel_iq/README.md)
[![Python Version](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](file:///Users/GFahmy/Documents/projects/aerofuel_iq/server/server.py)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](file:///Users/GFahmy/Documents/projects/aerofuel_iq/LICENSE)

**AeroFuel IQ Radar** is a real-time aviation fuel intelligence and flight planning dashboard for pilots, fleet operators, and general aviation (GA) aircraft owners. It provides instantaneous nationwide fuel price radar coverage, comprehensive FBO fuel grade breakdowns (100LL Self/Full, UL94, 100UL, 100R, Mogas, SAF, Jet-A), runway dimensions, communication frequencies (Tower, CTAF, UNICOM, Ground, ATIS), and distance vector tracking across statutory miles (`mi`), nautical miles (`NM`), and kilometers (`km`).

<p align="center">
  <img src="docs/images/dashboard_overview.png" alt="AeroFuel IQ Radar Dashboard Overview" width="100%" />
</p>

---

## 📋 Table of Contents

- [Features](#-key-features)
- [Visual Showcase & Screenshots](#-visual-showcase--screenshots)
  - [Cross-Country Flight Route Planning](#1-cross-country-flight-route-planning)
  - [Nationwide Fuel Radar Coverage](#2-nationwide-fuel-radar-coverage)
  - [Ranked Radar Sidebar & Price Tiers](#3-ranked-radar-sidebar--price-tiers)
  - [Airport Intelligence Modal & Live Savings Banner](#4-airport-intelligence-modal--live-savings-banner)
- [Quick Start](#-quick-start)
- [User Guide](#-user-guide)
  - [1. Searching Airports](#1-searching-airports)
  - [2. Setting Origin & Radius Controls](#2-setting-origin--radius-controls)
  - [3. Cross-Country Route Planner](#3-cross-country-route-planner)
  - [4. Fuel Price Tiers & Color Hierarchy](#4-fuel-price-tiers--color-hierarchy)
  - [5. Minimizable Radar Sidebar](#5-minimizable-radar-sidebar)
  - [6. Airport Details Modal & Popup](#6-airport-details-modal--popup)
  - [7. Fuel Feeds & Data Source Sync](#7-fuel-feeds--data-source-sync)
- [API Reference](#-api-reference)
- [Project Architecture](#-project-architecture)
- [Automated Testing](#-automated-testing)
- [License](#-license)

---

## ⚡ Key Features

- **🗺️ Cross-Country Flight Route Planning**: Intelligent multi-stop fuel routing connecting any Origin to Destination (e.g. `WVI` to `JFK`) with customizable aircraft fuel range limits (`NM`), step-by-step waypoint fuel pricing, and total leg distance calculations.
- **🎯 Radius Search & Distance Radar**: Instant radius scanning centered on any origin airport, configurable from 5 to 500+ miles with dynamic distance units (`mi`, `NM`, `km`).
- **💰 Lowest in Radius Savings Calculator**: Instant banner computing per-gallon savings and total tank fuel savings (e.g. on 50 gal fill-ups) against regional radius averages.
- **⛽ Real-Time FBO Retail Fuel Pricing**: Direct live AirNav scraping for 100LL (Self & Full-Serve), UL94, 100UL, 100R, Mogas, SAF, and Jet-A with 3-day local caching.
- **📡 Master Authoritative Dataset**: Integrated with OurAirports CSV baseline (`airports.csv`, `airport-frequencies.csv`, `runways.csv`) covering 5,000+ US public airports.
- **⚡ Ultra-Fast Memory Footprint**: Pre-encoded byte catalog (`airports_summary.json`) streams in 8ms with < 60MB browser V8 memory footprint.
- **📐 Interactive Zero-Drift Map**: Multi-layer basemap support, hardware-accelerated GPU canvas layer, distance vector line HUD, and interactive circle radar.
- **📊 Ranked Radar Sidebar**: Minimizable and expandable radar list showing cheapest fuel, price averages, and mileage.

---

## 📸 Visual Showcase & Screenshots

### 1. Cross-Country Flight Route Planning
Plan long-distance flights with automated fuel stop recommendations based on your aircraft's max nautical range. Features step-by-step itinerary breakdown, detour penalty metrics, and fuel rate comparisons at every intermediate airport.

<p align="center">
  <img src="docs/images/flight_route_planner.png" alt="Cross-Country Flight Route Planner" width="100%" />
</p>

---

### 2. Nationwide Fuel Radar Coverage
Explore 5,000+ public-use airports with instantaneous visual density, price tier color-coding, and confirmed fuel availability across the entire United States.

<p align="center">
  <img src="docs/images/nationwide_radar_map.png" alt="Nationwide Aviation Fuel Radar Map" width="100%" />
</p>

---

### 3. Ranked Radar Sidebar & Price Tiers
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
      <p align="left"><i>Dynamic 5-tier quintile color scale, distinct magenta pink for premium fuel, red outline for confirmed no-avgas fields, and unsearched dots.</i></p>
    </td>
  </tr>
</table>

---

### 4. Airport Intelligence Modal & Live Savings Banner
<table>
  <tr>
    <td width="55%" align="center"><b>✈️ Airport Specifications & FBO Directory</b></td>
    <td width="45%" align="center"><b>💰 Lowest-in-Radius Savings HUD</b></td>
  </tr>
  <tr>
    <td valign="top">
      <img src="docs/images/airport_details_modal.png" alt="Airport Details Modal" width="100%" />
      <p align="left"><i>Instant display of authentic runways, frequencies (CTAF/Tower/UNICOM), coordinates, and live FBO fuel rate breakdowns.</i></p>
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
- Bash shell (macOS / Linux / WSL)

### 2. Start Local Server
Run the included startup script:
```bash
./start_server.sh 8080
```

The server will perform environment checks, verify data files, and launch the application:
```text
======================================================================
 🛩️  AeroFuel IQ Radar v2.5.18 - Aviation Fuel Operations Dashboard
======================================================================
🏷️  Radar Version       : v2.5.18
🐍 Python Environment   : Python 3.14.3
----------------------------------------------------------------------
📂 Authoritative Data Files:
   • airports.csv           : Present (~85940 rows)
   • airport-frequencies.csv: Present (~30341 rows)
   • runways.csv            : Present (~48188 rows)
   • airports_summary.json  : Ready (2.1M fast catalog)
----------------------------------------------------------------------
🚀 Starting AeroFuel IQ Radar Server v2.5.18 on port 8080...
🌐 Dashboard Web UI       : http://localhost:8080
📡 Server Health Endpoint : http://localhost:8080/api/health
```

Open **`http://localhost:8080`** in your browser.

---

## 📖 User Guide

### 1. Searching Airports
- Type any airport **ICAO** (e.g. `KSQL`, `KBOI`), **FAA** (e.g. `SQL`, `E16`), city name, or airport title into the top search bar.
- Instant search suggestions display city, state, and lowest fuel quote.
- Select an airport to center the map and view its detail modal.

### 2. Setting Origin & Radius Controls
- Click **"Set as Radar Center"** in any airport popup or detail view.
- Adjust the **Radar Radius** slider (10 mi to 500 mi) or click the preset chips (`25`, `50`, `100`, `250`, `500`).
- Toggle distance units between **Statute Miles (`mi`)**, **Nautical Miles (`NM`)**, and **Kilometers (`km`)**.
- The map draws an interactive radar ring and distance vector lines pointing to nearby airports.

### 3. Cross-Country Route Planner
- Enter an **Origin Airport** and a **Destination Airport** (e.g., `WVI` to `JFK`).
- Set your aircraft's max comfortable fuel range (e.g., `400 NM`).
- Click **"Plan Route"** to plot optimized fuel stop waypoints and review total flight distance and fuel pricing along the corridor.

### 4. Fuel Price Tiers & Color Hierarchy
- **🟢 Ultra-Cheap (Best Value)**: Bottom 20% lowest prices in network (Emerald Green).
- **🔵 Budget (Cheap)**: 20%–40% percentile (Cyan / Teal).
- **🔷 Moderate (Average)**: 40%–60% median price range (Sky Blue).
- **🟡 High (Above Avg)**: 60%–80% percentile (Amber / Orange).
- **🌸 Expensive (Premium)**: Top 20% highest rates (Vivid Magenta / Fuchsia Pink).
- **⭕ No Fuel Confirmed**: Searched on AirNav and confirmed no commercial piston fuel available (Rose-Red Ring).
- **⚪ Unsearched / On-Demand**: Neutral slate dot indicating price lookup is available on-demand.

### 5. Minimizable Radar Sidebar
- Located on the right side of the dashboard.
- Lists all candidate airports within your current radar radius sorted by lowest fuel price or distance.
- Click the **Minimize/Expand Toggle (`▼`)** in the sidebar header to collapse the list into a compact header bar when you need full map visibility.

### 6. Airport Details Modal & Popup
Clicking an airport marker or list item opens the detail view showing:
- **Runway Dimensions & Surface**: e.g., `12/30: 2,600 ft (Asphalt)`.
- **Radio Frequencies**: Tower, CTAF, UNICOM, Ground, ATIS frequencies.
- **FBO Fuel Breakdown**: Full breakdown of all FBO operators, phone numbers, notes, and individual fuel grade prices.
- **"Refresh Live" Button**: Scrapes fresh live rates from AirNav on demand.

### 7. Fuel Feeds & Data Source Sync
Click **⚡ Sync Prices** in the header to open the Data Source Sync modal:
- **🌐 OurAirports Master Directory**: Updates baseline `airports.csv`, `airport-frequencies.csv`, and `runways.csv` from OurAirports.com.
- **📡 AirNav Live Sync**: Batch fetches live retail fuel quotes for airports in your active search radius with a 3-day local cache.

---

## 🔌 API Reference

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/airports` | `GET` | Streams the compact nationwide catalog summary (`airports_summary.json`). |
| `/api/airport/<ICAO>` | `GET` | Retrieves full details (runways, frequencies, FBO prices) for a single airport. |
| `/api/airnav?icao=<ICAO>` | `GET` | Fetches live AirNav fuel pricing and regional survey data for an ICAO (cached for 3 days). |
| `/api/airnav/sync` | `POST` | Triggers batch live fuel synchronization for specified airport ICAOs. |
| `/api/health` | `GET` | Returns server health status and version metadata. |

---

## 🏗️ Project Architecture

```
aerofuel_iq/
├── index.html                    # Main HTML single-page dashboard
├── css/
│   └── style.css                 # Dark-mode responsive HUD styles
├── js/
│   └── app.js                    # Modular Leaflet map, radar engine, and state logic
├── docs/
│   └── images/                   # Dashboard screenshots & documentation assets
├── server/
│   ├── server.py                 # Fast HTTP server & REST API proxy
│   ├── airnav_client.py          # AirNav HTML parser & 3-day multi-tier cache
│   ├── build_airport_database.py # OurAirports CSV compiler & catalog generator
│   └── fetch_fuel_data.py        # Data ingestion and sync CLI
├── data/
│   ├── airports.csv              # Authoritative airport locations
│   ├── airport-frequencies.csv   # Communication frequencies
│   ├── runways.csv               # Runway dimensions and surface types
│   └── airports_summary.json     # Pre-encoded fast catalog feed (2.1MB)
├── tests/
│   └── test_fuel_lookup.py       # Automated unit test suite (216 tests)
├── start_server.sh               # Executable startup script
└── README.md                     # Documentation & User Guide
```

---

## 🧪 Automated Testing

AeroFuel IQ includes a comprehensive 216-test suite covering HTML parsing, OurAirports CSV compilation, spatial calculations, caching, and REST endpoints.

Run the test suite via:
```bash
python3 -m unittest discover -s tests
```

---

## 📜 License

This project is open source and available under the [MIT License](LICENSE).
