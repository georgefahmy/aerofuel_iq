#!/usr/bin/env python3
"""
server.py - Root entry point for AeroFuel IQ.
Serves static frontend assets and proxies AirNav live pricing queries.
"""
import os
import sys
import importlib.util

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_DIR = os.path.join(BASE_DIR, "server")
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

server_file = os.path.join(SERVER_DIR, "server.py")
spec = importlib.util.spec_from_file_location("backend_server", server_file)
backend = importlib.util.module_from_spec(spec)
sys.modules["backend_server"] = backend
spec.loader.exec_module(backend)

# Re-export all public attributes from backend
for attr in dir(backend):
    if not attr.startswith("__"):
        globals()[attr] = getattr(backend, attr)

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", getattr(backend, "PORT", 8080)))
    backend.run_server(port)
