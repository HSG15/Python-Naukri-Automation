#!/usr/bin/env python3
"""
save_session.py — Save Naukri session & refresh cookies (nauk_at + nauk_rt).

Recommended (Zero-DevTools One-Click Browser Login):
  venv/bin/python save_session.py --browser --upload

  Opens a visible Chromium window backed by `.naukri_browser_profile/`.
  Log in once in that window (complete any reCAPTCHA/OTP if asked).
  All session cookies including HttpOnly `nauk_rt` (refresh token) and
  `nauk_at` are automatically captured and saved to `naukri_session.json`,
  allowing future scheduled runs to auto-refresh without re-logging in.

Manual Cookie / Token Modes:
  venv/bin/python save_session.py "<nauk_at_token>" --rt "<nauk_rt_token>" --upload
  venv/bin/python save_session.py "<full_cookie_header_string>" --upload
  venv/bin/python save_session.py "<nauk_at_token>" --upload
"""

import sys
import os
import json
import time
import base64
import argparse
import subprocess
from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_ROOT)

SESSION_FILE = os.path.join(PROJECT_ROOT, "naukri_session.json")
BROWSER_PROFILE_DIR = os.path.join(PROJECT_ROOT, ".naukri_browser_profile")


def clean_token(token: str) -> str:
    token = (token or "").strip()
    if (token.startswith('"') and token.endswith('"')) or (token.startswith("'") and token.endswith("'")):
        token = token[1:-1].strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def jwt_exp(token: str) -> float:
    if not token or token.count(".") != 2:
        return 0.0
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
        return float(payload.get("exp") or 0.0)
    except Exception:
        return 0.0


def parse_input_credentials(raw: str, explicit_rt: str = "") -> dict:
    raw = (raw or "").strip()
    result = {}

    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                result.update(parsed)
        except Exception:
            pass
    elif "nauk_at=" in raw or "nauk_rt=" in raw:
        # Parse Cookie header string: "foo=bar; nauk_at=...; nauk_rt=..."
        cookies = []
        for part in raw.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            v = clean_token(v)
            if k == "nauk_at":
                result["nauk_at"] = v
            elif k == "nauk_rt":
                result["nauk_rt"] = v
            cookies.append({"name": k, "value": v, "domain": ".naukri.com", "path": "/"})
        if cookies:
            result["cookies"] = cookies
    elif raw:
        result["nauk_at"] = clean_token(raw)

    if explicit_rt:
        result["nauk_rt"] = clean_token(explicit_rt)

    return result


def write_session_payload(new_data: dict) -> dict:
    existing = {}
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f) or {}
        except Exception:
            existing = {}

    merged = dict(existing)
    if new_data.get("nauk_at"):
        merged["nauk_at"] = new_data["nauk_at"]
    if new_data.get("nauk_rt"):
        merged["nauk_rt"] = new_data["nauk_rt"]
    if new_data.get("cookies"):
        merged["cookies"] = new_data["cookies"]
    merged["saved_at"] = time.time()

    with open(SESSION_FILE, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2)
    return merged


def verify_and_optionally_upload(run_upload: bool = False) -> bool:
    print("🔍 Verifying session with Naukri...")
    from src.client.naukri_client import NaukriLoginClient

    client = NaukriLoginClient("session_user", "session_user")
    try:
        session = client.login()
        if not session:
            print("❌ Verification failed: Could not establish session.")
            return False

        pid = client.fetch_profile_id()
        print("✅ Session verified successfully!")
        print(f"   Profile ID: {pid}")
    except Exception as exc:
        print(f"❌ Session verification failed: {exc}")
        print("   Please ensure you copied valid session credentials while logged in.")
        return False

    if run_upload:
        print("\n🚀 Running full profile update now...")
        python_bin = os.path.join(PROJECT_ROOT, "venv", "bin", "python")
        if not os.path.exists(python_bin):
            python_bin = sys.executable
        daily_script = os.path.join(PROJECT_ROOT, "daily_upload.py")
        subprocess.run([python_bin, daily_script, "--now"])

    return True


