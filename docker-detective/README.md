# Docker Detective

When a container dies, Docker Detective saves the evidence and tells you why.

It watches every container on one machine. When one crashes, fails to start, runs out of memory,
restarts in a loop or fails its health check, it opens a case.

![A case about a container that ran out of memory](docs/screenshot.png)

Each case holds:

- the likely cause in plain words, and how sure it is
- what to try
- the log of that run, up to the moment it died
- the memory history before it happened
- what changed in the container's setup beforehand
- other containers in the same project that failed just before it

It uses fixed rules, not AI. Nothing leaves your machine unless you turn on alerts.

## Start

You need Docker with Compose 2.24 or newer. On Windows and Mac, use Docker Desktop with Linux containers.

```bash
git clone https://github.com/zeez000/devops.git
cd devops/docker-detective
docker compose up -d --build
docker compose logs detective     # shows the password
```

Open http://localhost:8090 and sign in.

To choose the password and turn on alerts, run `cp .env.example .env` (Windows: `copy .env.example .env`),
edit the file, then run `docker compose up -d`.

## See it work

These containers fail on purpose:

```bash
docker compose -f demo/docker-compose.yml up -d
```

Compose reports an error for `typo`. That is expected: it is one of the cases. The memory leak takes
under a minute. Clean up with `docker compose -f demo/docker-compose.yml down`.

## What it recognises

| Case | How it knows |
|---|---|
| Out of memory | Docker's out-of-memory flag, not just exit code 137 |
| Killed from outside Docker | Exit code 137, no out-of-memory flag, no stop request |
| Ignored a stop request | Docker sent SIGTERM, then had to send SIGKILL |
| Could not start | Port taken, missing command, wrong processor type, bad mount |
| App failure | Database unreachable, wrong login, missing package, missing setting, full disk and others, from the log |
| Restart loop | Three failures in five minutes, kept as one case |
| Unhealthy | Failing health check, with what the check said |

Containers you stop yourself do not open a case. A case is marked recovered once its container has
stayed up for a minute, and closed when its container has been gone for a day.

## Alerts

Set `DD_ALERT_WEBHOOK` for Discord, Slack, ntfy or your own address, or the two `DD_TELEGRAM_` values
for Telegram. You get one message when a case opens, one if it turns into a restart loop, and one when
it recovers. The message holds the name, the cause and the first thing to try, never the log.

## Use it from your phone

By default only the computer it runs on can open the dashboard. To reach it from a phone, put it behind
HTTPS, for example with Tailscale Serve, Caddy or a Cloudflare Tunnel. Then use "Add to Home screen" in
the phone's browser to install it. Do not publish the port directly: the password would travel unencrypted.

## Safety

- The Docker socket is only given to a small proxy that allows reading. Docker Detective cannot start,
  stop or change anything.
- Reading still matters: anyone inside the `docker-api` network can see container settings, including
  environment variables. Do not attach other containers to it.
- Values of environment variables are never stored, only a keyed fingerprint to notice changes.
- Common secrets in logs (passwords, tokens, keys) are masked before saving. This is a safety net, not
  a guarantee, so treat the data volume as private.

## Limits

- One machine per install.
- Containers run with `--rm` are gone before their log can be read. The death is still recorded.
- Deaths while Docker Detective is off are found on its next start, up to 24 hours back, with less detail.
- Logs need a driver Docker can read back, such as `json-file` or `local`.

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
DD_PASSWORD=... python tests/real_check.py   # breaks real containers, needs the app running
uvicorn --factory detective.app:create_app --port 8090 --reload
```

| File | Job |
|---|---|
| `detective/watcher.py` | Follows Docker, gathers evidence |
| `detective/rules.py` | Turns evidence into a verdict |
| `detective/store.py` | Cases in SQLite |
| `detective/alerts.py` | Messages |
| `detective/app.py` | Login and API |
| `detective/static/` | Dashboard (font: Barlow, SIL Open Font License) |

To teach it a new failure, add a line to `LOG_CLUES` in `rules.py` and an example to `tests/test_rules.py`.
