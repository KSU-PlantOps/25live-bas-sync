# 25Live -> BAS Schedule Sync — web UI
# Copyright (C) 2026 Ryan Bibby and contributors
# Licensed under the GNU General Public License v3.0 or later. See LICENSE.
"""
The web UI served by the service (bassync/service.py): status, run history,
"Sync now" and the read-only tools, and the same room-map and settings
editing the desktop editor offers.

It edits the same files the sync reads, through bassync/mapedit.py — the
desktop editor's own helpers — so both editors accept and refuse the same
things. It never talks to 25Live or a BAS itself: every sync and tool is a
`bas-sync` process started through bassync/jobs.py.

Security, since this can start a sync that writes to building controllers:

- Microsoft Entra ID single sign-on, with Entra groups mapped to roles
  (Basic, Advanced, Admin, AI assistant — see access.py), set up on the
  Access page; and
  one local password, BAS_WEB_PASSWORD, which is Admin, for setting SSO up
  and for getting back in when it breaks. The password is checked in
  constant time, and five wrong attempts from an address lock it out for
  five minutes. Changing it — or the SSO app, or a group's role — takes
  effect on sessions already open.
- Every page and every action checks the role.
- Signed, HttpOnly, SameSite session cookies (Secure over HTTPS), which
  expire after 12 hours.
- A CSRF token on every form and every state-changing request.
- A strict Content-Security-Policy: no inline script, nothing loaded from
  anywhere but this server — which also means it works on a controls network
  with no internet.
- Every change and every job is logged with who made it, and from where.
- Served under a path prefix (BAS_WEB_BASE_PATH, or X-Forwarded-Prefix from
  a trusted proxy — see prefix.py), the session cookie is scoped to that
  path, so it isn't sent to the other apps on the same host.
- API tokens (tokens.py) work only under /api/v1/, never for a page, and
  can never hold an administrator's capabilities whatever their role. A
  token request carries no cookie, so it needs no CSRF token; wrong tokens
  are throttled per address, like passwords.
"""

import functools
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for

from .. import __version__, secretstore
from . import access, entra, tokens

SESSION_HOURS = 12
LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 300
_OPEN_ENDPOINTS = {"login", "static", "healthz", "auth_login", "auth_callback",
                   "branding_css", "branding_logo"}
SSO_SECRET = "BAS_WEB_SSO_CLIENT_SECRET"
SSO_PENDING_SECONDS = 600
API_PREFIX = "/api/v1/"


class LoginThrottle:
    """Wrong passwords per client address; too many locks that address out."""

    def __init__(self, attempts: int = LOGIN_ATTEMPTS, lockout: int = LOCKOUT_SECONDS):
        self.attempts, self.lockout = attempts, lockout
        self._fails: dict = {}
        self._lock = threading.Lock()

    def locked_for(self, addr: str) -> int:
        with self._lock:
            count, since = self._fails.get(addr, (0, 0.0))
            if count < self.attempts:
                return 0
            left = int(since + self.lockout - time.monotonic())
            if left <= 0:
                self._fails.pop(addr, None)
                return 0
            return left

    def failed(self, addr: str) -> None:
        with self._lock:
            count, _since = self._fails.get(addr, (0, 0.0))
            self._fails[addr] = (count + 1, time.monotonic())
            if len(self._fails) > 10000:             # don't grow without bound
                self._fails.clear()

    def succeeded(self, addr: str) -> None:
        with self._lock:
            self._fails.pop(addr, None)


def _secret_key(state_dir: Path) -> bytes:
    """A random key kept in the state folder, so sessions survive a restart.
    If it can't be stored, a fresh one per start just signs everyone out."""
    path = state_dir / "web_secret"
    try:
        data = path.read_bytes()
        if len(data) >= 32:
            return data
    except OSError:
        pass
    key = secrets.token_bytes(32)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
    except OSError:
        logging.warning("[web] could not store the session key in %s; sessions "
                        "end when the service restarts", state_dir)
    return key


