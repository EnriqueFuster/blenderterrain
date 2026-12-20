"""Session-only access to the official DGT CDD account and delegated storage.

Independent implementation of the portal's login form flow. Account credentials
are submitted only to Keycloak; storage requests use a separate cookie-free client.
Neither client writes cookies, passwords or signed download URLs to disk.
"""

from __future__ import annotations

import secrets
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

from ...errors import ProviderContractChanged, ProviderUnavailableError, UserInputError
from ...io import HTTP_USER_AGENT
from ...io.wms_download import WMSOpener, WMSResponse, build_wms_opener

PORTAL = "https://cdd.dgterritorio.gov.pt"
AUTH = "https://auth.cdd.dgterritorio.gov.pt"
REGISTRATION_URL = PORTAL
_REALM = AUTH + "/realms/dgterritorio/protocol/openid-connect"
_PORTAL_HOSTS = {"cdd.dgterritorio.gov.pt", "auth.cdd.dgterritorio.gov.pt"}
# Observed HTTPS delegation from the authenticated official asset endpoint.
# An unexpected destination requires verification rather than forwarding a session.
_STORAGE_ORIGINS = {"stor-002.a.acnca.pt:9000"}
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_REDIRECT_CODES = {301, 302, 303, 307, 308}


class _ExpiredSession(Exception):
    pass


class CddAccessExpired(UserInputError):
    """The asset still denied access after one official session renewal."""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _portal_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in _PORTAL_HOSTS or parsed.fragment:
        raise ProviderContractChanged("DGT CDD returned an unexpected authentication address")
    return url


class _LoginForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.hidden: dict[str, str] = {}
        self.in_login = False
        self.challenge = False

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        attrs = dict(attributes)
        if tag == "form":
            self.in_login = attrs.get("id") == "kc-form-login"
            if self.in_login:
                self.action = attrs.get("action")
        if tag == "input" and self.in_login:
            name = attrs.get("name") or ""
            if attrs.get("type") == "hidden" and name:
                self.hidden[name] = attrs.get("value") or ""
            if name.lower() in {"otp", "totp", "captcha", "g-recaptcha-response"}:
                self.challenge = True
        classes = attrs.get("class") or ""
        if "g-recaptcha" in classes or "cf-turnstile" in classes:
            self.challenge = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.in_login = False


