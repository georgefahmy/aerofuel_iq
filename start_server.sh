#!/usr/bin/env bash
# ==============================================================================
# AeroFuel IQ - Local Server Startup Script
# Starts the AeroFuel IQ Radar Server on port 8080 with status diagnostics.
# ==============================================================================

set -e

PORT=${1:-8080}
VERSION="2.5.29"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cd "$PROJECT_DIR"

echo "======================================================================"
echo " 🛩️  AeroFuel IQ Radar v${VERSION} - Aviation Fuel Operations Dashboard"
echo "======================================================================"

# 1. Check and free port if already occupied
if lsof -ti:"$PORT" >/dev/null 2>&1; then
    echo "⚠️  Port $PORT is currently in use. Stopping existing server process..."
    lsof -ti:"$PORT" | xargs kill -9 2>/dev/null || true
    sleep 1
    echo "✅ Port $PORT released."
fi

# 2. Check Python environment
if ! command -v python3 >/dev/null 2>&1; then
    echo "❌ Error: python3 is not installed or not in PATH."
    exit 1
fi

PYTHON_VER=$(python3 --version 2>&1)
echo "🏷️  Radar Version       : v$VERSION"
echo "🐍 Python Environment   : $PYTHON_VER"

# 3. Inspect data directory and summary catalog status
DATA_DIR="$PROJECT_DIR/data"
SUMMARY_JSON="$DATA_DIR/airports_summary.json"
AIRPORTS_CSV="$DATA_DIR/airports.csv"
FREQS_CSV="$DATA_DIR/airport-frequencies.csv"
RUNWAYS_CSV="$DATA_DIR/runways.csv"

echo "----------------------------------------------------------------------"
echo "📂 Authoritative Data Files:"

if [ -f "$AIRPORTS_CSV" ]; then
    AIRPORTS_COUNT=$(wc -l < "$AIRPORTS_CSV" | tr -d ' ')
    echo "   • airports.csv           : Present (~$AIRPORTS_COUNT rows)"
else
    echo "   • airports.csv           : ⚠️ Missing"
fi

if [ -f "$FREQS_CSV" ]; then
    FREQS_COUNT=$(wc -l < "$FREQS_CSV" | tr -d ' ')
    echo "   • airport-frequencies.csv: Present (~$FREQS_COUNT rows)"
else
    echo "   • airport-frequencies.csv: ⚠️ Missing"
fi

if [ -f "$RUNWAYS_CSV" ]; then
    RUNWAYS_COUNT=$(wc -l < "$RUNWAYS_CSV" | tr -d ' ')
    echo "   • runways.csv            : Present (~$RUNWAYS_COUNT rows)"
else
    echo "   • runways.csv            : ⚠️ Missing"
fi

if [ -f "$SUMMARY_JSON" ]; then
    SUMMARY_SIZE=$(du -h "$SUMMARY_JSON" | cut -f1)
    echo "   • airports_summary.json  : Ready ($SUMMARY_SIZE fast catalog)"
else
    echo "   • airports_summary.json  : Building initial catalog summary..."
    python3 server/build_airport_database.py
fi

echo "----------------------------------------------------------------------"
echo "🚀 Starting AeroFuel IQ Radar Server v${VERSION} on port $PORT..."
echo "🌐 Dashboard Web UI       : http://localhost:$PORT"
echo "📡 Server Health Endpoint : http://localhost:$PORT/api/health"
echo "⚡ AirNav Live Health     : http://localhost:$PORT/api/airnav/health"
echo "🔄 OurAirports Sync API   : http://localhost:$PORT/api/ourairports/sync"
echo "======================================================================"
echo "Press Ctrl+C to stop the server."
echo ""

# Execute Python server
exec python3 server/server.py "$PORT"
