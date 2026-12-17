# Legacy / one-off scripts

These files are **not part of the application** and are not imported by
`main.py`, `worker.py` or `bot.py`. They were moved out of `backend/` so that
they stop being mistaken for pytest modules and do not pollute the app root.

| File | What it was | Status |
|---|---|---|
| `test_api.py`, `test_auth.py`, `test_debug.py`, `test_tron*.py` | Manual smoke scripts that hit live explorers | Historical, network-dependent |
| `analyze_wallet_optimized.py`, `analyze_tron_2025.py` | Ad-hoc research scripts | Historical |
| `check_wallets.py`, `check_dirty_wallets.py` | One-off bulk wallet checks | Historical |
| `auto_run.py`, `run_tunnel.py` | Local dev tunnels (hardcoded personal paths, ngrok API removed) | **Broken — do not use** |

Real automated tests live in `backend/tests/` and run with:

```bash
cd backend && pytest tests/ -q
```

If you need one of these scripts again, rewrite it as a proper test or a
`scripts/` command with configurable paths — do not add personal absolute
paths (`/Users/...`) to the repository.
