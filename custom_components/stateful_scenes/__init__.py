"""Stateful scenes integration."""

from __future__ import annotations

import logging
import os

import aiofiles
import yaml

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, entity_registry

from .const import (
    CONF_ENABLE_DISCOVERY,
    CONF_NUMBER_TOLERANCE,
    CONF_SCENE_OVERRIDES,
    CONF_SCENE_PATH,
    DOMAIN,
    StatefulScenesYamlInvalid,
    StatefulScenesYamlNotFound,
)
from .discovery import DiscoveryManager
from .StatefulScenes import Hub, Scene, scene_identifier
from .helpers import async_cleanup_orphaned_entities

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
]


def _get_registered_scene_ids(hass: HomeAssistant, exclude_entry_id: str) -> set[str]:
    """Return scene ids already registered by other loaded config entries.

    Used to avoid setting up scenes whose id is already claimed by another
    Stateful Scenes config entry, which would otherwise create entities with
    duplicate unique_ids (see hugobloem/stateful_scenes#209).
    """
    scene_ids: set[str] = set()
    for other_entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
        if other_entry_id == exclude_entry_id:
            continue
        if isinstance(entry_data, Hub):
            scene_ids.update(scene.id for scene in entry_data.scenes)
        elif isinstance(entry_data, Scene):
            scene_ids.add(entry_data.id)
    return scene_ids


async def _async_reserved_scene_ids(
    hass: HomeAssistant, entry: ConfigEntry, scene_ids: set[str]
) -> set[str]:
    """Keep scenes on their previous hub even when it starts later."""
    registry = entity_registry.async_get(hass)
    reserved: set[str] = set()
    switches = {f"stateful_{scene_id}": scene_id for scene_id in scene_ids}
    by_path = {entry.data[CONF_SCENE_PATH]: scene_ids}
    for owner in hass.config_entries.async_entries(DOMAIN, include_disabled=False):
        path = owner.data.get(CONF_SCENE_PATH)
        if (
            not path
            or owner.entry_id == entry.entry_id
            or owner.state
            not in (
                ConfigEntryState.NOT_LOADED,
                ConfigEntryState.SETUP_IN_PROGRESS,
            )
        ):
            continue

        # The primary switch has a stable unique ID independent of the device ID.
        owned = {
            switches[row.unique_id]
            for row in entity_registry.async_entries_for_config_entry(
                registry, owner.entry_id
            )
            if row.domain == "switch" and row.unique_id in switches
        }
        if not owned:
            continue

        # Ignore stale registry rows for scenes removed from the previous file.
        if path not in by_path:
            try:
                configs = await load_scenes_file(hass, path)
                by_path[path] = {
                    scene_identifier(config["id"], config.get("learn", False))
                    for config in configs
                    if isinstance(config, dict) and "id" in config
                }
            except (StatefulScenesYamlInvalid, StatefulScenesYamlNotFound, TypeError):
                by_path[path] = set()
        reserved.update(owned & by_path[path])
    return reserved


def _migrate_device_identifiers(hass: HomeAssistant, entry_id: str) -> None:
    """Replace legacy (scene_id,) identifiers before entities register devices."""
    registry = device_registry.async_get(hass)
    for device in device_registry.async_entries_for_config_entry(registry, entry_id):
        identifiers = {
            (DOMAIN, identifier[0]) if len(identifier) == 1 else identifier
            for identifier in device.identifiers
        }
        if identifiers == device.identifiers:
            continue
        try:
            registry.async_update_device(device.id, new_identifiers=identifiers)
        except device_registry.DeviceIdentifierCollisionError:
            _LOGGER.warning(
                "Skipping identifier migration for device %s because another "
                "device already uses %s",
                device.id,
                identifiers,
            )


