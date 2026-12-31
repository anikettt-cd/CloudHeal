import ipaddress
import os

import uvicorn


def main() -> None:
    host = os.getenv("CLOUDHEAL_CONTROL_PLANE_HOST", "127.0.0.1")
    certfile = os.getenv("CLOUDHEAL_TLS_CERTFILE")
    keyfile = os.getenv("CLOUDHEAL_TLS_KEYFILE")
    if bool(certfile) != bool(keyfile):
        raise RuntimeError("Both TLS certificate and key must be configured")

    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = host.lower() == "localhost"
    allow_insecure = os.getenv(
        "CLOUDHEAL_ALLOW_INSECURE_HTTP",
        "",
    ).strip().lower() in {"1", "true", "yes", "on"}
    if not is_loopback and not certfile and not allow_insecure:
        raise RuntimeError(
            "TLS is required for a non-loopback Control Plane listener"
        )

    uvicorn.run(
        "cloudheal_control_plane.api:app",
        host=host,
        port=int(os.getenv("CLOUDHEAL_CONTROL_PLANE_PORT", "9000")),
        reload=False,
        ssl_certfile=certfile,
        ssl_keyfile=keyfile,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()