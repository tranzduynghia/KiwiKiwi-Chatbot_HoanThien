from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.web.static_assets import create_sanitized_static_router


STATIC_DIR = Path(__file__).resolve().parents[1] / "static"


@pytest.mark.parametrize(
    ("name", "media_type"),
    [("quill.js", "application/javascript"), ("quill.snow.css", "text/css")],
)
def test_quill_vendor_assets_are_served_without_modification(name, media_type):
    app = FastAPI()
    app.include_router(create_sanitized_static_router(STATIC_DIR, asset_version="test"))
    path = f"/static/vendor/quill/{name}"
    cache_control = "public, max-age=31536000, immutable"

    with TestClient(app) as client:
        response = client.get(path)
        assert response.status_code == 200
        assert response.content == (STATIC_DIR / "vendor" / "quill" / name).read_bytes()
        assert response.headers["content-type"] == f"{media_type}; charset=utf-8"
        assert response.headers["cache-control"] == cache_control

        head = client.head(path)
        assert head.status_code == 200
        assert not head.content
        assert head.headers["content-length"] == str(len(response.content))
        assert head.headers["etag"] == response.headers["etag"]

        cached = client.get(path, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304
        assert cached.headers["cache-control"] == cache_control
        assert cached.headers["etag"] == response.headers["etag"]
