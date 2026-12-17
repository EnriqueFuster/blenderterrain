"""Browser launch contracts without opening or closing the user's browser."""

import pytest

from blender_terrain.io.browser import open_browser


def test_windows_opens_the_http_link_with_its_registered_application(monkeypatch):
    calls = []
    monkeypatch.setattr("blender_terrain.io.browser.sys.platform", "win32")
    monkeypatch.setattr(
        "blender_terrain.io.browser.os.startfile",
        lambda url, operation: calls.append((url, operation)), raising=False,
    )
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: pytest.fail("Use the Windows shell"))
    url = "http://127.0.0.1:12345/?token=example"

    open_browser(url)

    assert calls == [(url, "open")]


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_other_platforms_request_a_browser_tab_and_report_failure(monkeypatch, platform):
    calls = []
    monkeypatch.setattr("blender_terrain.io.browser.sys.platform", platform)
    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: calls.append(url) or True)
    open_browser("http://127.0.0.1:12345/")
    assert calls == ["http://127.0.0.1:12345/"]

    monkeypatch.setattr("webbrowser.open_new_tab", lambda url: False)
    with pytest.raises(RuntimeError, match="default browser"):
        open_browser("http://127.0.0.1:12345/")


def test_windows_launch_errors_are_not_silently_accepted(monkeypatch):
    monkeypatch.setattr("blender_terrain.io.browser.sys.platform", "win32")

    def failed(*args, **kwargs):
        raise OSError("Browser launch failed")

    monkeypatch.setattr("blender_terrain.io.browser.os.startfile", failed, raising=False)
    with pytest.raises(OSError, match="Browser launch failed"):
        open_browser("http://127.0.0.1:12345/")
