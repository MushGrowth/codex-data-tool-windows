import os
import re
from pathlib import PureWindowsPath


WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def strip_windows_extended_prefix(value):
    """Return a normal Windows path without the Win32 extended-length prefix."""
    text = str(value or "")
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\"):
        return text[4:]
    return text


def is_windows_path(value):
    text = strip_windows_extended_prefix(value)
    return bool(WINDOWS_DRIVE_RE.match(text) or text.startswith("\\\\"))


def manifest_is_windows(manifest):
    """Accept current and legacy manifests only when they describe Windows data."""
    source_system = str(manifest.get("source_system", "")).strip()
    if source_system:
        return source_system.casefold() == "windows"
    platform_name = str(manifest.get("platform", "")).strip()
    if platform_name:
        return platform_name.casefold().startswith("windows")
    return is_windows_path(manifest.get("home", ""))


def external_relative_parts(child, parent):
    """Return child path components relative to parent using Windows semantics."""
    child_text = strip_windows_extended_prefix(child)
    parent_text = strip_windows_extended_prefix(parent)
    if not is_windows_path(child_text) or not is_windows_path(parent_text):
        return None
    child_parts = PureWindowsPath(child_text).parts
    parent_parts = PureWindowsPath(parent_text).parts
    if len(child_parts) < len(parent_parts):
        return None
    if not all(left.casefold() == right.casefold() for left, right in zip(child_parts, parent_parts)):
        return None
    return tuple(child_parts[len(parent_parts) :])


def external_path_key(value):
    parts = PureWindowsPath(strip_windows_extended_prefix(value)).parts
    return tuple(part.casefold() for part in parts)


def local_path_key(value):
    return os.path.normcase(os.path.normpath(str(value)))
