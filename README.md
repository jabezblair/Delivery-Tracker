# Muthoot Delivery Tracker

A responsive Flask operations app for assignment, same-day deadline monitoring, courier receipt, delivery handover, proof capture, and manager review.

## Run locally

1. Install Python 3.11 or newer.
2. On Windows, run `run_windows.bat`, or install `requirements.txt` in a virtual environment and run `python app.py`.
3. Open <http://127.0.0.1:5000>.
4. Local demo accounts are listed in `LOCAL_DEMO_CREDENTIALS.txt`. Those accounts and records are fictional; never use them in deployment.

SQLite data is stored under `instance/tracker.db`. `schema.sql` documents the local database tables. The application creates/migrates its schema automatically. Existing records receive a 5:00 PM India-time deadline on their original registration date. New records require a deadline, defaulting to 5:00 PM India time. Spreadsheet imports use the same default.

## Vercel setup

1. Import the project into a Vercel project. The Flask app entry point is `app.py`; static files are under `public/`.
2. Attach a PostgreSQL provider through Vercel Marketplace and configure its connection string as `DATABASE_URL`.
3. Add these server-side environment variables for Preview/Production:
   - `DATABASE_URL`: PostgreSQL connection string.
   - `SECRET_KEY`: at least 32 random characters, used to sign sessions.
   - `INITIAL_MANAGER_USERNAME` and `INITIAL_MANAGER_PASSWORD`: first Manager credentials; username 3–30 allowed characters and password 12–256 characters.
   - `INITIAL_MANAGER_NAME`: optional manager display name.
   - `APP_TIMEZONE=Asia/Kolkata` (default).
   - `OPENAI_API_KEY`: optional; only needed for the Manager's aggregate operations brief.
   - `OPENAI_MODEL`: optional; defaults to `gpt-6.2-astra`.
4. Redeploy. The database is initialized on first request.

CE accounts are separate per user. The Manager sets a password of at least 12 characters when registering one; a one-time `CE-<username>-credentials.txt` file downloads. Share it securely and remove the local copy after handoff. Only password hashes are stored in the database. The login page never reveals credentials.

## Workflows and safeguards

- Manager and CE have separate dashboards, role checks, and account credentials.
- All new consignments require a delivery deadline; same-day 5:00 PM India time is the default.
- Past-deadline items appear in both workspaces. The CE receives an in-app deadline reminder; managers can send additional in-app reminders.
- Countdown badges update in the browser. Desktop alerts are opt-in and work only while the workspace is open.
- Courier receipt must be acknowledged before CE handover. The CE workflow checks stage transitions.
- Mobile camera capture is available for delivery slips; uploads are checked against their file signatures and are limited in size.
- Event history records key assignment, status, proof, and verification actions.
- Login has a server-checked arithmetic challenge, persistent attempt throttling, and eight-hour signed sessions.
- POST forms use CSRF tokens. Response headers restrict framing and content sources; deployed database connections require TLS.
- Optional AI sends aggregate counts only to the OpenAI Responses API. It cannot update records, send reminders, or access individual shipment/customer details.

## Operational limitations

This bundle is a project prototype and cannot guarantee that valuable items will never be misdelivered or lost. It does not connect to courier APIs, SMS, WhatsApp, email, push services, or GPS. In-app reminders are created when the CE opens their workspace; browser alerts need the workspace to remain open. Before handling real valuables, conduct a security review and supervised pilot, configure managed database backups and access policies, verify account recovery and retention procedures, and connect a reliable out-of-app notification service.

The Vercel filesystem is not persistent, so deployed records and proofs are stored in PostgreSQL. Set the database, secrets, and manager credentials before the first deployment.
