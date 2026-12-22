// Multi-user mode: which RomM user's library this tab shows. Loads before app.js; does nothing with a single user.
(() => {
  const user = new URLSearchParams(location.search).get("user");
  const send = window.fetch.bind(window);
  if (user && /^[a-z0-9_-]+$/.test(user)) {
    // the header ties every request of this tab to its user; the cookie only remembers the choice for the next visit
    document.cookie = `romm_sync_user=${user}; path=/; max-age=31536000; SameSite=Strict`;
    window.fetch = (url, options = {}) => send(url, { ...options, headers: { ...options.headers, "X-Romm-Sync-User": user } });
  }
  window.fetch("/api/session").then((r) => r.json()).then((session) => {
    if (!session.user) return;
    document.body.classList.toggle("not-admin", !session.admin);
    document.title = `${session.user} · romm_syncthing_sync`;
    if (session.users.length < 2) return;
    for (const select of document.querySelectorAll(".user-switch")) {
      select.replaceChildren(...session.users.map((name) => new Option(name, name, false, name === session.user)));
      select.hidden = false;
      select.addEventListener("change", () => (location.search = `?user=${encodeURIComponent(select.value)}`));
    }
  }).catch(() => {});
})();