def create_app(service, settings: dict) -> Flask:
    """The Flask app for a running Service. `settings` is service.web_settings()."""
    app = Flask(__name__)
    secure = bool(settings.get("cert")) or bool(settings.get("behind_proxy"))
    prefix = settings.get("base_path") or ""
    app.config.update(
        SECRET_KEY=_secret_key(service.paths.state_dir),
        SESSION_COOKIE_NAME="bas_sync_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(settings.get("cert")),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS),
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
        TEMPLATES_AUTO_RELOAD=False,
    )
    if prefix or settings.get("behind_proxy"):
        # Under a prefix (see prefix.py): ProxyFix, outermost, may set
        # SCRIPT_NAME from X-Forwarded-Prefix; PathPrefix checks it, or moves
        # BAS_WEB_BASE_PATH from the path into it. The session cookie follows.
        from flask.sessions import SecureCookieSessionInterface

        from .prefix import PathPrefix

        class _PrefixedSessions(SecureCookieSessionInterface):
            def get_cookie_path(self, app):
                return request.script_root or super().get_cookie_path(app)

            def get_cookie_secure(self, app):
                # HTTPS that ends at the proxy is still HTTPS to the browser.
                return super().get_cookie_secure(app) or request.is_secure

        # Not APPLICATION_ROOT: Flask's test client would send it as
        # SCRIPT_NAME, which the server (cheroot) never does.
        app.config["SESSION_COOKIE_PATH"] = prefix or None
        app.session_interface = _PrefixedSessions()
        app.wsgi_app = PathPrefix(app.wsgi_app, prefix)  # type: ignore[method-assign]
    if settings.get("behind_proxy"):
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1,  # type: ignore[method-assign]
                                x_prefix=1)

    auth_required = settings.get("auth", "password") != "none"
    password = settings.get("password") or ""
    key = app.config["SECRET_KEY"]
    password_fp = hmac.new(key, password.encode(), hashlib.sha256).hexdigest()[:32]
    throttle = LoginThrottle()
    # Separate, so a script with a stale token can't lock the address's
    # people out of the sign-in page.
    token_throttle = LoginThrottle(attempts=10)
    tokens_file = tokens.path_for(service.paths.state_dir)
    authority_override = os.environ.get("BAS_WEB_SSO_AUTHORITY", "")
    app.extensions["bassync"] = {"service": service, "settings": settings,
                                 "write_lock": threading.Lock(), "last_refusal": None}

    def sso_fp(conf: dict) -> str:
        """Changes when the SSO app does, which signs its sessions out."""
        text = f"{conf['sso']['tenant_id']}|{conf['sso']['client_id']}".lower()
        return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()[:32]

    def sso_usable(conf: dict) -> bool:
        return conf["sso"]["enabled"] and not access.sso_problems(conf, bool(sso_secret()))

    def local_usable(conf: dict) -> bool:
        return bool(password) and conf["local_password"]

    # ── request guards ───────────────────────────────────────────────────────

    def _who() -> Optional[tuple]:
        """(user, capabilities, role label, what they may sync) for this
        session, or None. Worked out again on every request, so a changed
        password, SSO app, role or group applies to sessions already open."""
        if not auth_required:
            return {"name": "anyone", "via": "none"}, access.EVERYTHING, "Admin", None
        if not session.get("auth"):
            return None
        conf = load_access()
        via = session.get("via")
        if via == "password":
            if local_usable(conf) and hmac.compare_digest(str(session.get("fp", "")),
                                                          password_fp):
                return ({"name": "local admin", "via": "password"}, access.EVERYTHING,
                        "Admin", None)
            return None
        if via == "sso" and sso_usable(conf) and hmac.compare_digest(
                str(session.get("fp", "")), sso_fp(conf)):
            roles = access.roles_for(session.get("groups"), conf)
            caps = access.capabilities_of(roles, conf)
            if caps:
                names = access.role_names(conf)
                return (dict(session.get("user") or {}, via="sso"), caps,
                        " + ".join(names[r] for r in roles), access.sync_scope(roles, conf))
        return None

    def _token_who() -> tuple:
        """(user, capabilities, role label, sync scope) for the API token in
        this request's Authorization header; aborts 401 or 429 if there's
        no usable one."""
        wait = token_throttle.locked_for(g.addr)
        if wait:
            abort(429, f"Too many wrong API tokens from this address. Try again in "
                       f"{wait // 60 + 1} minute(s).")
        scheme, _, secret = request.headers.get("Authorization", "").partition(" ")
        row = (tokens.verify(tokens_file, secret.strip())
               if scheme.lower() == "bearer" else None)
        if row is None:
            token_throttle.failed(g.addr)
            logging.warning("[web] API request with an unknown, revoked or expired "
                            "token from %s", g.addr)
            abort(401)
        token_throttle.succeeded(g.addr)
        conf = load_access()
        role = next((r for r in conf["roles"] if r["id"] == row.get("role")), None)
        if role is None:
            abort(403, f"This token's role ({row.get('role')!r}) no longer exists. "
                       "Give it a role on the Access page's API tokens.")
        tokens.touch(tokens_file, row["id"])
        caps = access.role_capabilities(role) - tokens.TOKEN_NEVER
        return ({"name": f"token “{row['name']}”", "via": "token", "token": row["id"]},
                caps, role["name"], access.sync_scope([role["id"]], conf))

    @app.before_request
    def _guard():
        g.addr = request.remote_addr or "?"
        g.user, g.caps, g.role_label = {"name": "", "via": ""}, frozenset(), ""
        g.sync_scope = {"systems": set(), "buildings": set()}
        if request.endpoint in _OPEN_ENDPOINTS:
            return None
        if request.path.startswith(API_PREFIX) and "Authorization" in request.headers:
            # A token stands alone: the session cookie, if one came too, is
            # not used, and nothing is stored in it.
            g.user, g.caps, g.role_label, g.sync_scope = _token_who()
            return None
        who = _who()
        if who is None:
            session.clear()
            if request.method == "GET" and not request.path.startswith("/api/"):
                return redirect(url_for("login", next=request.full_path.rstrip("?")))
            abort(401)
        g.user, g.caps, g.role_label, g.sync_scope = who
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token") or ""
            if not hmac.compare_digest(sent, session["csrf"]):
                abort(400, "The form had expired or came from another site. "
                           "Reload the page and try again.")
        return None

    @app.after_request
    def _headers(response):
        csp = ("default-src 'self'; img-src 'self' data:; style-src 'self'; "
               "script-src 'self'; frame-src 'self'; frame-ancestors 'none'; "
               "base-uri 'none'; form-action 'self'; object-src 'none'")
        response.headers.setdefault("Content-Security-Policy", csp)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        if secure and request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    def _signed_in(via: str, user: dict, fp: str, groups=()) -> None:
        session.clear()
        session.permanent = True
        session.update(auth=True, via=via, user=user, fp=fp, groups=list(groups),
                       csrf=secrets.token_urlsafe(32))

    # ── signing in ───────────────────────────────────────────────────────────

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not auth_required:
            return redirect(url_for("dashboard"))
        conf = load_access()
        target = _safe_next(request.values.get("next"))
        error = request.args.get("error", "") if request.method == "GET" else ""
        if request.method == "POST":
            wait = throttle.locked_for(g.addr)
            if not local_usable(conf):
                error = "Sign in with Microsoft — the local password is turned off."
            elif wait:
                error = f"Too many wrong passwords. Try again in {wait // 60 + 1} minute(s)."
            elif hmac.compare_digest(request.form.get("password", "").encode(),
                                     password.encode()):
                throttle.succeeded(g.addr)
                _signed_in("password", {"name": "local admin"}, password_fp)
                logging.info("[web] local-password sign-in from %s", g.addr)
                return redirect(_local(target))
            else:
                throttle.failed(g.addr)
                logging.warning("[web] wrong password from %s", g.addr)
                error = "That password isn't right."
        return render_template("login.html", error=error, next=target,
                               sso=sso_usable(conf), local=local_usable(conf)), (
            401 if error and request.method == "POST" else 200)

    @app.route("/auth/login")
    def auth_login():
        conf = load_access()
        if not sso_usable(conf):
            return redirect(url_for("login", error="Single sign-on isn't set up."))
        pending = entra.new_request()
        pending["next"] = _safe_next(request.args.get("next"))
        session["sso_pending"] = pending
        try:
            return redirect(entra.authorize_url(conf, redirect_uri(conf), pending,
                                                authority_override))
        except entra.SsoError as exc:
            return redirect(url_for("login", error=str(exc)))

    @app.route("/auth/callback")
    def auth_callback():
        conf = load_access()
        pending = session.pop("sso_pending", None)

        def refuse(message: str, *log_args):
            logging.warning("[web] SSO sign-in refused from %s: %s", g.addr,
                            log_args[0] if log_args else message)
            return redirect(url_for("login", error=message))

        if not sso_usable(conf):
            return refuse("Single sign-on isn't set up.")
        if not pending or time.time() - pending.get("started", 0) > SSO_PENDING_SECONDS:
            return refuse("That sign-in took too long or was already used. Try again.")
        if request.args.get("error"):
            detail = (request.args.get("error_description") or request.args["error"])
            return refuse(f"Microsoft said: {detail.splitlines()[0][:300]}")
        if not hmac.compare_digest(request.args.get("state", ""), pending["state"]):
            return refuse("That sign-in didn't start here. Try again.")
        try:
            claims = entra.redeem(conf, sso_secret() or "", request.args.get("code", ""),
                                  redirect_uri(conf), pending, authority_override)
        except entra.SsoError as exc:
            return refuse(str(exc))
        user = entra.identity(claims)
        groups = claims.get("groups") or []
        roles = access.roles_for(groups, conf)
        if not access.capabilities_of(roles, conf):
            app.extensions["bassync"]["last_refusal"] = {
                "when": datetime.now(timezone.utc).isoformat(), "user": user,
                "groups": [str(x) for x in groups[:60]], "count": len(groups)}
            return refuse("Your account isn't in a group that may use this. Ask "
                          "an administrator to add one of your groups on the "
                          "Access page.",
                          f"{user['username'] or user['name']} is in none of the "
                          f"configured groups ({len(groups)} group(s) in the token)")
        _signed_in("sso", user, sso_fp(conf), access.matching(groups, conf))
        names = access.role_names(conf)
        logging.info("[web] SSO sign-in: %s (%s) as %s, from %s", user["name"],
                     user["username"], " + ".join(names[r] for r in roles), g.addr)
        return redirect(_local(_safe_next(pending.get("next"))))

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login") if auth_required else url_for("dashboard"))

    @app.route("/healthz")
    def healthz():
        # `boot` changes when the service restarts; the restart page waits on it.
        return {"ok": True, "boot": service.boot}

    # ── branding (public: the sign-in page uses it) ──────────────────────────

    @app.route("/branding.css")
    def branding_css():
        from flask import Response
        response = Response(access.accent_css(load_access()["branding"]["accent"]),
                            mimetype="text/css")
        response.headers["Cache-Control"] = "max-age=60"
        return response

    @app.route("/branding/logo")
    def branding_logo():
        from flask import send_file
        name = load_access()["branding"]["logo"]
        path = service.paths.web_file.parent / name if name else None
        if path is None or not path.is_file():
            abort(404)
        response = send_file(path, mimetype=access.LOGO_TYPES[name.rsplit(".", 1)[1]],
                             max_age=300)
        response.headers["Content-Security-Policy"] = "default-src 'none'"
        return response

    # ── template helpers ─────────────────────────────────────────────────────

    @app.context_processor
    def _globals():
        return {
            "app_version": __version__,
            "csrf_token": session.get("csrf", ""),
            "auth_required": auth_required,
            "user": g.get("user") or {},
            "brand": _brand(),
            "role_label": g.get("role_label", ""),
            "can": lambda capability: access.can(g.get("caps"), capability),
            "may_sync": lambda system=None, building=None: (
                access.can(g.get("caps"), "sync")
                and access.may_sync(g.get("sync_scope"), system, building)),
            "current_job": service.jobs.current,
            "local_time": lambda value, fmt="%Y-%m-%d %H:%M": local_time(service, value, fmt),
            "relative": relative_time,
            "duration": duration_text,
        }

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(405)
    @app.errorhandler(409)
    @app.errorhandler(413)
    @app.errorhandler(422)
    @app.errorhandler(429)
    def _error(exc):
        if request.path.startswith("/api/"):
            return {"error": exc.description}, exc.code
        return render_template("error.html", error=exc), exc.code

    @app.errorhandler(401)
    def _unauthorised(exc):
        if request.path.startswith(API_PREFIX):
            return {"error": "Send a valid API token: Authorization: Bearer bsk_…"}, 401
        return {"error": "sign in again"}, 401

    from . import announce, api, bookings, importer, schedules, setup, views
    views.register(app)
    api.register(app)
    bookings.register(app)
    importer.register(app)
    setup.register(app)
    schedules.register(app)
    announce.register(app)
    return app


