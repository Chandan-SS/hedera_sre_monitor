#!/usr/bin/env python3
"""Watch a Hedera testnet account and print recent faucet transfers.

Balance checks use the Hiero Python SDK. Transfer history uses the public
mirror node REST API. Settings live in config.json. The operator private key
is read from the HEDERA_OPERATOR_KEY environment variable.
"""

import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from datetime import datetime, timezone
from pathlib import Path

from hiero_sdk_python import (
    AccountId,
    Client,
    Hbar,
    MirrorNodeAccountBalanceQuery,
    PrivateKey,
)
from hiero_sdk_python.exceptions import PrecheckError


OPERATOR_KEY_ENV = "HEDERA_OPERATOR_KEY"
MIRROR_NODE_URL = "https://testnet.mirrornode.hedera.com/api/v1/transactions"
TINYBARS_PER_HBAR = 100_000_000
ACCOUNT_ID_PATTERN = re.compile(r"^\d+\.\d+\.\d+$")

RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}


def timestamp() -> str:
    """UTC time, second precision, safe to sort and to read in a log."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_hbar(tinybars: int) -> str:
    """Render an integer tinybar amount as HBAR with 8 decimal places."""
    sign = "-" if tinybars < 0 else ""
    whole, fraction = divmod(abs(int(tinybars)), TINYBARS_PER_HBAR)
    return f"{sign}{whole}.{fraction:08d} HBAR"


def say(message: str, log_file: Path | None = None) -> None:
    """Print one line. Also append it when a log file is given."""
    line = f"{timestamp()}  {message}"
    print(line, flush=True)
    if log_file is not None:
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")


def load_config(path: Path) -> dict:
    """Read the JSON settings and reject values that would break a run."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SystemExit(f"Config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Config file is not valid JSON: {path} ({exc})") from exc

    if not isinstance(data, dict):
        raise SystemExit("Config file must be a JSON object.")

    data["account_id"] = _account_id(data, "account_id")
    data["history_account_id"] = _account_id(data, "history_account_id")
    data["poll_interval_seconds"] = _number(data, "poll_interval_seconds", minimum=1)
    data["duration_seconds"] = _number(data, "duration_seconds", minimum=1)
    data["low_balance_threshold_hbar"] = _number(data, "low_balance_threshold_hbar", minimum=0)
    data["history_limit"] = _whole_number(data, "history_limit", 1, 100)
    data["request_timeout_seconds"] = _whole_number(data, "request_timeout_seconds", 1, 120)
    data["max_retries"] = _whole_number(data, "max_retries", 0, 10)
    data["balance_log_path"] = _required_text(data, "balance_log_path")
    # Build the Hbar value now so a bad threshold fails before any network call.
    try:
        Hbar(data["low_balance_threshold_hbar"])
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"low_balance_threshold_hbar is not a valid HBAR amount: {exc}") from exc
    return data


def _account_id(data: dict, name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or ACCOUNT_ID_PATTERN.fullmatch(value) is None:
        raise SystemExit(f"Set {name} in config.json to an account id like 0.0.1234.")
    return value


def _number(data: dict, name: str, minimum: float) -> int | float:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SystemExit(f"{name} must be a number.")
    if value < minimum:
        raise SystemExit(f"{name} must be at least {minimum}.")
    return value


def _whole_number(data: dict, name: str, low: int, high: int) -> int:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SystemExit(f"{name} must be a whole number.")
    if not low <= value <= high:
        raise SystemExit(f"{name} must be from {low} to {high}.")
    return value


def _required_text(data: dict, name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"{name} must be a non-empty string.")
    return value.strip()


def read_operator_key() -> str:
    key = os.environ.get(OPERATOR_KEY_ENV, "").strip()
    if not key:
        raise SystemExit(
            f"Set {OPERATOR_KEY_ENV} to the private key of the account in config.json."
        )
    return key


def is_retryable(exc: BaseException) -> bool:
    """True for timeouts and ledger/network failures. False for bad input."""
    if isinstance(exc, RuntimeError):
        # MirrorNodeAccountBalanceQuery wraps a transport error in RuntimeError
        # and reports HTTP failures as "Mirror Node error: HTTP <code>".
        cause = exc.__cause__
        if cause is not None and cause is not exc and is_retryable(cause):
            return True
        match = re.search(r"HTTP (\d+)$", str(exc))
        return match is not None and int(match.group(1)) in RETRYABLE_HTTP
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRYABLE_HTTP
    if isinstance(exc, urllib.error.URLError):
        return True
    # Unknown accounts, bad input, and other failures are not retried.
    return False


def call_with_retry(action, description: str, max_retries: int, log_file: Path | None = None):
    """Run action once, then up to max_retries more times. The wait starts at 1s and doubles."""
    delay = 1
    for retry in range(max_retries + 1):
        try:
            return action()
        except Exception as exc:
            if not is_retryable(exc) or retry == max_retries:
                raise
            say(
                f"RETRY {retry + 1}/{max_retries} {description} failed: {exc}. Waiting {delay}s.",
                log_file,
            )
            time.sleep(delay)
            delay *= 2


def install_ca_bundle() -> None:
    """Point urllib at the CA bundle that ships with the SDK."""
    context = ssl.create_default_context()
    try:
        import certifi
    except ImportError:
        pass
    else:
        context.load_verify_locations(cafile=certifi.where())
    urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=context)))


