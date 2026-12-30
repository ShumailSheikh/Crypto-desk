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

- Runs about every 15 minutes, plus manual dispatch and pushes to `main`
- Pushes to the `state` branch do not start a cycle, so publishing the snapshot cannot loop
- Uses the 1-core `ubuntu-slim` runner
- One cycle at a time (`concurrency` with no overlap)
- Stops at 2027-01-06 00:00 America/Chicago and disables the workflow

Durable files live on the `state` branch, rewritten as a single commit each cycle:

- Snapshot: branch `state`, path `dashboard_snapshot.json`
- Account database: branch `state`, path `desk.db`

Read the snapshot through the GitHub contents API:

```text
GET /repos/ShumailSheikh/Crypto-desk/contents/dashboard_snapshot.json?ref=state
```

The scheduled workflow starts only after this workflow file is on `main`. Actions must be allowed to run, and the workflow token needs permission to write repository contents.
