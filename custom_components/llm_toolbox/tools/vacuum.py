"""Tool to send a robot vacuum to clean several areas in one run."""

from __future__ import annotations

from typing import Any, override

import voluptuous as vol

from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers.llm import LLMContext, Tool, ToolInput
from homeassistant.util.json import JsonObjectType

from .common import ToolboxTool, exposed_states, match_targets

VACUUM_DOMAIN = "vacuum"
# VacuumEntityFeature.CLEAN_AREA; kept local so the vacuum integration is not imported.
FEATURE_CLEAN_AREA = 16384


def _area_mapping(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    """Return the vacuum's HA area id -> segments mapping set up in its entity settings."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return {}
    return entry.options.get(VACUUM_DOMAIN, {}).get("area_mapping") or {}


def _area_names(hass: HomeAssistant, area_ids: list[str]) -> list[str]:
    """Return the names of the given areas, skipping deleted ones."""
    areas = ar.async_get(hass)
    return [area.name for area_id in area_ids if (area := areas.async_get_area(area_id))]


class VacuumCleanAreasTool(ToolboxTool):
    """Clean one or more areas with a single clean_area call."""

    name = "llm_toolbox__vacuum_clean_areas"

    def __init__(self, hass: HomeAssistant, states: list[State]) -> None:
        """Build the description from the areas each vacuum can clean."""
        lines = [
            f"- {state.name}: "
            + ", ".join(_area_names(hass, list(_area_mapping(hass, state.entity_id))))
            for state in states
        ]
        self.description = (
            "Send a robot vacuum to clean one or more areas (rooms) in a single run. "
            "Pass every area the user asked for in one call: a new call replaces the "
            "vacuum's current job, so calling once per room only cleans the last one. "
            "Vacuums and the areas they can clean:\n" + "\n".join(lines)
        )
        self.parameters = vol.Schema(
            {
                vol.Required("areas"): vol.All(cv.ensure_list, [str], vol.Length(min=1)),
                vol.Optional("name"): str,
            }
        )

    @override
    async def async_run(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> JsonObjectType:
        """Start one cleaning run for all the requested areas."""
        data = self.parameters(tool_input.tool_args)
        states, error = match_targets(
            hass,
            llm_context,
            name=data.get("name"),
            domains=[VACUUM_DOMAIN],
            features=FEATURE_CLEAN_AREA,
        )
        if error:
            return error

        mappings = {state.entity_id: _area_mapping(hass, state.entity_id) for state in states}
        mapped = {area_id for mapping in mappings.values() for area_id in mapping}
        valid_areas = _area_names(hass, sorted(mapped))

        area_registry = ar.async_get(hass)
        area_ids: list[str] = []
        for area_name in data["areas"]:
            matches = [a.id for a in intent.find_areas(area_name, area_registry) if a.id in mapped]
            if not matches:
                return {
                    "success": False,
                    "error": f"No vacuum can clean the area '{area_name}'",
                    "valid_areas": valid_areas,
                }
            area_ids.extend(a for a in matches if a not in area_ids)

        # Only send the vacuums that can clean at least one of the areas.
        entity_ids = [
            entity_id
            for entity_id, mapping in mappings.items()
            if any(area_id in mapping for area_id in area_ids)
        ]
        try:
            await hass.services.async_call(
                VACUUM_DOMAIN,
                "clean_area",
                {"entity_id": entity_ids, "cleaning_area_id": area_ids},
                context=llm_context.context,
                blocking=True,
            )
        except HomeAssistantError as err:
            return {"success": False, "error": str(err) or type(err).__name__}

        names = [state.name for state in states if state.entity_id in entity_ids]
        return {
            "success": True,
            "action": True,
            "result": {"vacuums": names, "areas": _area_names(hass, area_ids)},
        }


def vacuum_tools(hass: HomeAssistant, llm_context: LLMContext) -> list[Tool]:
    """Return the tool when an exposed vacuum has its areas mapped to segments."""
    states = [
        state
        for state in exposed_states(hass, llm_context.assistant, VACUUM_DOMAIN)
        if state.attributes.get("supported_features", 0) & FEATURE_CLEAN_AREA
        and _area_mapping(hass, state.entity_id)
    ]
    return [VacuumCleanAreasTool(hass, states)] if states else []
