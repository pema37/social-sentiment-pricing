# Developer Setup Guide

Everything you need to go from `git clone` to a running local environment.
Follow each step in order. If you get stuck, check the Troubleshooting section at the bottom before asking the team.

---

## Prerequisites

Install these before anything else:

| Tool | Version | How to check | How to install |
|------|---------|--------------|----------------|
| Python | 3.11+ | `python3 --version` | [python.org](https://python.org) or `brew install python` |
| Node.js | 20.9+ | `node --version` | [nodejs.org](https://nodejs.org) or `brew install node` |
| PostgreSQL | 14+ | `psql --version` | [postgresql.org](https://postgresql.org) or `brew install postgresql` |
| Git | 2.x | `git --version` | [git-scm.com](https://git-scm.com) |

**Optional but recommended:**
- Docker (if you prefer running PostgreSQL in a container)
- VS Code with Python and ESLint extensions

---

## 1. Clone the Repo

```bash
git clone https://github.com/pema37/social-sentiment-pricing.git
cd social-sentiment-pricing
git checkout develop
```

All work happens on `develop` or feature branches off develop. Never work directly on `main`.

---

## 2. Backend Setup

### 2.1 Create a Virtual Environment

```bash
python3 -m venv .venv
source .venv/bin/activate   # macOS/Linux
# On Windows: .venv\Scripts\activate
```

You should see `(.venv)` in your terminal prompt. Always activate this before working on the backend.

### 2.2 Install Dependencies

```bash
pip install -r backend/requirements.txt -r backend/requirements-dev.txt
```

`requirements.txt` is what production installs. `requirements-dev.txt` adds the pinned
test and lint tooling (pytest and its plugins, ruff, mypy) that CI uses. Without it
`pytest` is not installed in the venv, and a `pytest` from elsewhere that lacks its plugins
exits with a usage error because `pyproject.toml` passes `--timeout=60`.

If you get errors about `psycopg2`, install the prerequisites:
```bash
# macOS
brew install libpq
pip install psycopg2-binary

# Ubuntu/Debian
sudo apt-get install libpq-dev
pip install psycopg2-binary
```

### 2.3 Set Up Environment Variables

Copy the example env file to `backend/.env`, the only env file the backend reads:
```bash
cp .env.example backend/.env
```

Then edit `backend/.env` with your own values. See the **Environment Variables Reference** section below for what each variable does and how to get your own keys.

Everything you start from `backend/` (the server, `alembic`, a Celery worker or beat) reads this file, so keep its `DATABASE_URL` and `REDIS_URL` pointed at your own local services.

**IMPORTANT:** `backend/.env` is in `.gitignore` and must NEVER be committed. If git tries to track it, something is wrong.

### 2.4 Set Up Your Local Database

**Option A: Local PostgreSQL (recommended)**

```bash
# Create a development database
createdb ssp_dev

# Your DATABASE_URL in backend/.env should be:
# DATABASE_URL=postgresql://your_username:your_password@localhost:5432/ssp_dev
```

**Option B: Docker**

```bash
docker run --name ssp-postgres -e POSTGRES_DB=ssp_dev -e POSTGRES_PASSWORD=devpassword -p 5432:5432 -d postgres:14

# Your DATABASE_URL in backend/.env should be:
# DATABASE_URL=postgresql://postgres:devpassword@localhost:5432/ssp_dev
```

### 2.5 Set Up the Database

Run both from `backend/`, where `alembic.ini` is:
```bash
cd backend
python init_db.py
alembic upgrade head
```

`init_db.py` creates all the tables in an empty database, and leaves every other database as it is. `alembic upgrade head` then applies the migrations that came later. On its own it stops on an empty database, because no migration creates the first tables. Both work on the database that `DATABASE_URL` in `backend/.env` names, so make sure it is your local one. If you get a connection error, check that `DATABASE_URL`.

### 2.6 Start the Backend

Still in `backend/`:
```bash
uvicorn main:app --reload
```

You should see:
```
INFO:     Uvicorn running on http://127.0.0.1:8000
INFO:     Started reloader process
```

Verify it works:
- Open http://localhost:8000 → should return `{"app": "Social Sentiment Pricing API", "version": "0.1.0", "status": "running", "docs": "/docs"}`
- Open http://localhost:8000/docs → interactive API documentation (Swagger UI)
- Open http://localhost:8000/health → health check (`"database": "ok"` once your database answers)

---

## 3. Frontend Setup

Open a **new terminal tab** at the project root (keep the backend running in the first one).

### 3.1 Install Dependencies

```bash
cd frontend
npm install
```

### 3.2 Set Up Frontend Environment

Create a `.env.local` file in the `frontend/` directory:

```bash
# frontend/.env.local
NEXT_PUBLIC_API_URL=http://localhost:8000
```

This tells the frontend where to find the backend API when running locally.

**IMPORTANT:** Never prefix secrets with `NEXT_PUBLIC_` — that exposes them to the client browser. Only the API URL should be public. (Today the frontend also reads `NEXT_PUBLIC_SENTRY_DSN`, `NEXT_PUBLIC_SHOPIFY_API_KEY`, `NEXT_PUBLIC_WALLETCONNECT_PROJECT_ID` and `NEXT_PUBLIC_ALCHEMY_SEPOLIA_URL`.)

### 3.3 Start the Frontend

```bash
npm run dev
```

You should see:
```
▲ Next.js 16.x
- Local: http://localhost:3000
```

Open http://localhost:3000 in your browser. The frontend should load and connect to your local backend.

---

## 4. Running Tests

### Backend Tests

From the project root, with your virtual environment activated:

```bash
cd backend
pytest
```

This runs the full test suite (8,600+ tests). All tests must pass before you open a PR.

Useful test commands:

```bash
# Run a specific test file
pytest tests/test_sentiment_analyzer.py -v

# Run tests matching a keyword
pytest -k "test_pricing" -v

# Run tests with output shown
pytest -s

# Run tests and stop on first failure
pytest -x
```

### Frontend Tests

From the project root:

```bash
cd frontend
npm run test:run      # Vitest suite, single run
npm run lint          # Check for lint errors
npx tsc --noEmit      # TypeScript type checking, as CI runs it
```

---

## 5. Environment Variables Reference

Below are the main environment variables. The root `.env.example` lists more, and every variable the backend's own code reads is a field of `Settings` in `backend/core/config.py`. Create your `backend/.env` file based on this.

### Example `backend/.env`

```bash
# =============================================================
# ActualPrice / Social Sentiment Pricing - Environment Variables
# =============================================================
# Copy this file to backend/.env and fill in your own values.
# NEVER commit .env to git. NEVER use production credentials locally.
# =============================================================

# --- Database ---
# Use your LOCAL database, not production.
# Option A: Local PostgreSQL
DATABASE_URL=postgresql://your_username:your_password@localhost:5432/ssp_dev
# Option B: Docker
# DATABASE_URL=postgresql://postgres:devpassword@localhost:5432/ssp_dev

# --- Authentication ---
# Generate your own: python3 -c "import secrets; print(secrets.token_hex(32))"
JWT_SECRET_KEY=generate-your-own-secret-key-here
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=60
# Encrypts the stored shop tokens. It must be a Fernet key, not a hex string. Generate your own:
# python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
ENCRYPTION_KEY=generate-your-own-fernet-key-here

# --- Google Gemini AI ---
# Get your own key: https://aistudio.google.com/apikey (free tier available)
GEMINI_API_KEY=your-gemini-api-key-here

# --- Shopify (only needed if working on Shopify integration) ---
# Create a dev store: https://partners.shopify.com → Development stores
# Then create a custom app in that store to get these values
SHOPIFY_CLIENT_ID=your-dev-shopify-client-id
SHOPIFY_CLIENT_SECRET=your-dev-shopify-client-secret
# Shopify returns to BACKEND_URL + /api/v1/integrations/oauth/callback, which then opens FRONTEND_URL
BACKEND_URL=http://localhost:8000
FRONTEND_URL=http://localhost:3000

# --- Social APIs (only needed if working on sentiment features) ---
# Twitter/X (future: no code uses it yet)
TWITTER_BEARER_TOKEN=your-twitter-bearer-token

# Reddit: https://www.reddit.com/prefs/apps (create a "script" app)
REDDIT_CLIENT_ID=your-reddit-client-id
REDDIT_CLIENT_SECRET=your-reddit-client-secret

# --- Redis (needed for background jobs, live updates and session refresh) ---
# Install Redis locally or use Docker: docker run -p 6379:6379 -d redis
# A worker or beat started from backend/ takes REDIS_URL from this file, for its broker and its
# results. Keep it on your own Redis: with another environment's REDIS_URL, your local worker would
# take that environment's tasks (they would then never run there) and run them with your local code
# and settings, and a local beat would send its periodic tasks a second time. The worker logs the
# broker's host and port when it starts.
# The CELERY_BROKER_URL line below is read by no code. Only environment variables override REDIS_URL:
# CELERY_BROKER_URL for the broker (docker-compose sets one) and CELERY_RESULT_BACKEND for results.
REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/0

# --- App Settings ---
ENVIRONMENT=development
DEBUG=true
CORS_ORIGINS=http://localhost:3000
```

### What You Need Right Away vs. Later

**Need immediately (to run the app locally):**
- `DATABASE_URL` — Set up a local PostgreSQL database
- `JWT_SECRET_KEY` — Generate one with the command shown above
- `ENCRYPTION_KEY` — Generate one with the Fernet command shown above

**Need for AI features:**
- `GEMINI_API_KEY` — Get your own free key from [Google AI Studio](https://aistudio.google.com/apikey)

**Need only if assigned Shopify tasks:**
- `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` — Ask the project lead to help create a dev store

**Need only if assigned sentiment pipeline tasks:**
- `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET` — Get your own free-tier keys

**You do NOT need:**
- Railway dashboard access
- Vercel dashboard access
- Production database credentials
- Production API keys of any kind

---

## 6. How to Get Your Own API Keys

### Google Gemini API Key (free)
1. Go to https://aistudio.google.com/apikey
2. Sign in with any Google account
3. Click "Create API Key"
4. Copy the key into your `backend/.env` as `GEMINI_API_KEY`

### Local PostgreSQL Database
```bash
# macOS (with Homebrew)
brew install postgresql
brew services start postgresql
createdb ssp_dev

# Your DATABASE_URL: postgresql://your_mac_username@localhost:5432/ssp_dev
# (no password needed for local connections on macOS by default)
```

### JWT Secret Key
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
# Copy the output into your backend/.env as JWT_SECRET_KEY
```

---

## 7. Daily Workflow

Once everything is set up, your daily routine looks like this:

```bash
# 1. Navigate to project
cd social-sentiment-pricing

# 2. Activate virtual environment
source .venv/bin/activate

# 3. Pull latest develop
git checkout develop
git pull origin develop

# 4. Create your feature branch
git checkout -b feature/your-task-name

# 5. Start backend (terminal 1)
cd backend && uvicorn main:app --reload

# 6. Start frontend (terminal 2, from the project root)
cd frontend && npm run dev

# 7. Code your changes...

# 8. Run tests before committing (in a third terminal, from the project root)
(cd backend && pytest)

# 9. Commit and push
git add .
git commit -m "feat: your clear commit message"
git push origin feature/your-task-name

# 10. Open PR on GitHub targeting develop
```

---

## 8. Troubleshooting

### "ModuleNotFoundError: No module named 'core'"
You're probably running from the wrong directory. Run `uvicorn`, `alembic` and `pytest` from inside `backend/`, not from the project root (`social-sentiment-pricing/`).

### "psycopg2 - Error: pg_config not found"
Install PostgreSQL development headers:
```bash
# macOS
brew install libpq
export PATH="/opt/homebrew/opt/libpq/bin:$PATH"
pip install psycopg2-binary

# Ubuntu
sudo apt-get install libpq-dev
pip install psycopg2-binary
```

### "Connection refused" when running backend
If the error names port 5432, your local PostgreSQL isn't running. Start it:
```bash
# macOS
brew services start postgresql

# Ubuntu
sudo systemctl start postgresql

# Docker
docker start ssp-postgres
```
If it names port 6379, Redis isn't running: start it with `brew services start redis` (macOS) or `docker run -p 6379:6379 -d redis`.

### "alembic upgrade head" fails
Run it from `backend/`, and check that your `DATABASE_URL` in `backend/.env` is correct and the database exists:
```bash
psql -l  # Lists all databases. Make sure ssp_dev is there.
```
On an empty database, run `python init_db.py` first (section 2.5).

### "The database has tables but no migration mark"
`init_db.py` found tables that neither it nor a migration made, for example those of an older version of the script. If it is a local database, delete it with all its data and make it again:
```bash
dropdb ssp_dev && createdb ssp_dev   # your own PostgreSQL
docker-compose down -v               # the one of docker-compose
```
For any other database, find out which migrations it already has, and mark the newest of them with `alembic stamp <revision>`.

### Frontend shows blank page or API errors
Make sure:
1. Backend is running on port 8000
2. `frontend/.env.local` has `NEXT_PUBLIC_API_URL=http://localhost:8000`
3. No CORS errors in the browser console

### Tests fail with import errors
Make sure your virtual environment is activated (`(.venv)` in your prompt) and all dependencies are installed:
```bash
source .venv/bin/activate
pip install -r backend/requirements.txt -r backend/requirements-dev.txt
```

---

## 9. What NOT to Do

- **Never use production credentials locally.** You have your own keys.
- **Never push `.env` files to git.** They contain secrets.
- **Never push directly to `main` or `develop`.** Use feature branches + PRs.
- **Never modify protected files** (`main.py`, `config.py`, `security.py`, `session.py`, `alembic/env.py`) without explicit approval from the project lead.
- **Never run untested code against any shared database.**

---

## Questions?

If something in this guide is wrong or unclear, open a GitHub Issue and it will be updated.
Read `CONTRIBUTING.md` for the workflow and code rules.