class CddSession:
    """One worker-owned authenticated session; not safe for concurrent requests.

    Keep the instance in memory, never serialize it. ``close`` clears account
    references and cookies. A request may renew an expired session once, without
    retrying invalid credentials or additional account challenges.
    """

    def __init__(
        self,
        email: str,
        password: str,
        *,
        opener: WMSOpener | None = None,
        asset_opener: WMSOpener | None = None,
    ) -> None:
        self._email = email.strip()
        self._password = password
        self._cookies = CookieJar()
        # Manual redirects make the credential and storage trust boundaries explicit.
        portal = build_opener(HTTPCookieProcessor(self._cookies), _NoRedirects())
        self._opener = opener or portal
        self._assets = asset_opener or build_wms_opener()
        self.connected = False

    def close(self) -> None:
        """Forget the account and its cookies without persisting a session."""
        self._email = ""
        self._password = ""
        self._cookies.clear()
        self.connected = False

    def worker_credentials(self) -> dict[str, str]:
        """Return session-only input for the private worker pipe, never a job file."""
        return {"email": self._email, "password": self._password}

    def login(self) -> None:
        """Use the official form, preserving hidden fields and TLS verification."""
        self.connected = False
        if not self._email or not self._password:
            raise UserInputError("Connect a free DGT CDD account before downloading elevation")
        self._cookies.clear()
        try:
            with self._follow(Request(PORTAL), 30) as response:
                response.read(_MAX_PAGE_BYTES)
            url = _REALM + "/auth?" + urlencode({
                "client_id": "aai-oidc-dgt", "response_type": "code",
                "redirect_uri": PORTAL + "/auth/callback", "scope": "openid profile email",
                "state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24),
            })
            with self._follow(Request(url), 30) as response:
                page = response.read(_MAX_PAGE_BYTES + 1)
                origin = response.geturl()
            if len(page) > _MAX_PAGE_BYTES:
                raise ProviderContractChanged("DGT CDD login page exceeded its response limit")
            form = _LoginForm()
            form.feed(page.decode("utf-8", errors="replace"))
            if form.challenge:
                raise UserInputError(
                    "DGT account requires an interactive verification on its portal"
                )
            if not form.action:
                raise ProviderContractChanged("DGT CDD login form is unavailable")
            action = _portal_url(urljoin(origin, form.action))
            if urlsplit(action).netloc != "auth.cdd.dgterritorio.gov.pt":
                raise ProviderContractChanged(
                    "DGT CDD credential form is not on its authentication host"
                )
            request = Request(action, data=urlencode({
                **form.hidden, "username": self._email, "password": self._password,
            }).encode(), headers={
                "Content-Type": "application/x-www-form-urlencoded", "Origin": AUTH,
            })
            with self._follow(request, 30) as response:
                response.read(_MAX_PAGE_BYTES)
                returned_to_portal = urlsplit(response.geturl()).netloc == urlsplit(PORTAL).netloc
            if not returned_to_portal:
                raise UserInputError(
                    "DGT account login failed or requires an action on the official portal; "
                    "check the account credentials and email verification"
                )
            # Login return is not proof of raster access: validate the binary at download.
            self.connected = True
        except HTTPError as exc:
            raise ProviderUnavailableError(f"DGT CDD login returned HTTP {exc.code}") from None
        except (URLError, OSError):
            raise ProviderUnavailableError("DGT CDD login could not reach the service") from None

    def open(self, request: Request, timeout: float = 30) -> WMSResponse:
        """Act as the existing discovery/download opener, with one session renewal."""
        _portal_url(request.full_url)
        if urlsplit(request.full_url).netloc != "cdd.dgterritorio.gov.pt":
            raise ProviderContractChanged("DGT data requests must target the official portal")
        if not self.connected:
            self.login()
        for attempt in range(2):
            try:
                return cast(WMSResponse, self._follow(request, timeout, data_request=True))
            except _ExpiredSession:
                self.connected = False
                if attempt:
                    raise CddAccessExpired(
                        "DGT CDD session is not authorized; reconnect the account"
                    ) from None
                self.login()
            except HTTPError as exc:
                # Signed storage locations and authentication query strings must
                # never enter persisted worker diagnostics through HTTPError URLs.
                raise ProviderUnavailableError(
                    f"DGT CDD data request returned HTTP {exc.code}"
                ) from None
            except (URLError, OSError):
                raise ProviderUnavailableError(
                    "DGT CDD data request could not reach the service"
                ) from None
        raise AssertionError("DGT session renewal did not terminate")

    def _follow(
        self, request: Request, timeout: float, *, data_request: bool = False,
    ) -> Any:
        for _ in range(8):
            _portal_url(request.full_url)
            request.add_header("User-Agent", HTTP_USER_AGENT)
            try:
                response: Any = self._opener.open(request, timeout=timeout)
            except HTTPError as exc:
                if data_request and exc.code in {401, 403}:
                    exc.close()
                    raise _ExpiredSession from None
                if exc.code not in _REDIRECT_CODES or not exc.headers.get("Location"):
                    raise
                if request.data is not None and exc.code in {307, 308}:
                    exc.close()
                    raise ProviderContractChanged(
                        "DGT CDD requires an unsupported credential or query replay"
                    ) from None
                location = urljoin(request.full_url, exc.headers["Location"])
                exc.close()
                destination = urlsplit(location)
                if data_request and destination.netloc not in _PORTAL_HOSTS:
                    if (
                        not urlsplit(request.full_url).path.startswith("/dgt-be/v1/download/")
                        or destination.scheme != "https"
                        or destination.netloc not in _STORAGE_ORIGINS
                        or destination.fragment
                    ):
                        raise ProviderContractChanged(
                            "DGT CDD returned an unverified storage address"
                        ) from None
                    # Do not copy any headers or body from the authenticated request.
                    return self._assets.open(Request(location, headers={
                        "User-Agent": HTTP_USER_AGENT,
                        "Accept": "image/tiff,application/octet-stream",
                    }), timeout=timeout)
                _portal_url(location)
                if data_request and destination.netloc == "auth.cdd.dgterritorio.gov.pt":
                    raise _ExpiredSession from None
                # Never resend the credential POST body or its headers after redirect.
                request = Request(location)
                continue
            final_url = response.geturl()
            _portal_url(final_url)
            if data_request and urlsplit(final_url).netloc == "auth.cdd.dgterritorio.gov.pt":
                response.close()
                raise _ExpiredSession
            return response
        raise ProviderContractChanged("DGT CDD exceeded its redirect limit")
