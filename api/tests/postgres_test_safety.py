"""URL validation shared by isolated PostgreSQL tests; no application imports."""
import re

from sqlalchemy.engine import make_url


def validated_test_url(raw, app_urls):
    """Validate before constructing an engine; never include credentials in errors."""
    try:
        url = make_url(raw)
    except Exception:
        raise ValueError("Invalid dedicated test URL") from None
    if (url.drivername != "postgresql+psycopg" or url.host not in ("127.0.0.1", "::1", "localhost")
            or not url.username or not url.port or not 1 <= url.port <= 65535 or url.query):
        raise ValueError("Test URL must specify postgresql+psycopg, a loopback host, user and port, without query options")
    name = url.database or ""
    if not re.fullmatch(r"[a-z0-9_]+", name) or not re.search(r"(?:^|_)test(?:_|$)", name):
        raise ValueError("Dedicated database name must contain a separate 'test' component")
    for app_url in app_urls:
        if not app_url:
            continue
        try:
            app_name = make_url(app_url).database
            if any(key.lower() in {"service", "dbname", "database"} for key in make_url(app_url).query):
                raise ValueError("Application URL has an ambiguous database selection")
        except Exception:
            raise ValueError("Cannot verify configured application database") from None
        if not app_name:
            raise ValueError("Cannot verify configured application database")
        if name.casefold() == app_name.casefold():
            raise ValueError("Test and application database names must differ")
    host = "::1" if url.host == "::1" else "127.0.0.1"
    return url.set(host=host), host
