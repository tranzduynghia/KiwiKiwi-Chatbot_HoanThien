from hashlib import sha256
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_quill_203_build_and_notices():
    vendor = ROOT / "static/vendor/quill"
    # Hash the original jsDelivr distribution including its license headers.
    for name, digest in {
        "quill.js": "f6157c72ac9b3f51cdead426335688a027b12405d9d6a4daadd38a676b2d7ff2",
        "quill.snow.css": "1c7948cd13aa92fac6390319bc1e5e461823da171519d3a768db56164f871636",
    }.items():
        assert sha256((vendor / name).read_bytes()).hexdigest() == digest
    assert "Quill Editor v2.0.3" in (vendor / "quill.js.LICENSE.txt").read_text()
    assert "Copyright (c) 2017-2024, Slab" in (vendor / "LICENSE").read_text()
    assert "static/vendor/quill/LICENSE" in (ROOT / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
