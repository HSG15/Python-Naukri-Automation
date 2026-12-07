# Naukri Auto-Pilot Automation Guide

## How the Automation Works (In Simple Words)

1. **Automatic Login**: The script logs into your Naukri.com account securely using the credentials stored in your local `.env` file.
2. **Profile Refresh (Full Run Only)**: It takes your resume directly from your local `MY_RESUME` folder (or downloads from Google Drive as a fallback), dynamically attaches a date stamp to refresh Naukri's "last updated" timestamp, and updates your profile headline slightly (e.g., adding or removing a trailing space/pipe depending on the time of day). This keeps your profile fresh and highly visible to recruiters.
3. **Smart Job Application & Relevance Filtering**: It searches for jobs using a single consolidated list of Data Engineering target keywords defined in `.env` under `JOB_KEYWORDS`.
   - Before applying to any job (both via keyword search and early-access/recommended roles), the bot runs it through a **strict relevance filter** that checks the job title, tags, and description.
   - It automatically blacklists and skips irrelevant roles (e.g., Coding Teacher, Drone Embedded, Gen AI Video Creator, Spring Boot Developer, Frontend Developer, Internships).
   - For generic roles (like Software Engineer or Python Developer), it validates that they explicitly list core Data Engineering skills (like PySpark, Databricks, ETL, ADF, Synapse) in their tags or description before applying.
4. **Session & Daily Caps**: It reads and writes to `apply_count_today.json` to keep track of how many jobs have been applied to today, ensuring you never exceed your configured daily cap (default: `20` applications/day) or session cap (default: `5` applications/run). This mimics organic human activity and respects Naukri limits.

---

## Running it Manually

Run these commands in your macOS Terminal:

```bash
# Navigate to the project directory
cd "/Users/harishankargiri/MyProject/Vibe Coding/Naukri-UpdateResume"

# Run a Full Cycle (Resume upload, Headline update, and Apply)
venv/bin/python daily_upload.py --now

# Run an Apply-Only Cycle (Job search and Apply only)
venv/bin/python daily_upload.py --apply-only
```

*Note: Alternatively, if you activate your virtual environment (`source venv/bin/activate`), you can run them using simple `python daily_upload.py --now` or `python daily_upload.py --apply-only`.*

---

## Viewing Scheduled Jobs on Your Mac (Launchd)

On macOS, background tasks are scheduled using Launchd (managed via `.plist` files) rather than standard Unix cron. Run the following commands to check them:

```bash
# List active Naukri launchd jobs
launchctl list | grep naukri

# Inspect the scheduled configuration files
cat ~/Library/LaunchAgents/com.harishankargiri.naukri-uploader.plist
cat ~/Library/LaunchAgents/com.harishankargiri.naukri-applier.plist

# Check standard user crontab logs (if any are set up)
crontab -l
```

### Manual Triggers via Launchd
You can also manually trigger the scheduled agents instantly in the background:
```bash
# Trigger Full Cycle Agent
launchctl start com.harishankargiri.naukri-uploader

# Trigger Apply-Only Agent
launchctl start com.harishankargiri.naukri-applier
```

---

## Checking Logs
To monitor what the automation is doing, check the output log files in the project folder:

```bash
# View combined logs
tail -f daily_upload.log

# View standard output logs
tail -f daily_upload_stdout.log

# View standard error logs
tail -f daily_upload_stderr.log
```

---

## Session Token & Automatic Refresh

Naukri requires interactive reCAPTCHA on raw password-based API logins, and its short-lived `nauk_at` access token expires after 1 hour. To keep scheduled runs working every day without re-logging in:

1. **Full Cookie + Refresh Token (`nauk_rt`) Persistence**:
   `src/client/naukri_client.py` caches both `nauk_at` and the long-lived `nauk_rt` refresh cookie in `naukri_session.json`. Whenever `nauk_at` expires, it automatically calls Naukri's `login-status` refresh endpoint to obtain a new 1-hour `nauk_at` token.
2. **One-Click Browser Login (Recommended)**:
   Run:
   ```bash
   venv/bin/python save_session.py --browser --upload
   ```
   Sign in once inside the visible browser window (completing any reCAPTCHA/OTP directly). All cookies including `HttpOnly` `nauk_rt` are saved to `naukri_session.json` and `.naukri_browser_profile/`, and today's upload starts immediately.
3. **Tampermonkey Auto-Sync Bridge (Optional extra layer)**:
   `setup_scheduler.sh` keeps `track_profile.py --serve` running on `http://127.0.0.1:5050`. Updating Tampermonkey with `naukri_engagement.user.js` (v1.3.0) automatically syncs live `nauk_at` tokens whenever a Naukri tab is open.
