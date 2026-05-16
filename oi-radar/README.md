# mdog 110 app directory

The public setup guide is at the repository root: [`../README.md`](../README.md).

This directory contains the Python application, tests, SQL, and deployment
scripts. Start here when running commands:

```bash
cd oi-radar
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
```

Important rule: do not commit real env files, Telegram tokens, Binance API keys,
database passwords, reports, or runtime data. Use `deploy/oi-radar.env.example`
as the template and keep real values on the server.
