"""Multi-user mode against a fake RomM with separate accounts: the real app runs as a subprocess, nothing must cross users."""
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from src.config import Config
from src.romm_api_func import RommUser
from src.syncthing import same_file
from src.syncthing_setup import SyncthingSetup
from src.users import load_users

ROOT = Path(__file__).parent.parent
ACCOUNTS = {"tok-alice": {"id": 1, "username": "Alice", "role": "admin", "avatar_path": ""},
            "tok-alice-2": {"id": 1, "username": "Alice", "role": "admin", "avatar_path": ""},
            "tok-bob": {"id": 2, "username": "Bob", "role": "viewer", "avatar_path": ""}}
ADMIN = ("admin", "admin-pass")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(check, seconds: float = 25):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except requests.ConnectionError:
            pass
        time.sleep(0.2)
    raise AssertionError("timed out")


class FakeRomm:
    def __init__(self):
        self.files: dict[tuple[str, int], dict] = {}  # (kind, id) -> row + owner + content
        self.next_id = 0
        self.snapshots: list[dict] = []  # pushed snapshots, with the account that pushed each
        self.snapshot_support = False
        app = FastAPI()

        def account(request: Request) -> dict:
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            if token not in ACCOUNTS:
                raise HTTPException(401)
            return ACCOUNTS[token]

        def row(entry: dict) -> dict:
            return {k: v for k, v in entry.items() if k not in ("content", "owner")}

        def owned(request: Request, kind: str, file_id: int) -> dict:
            entry = self.files.get((kind, file_id))
            if not entry or entry["owner"] != account(request)["id"]:
                raise HTTPException(404)
            return entry

        @app.get("/api/users/me")
        def me(request: Request):
            return account(request)

        @app.get("/api/heartbeat")
        def heartbeat():
            return {"SYSTEM": {"VERSION": "5.0.0"}} | ({"SAVE_SYNC": {}} if self.snapshot_support else {})

        @app.post("/api/snapshots")
        async def snapshot(request: Request):
            owner = account(request)["id"]
            form = await request.form()
            manifest = json.loads(form["manifest"])
            if "save" not in form:  # like RomM: ask for the bytes it lacks
                return JSONResponse({"missing": ["save"]}, 400)
            content = await form["save"].read()
            stored = {"id": len(self.snapshots) + 1, "owner": owner, "channel_id": manifest["channel_id"], "content": content,
                      "created_at": datetime.now(timezone.utc).isoformat(), "digest": "x", "states": {},
                      "save": {"id": 100 + len(self.snapshots), "content_hash": hashlib.md5(content).hexdigest(), "file_size_bytes": len(content)}}
            self.snapshots.append(stored)
            return JSONResponse({k: v for k, v in stored.items() if k not in ("owner", "content")}, 201)

        @app.get("/api/platforms")
        def platforms():
            return [{"id": 1, "slug": "gba", "fs_slug": "gba", "display_name": "Game Boy Advance", "rom_count": 1}]

        @app.get("/api/roms/")
        def roms():
            return {"total": 1, "items": [{"id": 10, "name": "Game", "platform_slug": "gba", "platform_id": 1, "fs_name": "Game.gba",
                                           "fs_size_bytes": 1024, "sha1_hash": "x", "platform_display_name": "Game Boy Advance",
                                           "files": [{"id": 7, "file_name": "Game.gba", "category": None, "sha1_hash": "x", "missing_from_fs": False}]}]}

        @app.post("/api/devices")
        def device():
            return {"device_id": "d1"}

        @app.get("/api/{kind}/")
        def listing(kind: str, request: Request):
            me_id = account(request)["id"]
            return [row(e) for (k, _), e in self.files.items() if k == kind and e["owner"] == me_id]

        @app.post("/api/{kind}/")
        async def add(kind: str, request: Request, rom_id: int, emulator: str | None = None):
            owner = account(request)["id"]
            upload: UploadFile = (await request.form())[f"{kind[:-1]}File"]
            return row(self.store(kind, owner, upload.filename, await upload.read(), rom_id, emulator))

        @app.put("/api/{kind}/{file_id}")
        async def update(kind: str, file_id: int, request: Request):
            entry = owned(request, kind, file_id)
            content = await (await request.form())[f"{kind[:-1]}File"].read()
            entry.update(self.describe(content))
            return row(entry)

        @app.get("/api/{kind}/{file_id}/content")
        def content(kind: str, file_id: int, request: Request):
            from fastapi.responses import Response
            return Response(owned(request, kind, file_id)["content"])

        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        threading.Thread(target=self.server.run, daemon=True).start()
        wait_for(lambda: requests.get(f"http://127.0.0.1:{self.port}/api/heartbeat").ok)

    @staticmethod
    def describe(content: bytes) -> dict:
        return {"content": content, "content_hash": hashlib.md5(content).hexdigest(), "file_size_bytes": len(content),
                "updated_at": datetime.now(timezone.utc).isoformat()}

    def store(self, kind, owner, file_name, content, rom_id=10, emulator=None) -> dict:
        self.next_id += 1
        self.files[(kind, self.next_id)] = entry = {
            "id": self.next_id, "rom_id": rom_id, "owner": owner, "file_name": file_name, "emulator": emulator,
            "file_path": f"users/{owner}/{kind}/gba/{rom_id}", "file_extension": Path(file_name).suffix.lstrip("."), **self.describe(content)}
        return entry

    def contents(self, owner: int) -> dict[str, bytes]:
        return {e["file_name"]: e["content"] for e in self.files.values() if e["owner"] == owner}


