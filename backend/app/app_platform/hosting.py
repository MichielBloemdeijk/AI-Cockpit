"""How app UIs are served; shared by the real host and the package check."""
from __future__ import annotations

from pathlib import Path

SDK_FILE = Path(__file__).parent / "sdk" / "cockpit-app.js"


def host_csp(network: list[str] | tuple[str, ...] = ()) -> str:
    """The CSP an app UI runs under. It runs in an opaque-origin sandbox and may not call the network
    itself (its data comes through the Cockpit page's bridge), but it may show images from the hosts its
    functions may fetch from (plan 20), such as product photos."""
    images = " ".join(f"https://{host}" for host in network)
    return (
        "sandbox allow-scripts allow-forms allow-popups allow-modals; default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob:{' ' + images if images else ''}; "
        "font-src 'self' data:; connect-src 'none'; frame-ancestors 'self'"
    )
