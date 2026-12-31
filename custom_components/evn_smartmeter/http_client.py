"""HTTP client setup for the Smart Meter portal."""

from __future__ import annotations

import ssl
from pathlib import Path

import httpx

from homeassistant.core import HomeAssistant
from homeassistant.util.ssl import create_client_context

TIMEOUT = 30.0
INTERMEDIATE_CA_FILE = (
    Path(__file__).parent / "certs" / "rapidssl_tls_rsa_ca_g1.pem"
)


async def create_portal_client(hass: HomeAssistant) -> httpx.AsyncClient:
    """Return a new, fully configured client; the caller must close it.

    helpers.httpx_client.create_async_httpx_client is not used because it
    wraps aclose() in a deprecation warning and registers a shutdown
    listener per client, neither of which suits a per-run client that must
    keep its own login cookies.
    """
    ssl_context = await hass.async_add_executor_job(_create_ssl_context)
    return httpx.AsyncClient(verify=ssl_context, timeout=TIMEOUT)


def _create_ssl_context() -> ssl.SSLContext:
    """Return the default SSL context plus the portal's intermediate CA.

    The portal does not send its intermediate certificate. Reads files, so
    this must not run on the event loop.
    """
    context = create_client_context()
    context.load_verify_locations(INTERMEDIATE_CA_FILE)
    return context
