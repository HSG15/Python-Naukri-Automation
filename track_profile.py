#!/usr/bin/env python3
"""
track_profile.py — Naukri Profile Performance, Search Appearance & Recruiter Tracker

Usage:
  python track_profile.py               # Fetch latest metrics, update history, print terminal report
  python track_profile.py --dashboard   # Start interactive graphical web dashboard & open in browser
  python track_profile.py --serve       # Start background dashboard server on http://localhost:5050
  python track_profile.py --open        # Open existing dashboard.html in browser
"""

import os
import sys
import json
import time
import base64
import argparse
import logging
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from src.client.naukri_client import NaukriLoginClient
from src.tracker.profile_tracker import (
    fetch_profile_metrics,
    save_daily_snapshot,
    generate_dashboard_html,
    format_terminal_dashboard,
    HISTORY_FILE,
    DASHBOARD_HTML_FILE,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("track_profile")

load_dotenv()


def sync_naukri_data():
    """Authenticate and fetch latest metrics from Naukri, then update history and HTML."""
    username = os.getenv("NAUKRI_USERNAME")
    password = os.getenv("NAUKRI_PASSWORD")

    if not username or not password:
        raise ValueError("Missing NAUKRI_USERNAME or NAUKRI_PASSWORD in .env file.")

    log.info("Logging into Naukri as %s...", username)
    client = NaukriLoginClient(username, password)
    client.login()

    log.info("Fetching search appearance & recruiter engagement metrics...")
    metrics = fetch_profile_metrics(client)

    log.info("Saving daily tracker snapshot...")
    history = save_daily_snapshot(metrics, HISTORY_FILE)

    log.info("Generating updated interactive dashboard.html...")
    generate_dashboard_html(history, DASHBOARD_HTML_FILE)

    return metrics, history


class TrackerServerHandler(SimpleHTTPRequestHandler):
    """Custom handler to serve dashboard.html and handle /api/sync and /api/session endpoints."""

    SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "naukri_session.json")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=os.path.dirname(os.path.abspath(__file__)), **kwargs)

    def _send_cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin in ("https://www.naukri.com", "https://naukri.com") or origin.startswith(
            ("http://localhost:", "http://127.0.0.1:")
        ):
            self.send_header("Access-Control-Allow-Origin", origin)
        else:
            self.send_header("Access-Control-Allow-Origin", "https://www.naukri.com")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    @staticmethod
    def _jwt_exp(token: str) -> float:
        if not token or token.count(".") != 2:
            return 0.0
        try:
            seg = token.split(".")[1]
            seg += "=" * (-len(seg) % 4)
            return float(json.loads(base64.urlsafe_b64decode(seg).decode("utf-8")).get("exp") or 0.0)
        except Exception:
            return 0.0

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/dashboard", "/dashboard.html"):
            self.path = "/" + DASHBOARD_HTML_FILE
            return super().do_GET()
        elif parsed.path == "/api/data":
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if os.path.exists(HISTORY_FILE):
                with open(HISTORY_FILE, "rb") as f:
                    self.wfile.write(f.read())
            else:
                self.wfile.write(b"{}")
            return
        elif parsed.path == "/api/sync":
            self.handle_sync()
            return
        elif parsed.path == "/api/session/status":
            self.handle_session_status()
            return
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/sync":
            self.handle_sync()
            return
        elif parsed.path == "/api/session":
            self.handle_session_update()
            return
        self.send_response(404)
        self.end_headers()

    def handle_session_status(self):
        data = {}
        if os.path.exists(self.SESSION_FILE):
            try:
                with open(self.SESSION_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
            except Exception:
                data = {}
        nauk_at = data.get("nauk_at", "")
        exp = self._jwt_exp(nauk_at)
        remaining = max(0, int(exp - time.time())) if exp else 0
        payload = json.dumps({
            "has_token": bool(nauk_at),
            "has_refresh_token": bool(data.get("nauk_rt")),
            "expires_in_seconds": remaining,
        }).encode("utf-8")
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def handle_session_update(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            incoming = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            err = json.dumps({"error": f"Invalid JSON: {exc}"}).encode("utf-8")
            self.send_response(400)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(err)
            return

        new_at = (incoming.get("nauk_at") or "").strip()
        new_rt = (incoming.get("nauk_rt") or "").strip()
        if not new_at and not new_rt:
            err = json.dumps({"error": "Missing nauk_at or nauk_rt"}).encode("utf-8")
            self.send_response(400)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(err)
            return

        new_exp = self._jwt_exp(new_at) if new_at else 0.0
        if new_at and new_exp and new_exp <= time.time():
            err = json.dumps({"error": "Provided nauk_at is already expired"}).encode("utf-8")
            self.send_response(400)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(err)
            return

        existing = {}
        if os.path.exists(self.SESSION_FILE):
            try:
                with open(self.SESSION_FILE, "r", encoding="utf-8") as f:
                    existing = json.load(f) or {}
            except Exception:
                existing = {}

        updated = dict(existing)
        existing_exp = self._jwt_exp(existing.get("nauk_at", ""))
        if new_at and (not existing_exp or new_exp >= existing_exp):
            updated["nauk_at"] = new_at
        if new_rt:
            updated["nauk_rt"] = new_rt
        updated["saved_at"] = time.time()

        with open(self.SESSION_FILE, "w", encoding="utf-8") as f:
            json.dump(updated, f, indent=2)

        log.info("Updated Naukri session token via local sync endpoint (expires_in=%ds).",
                 max(0, int((self._jwt_exp(updated.get("nauk_at", "")) - time.time()))))
        payload = json.dumps({"ok": True, "has_refresh_token": bool(updated.get("nauk_rt"))}).encode("utf-8")
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def handle_sync(self):
        log.info("Live sync requested via Web Dashboard...")
        try:
            _, history = sync_naukri_data()
            payload = json.dumps(history).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            log.info("Live sync completed successfully.")
        except Exception as e:
            log.error("Sync failed: %s", e)
            err_payload = json.dumps({"error": str(e)}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(err_payload)

    def log_message(self, format, *args):
        # Cleaner console logs
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))


def run_web_dashboard(port: int = 5050, auto_open: bool = True):
    """Start local web server and open the graphical dashboard."""
    # Ensure dashboard files exist first when running interactively
    if auto_open and (not os.path.exists(HISTORY_FILE) or not os.path.exists(DASHBOARD_HTML_FILE)):
        log.info("Initial metrics not found. Fetching now...")
        try:
            sync_naukri_data()
        except Exception as exc:
            log.warning("Initial sync skipped (%s)", exc)

    server_address = ("127.0.0.1", port)
    try:
        httpd = HTTPServer(server_address, TrackerServerHandler)
    except OSError as err:
        if auto_open and "Address already in use" in str(err):
            port += 1
            httpd = HTTPServer(("127.0.0.1", port), TrackerServerHandler)
        else:
            raise

    url = f"http://localhost:{port}"
    print("\n" + "=" * 65)
    print(f"  🚀 NAUKRI INTERACTIVE DASHBOARD RUNNING")
    print(f"  🔗 URL: {url}")
    print(f"  ⚡ Live Sync: Active (click 'Sync Live' button in UI)")
    print(f"  Press Ctrl+C to stop the server.")
    print("=" * 65 + "\n")

    if auto_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard server...")
        httpd.server_close()


def main():
    parser = argparse.ArgumentParser(
        description="Track Naukri profile search appearance, recruiter actions, and performance."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dashboard",
        action="store_true",
        help="Start the interactive web dashboard on localhost and open in browser",
    )
    group.add_argument(
        "--serve",
        action="store_true",
        help="Start the local dashboard web server without auto-opening",
    )
    group.add_argument(
        "--open",
        action="store_true",
        help="Open the existing static dashboard.html in your default web browser",
    )
    group.add_argument(
        "--sync",
        action="store_true",
        help="Force sync live metrics with Naukri and print terminal report",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5050,
        help="Custom port for the dashboard server (default: 5050)",
    )

    args = parser.parse_args()

    if args.open:
        abs_path = os.path.abspath(DASHBOARD_HTML_FILE)
        if not os.path.exists(abs_path):
            log.info("dashboard.html does not exist yet. Syncing now...")
            sync_naukri_data()
        log.info("Opening dashboard in browser: %s", abs_path)
        webbrowser.open("file://" + abs_path)
        return

    if args.dashboard:
        run_web_dashboard(port=args.port, auto_open=True)
        return

    if args.serve:
        run_web_dashboard(port=args.port, auto_open=False)
        return

    # Default action: sync and print terminal report
    metrics, history = sync_naukri_data()
    today_str = metrics.get("date")
    deltas = history.get("daily_snapshots", {}).get(today_str, {}).get("deltas", {})
    report = format_terminal_dashboard(metrics, deltas)
    print(report)
    print(f"💡 Tip: Run 'python track_profile.py --dashboard' to view the interactive graphical dashboard!\n")


if __name__ == "__main__":
    main()
