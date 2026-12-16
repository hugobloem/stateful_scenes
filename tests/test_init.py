"""Tests for Stateful Scenes integration setup."""

from __future__ import annotations

import logging
import os

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, entity_registry
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stateful_scenes import (
    _async_reserved_scene_ids,
    async_remove_entry,
    load_scenes_file,
)
from custom_components.stateful_scenes.const import (
    CONF_SCENE_OVERRIDES,
    CONF_SCENE_PATH,
    DOMAIN,
    StatefulScenesYamlInvalid,
    StatefulScenesYamlNotFound,
)
from custom_components.stateful_scenes.StatefulScenes import Hub, Scene

from .const import MOCK_HUB_DATA, SCENES_YAML_CONTENT


async def test_async_setup_entry_hub(
    hass: HomeAssistant, mock_config_entry_hub: MockConfigEntry, mock_scene_entities
):
    """Test setup of a hub config entry."""
    await hass.config_entries.async_setup(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    assert DOMAIN in hass.data
    assert mock_config_entry_hub.entry_id in hass.data[DOMAIN]
    assert isinstance(hass.data[DOMAIN][mock_config_entry_hub.entry_id], Hub)

    hub = hass.data[DOMAIN][mock_config_entry_hub.entry_id]
    assert len(hub.scenes) == 2
    assert hub.scenes[0].name == "Test Scene 1"
    assert hub.scenes[1].name == "Test Scene 2"


async def test_hub_recaptured_definition_persists_and_updates_switch(
    hass: HomeAssistant,
    mock_config_entry_hub: MockConfigEntry,
    mock_scene_entities,
    mock_light_entities,
):
    """Test recaptured hub definitions persist and update the scene switch."""
    await hass.config_entries.async_setup(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    hub = hass.data[DOMAIN][mock_config_entry_hub.entry_id]
    scene = hub.scenes[0]
    hass.states.async_set(
        "light.living_room",
        "on",
        {"brightness": 100, "friendly_name": "Living Room Light"},
    )
    await hass.async_block_till_done()

    switch_entity_id = entity_registry.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, "stateful_1001"
    )
    assert switch_entity_id is not None
    assert hass.states.get(switch_entity_id).state == "off"

    await scene.async_update_scene_definition()
    await hass.async_block_till_done()

    assert mock_config_entry_hub.data[CONF_SCENE_OVERRIDES]["1001"][
        "light.living_room"
    ]["brightness"] == 100
    assert scene.is_on

    assert hass.states.get(switch_entity_id).state == "on"

    previous_data = mock_config_entry_hub.data
    hass.states.async_set("light.living_room", "on", {"brightness": 150})
    await scene.async_update_scene_definition()
    await hass.async_block_till_done()

    assert previous_data[CONF_SCENE_OVERRIDES]["1001"]["light.living_room"][
        "brightness"
    ] == 100
    assert mock_config_entry_hub.data is not previous_data

    assert await hass.config_entries.async_reload(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()
    reloaded_hub = hass.data[DOMAIN][mock_config_entry_hub.entry_id]
    assert reloaded_hub is not hub
    assert reloaded_hub.scenes[0].entities["light.living_room"]["brightness"] == 150
    assert hass.states.get(switch_entity_id).state == "on"


async def test_external_recaptures_do_not_mutate_saved_definitions(
    hass: HomeAssistant,
    mock_config_entry_external: MockConfigEntry,
    mock_light_entities,
):
    """Test each external recapture is detected as a new config-entry update."""
    await hass.config_entries.async_setup(mock_config_entry_external.entry_id)
    await hass.async_block_till_done()
    scene = hass.data[DOMAIN][mock_config_entry_external.entry_id]
    registry = entity_registry.async_get(hass)
    button_entity_id = registry.async_get_entity_id(
        "button", DOMAIN, f"{scene.id}_recapture"
    )
    assert button_entity_id is not None

    for brightness in (100, 150):
        previous_data = mock_config_entry_external.data
        previous_brightness = previous_data["entities"]["light.living_room"][
            "brightness"
        ]
        hass.states.async_set("light.living_room", "on", {"brightness": brightness})
        await hass.services.async_call(
            "button", "press", {"entity_id": button_entity_id}, blocking=True
        )
        await hass.async_block_till_done()
        assert previous_data["entities"]["light.living_room"][
            "brightness"
        ] == previous_brightness
        assert mock_config_entry_external.data is not previous_data
        assert mock_config_entry_external.data["entities"]["light.living_room"][
            "brightness"
        ] == brightness

    assert await hass.config_entries.async_reload(
        mock_config_entry_external.entry_id
    )
    await hass.async_block_till_done()
    reloaded_scene = hass.data[DOMAIN][mock_config_entry_external.entry_id]
    assert reloaded_scene is not scene
    assert reloaded_scene.entities["light.living_room"]["brightness"] == 150


async def test_async_setup_entry_hub_skips_already_registered_scene_ids(
    hass: HomeAssistant, mock_scenes_yaml, mock_scene_entities, caplog
):
    """Two Hub entries loading overlapping scene ids must not duplicate entities.

    Regression test for https://github.com/hugobloem/stateful_scenes/issues/209:
    "Platform stateful_scenes does not generate unique IDs" log spam on startup,
    caused by a second Stateful Scenes config entry registering number/select/
    switch entities whose unique_id (derived from the underlying scene id) was
    already claimed by another loaded entry.
    """
    entry1 = MockConfigEntry(domain=DOMAIN, data=MOCK_HUB_DATA, title="Hub 1")
    entry1.add_to_hass(hass)
    entry2 = MockConfigEntry(domain=DOMAIN, data=MOCK_HUB_DATA, title="Hub 2")
    entry2.add_to_hass(hass)

    # Setting up the first entry causes Home Assistant to also bootstrap any
    # other not-yet-loaded config entries for this domain (mirroring what
    # happens for real on a Home Assistant restart with two Hub entries).
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        assert await hass.config_entries.async_setup(entry1.entry_id)
        await hass.async_block_till_done()

    assert entry1.state is ConfigEntryState.LOADED
    assert entry2.state is ConfigEntryState.LOADED

    duplicate_id_errors = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and "does not generate unique IDs" in record.message
    ]
    assert not duplicate_id_errors, (
        "Setting up a second Hub entry with overlapping scene ids must not "
        f"trigger duplicate unique ID errors, got: "
        f"{[r.message for r in duplicate_id_errors]}"
    )

    # Home Assistant sets both entries up concurrently, so either one may
    # claim the scenes first. Exactly one hub must own them and the other
    # must not attempt to re-register any of them.
    hub_scene_ids = sorted(
        [scene.id for scene in hass.data[DOMAIN][entry.entry_id].scenes]
        for entry in (entry1, entry2)
    )
    assert hub_scene_ids == [[], ["1001", "1002"]]


async def test_losing_hub_entry_does_not_remove_entities_it_owns(
    hass: HomeAssistant, mock_scenes_yaml, mock_scene_entities
):
    """The entry whose scenes were already claimed must not delete its entities.

    Which of two overlapping Hub entries claims the scenes first is not
    deterministic across restarts, so the registry rows may still belong to
    the entry that loses this time. Its orphan cleanup must not treat the
    skipped scenes as removed, or it would delete those rows on every
    restart where the winner changes.
    """
    entry1 = MockConfigEntry(domain=DOMAIN, data=MOCK_HUB_DATA, title="Hub 1")
    entry1.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry1.entry_id)
    await hass.async_block_till_done()

    # The registry says entry2 owned these on a previous boot.
    entry2 = MockConfigEntry(domain=DOMAIN, data=MOCK_HUB_DATA, title="Hub 2")
    entry2.add_to_hass(hass)
    er = entity_registry.async_get(hass)
    owned_by_entry2 = {
        unique_id: er.async_get_or_create(
            "number", DOMAIN, unique_id, config_entry=entry2
        ).id
        for unique_id in ("1001_transition_time", "1002_transition_time")
    }

    assert await hass.config_entries.async_setup(entry2.entry_id)
    await hass.async_block_till_done()

    assert hass.data[DOMAIN][entry2.entry_id].scenes == []
    for unique_id, registry_id in owned_by_entry2.items():
        entity_id = er.async_get_entity_id("number", DOMAIN, unique_id)
        assert entity_id is not None, f"{unique_id} was removed"
        assert er.async_get(entity_id).id == registry_id


