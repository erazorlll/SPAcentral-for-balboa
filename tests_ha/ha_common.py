"""Home Assistant's test helpers, whichever package provides them.

`pytest-homeassistant` is the official one, but exists only from Home Assistant
2026.12 on; older versions need the community package.
"""

try:
    from pytest_homeassistant.common import MockConfigEntry
except ModuleNotFoundError:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

__all__ = ["MockConfigEntry"]
