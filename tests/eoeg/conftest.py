"""Shared fixtures for the EOEG-Agent tests (no legacy IMF assets)."""

from __future__ import annotations

from pathlib import Path

import pytest

GCS_COMMON = """\
#include "GCS.h"

MAV_RESULT GCS_MAVLINK::handle_command_do_set_home(const mavlink_command_long_t &packet)
{
    Location loc;
    switch (packet.command) {
    case MAV_CMD_DO_SET_HOME:
        set_home(loc, true);
        return MAV_RESULT_ACCEPTED;
    }
    return MAV_RESULT_UNSUPPORTED;
}
"""

COPTER_COMMANDS = """\
bool Copter::set_home(const Location &loc, bool lock)
{
    return ahrs.set_home(loc, lock);
}
"""

AHRS_SOURCE = """\
bool AP_AHRS::set_home(const Location &loc, bool lock)
{
    Location tmp = loc;
    _home = tmp;
    return true;
}
"""

FENCE_SOURCE = """\
bool AC_Fence::check_sanity()
{
    Vector2f position;
    if (!AP::ahrs().get_relative_position_NE_home(position)) {
        return false;
    }
    float home_alt = 0.0f;
    UNUSED_RESULT(AP::ahrs().get_home().get_alt_m(Location::AltFrame::ABSOLUTE, home_alt));
    return true;
}
"""


def write_mini_repo(root: Path) -> Path:
    files = {
        "libraries/GCS_MAVLink/GCS_Common.cpp": GCS_COMMON,
        "ArduCopter/commands.cpp": COPTER_COMMANDS,
        "libraries/AP_AHRS/AP_AHRS.cpp": AHRS_SOURCE,
        "libraries/AC_Fence/AC_Fence.cpp": FENCE_SOURCE,
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def mini_repo(tmp_path: Path) -> Path:
    return write_mini_repo(tmp_path / "repo")


@pytest.fixture(autouse=True)
def _offline_eoeg_llm(monkeypatch):
    """Keep unit tests offline: never resolve API keys from workspace config."""
    from eoeg.config import DISABLE_EXTERNAL_LLM_ENV

    monkeypatch.setenv(DISABLE_EXTERNAL_LLM_ENV, "1")
    monkeypatch.delenv("EOEG_LLM_CONFIG", raising=False)
    monkeypatch.delenv("EOEG_STRONG_API_KEY", raising=False)
    monkeypatch.delenv("EOEG_CHEAP_API_KEY", raising=False)


@pytest.fixture
def base_cfg():
    from eoeg.config import load_config

    cfg = load_config()
    cfg["sitl"]["mode"] = "mock"
    return cfg
