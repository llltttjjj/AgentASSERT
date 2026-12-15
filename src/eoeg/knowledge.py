"""Domain knowledge used by the independent static extractor and Refiner.

Only symbolic names and regex patterns live here -- never concrete source line
numbers.  All locations are discovered from source or from CodeQL/SARIF output.
"""

from __future__ import annotations

import re
from typing import Any

# Shared states of interest.
STATES: dict[str, dict[str, Any]] = {
    "ahrs_home": {
        "display_name": "AHRS home location",
        "store_symbols": ["AP_AHRS::set_home"],
        "store_fields": ["_home"],
        "load_patterns": [
            r"AP::ahrs\(\)\.get_home\(\)",
            r"\bahrs\.get_home\(\)",
            r"AP::ahrs\(\)\.get_relative_position_NE_home\(",
            r"AP::ahrs\(\)\.get_relative_position_D_home\(",
        ],
        "cache_field_regex": r"\bLocation\s+_?home\w*\s*(?:;|=)|\b_?home_loc\s*(?:;|=)",
        "usage_tokens": ["get_home", "get_relative_position_NE_home", "_home"],
    },
}

# MAVLink commands wired into the state-contract graph.
COMMANDS: dict[str, dict[str, Any]] = {
    "MAV_CMD_DO_SET_HOME": {
        "state": "ahrs_home",
        "handler_hint": "handle_command_do_set_home",
        "write_call_patterns": [r"\bset_home\s*\("],
        "reader_modules": ["AC_Fence"],
    },
}

# Reader modules that consume shared state.
READER_MODULE_FILES: dict[str, list[str]] = {
    "AC_Fence": ["libraries/AC_Fence/AC_Fence.cpp", "libraries/AC_Fence/AC_Fence.h"],
}

DEFAULT_NOTIFICATION_PATTERNS: list[str] = [
    "invalidate",
    "notify",
    "home_changed",
    "on_home_change",
    "fence.*(update|recheck|notify|invalidate)",
]


def state_for_command(command: str) -> str:
    return COMMANDS.get(command, {}).get("state", "")


def reader_module_for_state(state: str) -> list[str]:
    modules: list[str] = []
    for command_info in COMMANDS.values():
        if command_info.get("state") == state:
            for mod in command_info.get("reader_modules", []):
                if mod not in modules:
                    modules.append(mod)
    return modules


def compile_patterns(patterns: list[str]) -> list[re.Pattern[str]]:
    return [re.compile(p, re.IGNORECASE) for p in patterns]


def module_for_path(rel_path: str) -> str:
    """Derive a reader/writer module label from a relative source path."""
    parts = rel_path.replace("\\", "/").split("/")
    if "libraries" in parts:
        idx = parts.index("libraries")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    if len(parts) >= 2 and parts[0] in {
        "ArduCopter",
        "ArduPlane",
        "ArduSub",
        "Rover",
        "Blimp",
        "AntennaTracker",
    }:
        return parts[0]
    return parts[0] if parts else ""
