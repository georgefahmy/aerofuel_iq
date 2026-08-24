# 🛩️ AeroFuel IQ — Aviation Fuel Radar & Operations Dashboard

[![Radar Version](https://img.shields.io/badge/Radar-v2.5.11-sky_blue.svg)](file:///Users/GFahmy/Documents/projects/aerofuel_iq/README.md)
[![Python Version](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](file:///Users/GFahmy/Documents/projects/aerofuel_iq/server/server.py)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](file:///Users/GFahmy/Documents/projects/aerofuel_iq/LICENSE)

**AeroFuel IQ Radar** is a real-time aviation fuel intelligence and flight planning dashboard for pilots, fleet operators, and general aviation (GA) aircraft owners. It provides instantaneous nationwide fuel price radar coverage, comprehensive FBO fuel grade breakdowns (100LL Self/Full, UL94, 100UL, 100R, Mogas, SAF, Jet-A), runway dimensions, communication frequencies (Tower, CTAF, UNICOM, Ground, ATIS), and distance vector tracking across statutory miles (`mi`), nautical miles (`NM`), and kilometers (`km`).

---

## 📋 Table of Contents

- [Features](#-key-features)
- [Quick Start](#-quick-start)
- [User Guide](#-user-guide)
  - [1. Searching Airports](#1-searching-airports)
  - [2. Setting Origin & Radius Controls](#2-setting-origin--radius-controls)
  - [3. Minimizable Radar Sidebar](#3-minimizable-radar-sidebar)
  - [4. Airport Details Modal & Popup](#4-airport-details-modal--popup)
  - [5. Fuel Feeds & Data Source Sync](#5-fuel-feeds--data-source-sync)
- [API Reference](#-api-reference)
- [Project Architecture](#-project-architecture)
- [Automated Testing](#-automated-testing)
- [License](#-license)

---

## ⚡ Key Features

- **🎯 Radius Search & Distance Radar**: Instant radius scanning centered on any origin airport, configurable from 5 to 150+ miles with dynamic distance units (`mi`, `NM`, `km`).
- **⛽ Real-Time FBO Retail Fuel Pricing**: Direct live AirNav scraping for 100LL (Self & Full-Serve), UL94, 100UL, 100R, Mogas, SAF, and Jet-A.
- **📡 Master Authoritative Dataset**: Integrated with OurAirports CSV baseline (`airports.csv`, `airport-frequencies.csv`, `runways.csv`) covering 5,000+ US public airports.
- **⚡ Ultra-Fast Memory Footprint**: Pre-encoded byte catalog (`airports_summary.json`) streams in 8ms with < 60MB browser V8 memory footprint.
- **📐 Interactive Leaflet Map**: Multi-layer basemap support, distance vector line HUD, interactive circle radar, and unblocked Leaflet controls.
- **📊 Collapsible Sidebar**: Minimizable and expandable radar list header with clear map clearance.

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
 🛩️  AeroFuel IQ Radar v2.5.4 - Aviation Fuel Operations Dashboard
======================================================================
🏷️  Radar Version       : v2.5.4
🐍 Python Environment   : Python 3.14.3
----------------------------------------------------------------------
📂 Authoritative Data Files:
   • airports.csv           : Present (~85940 rows)
   • airport-frequencies.csv: Present (~30341 rows)
   • runways.csv            : Present (~48188 rows)
   • airports_summary.json  : Ready (2.1M fast catalog)
----------------------------------------------------------------------
🚀 Starting AeroFuel IQ Radar Server v2.5.4 on port 8080...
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
- Adjust the **Radar Radius** slider (e.g., 25 mi, 50 mi, 75 mi).
- Toggle distance units between **Statute Miles (`mi`)**, **Nautical Miles (`NM`)**, and **Kilometers (`km`)**.
- The map draws an interactive radar ring and distance vector lines pointing to nearby airports.

### 3. Minimizable Radar Sidebar
- Located on the left side of the dashboard.
- Lists all candidate airports within your current radar radius sorted by lowest fuel price or distance.
- Click the **Minimize/Expand Toggle (`▼`)** in the sidebar header to collapse the list into a compact header bar when you need full map visibility.

### 4. Airport Details Modal & Popup
Clicking an airport marker or list item opens the detail view showing:
- **Runway Dimensions & Surface**: e.g., `12/30: 2,600 ft (Asphalt)`.
- **Radio Frequencies**: Tower, CTAF, UNICOM, Ground, ATIS frequencies.
- **FBO Fuel Breakdown**: Full breakdown of all FBO operators, phone numbers, notes, and individual fuel grade prices.
- **"Refresh Live" Button**: Scrapes fresh live rates from AirNav on demand.

### 5. Fuel Feeds & Data Source Sync
Click **⚡ Sync Prices** in the header to open the Data Source Sync modal:
- **🌐 OurAirports Master Directory**: Updates baseline `airports.csv`, `airport-frequencies.csv`, and `runways.csv` from OurAirports.com.
- **📡 AirNav Live Sync**: Batch fetches live retail fuel quotes for airports in your active search radius.

---

## 🔌 API Reference

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/api/airports` | `GET` | Streams the compact nationwide catalog summary (`airports_summary.json`). |
| `/api/airport/<ICAO>` | `GET` | Retrieves full details (runways, frequencies, FBO prices) for a single airport. |
| `/api/airnav?icao=<ICAO>` | `GET` | Fetches live AirNav fuel pricing and regional survey data for an ICAO. |
| `/api/airnav/sync` | `POST` | Triggers batch live fuel synchronization for specified airport ICAOs. |
| `/api/health` | `GET` | Returns server health status and version metadata. |

---

## 🏗️ Project Architecture

```
aerofuel_iq/
├── index.html                    # Main HTML single-page dashboard
├── css/
│   └── styles.css                # Dark-mode responsive HUD styles
├── js/
│   └── app.js                    # Modular Leaflet map, radar engine, and state logic
├── server/
│   ├── server.py                 # Fast HTTP server & REST API proxy
│   ├── airnav_client.py          # AirNav HTML parser & multi-tier cache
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
└── README.md                     # Documentation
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