@pytest.fixture
def romm():
    server = FakeRomm()
    yield server
    server.server.should_exit = True


class App:
    def __init__(self, tmp: Path, romm: FakeRomm, users: dict, **env):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        (tmp / "users.yaml").write_text(yaml.safe_dump({"users": users}))
        (tmp / "users").mkdir(exist_ok=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("ROMM_", "WEBUI_", "SYNC", "SAVE_", "STATE_", "ALL_"))}
        self.log = tmp / "app.log"
        self.process = subprocess.Popen(
            [sys.executable, "romm_sync.py"], cwd=ROOT, stdout=self.log.open("w"), stderr=subprocess.STDOUT,
            env=clean | {"ROMM_URL": f"http://127.0.0.1:{romm.port}", "USERS_FILE": str(tmp / "users.yaml"),
                         "USERS_SYNC_DIR": str(tmp / "users"), "DATA_DIR": str(tmp / "data"), "WEBUI_PORT": str(self.port),
                         "WATCHDOG_DELAY_SECONDS": "1", "PULL_INTERVAL_SECONDS": "1", **env})

    def get(self, path, **kwargs):
        return requests.get(self.url + path, timeout=10, **kwargs)

    def post(self, path, **kwargs):
        return requests.post(self.url + path, timeout=10, **kwargs)

    def stop(self) -> int:
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(timeout=20)


def save_file(tmp: Path, user: str, content: bytes) -> Path:
    path = tmp / "users" / user / "saves" / "gba" / "Game.srm"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


USERS = {"alice": {"romm_api_token": "tok-alice"},
         "bob": {"romm_api_token": "tok-bob", "webui_username": "bob", "webui_password": "bob-pass"}}
LOGIN = {"WEBUI_USERNAME": ADMIN[0], "WEBUI_PASSWORD": ADMIN[1], "WEBUI_API_KEY": "k" * 32}


def test_each_user_syncs_only_their_own_files(tmp_path, romm):
    alice, bob = save_file(tmp_path, "alice", b"alice v1"), save_file(tmp_path, "bob", b"bob v1")
    app = App(tmp_path, romm, USERS, **LOGIN)
    try:
        wait_for(lambda: romm.contents(1) == {"Game.srm": b"alice v1"} and romm.contents(2) == {"Game.srm": b"bob v1"})

        bob.write_bytes(b"bob v2")  # watch mode picks up Bob's change
        wait_for(lambda: romm.contents(2) == {"Game.srm": b"bob v2"})
        assert romm.contents(1) == {"Game.srm": b"alice v1"}

        web_save = next(e for e in romm.files.values() if e["owner"] == 1)  # Alice plays in RomM's web player
        web_save.update(romm.describe(b"alice web"))
        wait_for(lambda: alice.read_bytes() == b"alice web")
        assert bob.read_bytes() == b"bob v2"

        hashes = lambda user: {f["local"]["hash"] for f in app.get(f"/api/games/10?user={user}", auth=ADMIN).json()["files"]}
        wait_for(lambda: hashes("alice") == {hashlib.md5(b"alice web").hexdigest()})
        assert hashes("bob") == {hashlib.md5(b"bob v2").hexdigest()}
        assert (tmp_path / "data/users/alice/romm_sync.db").exists() and (tmp_path / "data/users/bob/romm_sync.db").exists()
        assert "[bob]" in app.log.read_text()
        assert app.stop() == 0
    finally:
        app.process.kill()


