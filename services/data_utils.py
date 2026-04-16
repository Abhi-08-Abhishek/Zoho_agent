# services/data_utils.py
"""
Universal Data Resilience Utilities.
Provides "Null-Safe" wrappers for common string operations 
to prevent 'NoneType' and 'AttributeError' crashes from external APIs.
"""

import logging

logger = logging.getLogger(__name__)

def safe_str(val: any, default: str = "") -> str:
    """Safely converts any value to a stripped string."""
    if val is None:
        return default
    return str(val).strip()

def safe_lower(val: any, default: str = "") -> str:
    """Safely converts to string, strips, and lowercases."""
    return safe_str(val, default).lower()

def safe_split(val: any, sep: str, index: int = 0, default: str = "") -> str:
    """
    Safely splits a string and returns the part at 'index'.
    Returns 'default' if the value is None, empty, or index is out of range.
    """
    s = safe_str(val)
    if not s or sep not in s:
        return default
    
    try:
        parts = s.split(sep)
        if 0 <= index < len(parts):
            return parts[index].strip()
    except Exception:
        pass
        
    return default

def safe_get(data: dict | None, key: str, default: any = None) -> any:
    """Safely gets a key from a dictionary, returning default if None or missing."""
    if not isinstance(data, dict):
        return default
    return data.get(key, default)
