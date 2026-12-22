"""Multi-user mode: one sync engine per users.yaml entry, side by side in one process behind one web UI.

Each engine is the single-user app unchanged, with its own Config. Syncs take turns (SYNC_LOCK), and a user whose RomM login
fails is retried without holding up the others."""
import os
import signal
import sys
import threading
from pathlib import Path

from loguru import logger

from .config import Config, set_config, user_log
from .conflict_resolution import ConflictResolution
from .sync_orchestrator import PeriodicSyncManager, prune_periodically
from .users import User, load_users
from .webui import create_app, serve_app
from .webui.users_router import UserRouter

RETRY_SECONDS = 60
UNCONFIRMED = "This user's RomM account hasn't been confirmed yet, so nothing is synced. See the log."


class AccountClaims:
    """Which RomM account each user syncs. Two tokens of one account would sync it into two people's folders."""

    def __init__(self):
        self._owners: dict[int, str] = {}
        self._lock = threading.Lock()

    def claim(self, user_name: str, account: dict) -> bool:
        with self._lock:
            return self._owners.setdefault(account["id"], user_name) == user_name


def run_user(engine, claims: AccountClaims, stop: threading.Event, initialize, build_watcher) -> None:
    """One user's sync, from the initial pass until `stop`."""
    name = engine.cfg.USER_NAME
    with user_log(name):
        while not stop.is_set():
            try:
                account = engine.user.get_me()
                if not claims.claim(name, account):
                    engine.blocked = f"This login is for the RomM account '{account['username']}', which another user already syncs."
                    logger.critical(f"Not syncing: {engine.blocked} Give each user an API token of their own account.")
                    return
                engine.blocked = None
                logger.info(f"Syncing as RomM user '{account['username']}'")
                _, srv, lcl = initialize(engine)
                break
            except Exception as error:
                logger.exception(f"Could not start syncing ({engine.failure_text(error)}). Trying again in {RETRY_SECONDS} s.")
                stop.wait(RETRY_SECONDS)
        if stop.is_set():
            return

        if engine.cfg.SYNC_MODE == "periodic":
            manager = PeriodicSyncManager(srv=srv, lcl=lcl, engine=engine)
            threading.Thread(target=lambda: (stop.wait(), manager.stop()), daemon=True).start()
            manager.run()
            return
        sync_manager, observer, pull_manager = build_watcher(srv, lcl, engine)
        observer.start()
        if pull_manager:
            pull_manager.start()
        stop.wait()
        sync_manager.cancel_pending()
        if pull_manager:
            pull_manager.stop()
        observer.stop()
        observer.join()


def run_multi_user(users_file: Path, build_engine, initialize, build_watcher) -> None:
    """Entry point when USERS_FILE is set. The three functions are romm_sync.py's single-user steps."""
    base = Config(save_sync_dir=None, state_sync_dir=None, all_sync_dir=None, external_emu_dir=None)
    if base.SYNC_MODE not in ("watch", "periodic"):
        logger.critical(f"Invalid sync mode {base.SYNC_MODE}. Allowed: 'periodic', 'watch'.")
        sys.exit(1)
    try:
        users: list[User] = load_users(users_file, base, Path(os.getenv("USERS_SYNC_DIR", "/syncdata/users")))
    except ValueError as error:
        logger.critical(str(error))
        sys.exit(1)
    if base.PLATFORM_MAP_PATH and not base.PLATFORM_MAP_PATH.exists():
        base.PLATFORM_MAP_PATH = None
    base.ROMM_CREDENTIALS = None  # no global account: code that forgets to pass a user's fails instead of using someone else's
    set_config(base)

    engines, apps = {}, {}
    for user in users:
        with user_log(user.name):
            engine = engines[user.name] = build_engine(user.cfg)
            engine.blocked = UNCONFIRMED
            conflicts = ConflictResolution(engine)
            apps[user.name] = create_app(engine, conflicts)
            prune_periodically(engine, conflicts, user.cfg.LOG_DB_RETENTION_DAYS)
    admin = None if base.webui_open else (base.WEBUI_USERNAME, base.WEBUI_PASSWORD, base.WEBUI_API_KEY)
    serve_app(UserRouter(apps, admin, {user.name: user.login for user in users if user.login}), base.WEBUI_PORT)

    stop = threading.Event()

    def shut_down(signum, frame):
        logger.info(f"Received signal {signum}, shutting down gracefully...")
        stop.set()

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    logger.info(f"Romm_sync starting for {len(users)} users: {', '.join(engines)}")
    claims = AccountClaims()
    threads = [threading.Thread(target=run_user, args=(engine, claims, stop, initialize, build_watcher), name=f"sync-{name}", daemon=True)
               for name, engine in engines.items()]
    for thread in threads:
        thread.start()
    stop.wait()
    for thread in threads:
        thread.join(timeout=30)