def test_logins_and_user_selection(tmp_path, romm):
    save_file(tmp_path, "alice", b"a"), save_file(tmp_path, "bob", b"b")
    app = App(tmp_path, romm, USERS, **LOGIN)
    try:
        wait_for(lambda: app.get("/api/session", auth=ADMIN).ok and romm.contents(2))
        bob = ("bob", "bob-pass")
        assert app.get("/api/state").status_code == 401
        assert app.get("/api/session", auth=ADMIN).json() == {"user": "alice", "users": ["alice", "bob"], "admin": True}
        assert app.get("/api/session", auth=bob).json() == {"user": "bob", "users": ["bob"], "admin": False}
        assert app.get("/api/state", auth=bob).json()["user"]["username"] == "Bob"
        assert app.get("/api/state", auth=ADMIN, headers={"X-Romm-Sync-User": "bob"}).json()["user"]["username"] == "Bob"
        referer = {"Referer": f"{app.url}/?user=bob", "Cookie": "romm_sync_user=alice"}  # an image in Bob's tab
        assert app.get("/api/session", auth=ADMIN, headers=referer).json()["user"] == "bob"

        # a user login cannot reach anyone else, or what everyone shares
        assert app.get("/api/state", auth=bob, headers={"X-Romm-Sync-User": "alice"}).status_code == 403
        assert app.get("/api/games?user=alice", auth=bob).status_code == 403
        assert app.post("/api/syncthing-setup/plan", auth=bob, json={}).status_code == 403
        assert app.get("/api/logs", auth=bob).json() == ["The log is only shown to the admin login."]
        assert len(app.get("/api/logs", auth=ADMIN).json()) > 1
        assert app.get("/?user=alice", auth=bob, allow_redirects=False).headers["location"] == "./?user=bob"

        assert app.get("/", auth=ADMIN, allow_redirects=False).headers["location"] == "./?user=alice"
        assert "users.js" in app.get("/?user=alice", auth=ADMIN).text
        # a change must name its user: a cookie left by another tab is not enough
        assert app.post("/api/actions/reset-ui-messages", auth=ADMIN, cookies={"romm_sync_user": "bob"}).status_code == 400
        assert app.post("/api/actions/reset-ui-messages?user=bob", auth=ADMIN).status_code == 200
        assert app.get("/api/session", auth=ADMIN, headers={"X-Romm-Sync-User": "nobody"}).status_code == 404
        assert app.get("/api/session", headers={"X-API-Key": "k" * 32}).json()["admin"]
    finally:
        app.process.kill()


def test_two_tokens_of_one_account_sync_only_once(tmp_path, romm):
    save_file(tmp_path, "alice", b"a"), save_file(tmp_path, "bob", b"b")
    app = App(tmp_path, romm, {"alice": {"romm_api_token": "tok-alice"}, "bob": {"romm_api_token": "tok-alice-2"}})
    try:
        wait_for(lambda: romm.contents(1) and "another user already syncs" in app.log.read_text())
        time.sleep(2)
        assert len(romm.files) == 1
        blocked = [u for u in ("alice", "bob") if app.get(f"/api/status?user={u}").json()["degraded"]]
        assert len(blocked) == 1
    finally:
        app.process.kill()


