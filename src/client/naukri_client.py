import logging
import random
import time
import functools
import os
import json
import base64
from io import BytesIO
from src.client.session import build_session
from src.config.constants import *
from src.exceptions.exceptions import *
from src.models.models import *
from src.utils.extractors import extract_form_key2, extract_all_js_urls
import requests
from src.utils.request_helper import with_exponential_retry
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%H:%M:%S"))
logger.addHandler(_handler)


# ------------------------------------------------------------------
# IMPORTANT — IP / HOSTING ADVICE (read before deploying)
#################################
# Naukri actively fingerprints the IP of every login and API request.
# Through testing, certain hosting environments consistently trigger
# MFA challenges or outright bans:
#
#   AVOID:
#     - Microsoft Azure (any region)     → flagged heavily, MFA on first req
#     - GitHub Actions / CI runners      → Azure-backed IPs, same result
#     - Google Cloud (some regions)      → increasingly flagged
#     - Any datacenter IP on known CIDR  → Naukri blocks entire ranges
#
#   WORKS RELIABLY:
#     - AWS (residential NAT gateway or EC2 with Elastic IP)
#     - Home broadband / personal IP     → most reliable, zero flags
#     - Mobile hotspot                   → works, good for testing
#     - Residential proxy                → works if clean IP
#
# WHY:
#   Naukri's fraud/bot detection checks whether the IP belongs to a
#   known cloud/datacenter ASN. Azure and GitHub Actions share the
#   same Microsoft AS8075 IP ranges — Naukri recognises these
#   immediately and forces MFA, effectively breaking any headless
#   client. AWS consumer-facing IPs (especially us-east-1 NAT) are
#   less aggressively flagged, but a home server or residential IP
#   is the gold standard.
#
# RECOMMENDATION FOR AGENTS / SCHEDULED WORKERS:
#   - Run the harvester (nk_param_getter.py) and the job client
#     from a home server, a Raspberry Pi, or an AWS EC2 instance
#     with a dedicated Elastic IP (not a shared NAT).
#   - If you must use cloud, attach a residential proxy to the
#     requests session in src/client/session.py:
#
#   - Never run from GitHub Actions — the IP pool is fully burned
#     for Naukri and will MFA-block on every single run.
#
# NOTE:
#   Your login Bearer token and session cookies are tied to the IP
#   that logged in. Switching IPs mid-session will invalidate the
#   session and force a re-login, which may itself trigger MFA.
#   Keep the same IP for the full session lifetime.
# ------------------------------------------------------------------

DEFAULT_HEADERS = {
    "accept": "application/json",
    "appid": "105",
    "clientid": "d3skt0p",
    "content-type": "application/json",
    "referer": "https://www.naukri.com/nlogin/login",
    "systemid": "jobseeker",
    "x-requested-with": "XMLHttpRequest",
}

UPLOAD_HEADERS = {
    "accept": "application/json, text/javascript, */*; q=0.01",
    "appid": "105",
    "origin": "https://www.naukri.com",
    "referer": "https://www.naukri.com/",
    "systemid": "fileupload",
}

OTP_HEADERS = {
  "accept": "application/json",
  "appid": "100",
  "content-type": "application/json",
  "referer": "https://www.naukri.com/nlogin/login?URL=//www.naukri.com/mnjuser/recommendedjobs",
  "sec-ch-ua": "\"Chromium\";v=\"146\", \"Not-A.Brand\";v=\"24\", \"Google Chrome\";v=\"146\"",
  "sec-ch-ua-mobile": "?0",
  "sec-ch-ua-platform": "\"Windows\"",
  "systemid": "jobseeker",
  "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
  "x-requested-with": "XMLHttpRequest"
}

# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class NaukriLoginClient:

    def __init__(self, username, password):
        self.username = username
        self.password = password
        self.session = build_session()
        self.naukri_session = None
        self.profile_id = None
        self.cache = {}

    def _build_headers(self, auth=False, extra=None):
        headers = DEFAULT_HEADERS.copy()
        if auth:
            if not self.naukri_session:
                raise NaukriAuthError("Login required")
            headers["authorization"] = f"Bearer {self.naukri_session.bearer_token}"
            headers["systemid"] = "Naukri"
        if extra:
            headers.update(extra)
        return headers

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    @with_exponential_retry(label="login")
    def _login_request(self):
        """Raw login HTTP call (separated so the decorator wraps only I/O)."""
        return self.session.post(
            LOGIN_URL,
            headers=self._build_headers(),
            json={"username": self.username, "password": self.password},
        )

    def _fetch_otp_from_gmail(self, app_password, max_retries=8):
        """Fetch 6-digit OTP from recent Naukri emails via IMAP."""
        from imap_tools import MailBox
        import re
        import time

        logger.info("Connecting to Gmail IMAP to retrieve OTP...")
        for attempt in range(max_retries):
            try:
                with MailBox('imap.gmail.com').login(self.username, app_password) as mailbox:
                    mailbox.folder.set('[Gmail]/All Mail')
                    found_any_naukri = False
                    for msg in mailbox.fetch(limit=20, reverse=True):
                        sender = msg.from_.lower()
                        if 'naukri' in sender or 'infoedge' in sender:
                            found_any_naukri = True
                            age_seconds = time.time() - msg.date.timestamp()
                            logger.info(
                                "Found Naukri email: '%s' | Age: %.0fs | Sender: %s",
                                msg.subject, age_seconds, msg.from_
                            )
                            if age_seconds > 300:  # Skip emails older than 5 minutes
                                logger.info("Skipping — too old (>5 min)")
                                continue

                            html_clean = re.sub(r'<[^>]+>', ' ', msg.html or "")
                            text = (msg.subject or "") + " " + (msg.text or "") + " " + html_clean
                            matches = re.findall(r'\b\d{6}\b', text)
                            logger.info("OTP candidates found: %s", matches)
                            if matches:
                                return matches[0]

                    if not found_any_naukri:
                        logger.info("No Naukri emails found in All Mail (attempt %d/%d)", attempt + 1, max_retries)

            except Exception as e:
                logger.warning("IMAP fetch error: %s", e)

            if attempt < max_retries - 1:
                logger.info("OTP not found yet. Waiting 15 seconds before retrying...")
                time.sleep(15)
        return None

    def _get_project_root(self):
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    def _get_session_file_path(self):
        return os.path.join(self._get_project_root(), "naukri_session.json")

    def _get_browser_profile_dir(self):
        return os.path.join(self._get_project_root(), ".naukri_browser_profile")

    @staticmethod
    def _jwt_payload(token: str) -> dict:
        if not token or token.count(".") != 2:
            return {}
        try:
            segment = token.split(".")[1]
            segment += "=" * (-len(segment) % 4)
            return json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
        except Exception:
            return {}

    def _jwt_remaining_seconds(self, token: str):
        exp = self._jwt_payload(token).get("exp")
        if isinstance(exp, (int, float)):
            return float(exp) - time.time()
        return None

    def _serialize_session_cookies(self) -> list:
        serialized = []
        try:
            for c in self.session.get_cookies_detailed():
                if not c.name:
                    continue
                serialized.append({
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain or ".naukri.com",
                    "path": c.path or "/",
                    "secure": bool(getattr(c, "secure", False)),
                    "http_only": bool(getattr(c, "http_only", False)),
                    "same_site": getattr(c, "same_site", "") or "",
                })
        except Exception as e:
            logger.debug("Failed serializing cookies: %s", e)
        return serialized

    def _apply_cookies_to_session(self, cookies_list: list):
        for c in cookies_list:
            name = c.get("name")
            value = c.get("value")
            if not name or value is None:
                continue
            domain = c.get("domain") or ".naukri.com"
            path = c.get("path") or "/"
            same_site = c.get("same_site") or c.get("sameSite") or ""
            if same_site not in ("Strict", "Lax", "None", ""):
                same_site = ""
            try:
                self.session.delete_cookie(name, domain=domain)
            except Exception:
                pass
            try:
                self.session.set_cookie(
                    name,
                    str(value),
                    domain=domain,
                    path=path,
                    secure=bool(c.get("secure", False)),
                    http_only=bool(c.get("http_only", c.get("httpOnly", False))),
                    same_site=same_site,
                )
            except Exception as e:
                logger.debug("Failed setting cookie %s: %s", name, e)

    def _set_single_naukri_cookie(self, name: str, value: str, http_only: bool = False):
        for dom in ("www.naukri.com", ".naukri.com", "naukri.com"):
            try:
                self.session.delete_cookie(name, domain=dom)
            except Exception:
                pass
        try:
            self.session.set_cookie(
                name,
                value,
                domain=".naukri.com",
                path="/",
                secure=True,
                http_only=http_only,
            )
        except Exception as e:
            logger.debug("Failed setting cookie %s: %s", name, e)

    def _save_session(self, token: str):
        try:
            path = self._get_session_file_path()
            existing = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                except Exception:
                    existing = {}

            merged_map = {}
            for c in existing.get("cookies", []):
                key = (c.get("name"), c.get("domain") or ".naukri.com", c.get("path") or "/")
                if c.get("name"):
                    merged_map[key] = c

            for c in self._serialize_session_cookies():
                key = (c["name"], c["domain"], c["path"])
                merged_map[key] = c

            merged_cookies = list(merged_map.values())
            nauk_rt = next(
                (c["value"] for c in merged_cookies if c["name"] == "nauk_rt" and c.get("value")),
                existing.get("nauk_rt") or os.getenv("NAUKRI_REFRESH_TOKEN"),
            )

            payload = {
                "nauk_at": token,
                "saved_at": time.time(),
            }
            if nauk_rt:
                payload["nauk_rt"] = nauk_rt
            if merged_cookies:
                payload["cookies"] = merged_cookies

            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            logger.info("Saved active session to %s (cookies=%d, has_refresh_token=%s)",
                        os.path.basename(path), len(merged_cookies), bool(nauk_rt))
        except Exception as e:
            logger.debug("Failed saving session file: %s", e)

    def _refresh_session_with_cookies(self):
        """
        Refresh expired `nauk_at` access token using Naukri's official
        `/central-login-services/v0/credentials/login-status` endpoint and
        persisted `nauk_rt` / session cookies.
        """
        cookies = self.session.get_cookies_detailed()
        has_rt = any(c.name == "nauk_rt" and c.value for c in cookies)
        if not has_rt and not cookies:
            return None

        logger.info("Attempting automatic session refresh via Naukri login-status...")
        # Remove stale nauk_at so we only pick up a newly issued token from Set-Cookie
        for dom in ("www.naukri.com", ".naukri.com", "naukri.com", ""):
            try:
                self.session.delete_cookie("nauk_at", domain=dom)
            except Exception:
                pass

        headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "appid": "105",
            "clientid": "d3skt0p",
            "systemid": "jobseeker",
            "referer": "https://www.naukri.com/mnjuser/homepage",
        }
        try:
            res = self.session.get(LOGIN_STATUS_URL, headers=headers, timeout=20)
        except Exception as exc:
            logger.warning("Session refresh request failed: %s", exc)
            return None

        if not res.ok:
            logger.warning("Session refresh endpoint returned HTTP %s", res.status_code)
            return None

        try:
            body = res.json()
        except Exception:
            body = {}

        logged_in = bool(body.get("loggedin") or (body.get("data") or {}).get("loggedin"))
        new_token = next(
            (c.value for c in self.session.get_cookies_detailed() if c.name == "nauk_at" and c.value),
            None,
        )
        if not logged_in or not new_token:
            logger.info("Automatic session refresh did not return an active session (loggedin=%s).", logged_in)
            return None

        self.naukri_session = NaukriSession(new_token, self.session.cookies)
        self.profile_id = None
        try:
            pid = self.fetch_profile_id()
            if pid:
                self._save_session(new_token)
                logger.info("Session auto-refreshed via nauk_rt! Logged in as profile_id=%s ✓", pid)
                try:
                    self.cache["form_key"] = self.get_form_key2()
                except Exception:
                    pass
                return self.naukri_session
        except Exception as exc:
            logger.warning("Refreshed token validation failed: %s", exc)
            self.naukri_session = None
            self.profile_id = None
        return None

    def _find_playwright_chromium_exe(self):
        import glob
        patterns = [
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
            os.path.expanduser("~/Library/Caches/ms-playwright/chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium"),
        ]
        for pattern in patterns:
            matches = sorted(glob.glob(pattern), reverse=True)
            if matches:
                return matches[0]
        return None

    def _refresh_from_browser_profile(self):
        """
        Fallback: if `.naukri_browser_profile` exists from a previous interactive
        login, check headless if that profile still holds an active logged-in session
        and harvest its refreshed cookies. Immediately aborts if logged out or on login page.
        """
        profile_dir = self._get_browser_profile_dir()
        if not os.path.isdir(profile_dir):
            return None
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return None

        logger.info("Checking persistent browser profile for active Naukri session...")
        exe = self._find_playwright_chromium_exe()
        try:
            with sync_playwright() as p:
                launch_kwargs = {
                    "headless": True,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if exe:
                    launch_kwargs["executable_path"] = exe
                ctx = p.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto("https://www.naukri.com/mnjuser/homepage", wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(4000)
                    if "nlogin" in page.url or "login" in page.url.lower():
                        logger.info("Persistent browser profile is not logged in (redirected to login).")
                        return None
                    cookies = ctx.cookies("https://www.naukri.com")
                finally:
                    ctx.close()
        except Exception as exc:
            logger.debug("Persistent browser profile check failed: %s", exc)
            return None

        at_cookie = next((c for c in cookies if c.get("name") == "nauk_at" and c.get("value")), None)
        if not at_cookie:
            return None

        self._apply_cookies_to_session(cookies)
        token = at_cookie["value"]
        self.naukri_session = NaukriSession(token, self.session.cookies)
        self.profile_id = None
        try:
            pid = self.fetch_profile_id()
            if pid:
                self._save_session(token)
                logger.info("Synced live session from browser profile! profile_id=%s ✓", pid)
                try:
                    self.cache["form_key"] = self.get_form_key2()
                except Exception:
                    pass
                return self.naukri_session
        except Exception as exc:
            logger.warning("Browser profile cookies validation failed: %s", exc)
            self.naukri_session = None
            self.profile_id = None
        return None

    def _load_saved_session(self):
        env_at = os.getenv("NAUKRI_AUTH_TOKEN")
        env_rt = os.getenv("NAUKRI_REFRESH_TOKEN")
        path = self._get_session_file_path()

        data = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
            except Exception as e:
                logger.debug("Failed reading session file: %s", e)

        cookies_list = data.get("cookies") or []
        if cookies_list:
            self._apply_cookies_to_session(cookies_list)

        token = env_at or data.get("nauk_at") or data.get("token")
        rt_token = env_rt or data.get("nauk_rt")

        # Keep whichever nauk_at is newer (higher exp) between cookies_list and top-level token
        cookie_at = next((c.get("value") for c in cookies_list if c.get("name") == "nauk_at" and c.get("value")), None)
        if token and cookie_at and token != cookie_at:
            exp_top = self._jwt_payload(token).get("exp") or 0
            exp_jar = self._jwt_payload(cookie_at).get("exp") or 0
            if exp_jar > exp_top and not env_at:
                token = cookie_at

        if token:
            self._set_single_naukri_cookie("nauk_at", token, http_only=False)
        if rt_token:
            has_rt_in_jar = any(c.name == "nauk_rt" and c.value == rt_token for c in self.session.get_cookies_detailed())
            if not has_rt_in_jar:
                self._set_single_naukri_cookie("nauk_rt", rt_token, http_only=True)

        if token:
            remaining = self._jwt_remaining_seconds(token)
            if remaining is not None and remaining <= 180:
                logger.info("Saved nauk_at is expired or expiring soon (%.0fs left). Refreshing first...", remaining)
                refreshed = self._refresh_session_with_cookies()
                if refreshed:
                    return refreshed
            else:
                logger.info("Found saved Naukri session token — validating session...")
                self.naukri_session = NaukriSession(token, self.session.cookies)
                try:
                    pid = self.fetch_profile_id()
                    if pid:
                        logger.info("Saved session is valid! Logged in as profile_id=%s ✓ (skipping password login)", pid)
                        try:
                            self.cache["form_key"] = self.get_form_key2()
                        except Exception:
                            pass
                        return self.naukri_session
                except Exception as exc:
                    logger.warning("Saved nauk_at validation failed (%s). Trying refresh token...", exc)
                    self.naukri_session = None
                    self.profile_id = None
                    refreshed = self._refresh_session_with_cookies()
                    if refreshed:
                        return refreshed
        elif rt_token or cookies_list:
            refreshed = self._refresh_session_with_cookies()
            if refreshed:
                return refreshed

        browser_session = self._refresh_from_browser_profile()
        if browser_session:
            return browser_session

        if token or rt_token or cookies_list:
            logger.warning("Saved session & refresh token expired/invalid. Falling back to password login...")
        return None

    def login(self):
        saved = self._load_saved_session()
        if saved:
            return saved

        res = self._login_request()

        if not res.ok:
            try:
                err_data = res.json()
            except Exception:
                err_data = {}
            
            if err_data.get("message") == "MFA required" or b"MFA required" in res.content:
                logger.info("MFA required detected by Naukri.")
                app_password = os.getenv("GMAIL_APP_PASSWORD")
                if not app_password:
                    raise NaukriAuthError("Login failed: MFA required, but GMAIL_APP_PASSWORD is not set in environment.")

                logger.info("Waiting 10 seconds for email to arrive...")
                time.sleep(10)

                otp = self._fetch_otp_from_gmail(app_password)
                if not otp:
                    raise NaukriAuthError("Login failed: Could not retrieve OTP from Gmail within the timeout.")

                logger.info("Successfully retrieved OTP: %s", otp)
                is_mobile = (err_data.get("data") or {}).get("medium") == "sms"
                return self.verify_otp(otp, is_mobile=is_mobile)

            # Check for OTP quota exhaustion — too many OTPs sent today
            validation_errors = err_data.get("validationErrors", [])
            for ve in validation_errors:
                if ve.get("customErrorCode") == 403009:
                    raise NaukriAuthError(
                        "Daily OTP quota limit reached. Naukri has blocked further OTP emails today. "
                        "This will reset tomorrow. No action needed — next scheduled run will succeed."
                    )

            if err_data.get("captchaSiteKey") or b"captcha" in res.content.lower():
                logger.error(
                    "Naukri password login blocked by reCAPTCHA. "
                    "Run 'venv/bin/python save_session.py --browser --upload' once to refresh session cookies."
                )
                raise NaukriAuthError("Login blocked by reCAPTCHA (run save_session.py --browser)")

            print(res.content)
            raise NaukriAuthError("Login failed")

        token = next((c.value for c in self.session.cookies if c.name == "nauk_at"), None)
        if not token:
            raise NaukriAuthError("No token")

        self.naukri_session = NaukriSession(token, self.session.cookies)
        self._save_session(token)

        try:
            self.cache["form_key"] = self.get_form_key2()
        except Exception:
            pass

        return self.naukri_session

    # ------------------------------------------------------------------
    # form_key helpers
    # ------------------------------------------------------------------
 



    @with_exponential_retry(label="verify_otp")
    def _verify_otp_request(self, username: str, otp: str, is_mobile: bool):
        payload = {
            "username": username,
            "token": otp,

            "flowId": "login",
            "isLoginByEmail": not is_mobile,
            "isLoginByMobile": is_mobile,
        }
        # Use headers consistent with the login request to avoid user-agent/appid mismatch
        headers = self._build_headers(extra={
            "referer": "https://www.naukri.com/nlogin/login?URL=//www.naukri.com/mnjuser/recommendedjobs"
        })
        return self.session.post(
            OTP_VERIFY_URL,
            headers=headers,
            json=payload,
        )

    def verify_otp(self, otp: str, username: str = None, is_mobile: bool = True):
        """
        Verify an OTP challenge issued by Naukri during login.

        Args:
            otp:        The 6-digit OTP received via SMS/email.
            username:   Phone number (if is_mobile=True) or email. Defaults
                        to the username supplied at client construction.
            is_mobile:  True if username is a mobile number (default),
                        False for email-based OTP.

        Returns:
            NaukriSession with the bearer token extracted from cookies.

        Raises:
            NaukriAuthError: On HTTP error or missing token in response.
        """
        target = username or self.username
        res = self._verify_otp_request(target, otp, is_mobile)

        if not res.ok:
            logger.error("OTP verification failed: %s %s", res.status_code, res.text)
            raise NaukriAuthError(f"OTP verification failed ({res.status_code})")

        token = next((c.value for c in self.session.cookies if c.name == "nauk_at"), None)
        if not token:
            # Some flows return the token in the JSON body instead
            try:
                token = res.json().get("authToken") or res.json().get("token")
            except Exception:
                pass

        if not token:
            raise NaukriAuthError("OTP verified but no auth token received")

        self.naukri_session = NaukriSession(token, self.session.cookies)
        self._save_session(token)

        try:
            self.cache["form_key"] = self.get_form_key2()
        except Exception:
            pass

        return self.naukri_session


    @with_exponential_retry(label="send_otp")
    def _send_otp_request(self, username: str, is_mobile: bool):
        payload = {
            "username": username,
            "flowId": "login",
            "isLoginByEmail": not is_mobile,
            "isLoginByMobile": is_mobile,
        }
        headers = self._build_headers()
        return self.session.post(
            OTP_SEND_URL,
            headers=headers,
            json=payload,
        )

    def send_otp(self, username: str = None, is_mobile: bool = True):
        """
        Trigger Naukri to send an OTP to the user's phone/email.

        Args:
            username:   Phone number or email. Defaults to the username
                        supplied at client construction.
            is_mobile:  True for SMS OTP (default), False for email OTP.

        Returns:
            dict: Parsed JSON response from Naukri (contains flowId, etc.)

        Raises:
            NaukriAuthError: If the request fails.
        """
        target = username or self.username
        res = self._send_otp_request(target, is_mobile)

        if not res.ok:
            logger.error("Send OTP failed: %s %s", res.status_code, res.text)
            raise NaukriAuthError(f"Failed to send OTP ({res.status_code})")

        try:
            return res.json()
        except Exception:
            return {}



    @with_exponential_retry(label="get_form_key")
    def _fetch_profile_html(self):
        return self.session.get(PROFILE_URL)

    @with_exponential_retry(label="get_js")
    def _fetch_js(self, js_url):
        return self.session.get(js_url)

    def get_form_key(self):
        if not self.naukri_session:
            raise NaukriAuthError("Login first")

        res = self._fetch_profile_html()
        html = res.text

        match = APP_JS_PATTERN.search(html)
        if not match:
            raise NaukriParseError("JS not found")

        js_url = match.group(1)
        if js_url.startswith("//"):
            js_url = "https:" + js_url

        js = self._fetch_js(js_url).text

        for pattern in FORM_KEY_PATTERNS:
            m = pattern.search(js)
            if m:
                return m.group(1)

        raise NaukriParseError("form key not found")

    @with_exponential_retry(label="get_profile_html_v2")
    def _fetch_profile_html_auth(self):
        return self.session.get(PROFILE_URL, headers=self._build_headers(auth=True))

    def get_form_key2(self):
        # Naukri now strictly validates the formKey against its component configurations on the backend.
        # F51f8e7e54e205 is the specific component config ID for the Profile Resume Upload form.
        # If an invalid/random formKey is sent, OCS silently drops the file upload.
        return "F51f8e7e54e205"

    # ------------------------------------------------------------------
    # Profile ID
    # ------------------------------------------------------------------

    @with_exponential_retry(label="fetch_profile_id")
    def _fetch_dashboard(self):
        return self.session.get(DASHBOARD_URL, headers=self._build_headers(auth=True))

    def fetch_profile_id(self):
        if self.profile_id:
            return self.profile_id

        res = self._fetch_dashboard()
        if not res.ok:
            raise NaukriAuthError(f"Dashboard request failed (HTTP {res.status_code})")
        try:
            data = res.json()
        except Exception as exc:
            raise NaukriParseError(f"Invalid dashboard response: {exc}") from exc

        pid = data.get("profileId") or data.get("dashBoard", {}).get("profileId")
        if not pid:
            raise NaukriParseError("profile id missing")

        self.profile_id = pid
        return pid

    # ------------------------------------------------------------------
    # File validation / resume upload
    # ------------------------------------------------------------------

    @with_exponential_retry(label="validate_file")
    def _validate_file_request(self, filename, file_bytes, form_key, file_key):
        return self.session.post(
            FILE_VALIDATION_URL,
            headers=UPLOAD_HEADERS,
            files={"file": (filename, BytesIO(file_bytes), "application/pdf")},
            data={
                "formKey": form_key,
                "fileName": filename,
                "uploadCallback": "true",
                "fileKey": file_key,
            },
            timeout=30,
        )

    def validate_file(self, file):
        if not self.naukri_session:
            raise NaukriAuthError("Login first")

        form_key = self.get_form_key2()
        file_key = "" # Let the server generate a valid fileKey

        if isinstance(file, str):
            filename = file.split("/")[-1]
            with open(file, "rb") as f:
                file_bytes = f.read()
        else:
            file_bytes = file.read()
            filename = getattr(file, "name", "resume.pdf")

        res = self._validate_file_request(filename, file_bytes, form_key, file_key)

        if not res.ok:
            print(res.request.headers.get("Content-Type"))
            print(res.text)
            raise NaukriUploadError("File validation failed")

        try:
            resp_json = res.json()
        except Exception:
            return [file_key, form_key]

        if file_key not in resp_json:
            return [next(iter(resp_json)), form_key]

        return [file_key, form_key]

    @with_exponential_retry(label="update_resume")
    def _update_resume_request(self, url, headers, payload):
        return self.session.post(url, headers=headers, json=payload)

    def update_resume(self, resume_file):
        pid = self.fetch_profile_id()
        url = f"https://www.naukri.com/cloudgateway-mynaukri/resman-aggregator-services/v0/users/self/profiles/{pid}/advResume"
        file_key, form_key = self.validate_file(resume_file)
        
        import os
        filename = os.path.basename(resume_file)

        headers = self._build_headers(
            auth=True,
            extra={
                "accept-encoding": "gzip, deflate, br, zstd",
                "accept-language": "en-US,en;q=0.9",
                "appid": "105",
                "content-type": "application/json",
                "origin": "https://www.naukri.com",
                "referer": "https://www.naukri.com/mnjuser/profile",
                "systemid": "105",
                "x-http-method-override": "PUT",
            },
        )

        payload = {
            "textCV": {
                "formKey": form_key, 
                "fileKey": file_key,
                "textCvContent": None
            }
        }
        res = self._update_resume_request(url, headers, payload)
        
        return ResumeUpdateResult(pid, res.json() if res.text.strip() else {}, res.status_code)

    # ------------------------------------------------------------------
    # Profile update
    # ------------------------------------------------------------------

    @with_exponential_retry(label="update_profile")
    def _update_profile_request(self, headers, payload):
        return self.session.post(PROFILE_UPDATE_URL, headers=headers, json=payload)

    def update_profile(self, headline: str = None, name: str = None, summary: str = None):
        pid = self.fetch_profile_id()

        headers = self._build_headers(
            auth=True,
            extra={
                "accept-encoding": "gzip, deflate, br, zstd",
                "accept-language": "en-US,en;q=0.9",
                "origin": "https://www.naukri.com",
                "referer": "https://www.naukri.com/mnjuser/profile?id=&altresid",
                "systemid": "105",
                "x-http-method-override": "PUT",
                "x-requested-with": "XMLHttpRequest",
            },
        )

        profile_fields = {}
        if headline is not None:
            profile_fields["resumeHeadline"] = headline
        if name is not None:
            profile_fields["name"] = name
        if summary is not None:
            profile_fields["summary"] = summary

        if not profile_fields:
            raise ValueError("At least one field must be provided")

        payload = {"profile": profile_fields, "profileId": pid}
        res = self._update_profile_request(headers, payload)
        return ProfileUpdateResult(pid, res.json(), res.status_code)
    


       

    @with_exponential_retry(label="fetch_history")
    def _fetch_history_request(self, page_size, days, page_number, mobile=False):
        headers = {
            "accept": "application/json",
            "appid": "135" if mobile else "107",
            "systemid": "135" if mobile else "107",
            "content-type": "application/json",
            "x-requested-with": "XMLHttpRequest",
            "referer": "https://www.naukri.com/apply/historypage" if mobile else "https://www.naukri.com/myapply/historypage",
            "authorization": f"Bearer {self.naukri_session.bearer_token}",
        }
        if mobile:
            headers["clientid"] = "m0b5"

        params = {
            "pageSize": page_size,
            "days": days,
            "pageNumber": page_number,
        }
        if not mobile:
            params["filterInfo"] = 2

        return self.session.get(HISTORY_URL, headers=headers, params=params)

    def get_application_history(self, page_size=10, days=90, page_number=1, mobile=False):
        """
        Fetch job application history.
        
        Args:
            page_size:    Number of results per page (default 10)
            days:         How far back to look (default 90)
            page_number:  Page number (default 1)
            mobile:       Use mobile headers (default False)
        """
        if not self.naukri_session:
            raise NaukriAuthError("Login first")

        res = self._fetch_history_request(page_size, days, page_number, mobile)

        if not res.ok:
            raise NaukriParseError(f"Failed to fetch history: {res.status_code}")

        return res.json()

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------
    
    def generate_file_key(self, length):
        chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        return "".join(random.choice(chars) for _ in range(length))
    

    def parse_history(self, raw: dict) -> list[ApplicationHistory]:
        results = []
        for item in raw.get("applyDetails", []):
            statuses = [
                ApplicationStatus(
                    status_id=s["statusId"],
                    status_value=s["statusValue"],
                    date_time=s["dateTime"],
                )
                for s in item.get("status", [])
            ]
            rating = item.get("companyRating", {})
            results.append(ApplicationHistory(
                job_id=item["jobId"],
                job_title=item["jobTitle"],
                company=item["company"],
                location=item["location"],
                apply_type=item["applyType"],
                is_open=item["isOpen"] == "true",
                ars_score=item.get("arsScore", 0),
                star_rating=item.get("starRating", "0"),
                job_type=item.get("jobType", ""),
                statuses=statuses,
                company_rating=float(rating["AggregateRating"]) if rating else None,
                logo_path=item.get("logoPath"),
            ))
        return results