"""
Datetime utilities - all datetime operations respect TZ environment variable.
"""
import os
from datetime import datetime, timezone


def get_timezone():
    """Get timezone from TZ environment variable, default to Asia/Shanghai."""
    return os.environ.get('TZ', 'Asia/Shanghai')


def get_current_time():
    """
    Get current time respecting TZ environment variable.
    Returns a timezone-aware datetime in the configured timezone.
    """
    tz_name = get_timezone()
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return datetime.now(tz)