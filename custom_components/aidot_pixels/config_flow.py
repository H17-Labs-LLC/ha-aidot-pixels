"""AiDot Pixels has nothing to configure: one entry adds a Pixels light for every AiDot RGBIC string."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

DOMAIN = "aidot_pixels"


class AidotPixelsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.async_show_form(step_id="user")
        return self.async_create_entry(title="AiDot Pixels", data={})

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """`aidot_pixels:` in configuration.yaml creates the entry once."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="AiDot Pixels", data={})