def _brand() -> dict:
    """The branding settings plus the name to show, for every template."""
    brand = dict(load_access()["branding"])
    brand["name"] = brand["site_name"] or access.DEFAULT_SITE_NAME
    return brand


def ctx() -> dict:
    from flask import current_app
    return current_app.extensions["bassync"]


def load_access() -> dict:
    """web.yaml, read fresh (it's small) so a change applies at once."""
    conf, _error = access.load(ctx()["service"].paths.web_file)
    return conf


def sso_secret() -> Optional[str]:
    return secretstore.get(SSO_SECRET, ctx()["service"].paths.secrets_file)


def redirect_uri(conf: dict) -> str:
    """Where Entra sends the browser back: the Public URL if one is set, else
    this request's own address. It must match the app registration exactly.
    Under a path prefix the callback is under it too, whether or not the
    Public URL already ends with it."""
    base = conf["sso"]["public_url"].rstrip("/")
    if not base:
        return url_for("auth_callback", _external=True)
    root = request.script_root
    if root and not base.endswith(root):
        base += root
    return f"{base}/auth/callback"


def requires(view, change: Optional[str] = None):
    """Refuse the request unless the role has `view` — one capability, or a
    tuple of which any will do — and `change`, for a POST. One decorator per
    route, so no page is left unchecked."""
    views = view if isinstance(view, tuple) else (view,)

    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            needed = (change,) if (change and request.method == "POST") else views
            if not any(access.can(g.get("caps"), c) for c in needed):
                label = " or ".join(f"“{access.CAPABILITY_LABELS.get(c, c)}”" for c in needed)
                abort(403, f"Your role ({g.get('role_label') or 'none'}) can't do that: it "
                           f"needs {label}.")
            return fn(*args, **kwargs)
        inner.required = (*views, change)                  # type: ignore[attr-defined]
        return inner
    return wrap