def save_via_browser(run_upload: bool = False, timeout_seconds: int = 300) -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("❌ Playwright is not installed in this environment.")
        return False

    from src.client.naukri_client import NaukriLoginClient
    helper = NaukriLoginClient("", "")
    exe = helper._find_playwright_chromium_exe()

    print("\n" + "=" * 65)
    print("  Naukri One-Click Browser Session Capture")
    print("=" * 65)
    print("Opening browser window to Naukri...")
    print("Please sign in (and complete any reCAPTCHA/OTP) in the browser window.")
    print("Waiting up to 5 minutes for authenticated session cookies...\n")

    captured_cookies = []
    with sync_playwright() as p:
        launch_kwargs = {
            "headless": False,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if exe:
            launch_kwargs["executable_path"] = exe

        ctx = p.chromium.launch_persistent_context(BROWSER_PROFILE_DIR, **launch_kwargs)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.naukri.com/mnjuser/profile", wait_until="domcontentloaded", timeout=30000)

            deadline = time.time() + timeout_seconds
            while time.time() < deadline:
                cookies = ctx.cookies("https://www.naukri.com")
                at = next((c["value"] for c in cookies if c.get("name") == "nauk_at" and c.get("value")), None)
                rt = next((c["value"] for c in cookies if c.get("name") == "nauk_rt" and c.get("value")), None)
                url_lower = (page.url or "").lower()
                is_login_page = "nlogin" in url_lower or "/login" in url_lower

                if at and not is_login_page and jwt_exp(at) > time.time() + 60:
                    # Wait briefly so any trailing Set-Cookie (like nauk_rt) finishes landing
                    page.wait_for_timeout(2000)
                    captured_cookies = ctx.cookies("https://www.naukri.com")
                    break
                if at and rt and jwt_exp(at) > time.time() + 60:
                    page.wait_for_timeout(1500)
                    captured_cookies = ctx.cookies("https://www.naukri.com")
                    break
                time.sleep(1.0)
        finally:
            ctx.close()

    if not captured_cookies:
        print("❌ Timed out waiting for authenticated Naukri login in the browser.")
        return False

    normalized = []
    nauk_at = ""
    nauk_rt = ""
    for c in captured_cookies:
        name = c.get("name", "")
        val = c.get("value", "")
        if not name:
            continue
        if name == "nauk_at" and val:
            nauk_at = val
        elif name == "nauk_rt" and val:
            nauk_rt = val
        normalized.append({
            "name": name,
            "value": val,
            "domain": c.get("domain") or ".naukri.com",
            "path": c.get("path") or "/",
            "secure": bool(c.get("secure", False)),
            "http_only": bool(c.get("httpOnly", False)),
            "same_site": c.get("sameSite") or "",
        })

    write_session_payload({
        "nauk_at": nauk_at,
        "nauk_rt": nauk_rt,
        "cookies": normalized,
    })
    print(f"💾 Saved {len(normalized)} cookies to {os.path.basename(SESSION_FILE)} "
          f"(nauk_at={'yes' if nauk_at else 'no'}, nauk_rt={'yes' if nauk_rt else 'no'})")

    return verify_and_optionally_upload(run_upload=run_upload)


def save_and_verify(raw_input: str, explicit_rt: str = "", run_upload: bool = False) -> bool:
    creds = parse_input_credentials(raw_input, explicit_rt=explicit_rt)
    if not creds.get("nauk_at") and not creds.get("nauk_rt"):
        print("\n❌ Error: No valid nauk_at or nauk_rt token provided.")
        return False

    write_session_payload(creds)
    print(f"\n💾 Saved session credentials to {os.path.basename(SESSION_FILE)}")
    return verify_and_optionally_upload(run_upload=run_upload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Save Naukri session & refresh cookies")
    parser.add_argument("token", nargs="?", default="", help="The 'nauk_at' value, Cookie header, or JSON")
    parser.add_argument("--rt", default="", help="Optional 'nauk_rt' refresh token cookie value")
    parser.add_argument("--browser", action="store_true", help="Open visible browser to log in once & capture all cookies (recommended)")
    parser.add_argument("--upload", action="store_true", help="Immediately run full profile update after verifying")
    args = parser.parse_args()

    if args.browser:
        success = save_via_browser(run_upload=args.upload)
        sys.exit(0 if success else 1)

    token = args.token
    if not token and not args.rt:
        print("=" * 60)
        print("Naukri Session Token Saver")
        print("=" * 60)
        print("Tip: For zero-DevTools setup, run:")
        print("  venv/bin/python save_session.py --browser --upload\n")
        print("Or paste your 'nauk_at' / 'Cookie:' header from DevTools:")
        try:
            token = input("Paste token or Cookie header: ")
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            sys.exit(1)

    success = save_and_verify(token, explicit_rt=args.rt, run_upload=args.upload)
    sys.exit(0 if success else 1)
