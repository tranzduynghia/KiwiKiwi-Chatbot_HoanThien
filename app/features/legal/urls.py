"""Dynamic public URLs for the legal pages served by the Dashboard SPA."""
from __future__ import annotations

import os

from app.features.legal.defaults import LEGAL_DOC_KEYS


def get_legal_urls() -> dict[str, str]:
    """Return the five legal page URLs using the current ``DASHBOARD_PUBLIC_URL`` value.

    The environment is read on every call so runtime/test environment updates are
    reflected without caching a stale host or embedding a deployment-specific domain.
    When no public base URL is configured, return the SPA paths without inventing a
    localhost or default public origin.
    """
    base = (os.getenv("DASHBOARD_PUBLIC_URL") or "").strip().rstrip("/")
    return {
        key: f"{base}/{key}" if base else f"/{key}"
        for key in LEGAL_DOC_KEYS
    }
