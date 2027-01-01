"""Microsoft identity platform OAuth for the Graph-based mail and chat connectors.

Delegated authorization code with refresh tokens, or app-only client credentials (admin
consent). Used by :class:`~ocm.connectors.exchange.ExchangeConnector` and
:class:`~ocm.connectors.teams.TeamsConnector`.
"""

from __future__ import annotations

from typing import Final
from urllib.parse import urlencode

from .http_api import HttpApi
from .interface import AuthContext, AuthRefreshError, ConnectorError, TokenSet

__all__ = ["GRAPH_DEFAULT_SCOPE", "LOGIN_URL", "GraphOAuth"]

LOGIN_URL: Final = "https://login.microsoftonline.com"
GRAPH_DEFAULT_SCOPE: Final = "https://graph.microsoft.com/.default"


class GraphOAuth:
    """Mixin: needs ``client_id``, ``_client_secret``, ``tenant``, ``scopes``, ``app_only``,
    ``_login`` and ``_api`` on the instance."""

    client_id: str
    _client_secret: str | None
    tenant: str
    scopes: tuple[str, ...]
    app_only: bool
    _login: str
    _api: HttpApi
    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": " ".join(self.scopes),
            "state": state,
        }
        return f"{self._login}/{self.tenant}/oauth2/v2.0/authorize?{urlencode(params)}"

    def _token_url(self) -> str:
        return f"{self._login}/{self.tenant}/oauth2/v2.0/token"

    def _form(self, form: dict[str, str]) -> dict[str, str]:
        out = {"client_id": self.client_id, **form}
        if self._client_secret:
            out["client_secret"] = self._client_secret
        return out

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        if ctx.authorization_code:
            if not ctx.redirect_uri:
                raise ConnectorError("redirect_uri is required", code="INVALID_REQUEST")
            form = {
                "grant_type": "authorization_code",
                "code": ctx.authorization_code,
                "redirect_uri": ctx.redirect_uri,
                "scope": " ".join(self.scopes),
            }
            return await self._api.token_request(
                self._token_url(), self._form(form), refreshing=False
            )
        if ctx.params.get("grant_type") != "client_credentials":
            raise ConnectorError("no authorization code or consent", code="INVALID_REQUEST")
        self.app_only = True
        return await self._client_credentials(refreshing=False)

    async def _client_credentials(self, *, refreshing: bool) -> TokenSet:
        form = {"grant_type": "client_credentials", "scope": GRAPH_DEFAULT_SCOPE}
        return await self._api.token_request(
            self._token_url(), self._form(form), refreshing=refreshing
        )

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        self._api.tokens = tokens
        if tokens.refresh_token:
            form = {
                "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token,
                "scope": " ".join(self.scopes),
            }
            return await self._api.token_request(
                self._token_url(), self._form(form), refreshing=True
            )
        if self.app_only:
            return await self._client_credentials(refreshing=True)
        raise AuthRefreshError("no refresh token")
