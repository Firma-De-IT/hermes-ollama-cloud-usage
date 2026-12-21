# Ollama Cloud Usage

A Hermes Desktop plugin that displays live Ollama Cloud usage:

- Right-side status bar chip with remaining allowance and reset countdown
- Full sidebar page with spend history and per-model token/cost breakdown
- Command palette actions to open or refresh the usage page

## Requirements

- Hermes Agent v0.21.6 or later with Hermes Desktop
- An Ollama Cloud API key, declared as `requires_env: [OLLAMA_API_KEY]`
- Python packages needed by the backend routes: `fastapi` and its runtime dependencies

## Install

This is a private modified copy of
[atomicsapien/hermes-ollama-cloud-usage](https://github.com/atomicsapien/hermes-ollama-cloud-usage)
(MIT). It adds every account in the `ollama-cloud` credential pool, and spend and
tokens on session/weekly plans. The catalog version does not have these.

1. Give the machine read access to this repository only.
2. Install from this repository, not from the catalog:
   ```bash
   hermes plugins install <Git URL of this repository> --enable
   ```
3. Restart the Hermes dashboard.
4. When Hermes Desktop connects to a remote Hermes, copy `desktop/plugin.js` to
   `desktop-plugins/ollama-cloud-usage/plugin.js` in the Hermes folder of the
   computer Desktop runs on (`%LOCALAPPDATA%\hermes` on Windows), then restart it.

Bring in a new upstream version with `git fetch upstream && git merge upstream/main`.

## Screenshots

Rendered from the plugin's own components with **demo data** — the numbers, plan and
model names below are synthetic and do not belong to a real account.

![Ollama Cloud usage page showing allowance, spend history and per-model breakdown](docs/screenshots/usage-page.png)

![Status bar chip and its quick-view popover](docs/screenshots/status-bar.png)

## Privacy & security disclosures

- **Network calls:** HTTPS requests to `ollama.com` only — `GET /api/balance`,
  `GET /api/usage?range=24h|7d|30d&group_by=model`, and `POST /api/me` (optional,
  plan label only). Redirects are refused. No other hosts are contacted.
  No telemetry, no analytics.
- **Credentials:** `OLLAMA_API_KEY` is resolved only through Hermes's credential
  routes — `agent.secret_scope.get_secret` (profile-scoped) and, for standalone
  dev runs, `hermes_cli.config.get_env_value`. The plugin never reads `.env`,
  `auth.json`, or any other credential store itself, and never logs or returns
  the key to the Desktop renderer. If neither helper resolves the key, the
  plugin reports it as unconfigured without reading the process environment.
- **Data written:** a small response cache under
  `$HERMES_HOME/cache/ollama-cloud-usage/` (balance, usage, and plan-tier
  payloads only; the `/api/me` name and email are discarded before caching; no
  credentials). Cache filenames use a SHA-256 prefix of the key as a namespace,
  which is not reversible to the key.
- **Data read:** session/weekly plans get only request counts from Ollama, so spend and
  tokens come from this profile's `state.db` (table `session_model_usage`, opened
  read-only) and prices from Hermes's `models_dev_cache.json`. Spend is an estimate.
- **Shell commands:** `scripts/health_check.py` is a developer/CI helper and is
  never run at install time. When run manually it executes `node --check`,
  `hermes plugins validate`, `python -m unittest`, and `uv run ... pytest`.
- **No self-updating code**, no background processes, no bundled binaries or
  compiled bytecode — everything at the pinned commit is readable source.

## Development

```bash
python3 -m unittest discover -s tests -p 'test_cron_regressions.py' -v
uv run --with pytest --with fastapi --with httpx python -m pytest tests -q
node --check desktop/plugin.js
hermes plugins validate .
python3 scripts/health_check.py
```

The health check validates response normalization, live Ollama API shapes, JavaScript syntax, plugin validation, and installed desktop-file synchronization.

## API endpoints

The plugin calls the official Ollama Cloud API with bearer authentication:

- `GET https://ollama.com/api/balance`
- `GET https://ollama.com/api/usage?range=24h|7d|30d&group_by=model`
- `POST https://ollama.com/api/me` (optional; plan metadata only)

Responses are cached briefly to stay below the documented 10 requests/minute rate limit.

## License

MIT
