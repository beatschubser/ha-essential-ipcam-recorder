"""Config flow tests."""

from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.essential_ipcam_recorder.const import DOMAIN

STREAM = "custom_components.essential_ipcam_recorder.config_flow.async_get_stream_source"


async def test_user_flow(hass: HomeAssistant, tmp_path) -> None:
    media = tmp_path / "media"
    (media / "IP").mkdir(parents=True)
    hass.config.media_dirs = {"local": str(media)}
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM

    def form(folder, sensors=("binary_sensor.m",)):
        return {"name": "Garden", "camera_entity": "camera.garden", "folder": folder, "motion_sensors": list(sensors)}

    with patch(STREAM, AsyncMock(return_value="rtsp://x")):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form("/config/x"))
        assert result["errors"] == {"folder": "folder_not_in_media"}

        # parent folder missing (network share not mounted): nothing is created
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form(f"{media}/NAS/Garden"))
        assert result["errors"] == {"folder": "folder_missing"}
        assert not (media / "NAS").exists()

        result = await hass.config_entries.flow.async_configure(result["flow_id"], form(f"{media}/IP/Garden", ()))
        assert result["errors"] == {"base": "no_sensors"}

    with patch(STREAM, AsyncMock(return_value=None)):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form(f"{media}/IP/Garden"))
        assert result["errors"] == {"camera_entity": "no_stream"}

    with (
        patch(STREAM, AsyncMock(return_value="rtsp://x")),
        patch("custom_components.essential_ipcam_recorder.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form(f"{media}/IP/Garden/"))
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {"camera_entity": "camera.garden", "folder": f"{media}/IP/Garden"}
    assert (media / "IP" / "Garden").is_dir()  # created once while setting up
    assert result["options"]["motion_sensors"] == ["binary_sensor.m"]
    assert result["options"]["video_duration"] == 60


async def test_options_change_folder(hass: HomeAssistant, tmp_path) -> None:
    media = tmp_path / "media"
    (media / "IP" / "Garden").mkdir(parents=True)
    hass.config.media_dirs = {"local": str(media)}
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="camera.garden",
        data={"camera_entity": "camera.garden", "folder": f"{media}/IP/Garden"},
        options={"motion_sensors": ["binary_sensor.m"]},
    )
    entry.add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, unique_id="camera.other", data={"camera_entity": "camera.other", "folder": f"{media}/IP/Other"}).add_to_hass(hass)

    def form(camera, folder):
        return {"camera_entity": camera, "folder": folder, "motion_sensors": ["binary_sensor.m"]}

    with (
        patch(STREAM, AsyncMock(return_value="rtsp://x")),
        patch("custom_components.essential_ipcam_recorder.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM

        result = await hass.config_entries.options.async_configure(result["flow_id"], form("camera.garden", "/config/x"))
        assert result["errors"] == {"folder": "folder_not_in_media"}

        result = await hass.config_entries.options.async_configure(result["flow_id"], form("camera.other", "/config/x"))
        assert result["errors"] == {"camera_entity": "camera_in_use"}

        result = await hass.config_entries.options.async_configure(result["flow_id"], form("camera.new", f"{media}/IP/Garten/"))
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["folder"] == f"{media}/IP/Garten"
    assert entry.options["camera_entity"] == "camera.new"
    assert entry.unique_id == "camera.new"
