"""Official login and raster access without storing or forwarding account secrets."""

from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.request import Request

import pytest

from blender_terrain.errors import ProviderContractChanged, ProviderUnavailableError, UserInputError

PORTAL = "https://cdd.dgterritorio.gov.pt"
AUTH = "https://auth.cdd.dgterritorio.gov.pt"
ASSET = PORTAL + "/dgt-be/v1/download/tile"


class Response(BytesIO):
    def __init__(self, content=b"", url=PORTAL):
        super().__init__(content)
        self.url = url

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout=30):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def form(action=AUTH + "/realms/dgterritorio/login-actions/authenticate"):
    return Response(
        ('<form id="kc-form-login" action="' + action + '">'
         '<input type="hidden" name="execution" value="official-state"></form>').encode(),
        AUTH + "/realms/dgterritorio/protocol/openid-connect/auth",
    )


def session(responses, assets=()):
    from blender_terrain.providers.portugal.auth import CddSession

    portal, storage = Opener(responses), Opener(assets)
    client = CddSession("account@example.test", "test-password", opener=portal,
                        asset_opener=storage)
    return client, portal, storage


def test_login_uses_hidden_fields_and_only_official_authentication_action():
    client, portal, _ = session([Response(), form(), Response()])
    client.login()
    assert client.connected
    assert portal.requests[-1].full_url.startswith(AUTH + "/")
    assert parse_qs(portal.requests[-1].data.decode()) == {
        "username": ["account@example.test"], "password": ["test-password"],
        "execution": ["official-state"],
    }
    assert "test-password" not in repr(client)
    client.close()
    assert not client.connected
    with pytest.raises(UserInputError, match="Connect"):
        client.login()


@pytest.mark.parametrize("action", ["https://other.invalid/login", PORTAL + "/login",
                                     "http://auth.cdd.dgterritorio.gov.pt/login"])
def test_rejects_untrusted_credential_form_before_submitting(action):
    client, portal, _ = session([Response(), form(action)])
    with pytest.raises(ProviderContractChanged):
        client.login()
    assert len(portal.requests) == 2
    assert all(request.data is None for request in portal.requests)


def test_additional_account_action_is_not_reported_as_connected():
    client, portal, _ = session([Response(), form(), form()])
    with pytest.raises(UserInputError, match="account"):
        client.login()
    assert not client.connected
    assert len(portal.requests) == 3


def test_official_temporary_get_redirect_is_followed_without_forwarding_headers():
    client, portal, _ = session([
        HTTPError(PORTAL, 307, "Temporary Redirect", {"Location": PORTAL + "/"}, None),
        Response(), form(), Response(),
    ])
    client.login()
    assert client.connected
    assert portal.requests[1].full_url == PORTAL + "/"
    assert portal.requests[1].data is None


def test_credential_post_is_never_replayed_by_a_preserving_redirect():
    action = AUTH + "/realms/dgterritorio/login-actions/authenticate"
    client, portal, _ = session([
        Response(), form(),
        HTTPError(action, 307, "Temporary Redirect", {"Location": AUTH + "/other"}, None),
    ])
    with pytest.raises(ProviderContractChanged, match="credential"):
        client.login()
    assert len(portal.requests) == 3


def test_delegated_storage_receives_neither_cookies_nor_account_headers():
    location = "https://stor-002.a.acnca.pt:9000/bucket/tile?signature=temporary"
    client, _, storage = session([
        Response(), form(), Response(),
        HTTPError(ASSET, 302, "Found", {"Location": location}, None),
    ], [Response(b"II*\x00raster", location)])
    client.login()
    original = Request(ASSET, headers={"Cookie": "portal-secret", "Authorization": "secret"})
    with client.open(original, timeout=30) as response:
        assert response.read(4) == b"II*\x00"
    delegated = storage.requests[0]
    assert delegated.full_url == location
    assert delegated.data is None
    assert delegated.get_header("Cookie") is None
    assert delegated.get_header("Authorization") is None
    assert delegated.get_header("Referer") is None


@pytest.mark.parametrize("location", ["http://stor-002.a.acnca.pt:9000/tile",
                                       "https://other.invalid/tile",
                                       "https://user@stor-002.a.acnca.pt:9000/tile"])
def test_rejects_unverified_storage_without_forwarding_session(location):
    client, _, storage = session([
        Response(), form(), Response(),
        HTTPError(ASSET, 302, "Found", {"Location": location}, None),
    ])
    client.login()
    with pytest.raises(ProviderContractChanged):
        client.open(Request(ASSET), timeout=30)
    assert storage.requests == []


def test_expired_session_is_renewed_once_and_request_repeated():
    client, portal, _ = session([
        Response(), form(), Response(),
        HTTPError(ASSET, 401, "Unauthorized", {}, None),
        Response(), form(), Response(), Response(b"II*\x00raster", ASSET),
    ])
    client.login()
    with client.open(Request(ASSET), timeout=30) as response:
        assert response.read(4) == b"II*\x00"
    assert sum(request.full_url == ASSET for request in portal.requests) == 2


def test_repeated_authorization_failure_does_not_loop_or_expose_error_url():
    failure = HTTPError(ASSET + "?secret=value", 401, "Unauthorized", {}, None)
    client, portal, _ = session([
        Response(), form(), Response(), failure,
        Response(), form(), Response(), failure,
    ])
    client.login()
    with pytest.raises(UserInputError) as caught:
        client.open(Request(ASSET), timeout=30)
    assert "secret" not in str(caught.value)
    assert len(portal.requests) == 8


def test_login_page_returned_as_http_200_is_not_a_raster():
    client, _, _ = session([
        Response(), form(), Response(), form(),
        Response(), form(), Response(), form(),
    ])
    client.login()
    with pytest.raises(UserInputError, match="session"):
        client.open(Request(ASSET), timeout=30)


def test_storage_http_errors_do_not_expose_signed_urls():
    location = "https://stor-002.a.acnca.pt:9000/bucket/tile?signature=temporary"
    client, _, _ = session([
        Response(), form(), Response(),
        HTTPError(ASSET, 302, "Found", {"Location": location}, None),
    ], [HTTPError(location, 503, "Service Unavailable", {}, None)])
    client.login()
    with pytest.raises(ProviderUnavailableError, match="HTTP 503") as caught:
        client.open(Request(ASSET), timeout=30)
    assert "signature" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_interactive_challenge_does_not_submit_credentials():
    challenge = Response(
        b'<form id="kc-form-login"><input name="otp"></form>', AUTH + "/auth"
    )
    client, portal, _ = session([Response(), challenge])
    with pytest.raises(UserInputError, match="interactive verification"):
        client.login()
    assert len(portal.requests) == 2
    assert all(request.data is None for request in portal.requests)
