"""Local HTTP policy shared by Trader and the optional Dashboard."""

LOOPBACK = "127.0.0.1"
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # Not "no-referrer": browsers then send "Origin: null" on our own form POSTs, which
    # same_origin() refuses. Other sites still get no referrer.
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def require_loopback(host: str, port: int) -> None:
    if host != LOOPBACK:
        raise ValueError("dashboard binds to 127.0.0.1 only")
    if not 1024 <= port <= 65535:
        raise ValueError("dashboard port must be 1024-65535")


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def same_origin(origin: str | None, port: int) -> bool:
    return origin in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
