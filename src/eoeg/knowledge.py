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
    "motor_estop": {
        "display_name": "SRV_Channels latched emergency-stop state",
        "store_symbols": ["SRV_Channels::set_emergency_stop"],
        "store_fields": ["emergency_stop"],
        "load_patterns": [
            r"SRV_Channels::emergency_stop",
            r"\bshould_e_stop\s*\(",
        ],
        "cache_field_regex": r"\bemergency_stop\w*\s*(?:;|=)",
        "usage_tokens": ["emergency_stop", "should_e_stop"],
    },
    "fence_manual_recovery": {
        "display_name": "AC_Fence manual-recovery suppression window",
        "store_symbols": ["AC_Fence::manual_recovery_start"],
        "store_fields": ["_manual_recovery_start_ms"],
        "load_patterns": [
            r"fence\.check\s*\(",
            r"fence\.get_breaches\s*\(",
        ],
        "cache_field_regex": r"\b_manual_recovery_start_ms\s*(?:;|=)",
        "usage_tokens": ["fence.check", "get_breaches"],
    },
    "fence_enable": {
        "display_name": "AC_Fence enabled/commanded fence bitmask",
        "store_symbols": ["AC_Fence::enable"],
        "store_fields": ["_commanded_fences", "_enabled_fences"],
        "load_patterns": [
            r"fence\.check\s*\(",
            r"fence\.get_breaches\s*\(",
            r"fence\.get_breach_distance\s*\(",
        ],
        "cache_field_regex": r"\b(?:_enabled_fences|_commanded_fences)\s*(?:;|=)",
        "usage_tokens": ["fence.check", "get_breaches", "get_breach_distance"],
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
    "MAV_CMD_DO_AUX_FUNCTION": {
        "state": "motor_estop",
        "handler_hint": "handle_command_do_aux_function",
        "write_call_patterns": [r"\brun_aux_function\s*\("],
        "reader_modules": ["SRV_Channel"],
    },
    "MAV_CMD_DO_SET_MODE": {
        "state": "fence_manual_recovery",
        "handler_hint": "handle_command_do_set_mode",
        "write_call_patterns": [r"\b_set_mode_common\s*\("],
        "reader_modules": ["ArduCopter"],
    },
    "MAV_CMD_DO_FENCE_ENABLE": {
        "state": "fence_enable",
        "handler_hint": "handle_command_do_fence_enable",
        "write_call_patterns": [r"fence->enable\s*\("],
        "reader_modules": ["ArduCopter"],
    },
}

# Reader modules that consume shared state.
READER_MODULE_FILES: dict[str, list[str]] = {
    "AC_Fence": ["libraries/AC_Fence/AC_Fence.cpp", "libraries/AC_Fence/AC_Fence.h"],
    "SRV_Channel": ["libraries/SRV_Channel/SRV_Channel.cpp"],
    "ArduCopter": ["ArduCopter/fence.cpp"],
}

DEFAULT_NOTIFICATION_PATTERNS: list[str] = [
    "invalidate",
    "(?<![A-Za-z0-9_])notify",
    "home_changed",
    "on_home_change",
    "fence.*(update|recheck|notify|invalidate)",
]


def resolve_registry(overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge the hardcoded registry with an optional LLM-discovery overlay.

    Base entries always win; an overlay can only add states/commands/module
    file lists that were validated against source by ``eoeg.discover``.
    """
    states: dict[str, dict[str, Any]] = {k: dict(v) for k, v in STATES.items()}
    commands: dict[str, dict[str, Any]] = {k: dict(v) for k, v in COMMANDS.items()}
    reader_files: dict[str, list[str]] = {
        k: list(v) for k, v in READER_MODULE_FILES.items()
    }
    data = overlay or {}
    for state, info in (data.get("states") or {}).items():
        if state not in states and isinstance(info, dict):
            states[state] = dict(info)
    for command, info in (data.get("commands") or {}).items():
        if command not in commands and isinstance(info, dict):
            commands[command] = dict(info)
    for module, files in (data.get("reader_module_files") or {}).items():
        if module not in reader_files and isinstance(files, list):
            reader_files[module] = [str(f) for f in files]
    return {
        "states": states,
        "commands": commands,
        "reader_module_files": reader_files,
    }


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