# Everything str.splitlines() breaks a line at, and the other control characters.
_LINE_BREAKS = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")


def audit(message: str, *args) -> None:
    """Log a change with who made it, and from where."""
    user = g.get("user") or {}
    who = user.get("username") or user.get("name") or "?"
    line = (message + " (by %s, from %s)") % (*args, who, g.get("addr", "?"))
    # One change, one line: Activity reads the log a line at a time, so a
    # line break in a name someone typed would read as an entry of its own.
    logging.info("[web] %s", _LINE_BREAKS.sub(" ", line))


def notice(message: str, kind: str = "ok") -> None:
    flash(message, kind)


def _safe_next(target: Optional[str]) -> str:
    """Only ever redirect to a path in this web UI after signing in. The
    answer is a path within the app, like request.full_path (`/runs`), so
    it's the same under a prefix; _local() adds the prefix. A `next` that
    already carries the prefix (`/bas/runs`) is taken as that path."""
    if not target:
        return "/"
    parts = urlsplit(target)
    # A backslash or control character: browsers read `/\evil.example` as
    # `//evil.example`, another site.
    if (parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//")
            or any(ch == "\\" or ord(ch) < 32 or ord(ch) == 127 for ch in target)):
        return "/"
    root = request.script_root
    if root and (target == root or target.startswith(root + "/")):
        target = target[len(root):] or "/"
    return target


