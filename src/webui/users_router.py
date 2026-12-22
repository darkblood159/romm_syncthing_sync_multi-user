"""Multi-user front of the web UI: checks the login, picks whose app answers, and keeps user logins to their own data.

Each user has a complete app of their own (create_app), so no route can reach another user's files. The user of a request is, in order:
the X-Romm-Sync-User header (the page and scripts send it), ?user=, the same in the page's Referer (images), then the cookie.
A request that changes something must name the user itself, so a stale cookie can never aim it at someone else."""
import base64
import secrets
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, quote, urlsplit

from fastapi.responses import JSONResponse, RedirectResponse
from loguru import logger

USER_HEADER = "x-romm-sync-user"
USER_COOKIE = "romm_sync_user"
# the wizard reads and changes the Syncthing everyone shares; a user's own empty library is theirs to set up
SHARED_PREFIX = "/api/syncthing-setup/"
OWN_SETUP_ROUTES = {f"{SHARED_PREFIX}platforms", f"{SHARED_PREFIX}init-library"}


def _same(sent: str, expected: str) -> bool:
    return secrets.compare_digest(sent.encode(), expected.encode())


def _basic(username: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


class UserRouter:
    """An ASGI app over {user name: app}. `admin` is (username, password, api_key), or None for an open web UI."""

    def __init__(self, apps: dict, admin: tuple[str, str, str] | None, logins: dict):
        self.apps, self.admin, self.logins = apps, admin, logins

    def identify(self, headers: dict[str, str]) -> tuple[bool, str | None]:
        """(logged in, the only user this login sees; None for the admin)."""
        if self.admin is None:
            return True, None
        sent = headers.get("authorization", "")
        api_key = headers.get("x-api-key") or sent.removeprefix("Bearer ")
        username, password, admin_key = self.admin
        if _same(sent, _basic(username, password)) or _same(api_key, admin_key):
            return True, None
        for name, login in self.logins.items():
            if _same(sent, _basic(login.username, login.password)) or (login.api_key and _same(api_key, login.api_key)):
                return True, name
        return False, None

    @staticmethod
    def _cookie(headers: dict[str, str]) -> str | None:
        try:
            morsel = SimpleCookie(headers.get("cookie", "")).get(USER_COOKIE)
        except CookieError:
            return None
        return morsel.value if morsel else None

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await next(iter(self.apps.values()))(scope, receive, send)
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        ok, own = self.identify(headers)
        if not ok:
            return await JSONResponse({"detail": "Login required."}, 401, headers={"WWW-Authenticate": 'Basic realm="romm_sync"'})(scope, receive, send)

        method, path = scope["method"], scope["path"]
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        in_query = query.get("user", [None])[0]
        named = headers.get(USER_HEADER) or in_query or parse_qs(urlsplit(headers.get("referer", "")).query).get("user", [None])[0]
        is_page = method in ("GET", "HEAD") and path == "/"

        refusal = None
        if own:
            if named and named != own and not is_page:
                refusal = (403, f"This login only sees {own}. Reload the page.")
            name = own
        elif named in self.apps:
            name = named
        else:
            if named and not is_page:
                refusal = (404, f"No user named {named!r}.")
            elif not named and method not in ("GET", "HEAD", "OPTIONS"):
                refusal = (400, f"Say which user this is for, in the X-Romm-Sync-User header or ?user=. Users: {', '.join(self.apps)}.")
            cookie = self._cookie(headers)
            name = cookie if cookie in self.apps else next(iter(self.apps))
        if refusal:
            return await JSONResponse({"detail": refusal[1]}, refusal[0])(scope, receive, send)

        if is_page and in_query != name:  # every tab carries its user in the address, so two tabs stay on their own users
            return await RedirectResponse(f"./?user={quote(name)}", 302)(scope, receive, send)
        if own and path.startswith(SHARED_PREFIX) and path not in OWN_SETUP_ROUTES:
            return await JSONResponse({"detail": "Only the admin login can change the shared Syncthing setup."}, 403)(scope, receive, send)
        if own and path == "/api/logs":  # one log for everyone, with their file and game names
            return await JSONResponse(["The log is only shown to the admin login."])(scope, receive, send)

        scope = {**scope, "romm_sync.authenticated": True,
                 "romm_sync.session": {"user": name, "users": [own] if own else list(self.apps), "admin": not own}}
        with logger.contextualize(user=name):
            await self.apps[name](scope, receive, send)