# https://developers.home-assistant.io/docs/config_entries_index/#setting-up-an-entry
async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up this integration using UI."""
    hass.data.setdefault(DOMAIN, {})
    _migrate_device_identifiers(hass, entry.entry_id)
    is_hub = entry.data.get("hub", None)

    if is_hub is None:
        is_hub = CONF_SCENE_PATH in entry.data

    if is_hub:
        if entry.data.get(CONF_SCENE_PATH, None) is None:
            raise StatefulScenesYamlNotFound("Scenes file not specified.")

        scene_confs = await load_scenes_file(hass, entry.data[CONF_SCENE_PATH])

        hub = Hub(
            hass=hass,
            scene_confs=scene_confs,
            number_tolerance=entry.data[CONF_NUMBER_TOLERANCE],
            scene_overrides=entry.data.get(CONF_SCENE_OVERRIDES),
            config_entry=entry,
        )

        # Skipped scenes are still valid for orphan cleanup.
        valid_scene_ids = {scene.id for scene in hub.scenes}

        # Recheck loaded entries after any file reads to prevent duplicate IDs (#209).
        registered_scene_ids = await _async_reserved_scene_ids(hass, entry, valid_scene_ids)
        registered_scene_ids.update(_get_registered_scene_ids(hass, entry.entry_id))
        duplicate_scenes = [
            scene for scene in hub.scenes if scene.id in registered_scene_ids
        ]
        for scene in duplicate_scenes:
            _LOGGER.warning(
                "Scene '%s' (id: %s) belongs to another "
                "Stateful Scenes config entry, skipping to avoid duplicate "
                "entities",
                scene.name,
                scene.id,
            )
        if duplicate_scenes:
            hub.scenes = [
                scene for scene in hub.scenes if scene.id not in registered_scene_ids
            ]

        hass.data[DOMAIN][entry.entry_id] = hub

        # Clean up orphaned entities for removed scenes
        await async_cleanup_orphaned_entities(
            hass, DOMAIN, entry.entry_id, valid_scene_ids
        )

    else:
        scene = Scene(hass, entry.data, config_entry=entry)
        hass.data[DOMAIN][entry.entry_id] = scene

        # Clean up orphaned entities for single scene setup
        valid_scene_ids = {scene.id}
        await async_cleanup_orphaned_entities(
            hass, DOMAIN, entry.entry_id, valid_scene_ids
        )

    if is_hub and entry.data.get(CONF_ENABLE_DISCOVERY, False):
        discovery_manager = DiscoveryManager(hass, entry)
        await discovery_manager.async_start_discovery()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Handle unloading of an entry."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle removal of an entry."""
    er = entity_registry.async_get(hass)
    dr = device_registry.async_get(hass)

    # Remove all entities associated with this config entry
    entities_to_remove = [
        entity.entity_id
        for entity in entity_registry.async_entries_for_config_entry(
            er, entry.entry_id
        )
    ]
    for entity_id in entities_to_remove:
        er.async_remove(entity_id)

    # Remove all devices associated with this config entry
    devices_to_remove = [
        device.id
        for device in device_registry.async_entries_for_config_entry(
            dr, entry.entry_id
        )
    ]
    for device_id in devices_to_remove:
        dr.async_remove_device(device_id)


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)


async def load_scenes_file(hass: HomeAssistant, scene_path: str) -> list:
    """Load scenes from yaml file.

    Args:
        hass: Home Assistant instance for path resolution
        scene_path: Path to scenes file (relative to config dir or absolute)

    Returns:
        List of scene configurations

    Raises:
        StatefulScenesYamlNotFound: If file path is invalid or file not found
        StatefulScenesYamlInvalid: If YAML parsing fails or no scenes found

    """
    # Validate input
    if scene_path is None:
        raise StatefulScenesYamlNotFound("Scenes file not specified.")

    if not scene_path or not scene_path.strip():
        raise StatefulScenesYamlNotFound("Scenes file path is empty.")

    # Resolve relative paths against config directory
    # This allows users to use "scenes.yaml" instead of "/config/scenes.yaml"
    resolved_path = hass.config.path(scene_path)

    # Check if file exists
    if not os.path.exists(resolved_path):
        raise StatefulScenesYamlNotFound(
            f"No scenes file found at {resolved_path} (from input path: {scene_path})"
        )

    # Verify it's a file, not a directory
    if not os.path.isfile(resolved_path):
        raise StatefulScenesYamlNotFound(f"Path {resolved_path} is not a file")

    try:
        async with aiofiles.open(resolved_path, encoding="utf-8") as f:
            scenes_confs = yaml.load(await f.read(), Loader=yaml.FullLoader)
    except OSError as err:
        raise StatefulScenesYamlInvalid(
            f"Error reading scenes file {resolved_path}: {err}"
        ) from err
    except yaml.YAMLError as err:
        raise StatefulScenesYamlInvalid(
            f"Invalid YAML in {resolved_path}: {err}"
        ) from err

    if not scenes_confs or not isinstance(scenes_confs, list):
        raise StatefulScenesYamlInvalid(
            f"No scenes found in {resolved_path}. "
            "Ensure the file contains a list of scenes."
        )

    return scenes_confs
