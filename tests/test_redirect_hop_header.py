"""The headers a redirect hop carries through a proxy.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import io
import json

import pytest
import requests

from src.safety import fetcher as safe_fetcher
from src.safety import settings as safety_settings


@pytest.mark.parametrize(
    ("proxy", "kept"),
    [("socks5h://bob:%s@192.0.2.1:9050", False), ("socks4a://bob:%s@192.0.2.1:9050", False), ("http://bob:%s@192.0.2.1:8118", True)],
)
@pytest.mark.parametrize("target", ["http://www.example.org/b", "https://www.example.org/b"])
def test_a_redirect_hop_carries_the_proxys_header_only_for_an_http_proxy(tmp_path, monkeypatch, proxy, kept, target):
    for name in ("OO_FETCH_MODE", "OO_HTTP_PROXY", "OO_HTTP_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(safety_settings, "_use_kv", lambda: False)
    monkeypatch.setattr(safety_settings, "_path", lambda: tmp_path / "safety.json")
    stored = {"fetch_mode": "protected", "http_proxy": proxy % "Pw7qXkZt2"}
    (tmp_path / "safety.json").write_text(json.dumps(stored), encoding="utf-8")
    sent = []

    class _Stub(requests.adapters.BaseAdapter):
        def send(self, request, **_kwargs):
            sent.append(request)
            answer = requests.Response()
            answer.status_code, answer.url, answer.request, answer.raw = 200, request.url, request, io.BytesIO(b"")
            if len(sent) == 1:
                answer.status_code, answer.headers["Location"] = 302, target
            return answer

        def close(self):
            pass

    session = safe_fetcher.guarded_session(user_agent="test-agent", isolation_token="t")
    session.mount("http://", _Stub())
    session.mount("https://", _Stub())
    assert session.get("http://example.org/a", timeout=2).status_code == 200
    assert [r.url for r in sent] == ["http://example.org/a", target]
    assert "Proxy-Authorization" not in sent[0].headers
    assert ("Proxy-Authorization" in sent[1].headers) is (kept and target.startswith("http:"))