async def test_async_setup_entry_external_scene(
    hass: HomeAssistant,
    mock_config_entry_external: MockConfigEntry,
    mock_light_entities,
):
    """Test setup of an external scene config entry."""
    await hass.config_entries.async_setup(mock_config_entry_external.entry_id)
    await hass.async_block_till_done()

    assert DOMAIN in hass.data
    assert mock_config_entry_external.entry_id in hass.data[DOMAIN]
    assert isinstance(hass.data[DOMAIN][mock_config_entry_external.entry_id], Scene)

    scene = hass.data[DOMAIN][mock_config_entry_external.entry_id]
    assert scene.name == "External Scene"
    assert "light.living_room" in scene.entities
    assert "light.bedroom" in scene.entities


async def test_async_unload_entry(
    hass: HomeAssistant, mock_config_entry_hub: MockConfigEntry, mock_scene_entities
):
    """Test unloading a config entry."""
    await hass.config_entries.async_setup(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    assert mock_config_entry_hub.entry_id in hass.data[DOMAIN]

    result = await hass.config_entries.async_unload(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    assert result is True
    assert mock_config_entry_hub.entry_id not in hass.data[DOMAIN]


async def test_load_scenes_file_success(hass: HomeAssistant, mock_scenes_yaml):
    """Test loading a valid scenes file."""
    scenes = await load_scenes_file(hass, "scenes.yaml")
    assert isinstance(scenes, list)
    assert len(scenes) == 2
    assert scenes[0]["name"] == "Test Scene 1"
    assert scenes[1]["name"] == "Test Scene 2"


async def test_load_scenes_file_not_found(hass: HomeAssistant):
    """Test loading a nonexistent scenes file raises error."""
    with pytest.raises(StatefulScenesYamlNotFound):
        await load_scenes_file(hass, "nonexistent.yaml")


async def test_load_scenes_file_none(hass: HomeAssistant):
    """Test loading with None path raises error."""
    with pytest.raises(StatefulScenesYamlNotFound):
        await load_scenes_file(hass, None)  # type: ignore


async def test_load_scenes_file_empty_string(hass: HomeAssistant):
    """Test loading with empty string raises error."""
    with pytest.raises(StatefulScenesYamlNotFound):
        await load_scenes_file(hass, "")


async def test_load_scenes_file_invalid_yaml(hass: HomeAssistant):
    """Test loading an invalid YAML file raises error."""
    path = os.path.join(hass.config.config_dir, "bad_scenes.yaml")
    with open(path, "w") as f:
        f.write("{{{{invalid yaml content: [}")

    with pytest.raises(StatefulScenesYamlInvalid):
        await load_scenes_file(hass, "bad_scenes.yaml")


async def test_load_scenes_file_empty_list(hass: HomeAssistant):
    """Test loading a file with empty list raises error."""
    path = os.path.join(hass.config.config_dir, "empty_scenes.yaml")
    with open(path, "w") as f:
        f.write("[]")

    with pytest.raises(StatefulScenesYamlInvalid):
        await load_scenes_file(hass, "empty_scenes.yaml")


async def test_load_scenes_file_not_a_list(hass: HomeAssistant):
    """Test loading a file without a list raises error."""
    path = os.path.join(hass.config.config_dir, "notlist.yaml")
    with open(path, "w") as f:
        f.write("key: value\n")

    with pytest.raises(StatefulScenesYamlInvalid):
        await load_scenes_file(hass, "notlist.yaml")


async def test_async_remove_entry_cleans_up_entities_and_devices(
    hass: HomeAssistant,
    mock_config_entry_external: MockConfigEntry,
    mock_light_entities,
):
    """Test removing a config entry cleans up its entities and devices."""
    await hass.config_entries.async_setup(mock_config_entry_external.entry_id)
    await hass.async_block_till_done()

    er = entity_registry.async_get(hass)
    dr = device_registry.async_get(hass)

    # Register a device and entity for this config entry
    device = dr.async_get_or_create(
        config_entry_id=mock_config_entry_external.entry_id,
        identifiers={(DOMAIN, "test_device_1")},
        name="Test Device",
    )
    er.async_get_or_create(
        domain="switch",
        platform=DOMAIN,
        unique_id="ext_1001",
        config_entry=mock_config_entry_external,
        device_id=device.id,
    )

    # Verify entity and device exist
    entities_before = entity_registry.async_entries_for_config_entry(
        er, mock_config_entry_external.entry_id
    )
    assert len(entities_before) >= 1

    devices_before = device_registry.async_entries_for_config_entry(
        dr, mock_config_entry_external.entry_id
    )
    assert len(devices_before) >= 1

    # Unload then remove
    await hass.config_entries.async_unload(mock_config_entry_external.entry_id)
    await hass.async_block_till_done()

    await async_remove_entry(hass, mock_config_entry_external)

    # Verify entities are removed
    entities_after = entity_registry.async_entries_for_config_entry(
        er, mock_config_entry_external.entry_id
    )
    assert len(entities_after) == 0

    # Verify devices are removed
    devices_after = device_registry.async_entries_for_config_entry(
        dr, mock_config_entry_external.entry_id
    )
    assert len(devices_after) == 0


async def test_async_remove_entry_no_entities(
    hass: HomeAssistant,
    mock_config_entry_external: MockConfigEntry,
    mock_light_entities,
):
    """Test removing an entry with no registered entities does not error."""
    await hass.config_entries.async_setup(mock_config_entry_external.entry_id)
    await hass.async_block_till_done()

    await hass.config_entries.async_unload(mock_config_entry_external.entry_id)
    await hass.async_block_till_done()

    # Should not raise even with no entities/devices to clean up
    await async_remove_entry(hass, mock_config_entry_external)


async def test_async_remove_entry_hub(
    hass: HomeAssistant,
    mock_config_entry_hub: MockConfigEntry,
    mock_scene_entities,
):
    """Test removing a hub config entry cleans up its devices."""
    await hass.config_entries.async_setup(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    er = entity_registry.async_get(hass)
    dr = device_registry.async_get(hass)

    # Register a device for the hub entry
    device = dr.async_get_or_create(
        config_entry_id=mock_config_entry_hub.entry_id,
        identifiers={(DOMAIN, "hub_device_1")},
        name="Hub Device",
    )
    er.async_get_or_create(
        domain="switch",
        platform=DOMAIN,
        unique_id="1001",
        config_entry=mock_config_entry_hub,
        device_id=device.id,
    )

    await hass.config_entries.async_unload(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    await async_remove_entry(hass, mock_config_entry_hub)

    # Verify cleanup
    entities_after = entity_registry.async_entries_for_config_entry(
        er, mock_config_entry_hub.entry_id
    )
    assert len(entities_after) == 0

    devices_after = device_registry.async_entries_for_config_entry(
        dr, mock_config_entry_hub.entry_id
    )
    assert len(devices_after) == 0


async def test_scene_device_identifiers(
    hass: HomeAssistant, mock_config_entry_hub: MockConfigEntry, mock_scene_entities
):
    """Migrate legacy devices in place and register new scenes with domain pairs."""
    entry_id = mock_config_entry_hub.entry_id
    registry = device_registry.async_get(hass)
    legacy = registry.async_get_or_create(
        config_entry_id=entry_id, identifiers={("1001",)}, name="Test Scene 1"
    )
    registry.async_update_device(legacy.id, name_by_user="Movie night")

    assert await hass.config_entries.async_setup(entry_id)
    await hass.async_block_till_done()

    devices = device_registry.async_entries_for_config_entry(registry, entry_id)
    assert len(devices) == 2
    assert {frozenset(device.identifiers) for device in devices} == {
        frozenset({(DOMAIN, "1001")}),
        frozenset({(DOMAIN, "1002")}),
    }
    migrated = registry.async_get(legacy.id)
    assert migrated.identifiers == {(DOMAIN, "1001")}
    assert migrated.name_by_user == "Movie night"


async def test_scene_device_identifier_collision(
    hass: HomeAssistant,
    mock_config_entry_hub: MockConfigEntry,
    mock_scene_entities,
    caplog,
):
    """Keep conflicting devices intact and migrate other scenes during setup."""
    entry_id = mock_config_entry_hub.entry_id
    registry = device_registry.async_get(hass)
    legacy = registry.async_get_or_create(
        config_entry_id=entry_id, identifiers={("1001",)}, name="Legacy scene"
    )
    current = registry.async_get_or_create(
        config_entry_id=entry_id, identifiers={(DOMAIN, "1001")}, name="Current scene"
    )
    other = registry.async_get_or_create(
        config_entry_id=entry_id, identifiers={("1002",)}, name="Other scene"
    )

    # Devices without entities are removed by orphan cleanup during setup.
    entities = entity_registry.async_get(hass)
    for device, platform, unique_id in (
        (legacy, "switch", "stateful_1001"),
        (current, "number", "1001_transition_time"),
        (other, "switch", "stateful_1002"),
    ):
        entities.async_get_or_create(
            domain=platform,
            platform=DOMAIN,
            unique_id=unique_id,
            config_entry=mock_config_entry_hub,
            device_id=device.id,
        )

    assert await hass.config_entries.async_setup(entry_id)
    await hass.async_block_till_done()

    assert registry.async_get(legacy.id).identifiers == {("1001",)}
    assert registry.async_get(current.id).identifiers == {(DOMAIN, "1001")}
    assert registry.async_get(other.id).identifiers == {(DOMAIN, "1002")}
    assert any(
        record.levelno == logging.WARNING and legacy.id in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("legacy", [True, False])
async def test_overlapping_hubs_keep_registered_owners(
    hass: HomeAssistant, mock_scenes_yaml, mock_scene_entities, legacy
):
    """Each hub keeps its existing scene even if the other hub loads first."""
    registry = device_registry.async_get(hass)
    entities = entity_registry.async_get(hass)
    owners = {}
    for scene_id in ("1001", "1002"):
        entry = MockConfigEntry(domain=DOMAIN, data=MOCK_HUB_DATA, title=scene_id)
        entry.add_to_hass(hass)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(scene_id,) if legacy else (DOMAIN, scene_id)},
            name=scene_id,
        )
        switch = entities.async_get_or_create(
            "switch",
            DOMAIN,
            f"stateful_{scene_id}",
            config_entry=entry,
            device_id=device.id,
        )
        owners[scene_id] = (entry, device.id, switch.entity_id)

    assert await hass.config_entries.async_setup(owners["1002"][0].entry_id)
    await hass.async_block_till_done()

    for scene_id, (entry, device_id, entity_id) in owners.items():
        assert entry.state is ConfigEntryState.LOADED
        assert [scene.id for scene in hass.data[DOMAIN][entry.entry_id].scenes] == [
            scene_id
        ]
        assert registry.async_get(device_id).identifiers == {(DOMAIN, scene_id)}
        assert entities.async_get(entity_id).config_entry_id == entry.entry_id
        assert entities.async_get(entity_id).device_id == device_id
        rows = entity_registry.async_entries_for_config_entry(entities, entry.entry_id)
        assert len(rows) == 9
        assert {row.device_id for row in rows} == {device_id}


@pytest.mark.parametrize("disabled", [True, False])
async def test_previous_hub_only_reserves_active_scenes(
    hass: HomeAssistant, mock_config_entry_hub, mock_scene_entities, disabled
):
    """A disabled hub or a stale switch must not prevent another hub taking over."""
    with open(hass.config.path("other.yaml"), "w") as scenes:
        scenes.write(SCENES_YAML_CONTENT.split("- id: '1002'")[0])
    previous = MockConfigEntry(
        domain=DOMAIN,
        data={**MOCK_HUB_DATA, CONF_SCENE_PATH: "other.yaml"},
        disabled_by=ConfigEntryDisabler.USER if disabled else None,
    )
    previous.add_to_hass(hass)
    registry = entity_registry.async_get(hass)
    for scene_id in ("1001", "1002"):
        registry.async_get_or_create(
            "switch", DOMAIN, f"stateful_{scene_id}", config_entry=previous
        )

    assert await hass.config_entries.async_setup(mock_config_entry_hub.entry_id)
    await hass.async_block_till_done()

    hub = hass.data[DOMAIN][mock_config_entry_hub.entry_id]
    assert {scene.id for scene in hub.scenes} == (
        {"1001", "1002"} if disabled else {"1002"}
    )
    if not disabled:
        assert [s.id for s in hass.data[DOMAIN][previous.entry_id].scenes] == ["1001"]


async def test_learned_scene_reservation_matches_runtime_id(
    hass: HomeAssistant, mock_config_entry_hub, mock_scene_entities
):
    """A pending hub reserves only the learned variant from its own YAML file."""
    with open(hass.config.path("learned.yaml"), "w") as scenes:
        scenes.write(
            SCENES_YAML_CONTENT.replace(
                "  name: Test Scene 1", "  learn: true\n  name: Test Scene 1"
            )
        )
    owner = MockConfigEntry(
        domain=DOMAIN,
        data={**MOCK_HUB_DATA, CONF_SCENE_PATH: "learned.yaml"},
    )
    owner.add_to_hass(hass)
    registry = entity_registry.async_get(hass)
    for scene_id in ("1001", "1001_learned"):
        registry.async_get_or_create(
            "switch", DOMAIN, f"stateful_{scene_id}", config_entry=owner
        )

    reserved = await _async_reserved_scene_ids(
        hass, mock_config_entry_hub, {"1001", "1001_learned"}
    )
    assert reserved == {"1001_learned"}

    assert await hass.config_entries.async_setup(owner.entry_id)
    await hass.async_block_till_done()
    assert reserved <= {scene.id for scene in hass.data[DOMAIN][owner.entry_id].scenes}