def fetch_transfers(account_id: str, limit: int, timeout: int) -> list:
    """Last N CRYPTOTRANSFER records, newest first. Other transaction types are dropped."""
    query = urllib.parse.urlencode(
        {
            "account.id": account_id,
            "transactiontype": "CRYPTOTRANSFER",
            "limit": limit,
            "order": "desc",
        }
    )
    install_ca_bundle()
    request = urllib.request.Request(
        f"{MIRROR_NODE_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": "hedera-monitor/1.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)

    transactions = payload.get("transactions", [])
    return [tx for tx in transactions if tx.get("name") == "CRYPTOTRANSFER"]


def show_transfer_history(config: dict) -> None:
    account_id = config["history_account_id"]
    limit = config["history_limit"]
    say(f"Fetching last {limit} CRYPTOTRANSFER records for {account_id}.")
    timeout = config["request_timeout_seconds"]

    try:
        transactions = call_with_retry(
            lambda: fetch_transfers(account_id, limit, timeout),
            "mirror node history",
            config["max_retries"],
        )
    except Exception as exc:
        say(f"ERROR transfer history failed: {exc}")
        return

    if not transactions:
        print("  No crypto transfers returned.", flush=True)
        return

    for number, tx in enumerate(transactions, start=1):
        when = _consensus_time(tx.get("consensus_timestamp", ""))
        print(
            f"  {number}. {when}  id={tx.get('transaction_id')}  result={tx.get('result')}",
            flush=True,
        )
        for transfer in tx.get("transfers") or []:
            amount = format_hbar(int(transfer.get("amount", 0)))
            print(f"       {transfer.get('account')}  {amount}", flush=True)


def _consensus_time(raw: str) -> str:
    """Mirror node timestamps look like '1797844008.548841853' (seconds.nanos)."""
    seconds_text, _, nanos_text = str(raw).partition(".")
    try:
        seconds = int(seconds_text)
    except ValueError:
        return raw or "unknown time"
    micros = int((nanos_text + "000000")[:6]) if nanos_text else 0
    moment = datetime.fromtimestamp(seconds, tz=timezone.utc).replace(microsecond=micros)
    return moment.isoformat(timespec="microseconds")


def build_client(account_id: str, operator_key: str) -> Client:
    """Parse the operator key and open a testnet client. A bad key stops here."""
    try:
        # Hide the SDK warning: a 32-byte portal key is an Ed25519 seed.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            private_key = PrivateKey.from_string(operator_key)
    except Exception as exc:
        raise SystemExit(
            f"{OPERATOR_KEY_ENV} is not a valid Hedera private key. "
            "Use the hex or DER key from the Hedera portal."
        ) from exc

    client = Client.for_testnet()
    client.set_operator(AccountId.from_string(account_id), private_key)
    return client


def fetch_balance(client: Client, account_id: AccountId, timeout: int):
    """Mirror-node balance query. One SDK attempt; call_with_retry does the rest."""
    install_ca_bundle()
    query = MirrorNodeAccountBalanceQuery(account_id).set_max_attempts(1)
    return query.execute(client, timeout=timeout)


def watch_balance(client: Client, config: dict) -> None:
    account = config["account_id"]
    account_id = AccountId.from_string(account)
    interval = config["poll_interval_seconds"]
    threshold = Hbar(config["low_balance_threshold_hbar"])
    deadline = time.monotonic() + config["duration_seconds"]
    log_file = Path(config["balance_log_path"])

    say(
        f"Watching {account} every {interval}s for {config['duration_seconds']}s. "
        f"Low balance threshold is {format_hbar(threshold.to_tinybars())}.",
        log_file,
    )

    while True:
        _poll_once(client, account_id, account, threshold, config, log_file)
        if time.monotonic() + interval > deadline:
            break
        time.sleep(interval)

    say(f"Finished watching {account}.", log_file)


def _poll_once(
    client: Client,
    account_id: AccountId,
    account: str,
    threshold: Hbar,
    config: dict,
    log_file: Path,
) -> None:
    timeout = config["request_timeout_seconds"]
    try:
        balance = call_with_retry(
            lambda: fetch_balance(client, account_id, timeout),
            "balance poll",
            config["max_retries"],
            log_file,
        )
    except PrecheckError as exc:
        say(f"ERROR balance query rejected for {account}: {exc}", log_file)
        raise SystemExit(1) from exc
    except Exception as exc:
        say(f"ERROR balance poll failed after retries: {exc}", log_file)
        return

    amount = format_hbar(balance.hbars.to_tinybars())
    say(f"balance {account} = {amount}", log_file)

    # Check every poll, including the first. A "only when it crosses" alert
    # would stay silent if the threshold starts out above the real balance.
    if balance.hbars < threshold:
        say(
            f"ALERT low balance {account}: {amount} is below {format_hbar(threshold.to_tinybars())}",
            log_file,
        )


def main() -> None:
    config_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("config.json")
    config = load_config(config_path)
    operator_key = read_operator_key()

    show_transfer_history(config)

    client = build_client(config["account_id"], operator_key)
    try:
        watch_balance(client, config)
    except KeyboardInterrupt:
        say("Stopped.", Path(config["balance_log_path"]))
    finally:
        client.close()


if __name__ == "__main__":
    main()