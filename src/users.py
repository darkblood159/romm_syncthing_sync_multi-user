"""Multi-user mode: read users.yaml into one Config per RomM user, refusing any setup that could mix two users' files.

Everything a user owns (RomM account, sync folders, history DB, backups) lives in their Config. Every other setting comes from the
environment and is shared. See docs/MULTI_USER.md."""
import os
import re
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

import yaml

from .config import Config
from .romm_api_func import RommUser

USER_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")  # used in folder names, headers, URLs and Syncthing folder ids
DIR_KEYS = ("save_dir", "state_dir", "all_dir", "external_emu_dir", "data_dir")
KEYS = {"romm_api_token", "romm_username", "romm_password", "webui_username", "webui_password", "webui_api_key", *DIR_KEYS}
ENV_REFERENCE = re.compile(r"^\$\{(\w+)\}$")


@dataclass
class WebLogin:
    username: str
    password: str
    api_key: str = ""


@dataclass
class User:
    cfg: Config
    login: WebLogin | None  # a web UI login that sees only this user

    @property
    def name(self) -> str:
        return self.cfg.USER_NAME


def _value(name: str, key: str, raw) -> str:
    """A value as text. A value that is exactly ${VAR} is read from the environment, so secrets can stay in .env."""
    text = "" if raw is None else str(raw)
    if reference := ENV_REFERENCE.match(text):
        if not (text := os.getenv(reference[1], "")):
            raise ValueError(f"users.yaml: {name}.{key} refers to ${{{reference[1]}}}, which is not set.")
    return text


def _entries(path: Path) -> dict[str, dict[str, str]]:
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as error:
        raise ValueError(f"Could not read {path}: {error}") from error
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, dict) or not users:
        raise ValueError(f"{path} needs a 'users:' mapping with at least one user.")
    entries = {}
    for name, entry in users.items():
        if not isinstance(name, str) or not USER_NAME.match(name):
            raise ValueError(f"users.yaml: {name!r} is not a usable user name (lowercase letters, digits, - and _, up to 32).")
        if not isinstance(entry, dict):
            raise ValueError(f"users.yaml: {name} has no settings.")
        if unknown := sorted(set(entry) - KEYS):
            raise ValueError(f"users.yaml: {name} has unknown setting(s): {', '.join(map(str, unknown))}.")
        entries[name] = {key: _value(name, key, raw) for key, raw in entry.items()}
    return entries


def _credentials(name: str, entry: dict, shared: RommUser) -> RommUser:
    token, username, password = (entry.get(key, "") for key in ("romm_api_token", "romm_username", "romm_password"))
    if bool(token) == bool(username or password) or bool(username) != bool(password):
        raise ValueError(f"users.yaml: give {name} either romm_api_token, or both romm_username and romm_password.")
    return RommUser(romm_url=shared.url, api_limit=shared.api_limit, romm_api_token=token, romm_username=username,
                    romm_password=password, auth_type="api" if token else "http")


def _config(name: str, entry: dict, base: Config, sync_root: Path) -> Config:
    dirs = {key: Path(entry[key]) if entry.get(key) else None for key in DIR_KEYS}
    if not dirs["all_dir"]:
        for kind in ("save", "state"):
            if not dirs[f"{kind}_dir"]:
                dirs[f"{kind}_dir"] = sync_root / name / f"{kind}s"
                # only under a root that exists: otherwise the mount is missing and saves would land inside the container
                if sync_root.is_dir():
                    dirs[f"{kind}_dir"].mkdir(parents=True, exist_ok=True)
    return Config(romm_credentials=_credentials(name, entry, base.ROMM_CREDENTIALS), user_name=name,
                  save_sync_dir=dirs["save_dir"], state_sync_dir=dirs["state_dir"], all_sync_dir=dirs["all_dir"],
                  external_emu_dir=dirs["external_emu_dir"], data_dir=dirs["data_dir"] or base.DATA_DIR / "users" / name)


def _login(name: str, entry: dict) -> WebLogin | None:
    username, password, api_key = (entry.get(key, "") for key in ("webui_username", "webui_password", "webui_api_key"))
    if not (username or password or api_key):
        return None
    if not (username and password):
        raise ValueError(f"users.yaml: {name}'s web UI login needs both webui_username and webui_password.")
    return WebLogin(username, password, api_key)


def _overlaps(first: Path, second: Path) -> bool:
    """Whether two folders share files: the same folder (also through two mounts), or one inside the other."""
    first, second = first.resolve(), second.resolve()
    if first.is_relative_to(second) or second.is_relative_to(first):
        return True
    return first.exists() and second.exists() and first.samefile(second)


def _check_isolation(users: list[User], base: Config) -> None:
    for first, second in combinations(users, 2):
        both = f"users.yaml: {first.name} and {second.name}"
        folders = [[*user.cfg.sync_dirs, *filter(None, [user.cfg.EXTERNAL_EMU_DIR])] for user in (first, second)]
        for one in folders[0]:
            for other in folders[1]:
                if _overlaps(one, other):
                    raise ValueError(f"{both} have overlapping folders ({one} and {other}). Each user needs folders of their own.")
        if first.cfg.DATA_DIR.resolve() == second.cfg.DATA_DIR.resolve():
            raise ValueError(f"{both} have the same data_dir. Their sync histories must be separate.")
        one, other = first.cfg.ROMM_CREDENTIALS, second.cfg.ROMM_CREDENTIALS
        if (one.api_token and one.api_token == other.api_token) or (one.user and one.user == other.user):
            raise ValueError(f"{both} use the same RomM login.")

    logins = [WebLogin(base.WEBUI_USERNAME, base.WEBUI_PASSWORD, base.WEBUI_API_KEY), *(u.login for u in users if u.login)]
    for field in ("username", "api_key"):
        values = [getattr(login, field) for login in logins if getattr(login, field)]
        if len(values) != len(set(values)):
            raise ValueError(f"Two web UI logins share the same {field}; each needs its own (including WEBUI_{field.upper()}).")


def load_users(path: Path, base: Config, sync_root: Path) -> list[User]:
    """Every user of users.yaml, validated. `base` holds the shared settings; users without folders get <sync_root>/<name>/."""
    if not base.ROMM_CREDENTIALS.url:
        raise ValueError("ROMM Host URL is required!")
    admin = (base.WEBUI_USERNAME, base.WEBUI_PASSWORD, base.WEBUI_API_KEY)
    if any(admin) and not all(admin):
        raise ValueError("Set all of WEBUI_USERNAME, WEBUI_PASSWORD and WEBUI_API_KEY, or none for an open web UI!")
    users = []
    for name, entry in _entries(path).items():
        try:
            user = User(_config(name, entry, base, sync_root), _login(name, entry))
            user.cfg.validate()
        except (OSError, ValueError) as error:
            raise ValueError(f"User {name}: {error}") from error
        users.append(user)
    if base.webui_open and any(user.login for user in users):
        raise ValueError("A user has a web UI login, but the web UI is open. Set WEBUI_USERNAME, WEBUI_PASSWORD and WEBUI_API_KEY (the admin login) too.")
    _check_isolation(users, base)
    return users
