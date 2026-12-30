# Hedera testnet monitor

Small Python tool for the SRE take-home. It does two things:

1. Polls the HBAR balance of one testnet account, appends each reading to `balance_log.txt`, and prints a low-balance alert when the balance is under the configured threshold.
2. Prints the last N `CRYPTOTRANSFER` records for the testnet faucet account `0.0.1001`.

Balance checks go through the Hiero Python SDK (the Hedera Python SDK), using `MirrorNodeAccountBalanceQuery`. Transfer history is a separate call to the public [Hedera mirror node REST API](https://testnet.mirrornode.hedera.com), made with the Python standard library.

Consensus nodes retired the old `cryptoGetBalance` query. They now answer that call with `BUSY`, so the SDK's mirror node balance query is the one that works.

## Scope

Creating Kubernetes manifests and deploying with Argo CD are not in the scope of this assessment. This repo covers only the Python monitor, its configuration, and this README.

## Setup

Python 3.10 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Edit `config.json` and set `account_id` to your testnet account, for example `0.0.1234567`.

Export that account's private key in the same terminal. The key is the operator for the SDK client. It is not written to `config.json` or to git.

```bash
export HEDERA_OPERATOR_KEY="paste-the-portal-private-key-here"
python monitor.py
```

The portal key is a hex string. DER keys (they usually start with `302e`) and raw hex keys both work.

Run the command from this directory. `config.json` and `balance_log.txt` are read and written in the current directory. You can pass another config path:

```bash
python monitor.py /path/to/config.json
```

## Configuration

| Field | Meaning | Default in this repo |
| --- | --- | --- |
| `account_id` | Account whose HBAR balance is polled. The SDK operator is set to this same account. | replace `0.0.REPLACE_ME` |
| `poll_interval_seconds` | Pause between balance polls. | `30` |
| `duration_seconds` | How long the balance watch runs. `600` is the 10 minute run from the assignment. | `600` |
| `low_balance_threshold_hbar` | Alert when the balance is below this many HBAR. | `10` |
| `history_account_id` | Account for the mirror node transfer list. The assignment uses the testnet faucet. | `0.0.1001` |
| `history_limit` | How many crypto transfers to print. `1` to `100`. | `5` |
| `balance_log_path` | File that receives each balance line and alert. | `balance_log.txt` |
| `request_timeout_seconds` | How long one mirror-node call may take. `1` to `120`. | `10` |
| `max_retries` | Extra attempts after a timeout or a retryable HTTP error. `0` to `10`. | `3` |

`duration_seconds` is in the config so a short practice run does not require a code change. Set it to `60` to watch for one minute, then put it back to `600` for the graded run.

## What a run does

1. Fetch and print faucet transfers once, before the wait. That way the history is on screen immediately.
2. Query the account balance, print it, and append the same line to `balance_log.txt` with a UTC timestamp.
3. If the balance is below the threshold, print and log an `ALERT` line. This happens on every low poll, including the first one.
4. Sleep for `poll_interval_seconds`, then poll again, until `duration_seconds` has elapsed.
5. If a poll hits a timeout or an unavailable mirror node, retry up to `max_retries` more times. The wait starts at 1 second and doubles, so the default of 3 retries waits 1, 2, then 4 seconds. After that the error is logged and the watch continues. An unknown account, or a key that cannot be parsed, stops the program instead of retrying.

Press Ctrl+C to stop early. The client connection is closed on the way out.

## Forcing the low-balance alert

Set `low_balance_threshold_hbar` above the account's real balance and run again. A threshold of `100000000` is enough for a normal testnet account. The alert fires on the first poll, so you do not need to wait for the balance to fall. Put the threshold back to `10` afterward.

Comparison is strict: a balance equal to the threshold does not alert. Amounts are compared in tinybars (1 HBAR = 100,000,000 tinybars) so the check does not use floating point.

## Mirror node request

The history call is a GET, not an SDK call:

```text
https://testnet.mirrornode.hedera.com/api/v1/transactions?account.id=0.0.1001&transactiontype=CRYPTOTRANSFER&limit=5&order=desc
```

`transactiontype=CRYPTOTRANSFER` keeps the response to HBAR transfers. Consensus messages and other network traffic are left out. The script also drops any row whose `name` is not `CRYPTOTRANSFER`.

Each printed transfer is one leg of the transaction. A negative amount left that account, a positive amount arrived.

## Retry behavior

| Attempt | What happens |
| --- | --- |
| 1 | Call immediately |
| 2 | After a 1 second wait |
| 3 | After a 2 second wait |
| 4 | After a 4 second wait |

`MirrorNodeAccountBalanceQuery` has its own retry loop. The script sets that to one attempt, then `call_with_retry` applies the waits from `max_retries`. Each HTTP call gives up after `request_timeout_seconds`.

A timeout, a connection error, and mirror node HTTP 408 / 429 / 500 / 502 / 503 / 504 are retried. An unknown account, a key that does not parse, and bad JSON in the config are not retried.

## Files

| File | Role |
| --- | --- |
| `monitor.py` | The tool. Start at `main`. |
| `config.json` | Account, interval, duration, threshold, and history size. |
| `requirements.txt` | Pins `hiero-sdk-python`. |
| `balance_log.txt` | Created on the first poll. Git ignores it. |

`main` calls three functions:

- `show_transfer_history` — mirror node, standard library HTTP
- `build_client` — testnet SDK client, operator set from the environment
- `watch_balance` — poll loop, log line, alert

`call_with_retry` wraps both the history request and each balance poll.

## Notes

- The balance query is `GET /api/v1/balances?account.id=...`. The mirror node is a few seconds behind consensus. The read is free and does not send the private key. The key is still required: it is parsed and stored as the SDK operator, and a key that does not parse stops the run immediately.
- Keep the private key in `HEDERA_OPERATOR_KEY`. Do not put it in `config.json`.
- `.gitignore` excludes `.env`, `.venv/`, and `balance_log.txt`.