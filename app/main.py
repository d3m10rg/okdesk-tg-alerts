from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time

from .clients import AuthenticationError, RemoteServiceError, TelegramClient
from .web import WebOkdeskClient, make_client
from .config import Config, ConfigError
from .monitor import IssueMonitor
from .state import CredentialStore, Credentials, StateStore


LOGGER = logging.getLogger(__name__)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Monitor new Okdesk issues")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check", action="store_true", help="Inspect web table and cursor without sending or saving"
    )
    mode.add_argument(
        "--once", action="store_true", help="Run one polling cycle and exit"
    )
    return parser


def _active_credentials(config: Config, store: CredentialStore) -> Credentials:
    return store.load() or Credentials(config.okdesk_login, config.okdesk_password)


def run() -> int:
    args = _parser().parse_args()
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    state_store = StateStore(config.state_path)
    credential_store = CredentialStore(config.credentials_path)
    stored_credentials = credential_store.load()
    credentials = stored_credentials or Credentials(
        config.okdesk_login, config.okdesk_password
    )
    if stored_credentials is not None:
        LOGGER.info("Using Okdesk credentials saved through the server admin menu")

    okdesk = make_client(config, credentials)
    if isinstance(okdesk, WebOkdeskClient):
        LOGGER.info("Using Okdesk web table %d", okdesk.entity_id)
    if args.check:
        if not isinstance(okdesk, WebOkdeskClient):
            print("Set OKDESK_WEB_ENTITY_ID before using --check", file=sys.stderr)
            return 2
        state = state_store.load()
        cursor = state.high_watermark if state.initialized else None
        try:
            rows = okdesk.issues_since(cursor)
        except RemoteServiceError as exc:
            print(f"Web check failed: {exc}", file=sys.stderr)
            return 1
        if not rows:
            print("Web table empty. Check filters and entity ID.", file=sys.stderr)
            return 1
        highest = rows[0]["id"]
        pending = sum(row["id"] > cursor for row in rows) if cursor is not None else 0
        print(f"WEB OK | cursor={cursor} newest={highest} rows={len(rows)} pending={pending}")
        if cursor is None:
            print("No saved cursor: startup will set a baseline without sending existing issues.")
        elif highest < cursor:
            print("Newest visible number below cursor. Check table filters.", file=sys.stderr)
            return 1
        return 0

    telegram = TelegramClient(
        config.telegram_bot_token,
        config.telegram_chat_id,
        config.request_timeout_seconds,
    )
    monitor = IssueMonitor(
        okdesk,
        telegram,
        state_store,
        config.max_issues_per_cycle,
    )

    stop_event = threading.Event()

    def stop(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    backoff = 5
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            desired = _active_credentials(config, credential_store)
            if (desired.login, desired.password) != (okdesk.login, okdesk.password):
                okdesk.replace_credentials(desired.login, desired.password)
                LOGGER.info("Reloaded Okdesk credentials changed through the admin menu")

            sent = monitor.poll_once()
            LOGGER.info("Polling cycle completed; alerts sent: %d", sent)
            backoff = 5
        except AuthenticationError as exc:
            LOGGER.error("Okdesk authentication failed: %s", exc)
            if args.once:
                return 1
            stop_event.wait(max(60, config.poll_interval_seconds))
            continue
        except Exception:
            # Client exceptions suppress lower-level URLs so secrets stay out of logs.
            LOGGER.exception("Polling cycle failed")
            if args.once:
                return 1
            sleep_for = min(backoff, config.poll_interval_seconds)
            backoff = min(backoff * 2, config.poll_interval_seconds)
            LOGGER.info("Retrying after %d second(s)", sleep_for)
            stop_event.wait(sleep_for)
            continue

        if args.once:
            return 0
        remaining = config.poll_interval_seconds - (time.monotonic() - started)
        if remaining > 0:
            stop_event.wait(remaining)
    LOGGER.info("Monitor stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
