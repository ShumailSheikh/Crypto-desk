# Crypto desk

Simulated Solana paper-trading desk. It uses play money only: no wallets, keys, or real trades.

`python3 run_cycle.py` runs one cycle against public market data and writes `state/dashboard_snapshot.json`.

## Local run

```bash
python3 -m engine.persist restore-seed
python3 -m unittest discover -s tests
python3 run_cycle.py
```

`restore-seed` loads `seed/desk-state.sql` only when `state/desk.db` is missing. A damaged database is never replaced with a fresh $100 account.

## GitHub Actions

Workflow: `.github/workflows/paper-desk.yml`

- One job loops for about 5 hours 30 minutes: restore state, run an entry cycle about every 2 minutes, check open-position exits about every 45 seconds, and publish the snapshot every 2 to 5 minutes
- Before that job exits it dispatches the next run with `gh workflow run`
- The `*/15` cron and pushes to `main` stay as backups; `concurrency` keeps a single loop
- Pushes to the `state` branch do not start a cycle, so publishing the snapshot cannot loop
- Uses `ubuntu-latest`, which is free on public repositories and can run longer than `ubuntu-slim`'s 15-minute cap
- A failed cycle is logged and does not stop the loop
- SMART MONEY watches confirmed FOMO wallets in `config/smart_wallets.json` and flags tokens bought by several of them. It does not trade. Each cycle checks a subset of wallets over the public Solana RPC, and a scan failure does not stop the cycle
- Stops at 2027-01-16 00:00 America/Chicago and disables the workflow
- Feature flags in `engine/config.py` can turn the $500 epoch, fast cycles, early discovery, smart-money boost, hype boost, and missed-movers summary back off

Durable files live on the `state` branch, rewritten as a single commit each cycle:

- Snapshot: branch `state`, path `dashboard_snapshot.json`
- Account database: branch `state`, path `desk.db`

Read the snapshot through the GitHub contents API:

```text
GET /repos/ShumailSheikh/Crypto-desk/contents/dashboard_snapshot.json?ref=state
```

The scheduled workflow starts only after this workflow file is on `main`. Actions must be allowed to run, and the workflow token needs permission to write repository contents.
