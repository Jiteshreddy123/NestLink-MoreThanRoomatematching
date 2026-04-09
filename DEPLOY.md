# Deploying NestLink

## 1. Environment

Copy `.env.example` to `.env` and set:

- `FLASK_SECRET_KEY` — long random string (required when `NESTLINK_ENV=production`).
- `MYSQL_*` — host, user, password, database.
- `NESTLINK_ENV=production` for live servers.
- `SESSION_COOKIE_SECURE=1` when the site is served only over HTTPS.
- `TRUST_PROXY=1` when behind nginx, Cloudflare, or another reverse proxy (so Flask sees correct `https` and client IP).

Optional tuning:

- `MATCH_MAX_BUDGET_REL_DIFF` — max relative budget gap between you and a match (default `0.55` ≈ 55%).
- `MATCH_TOP_N` — max number of match cards (default `50`).

## 2. Dependencies

```bash
pip install -r requirements.txt
```

## 3. Process manager

**Linux / macOS** (Gunicorn):

```bash
gunicorn -w 4 -b 127.0.0.1:8000 wsgi:app
```

**Windows** (Waitress):

```bash
waitress-serve --listen=127.0.0.1:8000 wsgi:app
```

Put nginx or Caddy in front for TLS and static files if needed.

## 4. Health check

`GET /health` returns JSON `{ "status": "ok", "database": "up" }` or `503` if MySQL is unreachable.

## 5. Do not use `flask run` or `debug=True` in production

Use `NESTLINK_ENV=production` and leave `FLASK_DEBUG` unset or `0`.
