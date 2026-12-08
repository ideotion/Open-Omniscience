"""Row 829: the proxy-leak check is exact -- a token that happens to hold the port's digits passes, a real leak still fails.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import pytest

from tests.proxy_leak_helpers import assert_no_proxy_address, proxy_address_leaks

_PROXY = "socks5h://127.0.0.1:9050"


@pytest.mark.parametrize(
    "text",
    [
        # the CI failure: a display token with the port's four digits inside it
        repr({"held_by": "protected", "resume_transport": "proxy", "resume_token": "23905068ffc19d0f"}),
        "protected:9050ab12cd34ef56",  # a transport identity whose digest starts with them
        "protected:23905068ffc19d0f",
        repr({"kind": "pool", "members": 2}),
    ],
)
def test_digits_inside_a_token_are_not_a_leak(text) -> None:
    assert proxy_address_leaks(text, _PROXY) == []
    assert_no_proxy_address(text, _PROXY)


@pytest.mark.parametrize(
    "text",
    [
        repr({"resume_token": "23905068ffc19d0f", "proxy": _PROXY}),
        repr({"via": "127.0.0.1:9050"}),
        "connect to 127.0.0.1 failed",
        "port :9050",
        "socks5h://user:secret@127.0.0.1:9050",
        repr({"port": 9050}),
        "proxy port 9050 refused",
    ],
)
def test_the_address_in_any_form_still_fails(text) -> None:
    assert proxy_address_leaks(text, _PROXY)
    with pytest.raises(AssertionError, match="never the proxy address"):
        assert_no_proxy_address(text, _PROXY)
