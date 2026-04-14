"""
Satyam Polyplast ERP — Landing Page Server
Run: python Homepage.py
Then open: http://localhost:8080
"""
import http.server
import socketserver
import os
import webbrowser
from functools import partial

PORT = 8081
DIR  = os.path.dirname(os.path.abspath(__file__))

handler = partial(http.server.SimpleHTTPRequestHandler, directory=DIR)

print(f"\n  Satyam Polyplast ERP")
print(f"  ─────────────────────────────────")
print(f"  Server: http://localhost:{PORT}")
print(f"  Press Ctrl+C to stop\n")

webbrowser.open(f"http://localhost:{PORT}/index.html")

with socketserver.TCPServer(("", PORT), handler) as httpd:
    httpd.serve_forever()