def test_snapshots_stay_in_each_users_own_channel(tmp_path, romm):
    romm.snapshot_support = True
    save_file(tmp_path, "alice", b"alice v1"), save_file(tmp_path, "bob", b"bob v1")
    app = App(tmp_path, romm, USERS, ROMM_SNAPSHOTS="true", **LOGIN)
    try:
        wait_for(lambda: len(romm.snapshots) == 2)
        save_file(tmp_path, "bob", b"bob v2")
        wait_for(lambda: len(romm.snapshots) == 3)
        assert {(s["owner"], s["content"]) for s in romm.snapshots} == {(1, b"alice v1"), (2, b"bob v1"), (2, b"bob v2")}
        channels = {owner: {s["channel_id"] for s in romm.snapshots if s["owner"] == owner} for owner in (1, 2)}
        assert len(channels[1]) == len(channels[2]) == 1 and channels[1] != channels[2]
    finally:
        app.process.kill()


def base_config(tmp: Path, **kwargs) -> Config:
    return Config(romm_credentials=RommUser(romm_url="http://romm"), save_sync_dir=None, state_sync_dir=None, all_sync_dir=None,
                  external_emu_dir=None, platform_map=None, data_dir=tmp / "data", webui_username="", webui_password="", webui_api_key="", **kwargs)


def load(tmp: Path, users: dict) -> list:
    (tmp / "users.yaml").write_text(yaml.safe_dump({"users": users}))
    (tmp / "users").mkdir(exist_ok=True)
    return load_users(tmp / "users.yaml", base_config(tmp), tmp / "users")


def test_env_references_and_default_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("BOB_TOKEN", "secret")
    bob = load(tmp_path, {"bob": {"romm_api_token": "${BOB_TOKEN}"}})[0]
    assert bob.cfg.ROMM_CREDENTIALS.api_token == "secret" and bob.cfg.ROMM_CREDENTIALS.auth_type == "api"
    assert bob.cfg.SAVE_SYNC_DIR == tmp_path / "users/bob/saves" and bob.cfg.DATA_DIR == tmp_path / "data/users/bob"


@pytest.mark.parametrize("users, message", [
    ({"a": {"romm_api_token": "1"}, "b": {"romm_api_token": "1"}}, "same RomM login"),
    ({"a": {"romm_api_token": "1"}, "b": {"romm_api_token": "2", "all_dir": "{users}/a"}}, "overlapping folders"),
    ({"a": {"romm_api_token": "1"}, "b": {"romm_api_token": "2", "data_dir": "{data}/users/a"}}, "same data_dir"),
    ({"a": {"romm_token": "1"}}, "unknown setting"),
    ({"a": {"romm_api_token": "${NOT_SET_ANYWHERE}"}}, "not set"),
    ({"a": {}}, "give a either"),
    ({"Bad Name": {"romm_api_token": "1"}}, "not a usable user name"),
    ({"a": {"romm_api_token": "1", "webui_username": "a", "webui_password": "p"}}, "admin login"),
])
def test_unsafe_setups_are_refused(tmp_path, users, message):
    for entry in users.values():
        for key, value in entry.items():
            entry[key] = value.replace("{users}", str(tmp_path / "users")).replace("{data}", str(tmp_path / "data"))
    with pytest.raises(ValueError, match=message):
        load(tmp_path, users)


def test_share_wizard_names_folders_per_user(tmp_path):
    (tmp_path / "gba").mkdir()
    snap = {"my_id": "SERVER", "devices": [{"deviceID": "DEV", "name": "handheld"}], "folders": [], "connections": {}}
    plan = lambda owner: SyncthingSetup.plan(snap, {"save": tmp_path, "state": tmp_path}, {"save": "/st", "state": "/st2"},
                                             [{"device": "DEV", "profile": "retroarch_tree"}], owner=owner)[0]
    assert {u.folder_id for u in plan("")} == {"rs-save-all", "rs-state-all"}
    assert {(u.folder_id, u.label) for u in plan("bob")} == {("rs-bob-save-all", "SAVES_ALL_BOB"), ("rs-bob-state-all", "STATES_ALL_BOB")}


def test_syncthing_entry_must_describe_our_file(tmp_path):
    path = tmp_path / "Game.srm"
    path.write_bytes(b"1234")
    modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    assert same_file({"size": 4, "modified": modified}, path.stat())
    assert not same_file({"size": 5, "modified": modified}, path.stat())
    assert not same_file({"size": 4, "modified": "2020-01-01T00:00:00Z"}, path.stat())
