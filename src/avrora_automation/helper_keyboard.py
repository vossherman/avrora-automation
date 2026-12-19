"""Shared entry points for the embedded aurora-helper engine."""

from pathlib import Path

from ._helper import avrora_helper, keys


HELPER_SCRIPT = Path(avrora_helper.__file__).resolve()


def keyboard_profile():
    return keys.PROFILES[avrora_helper.SPEED]
