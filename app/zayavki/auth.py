"""Вход сотрудников.

Коннектор Claude: наш сервер сам является OAuth-сервером. Claude регистрируется (DCR),
отправляет сотрудника на /login, тот вводит логин и пароль, Claude получает токен,
привязанный к сотруднику. Так сервер всегда знает, кто работает и в какой роли.
"""
import hashlib
import json
import secrets
import time
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from . import db
from .config import ACCESS_TOKEN_TTL, PUBLIC_URL, REFRESH_TOKEN_TTL

_ph = PasswordHasher()


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def check_password(pw_hash: str | None, pw: str) -> bool:
    if not pw_hash:
        return False
    try:
        return _ph.verify(pw_hash, pw)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def login_user(login: str, password: str) -> dict | None:
    u = await db.fetch_one("SELECT * FROM app_user WHERE login = %s AND active", login.strip())
    if u and check_password(u["password_hash"], password):
        return u
    return None


async def current_user() -> dict:
    """Сотрудник, от имени которого Claude вызвал команду коннектора."""
    tok = get_access_token()
    if tok is None or tok.subject is None:
        raise PermissionError("Нет входа. Подключите коннектор «Заявки» заново.")
    u = await db.fetch_one("SELECT id, login, full_name, role FROM app_user WHERE id = %s AND active", int(tok.subject))
    if u is None:
        raise PermissionError("Учётная запись отключена. Обратитесь к куратору.")
    return u


class Provider:
    """OAuthAuthorizationServerProvider на таблицах oauth_* в Postgres."""

    # --- клиенты (Claude регистрируется сам) ---
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        r = await db.fetch_one("SELECT info FROM oauth_client WHERE client_id = %s", client_id)
        return OAuthClientInformationFull.model_validate(r["info"]) if r else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        await db.fetch(
            "INSERT INTO oauth_client(client_id, info) VALUES (%s, %s) ON CONFLICT (client_id) DO UPDATE SET info = EXCLUDED.info",
            client_info.client_id, json.dumps(client_info.model_dump(mode="json")),
        )

    # --- авторизация: отправляем на страницу входа ---
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pid = secrets.token_urlsafe(24)
        await db.fetch(
            "INSERT INTO oauth_pending(id, client_id, params, expires_at) VALUES (%s, %s, %s, %s)",
            pid, client.client_id, params.model_dump_json(), _now() + timedelta(minutes=15),
        )
        return f"{PUBLIC_URL}/login?req={pid}"

    async def complete_login(self, pending_id: str, user_id: int) -> str:
        """Вызывается страницей входа после проверки пароля. Возвращает адрес возврата в Claude."""
        p = await db.fetch_one(
            "DELETE FROM oauth_pending WHERE id = %s AND expires_at > now() RETURNING client_id, params", pending_id
        )
        if p is None:
            raise ValueError("Запрос входа устарел. Нажмите «Подключить» в Claude ещё раз.")
        params = AuthorizationParams.model_validate(p["params"])
        code = secrets.token_urlsafe(32)
        ac = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + 300,
            client_id=p["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=str(user_id),
        )
        await db.fetch(
            "INSERT INTO oauth_code(code, client_id, user_id, data, expires_at) VALUES (%s, %s, %s, %s, %s)",
            _h(code), p["client_id"], user_id, ac.model_dump_json(), _now() + timedelta(minutes=5),
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        r = await db.fetch_one(
            "SELECT data FROM oauth_code WHERE code = %s AND client_id = %s AND expires_at > now()",
            _h(authorization_code), client.client_id,
        )
        return AuthorizationCode.model_validate(r["data"]) if r else None

    async def _issue(self, client_id: str, user_id: int, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        async with db.conn() as c:
            await c.execute(
                "INSERT INTO oauth_token(token, kind, client_id, user_id, scopes, resource, expires_at) VALUES "
                "(%s,'access',%s,%s,%s,%s,%s), (%s,'refresh',%s,%s,%s,%s,%s)",
                (_h(access), client_id, user_id, scopes, resource, _now() + timedelta(seconds=ACCESS_TOKEN_TTL),
                 _h(refresh), client_id, user_id, scopes, resource, _now() + timedelta(seconds=REFRESH_TOKEN_TTL)),
            )
        return OAuthToken(access_token=access, expires_in=ACCESS_TOKEN_TTL, refresh_token=refresh,
                          scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        r = await db.fetch_one("DELETE FROM oauth_code WHERE code = %s RETURNING user_id", _h(authorization_code.code))
        if r is None:
            raise TokenError("invalid_grant", "код уже использован")
        return await self._issue(client.client_id, r["user_id"], authorization_code.scopes, authorization_code.resource)

    # --- токены ---
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        r = await db.fetch_one(
            "SELECT t.*, extract(epoch FROM t.expires_at)::bigint AS exp FROM oauth_token t JOIN app_user u ON u.id = t.user_id "
            "WHERE t.token = %s AND t.kind = 'refresh' AND NOT t.revoked AND t.client_id = %s AND t.expires_at > now() AND u.active",
            _h(refresh_token), client.client_id,
        )
        if r is None:
            return None
        return RefreshToken(token=refresh_token, client_id=r["client_id"], scopes=list(r["scopes"]),
                            expires_at=r["exp"], resource=r["resource"], subject=str(r["user_id"]))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        await db.fetch("UPDATE oauth_token SET revoked = true WHERE token = %s", _h(refresh_token.token))
        return await self._issue(client.client_id, int(refresh_token.subject), scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str):
        r = await db.fetch_one(
            "SELECT t.*, extract(epoch FROM t.expires_at)::bigint AS exp FROM oauth_token t JOIN app_user u ON u.id = t.user_id "
            "WHERE t.token = %s AND t.kind = 'access' AND NOT t.revoked AND t.expires_at > now() AND u.active",
            _h(token),
        )
        if r is None:
            return None
        return AccessToken(token=token, client_id=r["client_id"], scopes=list(r["scopes"]), expires_at=r["exp"],
                           resource=r["resource"], subject=str(r["user_id"]))

    async def revoke_token(self, token) -> None:
        await db.fetch("UPDATE oauth_token SET revoked = true WHERE token = %s", _h(token.token))

    async def exchange_identity_assertion(self, *a, **kw):
        raise TokenError("unsupported_grant_type", "не поддерживается")


# --- сессии веб-страницы ---
async def new_web_session(user_id: int, ttl: int) -> str:
    sid = secrets.token_urlsafe(32)
    await db.fetch("INSERT INTO web_session(id, user_id, expires_at) VALUES (%s, %s, %s)",
                   _h(sid), user_id, _now() + timedelta(seconds=ttl))
    return sid


async def web_user(sid: str | None) -> dict | None:
    if not sid:
        return None
    return await db.fetch_one(
        "SELECT u.id, u.login, u.full_name, u.role FROM web_session s JOIN app_user u ON u.id = s.user_id "
        "WHERE s.id = %s AND s.expires_at > now() AND u.active", _h(sid))


async def end_web_session(sid: str | None) -> None:
    if sid:
        await db.fetch("DELETE FROM web_session WHERE id = %s", _h(sid))
