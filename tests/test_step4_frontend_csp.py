import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_SECRET")
os.environ.setdefault("PROXY_SECRET", "super_proxy_secret_value")

import main  # noqa: E402


def test_csp_has_no_cdn_or_unsafe_inline():
    client = TestClient(main.app, raise_server_exceptions=False)
    r = client.get("/")
    assert r.status_code == 200
    csp = r.headers["Content-Security-Policy"]
    assert "cdnjs.cloudflare.com" not in csp
    assert "cdn.jsdelivr.net" not in csp
    assert "'unsafe-inline'" not in csp
    assert "object-src 'none'" in csp
    assert "base-uri 'self'" in csp
    assert "form-action 'self'" in csp


def test_local_vendor_assets_and_fonts_served_safely():
    client = TestClient(main.app, raise_server_exceptions=False)
    for asset in [
        "/js/vendor/lottie.min.js",
        "/js/vendor/opentype.min.js",
        "/styles/fonts/Roboto-Bold.woff",
        "/styles/fonts/Jost-wght.ttf",
    ]:
        r = client.get(asset)
        assert r.status_code == 200, f"Expected 200 for {asset}, got {r.status_code}"

    for bad in [
        "/styles/fonts/../../main.py",
        "/styles/../main.py",
    ]:
        assert client.get(bad).status_code == 404


def test_app_js_uses_local_vendor_and_fonts():
    app_js = (Path(__file__).resolve().parent.parent / "js" / "app.js").read_text("utf-8")
    assert "cdnjs.cloudflare.com" not in app_js
    assert "cdn.jsdelivr.net" not in app_js
    assert "/js/vendor/lottie.min.js" in app_js
    assert "/js/vendor/opentype.min.js" in app_js
    assert "/styles/fonts/Roboto-Bold.woff" in app_js
    assert "/styles/fonts/Jost-wght.ttf" in app_js
