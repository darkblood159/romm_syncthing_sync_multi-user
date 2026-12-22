# Multi-user mode

One container syncs several RomM users. Each user has their own RomM login, sync folders, history database and backups. Everything
else (RomM URL, sync mode, timings, platform map, snapshots, central Syncthing) is shared and still set in `.env`.

Without `USERS_FILE` nothing changes: single-user mode works as before.

## Setup

1. Each person creates an API token **in their own RomM account**, with the permissions shown in `api_token_permissions.png`.
2. Copy `users.example.yaml` to `users.yaml` and add one entry per person.
3. In `.env` set `USERS_SYNC_FOLDER` and the tokens `users.yaml` refers to.
4. Give the central Syncthing access to `USERS_SYNC_FOLDER`, as it has to your sync folders today.
5. `docker compose -f docker-compose.multi-user.yml up -d --build`

```
USERS_SYNC_FOLDER/
├── alice/
│   ├── saves/<platform>/…
│   └── states/<platform>/[<core>/]…
└── bob/
    ├── saves/…
    └── states/…
```

## users.yaml settings

| Setting | Meaning |
|---|---|
| `romm_api_token` | The user's RomM token. Or use `romm_username` and `romm_password`. |
| `save_dir`, `state_dir` | Paths **inside the container**. Default `/syncdata/users/<name>/saves` and `states`. |
| `all_dir` | Use instead of the two above when saves and states share a folder. |
| `external_emu_dir` | Standalone emulator saves (Peanuts Native). Off unless set, and needs its own mount. |
| `data_dir` | History and backups. Default `/data/users/<name>`. |
| `webui_username`, `webui_password`, `webui_api_key` | A web login limited to this user. The API key is optional. |

## Moving from single-user

Point one user (the account you already sync) at the old folders with `save_dir: /syncdata/saves`, `state_dir: /syncdata/states`
and `data_dir: /data`, and uncomment the two old mounts in `docker-compose.multi-user.yml`. Their history and Syncthing shares carry
over. Leave out `data_dir` and that user starts with no history: files that differ from RomM show up under "Needs you".

Don't put `USERS_SYNC_FOLDER` inside the old saves or states folders.

## Web UI

The admin login (`WEBUI_*`) switches between users with the menu beside the theme toggle. A user's own login shows only their library,
and can't open the Syncthing Share Wizard or the log, because both cover everyone. An open web UI (no `WEBUI_*`) lets anyone on the
network switch to anyone.

The share wizard works on whichever user is selected. Its Syncthing folders are named per user (`GBA_SAVES_BOB`), so pick only that
user's devices. Run it once per user.

Scripts name the user with the `X-Romm-Sync-User` header or `?user=`. Requests that change something must do so.

## What is refused at startup

Two users with overlapping folders, the same `data_dir`, the same RomM login, or the same web login. Two different tokens that turn
out to belong to one RomM account: the second user to connect is not synced, and the log says why.

## Limits

- Syncs take turns, so one person's large first sync delays the others.
- A Syncthing device belongs to one person. A handheld shared by two people would need separate save folders on the device.
- Adding or removing a user needs a container restart.
