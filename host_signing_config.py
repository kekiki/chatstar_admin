"""Opt in to issuing H5 invitations once the API signing service is configured."""
import os
from urllib.parse import urlsplit


def public_signing_url() -> str | None:
    try:
        parsed = urlsplit(os.getenv('HOST_SIGNING_PUBLIC_URL', '').strip())
        # Accessing .port validates it. Allow HTTP only on loopback for local development.
        _ = parsed.port
        local = parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}
        if ((parsed.scheme == 'https' or local) and parsed.hostname and parsed.username is None
                and parsed.path == '/host-signing' and not parsed.query and not parsed.fragment):
            return parsed.geturl()
    except ValueError:
        pass
    return None
