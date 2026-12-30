"""Which proxies may tell Venom who the visitor is.

X-Forwarded-For, -Host and -Proto are plain request headers: anyone can send them. They are
believed only when the connection comes from a trusted proxy. By default that is a proxy on the
same machine or a private network (loopback, 10/8, 172.16/12, 192.168/16, fc00::/7), which covers
nginx, Caddy, Docker and most load balancers in front of an app, the way Rails trusts them.

TRUSTED_PROXIES in .env (config 'app.trusted_proxies') changes that:

    TRUSTED_PROXIES=*                          every proxy (only when nothing reaches the app directly)
    TRUSTED_PROXIES=203.0.113.0/24,10.0.0.7    these addresses and ranges, instead of the private ones
    TRUSTED_PROXIES=none                       no proxy: forwarded headers are ignored

X-Forwarded-Host is believed only when TRUSTED_PROXIES names the proxy. nginx passes that header on
as the visitor wrote it unless told otherwise, and it decides which host the app's links point at.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from typing import Any

PRIVATE_NETWORKS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7")


def configuredProxies() -> Any:
    """config('app.trusted_proxies'), else TRUSTED_PROXIES from the environment, for apps whose
    config/app.py was written before the setting existed."""
    try:
        from venom.support.config import config

        value = config("app.trusted_proxies")
    except Exception:  # noqa: BLE001  (no application booted: the environment and defaults apply)
        value = None
    if value is None:
        from venom.support.env import env

        value = env("TRUSTED_PROXIES")
    return value


@lru_cache(maxsize=32)
def _networks(setting: str) -> tuple[Any, ...] | str:
    cleaned = setting.strip().lower()
    if cleaned == "*":
        return "*"
    if cleaned in ("", "default"):
        cleaned = ",".join(PRIVATE_NETWORKS)
    if cleaned == "none":
        return ()
    return tuple(ipaddress.ip_network(part.strip(), strict=False) for part in cleaned.split(",") if part.strip())


def believesForwardedHost() -> bool:
    """True when the app itself says which proxies it trusts."""
    setting = configuredProxies()
    return setting not in (None, True, False) and str(setting).strip().lower() not in ("", "default")


def isTrusted(address: str | None) -> bool:
    """True when a connection from this address may set the forwarded headers."""
    if not address:
        return False
    setting = configuredProxies()
    if isinstance(setting, (list, tuple)):
        setting = ",".join(str(item) for item in setting)
    networks = _networks("default" if setting in (None, True) else ("none" if setting is False else str(setting)))
    if networks == "*":
        return True
    try:
        ip = ipaddress.ip_address(address.strip("[]"))
    except ValueError:
        return False
    return any(ip in network for network in networks if network.version == ip.version)


def clientAddress(peer: str | None, forwardedFor: str | None) -> str | None:
    """The visitor's address: read X-Forwarded-For from the right, past every trusted proxy.
    A proxy appends the address it saw, so what lies further left was written by the visitor."""
    if not isTrusted(peer) or not forwardedFor:
        return peer
    hops = [hop.strip() for hop in forwardedFor.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not isTrusted(hop):
            return hop
    return hops[0] if hops else peer