def _local(path: str) -> str:
    """A path within the app (from _safe_next) as a URL path on this server:
    under the prefix, if the web UI has one."""
    return request.script_root + path


def campus_zone(service) -> ZoneInfo:
    try:
        return ZoneInfo(service.schedule.timezone or "UTC")
    except Exception:                                  # noqa: BLE001
        return ZoneInfo("UTC")


def parse_time(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def local_time(service, value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    parsed = parse_time(value)
    return parsed.astimezone(campus_zone(service)).strftime(fmt) if parsed else ""


def relative_time(value) -> str:
    """'in 3 h 5 min' / '12 min ago' from an aware datetime or ISO text."""
    parsed = parse_time(value)
    if parsed is None:
        return ""
    seconds = int((parsed - datetime.now(timezone.utc)).total_seconds())
    future, seconds = seconds > 0, abs(seconds)
    if seconds < 60:
        text = "under a minute"
    elif seconds < 3600:
        text = f"{seconds // 60} min"
    elif seconds < 86400 * 2:
        text = f"{seconds // 3600} h {seconds % 3600 // 60} min"
    else:
        text = f"{seconds // 86400} days"
    return f"in {text}" if future else f"{text} ago"


def duration_text(started, finished) -> str:
    start, end = parse_time(started), parse_time(finished)
    if start is None or end is None:
        return ""
    seconds = max(0, int((end - start).total_seconds()))
    return f"{seconds // 60} min {seconds % 60} s" if seconds >= 60 else f"{seconds} s"
