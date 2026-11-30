"""cdn_proxy 特性完整测试：配置校验、API 更新/422 拒绝、_proxies() 与请求透传。"""
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import backend.config as config
from backend.config import AppConfig
from backend.main import app
import backend.mediainfo_runner as mr


def test_cdn_proxy_model_validation():
    """合法代理地址与空字符串通过；非法 scheme/缺 host/含空白控制字符被拒绝。"""
    assert AppConfig().cdn_proxy == ""
    assert AppConfig(cdn_proxy="  ").cdn_proxy == ""
    assert AppConfig(cdn_proxy="socks5h://warp:1080").cdn_proxy == "socks5h://warp:1080"
    assert AppConfig(cdn_proxy="http://127.0.0.1:7890").cdn_proxy == "http://127.0.0.1:7890"

    for bad in [
        "warp:1080",
        "file:///etc/passwd",
        "ftp://proxy:21",
        "socks5h://",
        "http://proxy:8080\r\nX-Injected: 1",
        "http://proxy 1:8080",
    ]:
        with pytest.raises(ValidationError):
            AppConfig(cdn_proxy=bad)


def test_api_update_cdn_proxy_and_reject_invalid_422(tmp_path, monkeypatch):
    """PUT /api/config 正确保存与清空 cdn_proxy；非法配置返回 422 而非 500。"""
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    config._config_cache = AppConfig()
    client = TestClient(app)

    r1 = client.put("/api/config", json={"cdn_proxy": "socks5h://warp:1080"})
    assert r1.status_code == 200
    assert r1.json()["cdn_proxy"] == "socks5h://warp:1080"

    # 清空回直连
    r2 = client.put("/api/config", json={"cdn_proxy": ""})
    assert r2.status_code == 200
    assert r2.json()["cdn_proxy"] == ""

    # 非法代理 → 422（不是 500）
    r3 = client.put("/api/config", json={"cdn_proxy": "invalid-proxy"})
    assert r3.status_code == 422

    # 越界数值 → 422（不是 500）
    r4 = client.put("/api/config", json={"max_concurrency": 999})
    assert r4.status_code == 422


def test_proxies_helper_and_mediainfo_requests_passthrough(tmp_path, monkeypatch):
    """配置 cdn_proxy 时，_download_range / _content_length(含 Range 兜底) / _get_range 均透传代理。"""
    config._config_cache = AppConfig(cdn_proxy="")
    assert mr._proxies() is None

    config._config_cache = AppConfig(cdn_proxy="socks5h://warp:1080")
    expected = {"http": "socks5h://warp:1080", "https": "socks5h://warp:1080"}
    assert mr._proxies() == expected

    seen = []

    class _Resp:
        def __init__(self, status=206, body=b"hello", headers=None):
            self.status_code = status
            self._body = body
            self.headers = headers or {}
        def iter_content(self, chunk_size=1024):
            yield self._body
        def close(self):
            pass

    def fake_get(url, headers=None, timeout=None, stream=False, allow_redirects=True, proxies=None):
        seen.append(("GET", proxies))
        return _Resp(206, b"hello", {"Content-Range": "bytes 0-0/100"})

    def fake_head(url, timeout=None, allow_redirects=True, proxies=None):
        seen.append(("HEAD", proxies))
        return _Resp(405, b"", {})

    monkeypatch.setattr(mr.requests, "get", fake_get)
    monkeypatch.setattr(mr.requests, "head", fake_head)

    assert mr._download_range("http://x/a.mp4", 0, 4, timeout=5, dest=tmp_path / "a.mp4") is True
    assert mr._content_length("http://x/a.mp4") == 100
    assert mr._get_range("http://x/a.mp4", 0, 4, timeout=5) == b"hello"

    # 期望：_download_range(GET), _content_length(HEAD + 兜底 GET), _get_range(GET) 全部带 proxies
    assert len(seen) == 4
    assert all(p == expected for _, p in seen)
