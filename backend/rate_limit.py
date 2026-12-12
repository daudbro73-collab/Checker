"""
Shared rate limiter + real client IP resolution.

Kept in its own module (not main.py) so routers can import it without
creating a circular import with the FastAPI app.

Security note: X-Forwarded-For / CF-Connecting-IP are only trusted when the
direct TCP peer is a known reverse proxy (TRUSTED_PROXIES). Otherwise a client
can invent any IP and get a fresh rate-limit / free-check bucket per request.
"""
import ipaddress

from slowapi import Limiter
from starlette.requests import Request

from config import get_settings

settings = get_settings()


def _ip_in_networks(ip: str, networks) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for net in networks:
        try:
            if addr in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return False


def is_peer_trusted(peer: str) -> bool:
    """True when the TCP peer is a configured reverse proxy (or loopback)."""
    if not peer:
        return False
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return _ip_in_networks(str(addr), settings.get_trusted_proxies())


def resolve_client_ip(request: Request) -> str:
    """
    Real client IP, safe behind Nginx/Cloudflare/Docker.

    Order (trusted proxy only):
      1. CF-Connecting-IP (Cloudflare)
      2. X-Forwarded-For — first (client) hop
      3. X-Real-IP
      4. TCP peer (request.client.host)
    """
    peer = request.client.host if request.client and request.client.host else "127.0.0.1"

    if is_peer_trusted(peer):
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip:
            return cf_ip.strip()

        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            first = forwarded.split(",")[0].strip()
            if first:
                return first

        real_ip = request.headers.get("X-Real-IP")
        if real_ip:
            return real_ip.strip()

    return peer


def get_real_client_ip(request: Request) -> str:
    """Backward-compatible alias used as SlowAPI key_func."""
    return resolve_client_ip(request)


limiter = Limiter(key_func=get_real_client_ip)
