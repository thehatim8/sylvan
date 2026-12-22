"""Sign in with ChatGPT, so Sylvan can use your ChatGPT plan (the plan Codex uses) for its own requests.

This is OpenAI's documented flow for open-source and locally hosted apps:
https://developers.openai.com/siwc/token-sharing-open-source

You sign in and approve in your own browser. Sylvan then holds its own tokens, for its own registration, in
``~/.sylvan/chatgpt.json``. It never reads Codex's login. You can limit or disconnect it at any time in
https://chatgpt.com/settings/usage. Tokens and sign-in addresses are never logged.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from sylvan.providers import PlanUnavailable

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
REVOKE_URL = f"{ISSUER}/api/accounts/oauth/revoke"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
API_BASE = "https://api.openai.com/v1"
USAGE_URL = "https://chatgpt.com/settings/usage"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN_SCOPE}"
CALLBACK_PATH = "/auth/callback"
PREFERRED_PORT = 1455
_REFRESH_EARLY_S = 180
_DEAD_REFRESH = frozenset({"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
                           "refresh_token_invalidated", "refresh_token_reused"})
_TOKEN_FIELDS = ("access_token", "refresh_token", "id_token", "expires_at")
SIGN_IN_AGAIN = "Your ChatGPT sign-in has ended. Open Sylvan's Settings, AI model, and choose Continue with ChatGPT."


class SignInError(RuntimeError):
    """The sign-in did not finish; the message is safe to show."""


class _CodeRejected(SignInError):
    """OpenAI refused the one-time code: its documented remedy is a fresh sign-in with the same registration."""


# ---------------------------------------------------------------- storage


def store_path() -> Path:
    override = os.getenv("SYLVAN_CHATGPT_STORE", "").strip()
    return Path(override) if override else Path.home() / ".sylvan" / "chatgpt.json"


def load() -> dict[str, Any]:
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("SYLVAN_CHATGPT_STORE"):
        return {}  # tests never see the real sign-in
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(record: dict[str, Any]) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=1)
    os.replace(tmp, path)


_THREAD_LOCK = threading.RLock()


@contextlib.contextmanager
def _locked(timeout_s: float = 40.0) -> Iterator[None]:
    """One writer at a time across Sylvan's processes: a refresh token works once, so two refreshes would race."""
    with _THREAD_LOCK:
        lock = store_path().with_suffix(".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+b") as fh:
            if os.name != "nt":
                yield
                return
            import msvcrt

            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("another Sylvan process is still renewing the ChatGPT sign-in") from None
                    time.sleep(0.1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def signed_in(record: Optional[dict[str, Any]] = None) -> bool:
    rec = load() if record is None else record
    return bool(rec.get("refresh_token") and rec.get("client_id") and PLAN_SCOPE in (rec.get("scopes") or []))


def account_label() -> str:
    return str(load().get("email") or "your ChatGPT account")


# ---------------------------------------------------------------- tokens


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_id_token(token: str, client_id: str, nonce: str, jwks: dict[str, Any]) -> dict[str, Any]:
    """Check the signature, issuer, audience, expiry and nonce; return the claims."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers

    try:
        head_raw, body_raw, sig_raw = token.split(".")
        head, claims = json.loads(_unb64url(head_raw)), json.loads(_unb64url(body_raw))
        if head.get("alg") != "RS256":
            raise SignInError("OpenAI's sign-in reply used an unexpected signature type.")
        key = next(k for k in jwks.get("keys", []) if k.get("kid") == head.get("kid") and k.get("kty") == "RSA")
        public = RSAPublicNumbers(int.from_bytes(_unb64url(key["e"]), "big"),
                                  int.from_bytes(_unb64url(key["n"]), "big")).public_key()
        public.verify(_unb64url(sig_raw), f"{head_raw}.{body_raw}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except SignInError:
        raise
    except (InvalidSignature, StopIteration, ValueError, KeyError, TypeError):
        raise SignInError("OpenAI's sign-in reply could not be verified.") from None
    audience = claims.get("aud")
    if (claims.get("iss") != ISSUER or client_id not in (audience if isinstance(audience, list) else [audience])
            or float(claims.get("exp") or 0) < time.time() - 60 or claims.get("nonce") != nonce or not claims.get("sub")):
        raise SignInError("OpenAI's sign-in reply was not meant for this sign-in. Try again.")
    return claims


def _token_fields(reply: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"access_token": reply["access_token"],
                           "expires_at": time.time() + float(reply.get("expires_in") or 3600)}
    for name in ("refresh_token", "id_token"):
        if reply.get(name):
            out[name] = reply[name]
    if reply.get("scope"):
        out["scopes"] = sorted(str(reply["scope"]).split())
    return out


def _error_code(resp: httpx.Response) -> str:
    try:
        error = resp.json().get("error")
        return str(error.get("code") if isinstance(error, dict) else error or "")
    except Exception:  # noqa: BLE001 - any non-JSON body
        return ""


def _error_description(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        error = body.get("error")
        text = body.get("error_description") or (error.get("message") if isinstance(error, dict) else "")
        return " ".join(str(text or "").split())[:200]
    except Exception:  # noqa: BLE001
        return ""


def _http_client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))


def access_token(force_refresh: bool = False, stale: str = "") -> str:
    """A valid access token, renewed when needed. ``stale``: the token OpenAI just rejected."""
    rec = load()
    if not signed_in(rec):
        raise PlanUnavailable("chatgpt", "Sylvan is not signed in to ChatGPT. Open Settings, AI model, and choose Continue with ChatGPT.")

    def _fresh(r: dict[str, Any]) -> bool:
        token = str(r.get("access_token") or "")
        return bool(token) and float(r.get("expires_at") or 0) - time.time() > _REFRESH_EARLY_S and (
            token != stale if force_refresh else True)

    if _fresh(rec):
        return str(rec["access_token"])
    with _locked():
        rec = load()  # another process may have renewed it while this one waited
        if not signed_in(rec):
            raise PlanUnavailable("chatgpt", SIGN_IN_AGAIN)
        if _fresh(rec):
            return str(rec["access_token"])
        try:
            with _http_client() as http:
                resp = http.post(TOKEN_URL, data={"grant_type": "refresh_token", "client_id": rec["client_id"],
                                                  "refresh_token": rec["refresh_token"], "resource": API_BASE})
        except httpx.HTTPError:
            if not force_refresh and float(rec.get("expires_at") or 0) > time.time() + 10:
                return str(rec["access_token"])
            raise
        if resp.status_code == 200:
            rec.update(_token_fields(resp.json()))
            _save(rec)
            return str(rec["access_token"])
        code = _error_code(resp)
        if code in _DEAD_REFRESH:
            for name in _TOKEN_FIELDS:
                rec.pop(name, None)
            _save(rec)  # the registration stays, so signing in again is one click
            raise PlanUnavailable("chatgpt", SIGN_IN_AGAIN)
        raise RuntimeError(f"chatgpt sign-in renewal HTTP {resp.status_code}: {code or 'no details'}")


# ---------------------------------------------------------------- sign in / out

_PAGE = ("<!doctype html><meta charset=utf-8><title>Sylvan</title><body style='font:16px system-ui;background:#0f172a;"
         "color:#e2e8f0;display:grid;place-items:center;height:95vh'><p>{}</p>")


def _wait_for_callback(state: str, authorize_url_for: Callable[[str], str], open_browser: Callable[[str], Any],
                       timeout_s: float, cancel: Optional[threading.Event]) -> tuple[dict[str, str], str]:
    got: dict[str, str] = {}
    arrived = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            ours = url.path == CALLBACK_PATH and secrets.compare_digest(query.get("state", "").encode(), state.encode())
            if ours and not arrived.is_set():
                got.update(query)
                arrived.set()  # exchange the code at once: it is short-lived
            text = "You can close this tab and go back to Sylvan." if ours else "Not a Sylvan sign-in."
            body = _PAGE.format(text).encode("utf-8")
            self.send_response(200 if ours else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:  # the address holds the sign-in code
            return

    # One thread per connection: browsers also open spare connections and leave them idle. Handling one at a time, Sylvan
    # waited on the idle one while the real reply, with its short-lived code, sat in the queue.
    class _Server(ThreadingHTTPServer):
        allow_reuse_address = False  # on Windows, reuse would let two programs share the port

    try:
        server = _Server(("127.0.0.1", PREFERRED_PORT), _Handler)
    except OSError:
        server = _Server(("127.0.0.1", 0), _Handler)
    with server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            redirect = f"http://127.0.0.1:{server.server_address[1]}{CALLBACK_PATH}"
            open_browser(authorize_url_for(redirect))
            deadline = time.monotonic() + timeout_s
            while not arrived.wait(0.1):
                if cancel is not None and cancel.is_set():
                    raise SignInError("Sign-in cancelled.")
                if time.monotonic() > deadline:
                    raise SignInError("Sign-in timed out. Try again when you are ready.")
        finally:
            server.shutdown()
    return got, redirect


def sign_in(open_browser: Callable[[str], Any] = webbrowser.open, timeout_s: float = 300.0,
            cancel: Optional[threading.Event] = None, new_account: bool = False) -> dict[str, Any]:
    """Run the browser sign-in and save the result. Blocks: call it from a thread. Returns {"email", "models"}."""
    log = logging.getLogger("sylvan.live")

    def _attempt(number: int, fresh: bool) -> dict[str, Any]:
        started = time.monotonic()
        try:
            result = _sign_in_once(open_browser, timeout_s, cancel, fresh)
        except Exception as exc:
            log.warning("CHATGPT_SIGN_IN: attempt %d ended after %.0fs: %s", number, time.monotonic() - started, str(exc)[:200])
            raise
        log.info("CHATGPT_SIGN_IN: attempt %d worked after %.0fs", number, time.monotonic() - started)
        return result

    try:
        return _attempt(1, new_account)
    except _CodeRejected:
        return _attempt(2, False)  # reuses the registration just issued


def _sign_in_once(open_browser: Callable[[str], Any], timeout_s: float, cancel: Optional[threading.Event],
                  new_account: bool) -> dict[str, Any]:
    with _locked():
        old = load()
        if not old.get("host_id"):
            old["host_id"] = f"urn:uuid:{uuid.uuid4()}"  # one per PC, chosen before the first sign-in
            _save(old)
    host_id = old["host_id"]
    known_client = "" if new_account else str(old.get("client_id") or "")
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(64)

    def _authorize_url(redirect: str) -> str:
        query = {
            "client_id": known_client or "dynamic_agent_client", "ext_agent_host_id": host_id, "response_type": "code",
            "redirect_uri": redirect, "scope": SCOPES, "resource": API_BASE, "state": state, "nonce": nonce,
            "code_challenge_method": "S256", "code_challenge": _b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
        }
        if not known_client:
            query["agent_name_hint"] = "Sylvan"
        elif PLAN_SCOPE not in (old.get("scopes") or [PLAN_SCOPE]):
            query["prompt"] = "consent"  # declined last time: without this OpenAI skips the question
        elif old.get("id_token"):
            query["id_token_hint"] = old["id_token"]
        return f"{AUTHORIZE_URL}?{urlencode(query)}"

    reply, redirect = _wait_for_callback(state, _authorize_url, open_browser, timeout_s, cancel)
    if reply.get("error") == "access_denied":
        raise SignInError("ChatGPT sign-in was declined, so nothing changed.")
    if reply.get("error") or not reply.get("code"):
        raise SignInError(f"ChatGPT sign-in failed ({reply.get('error') or 'no code returned'}).")
    if reply.get("iss", ISSUER) != ISSUER:
        raise SignInError("The sign-in reply did not come from OpenAI.")
    client_id = known_client or reply.get("client_id", "")
    if not client_id or client_id == "dynamic_agent_client":
        raise SignInError("OpenAI did not finish registering Sylvan. Try again.")
    if reply.get("client_id", client_id) != client_id:
        raise SignInError("The reply was for a different registration, so nothing changed.")
    with _http_client() as http:
        resp = http.post(TOKEN_URL, data={
            "grant_type": "authorization_code", "client_id": client_id, "code": reply["code"],
            "code_verifier": verifier, "redirect_uri": redirect, "resource": API_BASE})
        if resp.status_code != 200:
            code, why = _error_code(resp), _error_description(resp)
            logging.getLogger("sylvan.live").warning(
                "CHATGPT_SIGN_IN: code refused: HTTP %s %s %s (registration %s)", resp.status_code, code, why,
                "reused" if known_client else "new")
            if code == "invalid_grant":
                if not known_client:
                    with _locked():
                        _save({"host_id": host_id, "client_id": client_id})
                raise _CodeRejected("OpenAI refused the sign-in code twice. Try again in a minute."
                                    + (f" It said: {why}" if why else ""))
            raise SignInError(f"ChatGPT sign-in failed (HTTP {resp.status_code} {code}). {why}".strip())
        tokens = resp.json()
        claims = verify_id_token(str(tokens.get("id_token") or ""), client_id, nonce, http.get(JWKS_URL).json())
        if known_client and old.get("subject") and claims["sub"] != old["subject"]:
            raise SignInError("That is a different ChatGPT account from last time. To switch, run: "
                              "python -m sylvan login chatgpt --new-account")
        fields = _token_fields(tokens)
        scopes = fields.get("scopes") or []
        record = {"issuer": ISSUER, "subject": claims["sub"], "email": claims.get("email") or "",
                  "client_id": client_id, "host_id": host_id, "saved_at": time.time(), **fields}
        if PLAN_SCOPE in scopes:
            record["models"] = _fetch_models(http, fields["access_token"])
    with _locked():
        _save(record)
    if PLAN_SCOPE not in scopes:
        raise SignInError("You are signed in, but Sylvan was not allowed to use your ChatGPT plan. "
                          "Sign in again and allow plan usage.")
    if not record.get("refresh_token"):
        raise SignInError("OpenAI did not return a lasting sign-in. Try again.")
    from sylvan.providers.routing import reset_plan_state

    reset_plan_state("chatgpt")
    return {"email": record["email"], "models": record["models"]}


def _fetch_models(http: httpx.Client, token: str) -> list[str]:
    """Models this account may use, in OpenAI's order. Empty if the list can't be read."""
    try:
        resp = http.get(f"{API_BASE}/models", headers={"Authorization": f"Bearer {token}"})
        rows = resp.json().get("models") or [] if resp.status_code == 200 else []
        return [str(m["slug"]) for m in rows if m.get("visibility") == "list" and m.get("slug")]
    except Exception:  # noqa: BLE001 - the list is a convenience
        return []


def sign_out() -> bool:
    """Forget the tokens; True if OpenAI confirmed the session is revoked."""
    with _locked():
        rec = load()
        revoked = not rec.get("refresh_token")
        for attempt in range(2):
            if revoked:
                break
            try:
                with _http_client() as http:
                    revoked = http.post(REVOKE_URL, data={
                        "token": rec["refresh_token"], "token_type_hint": "refresh_token",
                        "client_id": rec["client_id"]}).status_code == 200
            except httpx.HTTPError:
                time.sleep(0.5 * (attempt + 1))
        for name in _TOKEN_FIELDS:
            rec.pop(name, None)
        if rec:
            _save(rec)
        return revoked
