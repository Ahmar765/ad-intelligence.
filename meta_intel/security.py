"""Request integrity for the standalone, password-protected dashboard."""
import hmac
import secrets
from urllib.parse import urlsplit


def generate_csrf_token():
    return secrets.token_urlsafe(32)


def validate_csrf(request):
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if source:
        supplied = urlsplit(source)
        expected = urlsplit(request.host_url)
        if (supplied.scheme, supplied.netloc) != (expected.scheme, expected.netloc):
            return False
    cookie = request.cookies.get("csrf_token", "")
    header = request.headers.get("X-CSRF-Token", "")
    return bool(cookie and header and hmac.compare_digest(cookie, header))
