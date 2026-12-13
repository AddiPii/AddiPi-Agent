from datetime import datetime, timezone
from typing import Optional


def utc_iso(dt: Optional[datetime] = None) -> str:
    """Zwraca kanoniczny znacznik czasu UTC w formacie ISO-8601 zakończony 'Z'."""
    if dt is None:
        aware = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        aware = dt.replace(tzinfo=timezone.utc)
    else:
        aware = dt.astimezone(timezone.utc)
    return aware.isoformat().replace('+00:00', 'Z')
