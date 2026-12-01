"""End to end: sensor fires, video and image land in the day folder."""

import asyncio
import os
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.essential_ipcam_recorder.const import DOMAIN, EVENT_SAVED


async def test_record_label_and_favorite(
    hass: HomeAssistant, tmp_path, hass_ws_client, hass_read_only_user
) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    folder = tmp_path / "Garden"
    folder.mkdir()

    stream = MagicMock()
    stream.remove_provider = AsyncMock()

    async def fake_record(path, duration, lookback):
        assert os.path.basename(path).startswith("~")
        assert os.path.dirname(path) == str(folder)
        with open(path, "wb") as f:
            f.write(b"video")
        # a slow recording: file untouched for an hour, cleanup runs meanwhile
        old = time.time() - 3600
        os.utime(path, (old, old))
        await entry.runtime_data._async_cleanup_temp()
        assert os.path.exists(path)
        hass.states.async_set("binary_sensor.motion", "off")  # quiet at the end

    stream.async_record = AsyncMock(side_effect=fake_record)
    stream.start = AsyncMock()
    stream.stop = AsyncMock()

    async def fake_ffmpeg(self, args, output):
        with open(output, "wb") as f:
            f.write(b"jpg")
        return True

    hass.states.async_set("binary_sensor.motion", "off")
    hass.states.async_set("binary_sensor.person", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Garden",
        data={"camera_entity": "camera.garden", "folder": str(folder)},
        options={
            "motion_sensors": ["binary_sensor.motion"],
            "person_sensors": ["binary_sensor.person"],
            "lookback": 0,
            "post_motion": 5,
        },
    )
    entry.add_to_hass(hass)
    events = []
    hass.bus.async_listen(EVENT_SAVED, lambda e: events.append(e))

    base = "custom_components.essential_ipcam_recorder"
    with (
        patch(f"{base}.recorder.create_stream", return_value=stream),
        patch(f"{base}.recorder.async_get_stream_source", AsyncMock(return_value="rtsp://x")),
        patch(f"{base}.recorder.IpCamRecorder._async_ffmpeg", fake_ffmpeg),
        patch(f"{base}.add_extra_js_url"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # motion first, person later during the recording
        hass.states.async_set("binary_sensor.motion", "on")
        hass.states.async_set("binary_sensor.person", "on")
        hass.states.async_set("binary_sensor.person", "off")
        await hass.async_block_till_done(wait_background_tasks=True)

    assert len(events) == 1
    data = events[0].data
    assert data["label"] == "PERSON"
    assert data["trigger"] == "motion"
    assert os.path.exists(data["video_path"]) and os.path.exists(data["image_path"])
    assert not [n for n in os.listdir(folder) if n.startswith("~")]  # temp files renamed

    state = hass.states.get("sensor.garden_last_event")
    assert state is not None and state.attributes["label"] == "PERSON"

    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/cameras"})
    msg = await client.receive_json()
    assert msg["result"][0]["path"] == "media-source://media_source/local/Garden"

    await hass.services.async_call(
        DOMAIN, "toggle_favorite", {"media_content_id": data["image"]}, blocking=True
    )
    name = os.path.basename(data["video_path"])
    assert (folder / "Protected" / name).exists()

    fav_id = data["image"].rsplit("/", 2)[0] + "/Protected/" + os.path.basename(data["image_path"])
    await hass.services.async_call(
        DOMAIN, "toggle_favorite", {"media_content_id": fav_id}, blocking=True
    )
    assert os.path.exists(data["video_path"])

    # delete: protected events are refused, day folder events are deleted (image + video)
    await hass.services.async_call(
        DOMAIN, "toggle_favorite", {"media_content_id": data["image"]}, blocking=True
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "delete_event", {"media_content_id": fav_id}, blocking=True
        )
    assert (folder / "Protected" / name).exists()
    await hass.services.async_call(
        DOMAIN, "toggle_favorite", {"media_content_id": fav_id}, blocking=True
    )
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "delete_event",
            {"media_content_id": data["image"]},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert os.path.exists(data["image_path"])
    await hass.services.async_call(
        DOMAIN, "delete_event", {"media_content_id": data["image"]}, blocking=True
    )
    assert not os.path.exists(data["video_path"]) and not os.path.exists(data["image_path"])

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_stop_when_quiet(hass: HomeAssistant, tmp_path) -> None:
    """The recording ends post_motion seconds after the last sensor went off."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    folder = tmp_path / "Garden"
    folder.mkdir()
    stopped = asyncio.Event()
    outputs: dict = {}
    stream = MagicMock()
    stream.outputs = lambda: outputs
    stream.start = AsyncMock()
    stream.stop = AsyncMock()

    async def fake_record(path, duration, lookback):
        outputs["recorder"] = recorder = MagicMock()
        with open(path, "wb") as f:
            f.write(b"video")
        await stopped.wait()  # a real recording runs until it is stopped
        assert "recorder" not in outputs or outputs.get("recorder") is not recorder

    async def remove_provider(provider):
        outputs.pop("recorder", None)
        stopped.set()

    stream.async_record = AsyncMock(side_effect=fake_record)
    stream.remove_provider = AsyncMock(side_effect=remove_provider)

    async def fake_ffmpeg(self, args, output):
        with open(output, "wb") as f:
            f.write(b"jpg")
        return True

    hass.states.async_set("binary_sensor.motion", "off")
    hass.states.async_set("binary_sensor.pet", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Garden",
        data={"camera_entity": "camera.garden", "folder": str(folder)},
        options={
            "motion_sensors": ["binary_sensor.motion"],
            "pet_sensors": ["binary_sensor.pet"],
            "lookback": 0,
            "post_motion": 5,
            "video_duration": 300,
        },
    )
    entry.add_to_hass(hass)
    base = "custom_components.essential_ipcam_recorder"
    with (
        patch(f"{base}.recorder.create_stream", return_value=stream),
        patch(f"{base}.recorder.async_get_stream_source", AsyncMock(return_value="rtsp://x")),
        patch(f"{base}.recorder.IpCamRecorder._async_ffmpeg", fake_ffmpeg),
        patch(f"{base}.add_extra_js_url"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set("binary_sensor.motion", "on")
        await hass.async_block_till_done()
        for _ in range(100):  # the recording runs as a background task
            if "recorder" in outputs:
                break
            await asyncio.sleep(0.01)
        hass.states.async_set("binary_sensor.motion", "off")
        hass.states.async_set("binary_sensor.pet", "on")  # another sensor keeps it going
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
        await hass.async_block_till_done()
        assert not stopped.is_set()
        hass.states.async_set("binary_sensor.pet", "off")
        await hass.async_block_till_done()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
        assert not stopped.is_set()  # post_motion not over yet
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
        await hass.async_block_till_done()
        assert stopped.is_set()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.recording is False
        assert entry.runtime_data.last_event["label"] == "PET"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_follow_up_when_activity_continues(hass: HomeAssistant, tmp_path) -> None:
    """A sensor still on at the maximum length starts the next recording at once."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    folder = tmp_path / "Garden"
    folder.mkdir()
    calls = []
    stream = MagicMock()
    stream.start = AsyncMock()
    stream.stop = AsyncMock()
    stream.remove_provider = AsyncMock()

    async def fake_record(path, duration, lookback):
        calls.append(path)
        with open(path, "wb") as f:
            f.write(b"video")
        if len(calls) == 2:  # the person leaves during the second recording
            hass.states.async_set("binary_sensor.person", "off")

    stream.async_record = AsyncMock(side_effect=fake_record)

    async def fake_ffmpeg(self, args, output):
        with open(output, "wb") as f:
            f.write(b"jpg")
        return True

    hass.states.async_set("binary_sensor.person", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Garden",
        data={"camera_entity": "camera.garden", "folder": str(folder)},
        options={"person_sensors": ["binary_sensor.person"], "lookback": 0, "post_motion": 0},
    )
    entry.add_to_hass(hass)
    events = []
    hass.bus.async_listen(EVENT_SAVED, lambda e: events.append(e))
    base = "custom_components.essential_ipcam_recorder"
    with (
        patch(f"{base}.recorder.create_stream", return_value=stream),
        patch(f"{base}.recorder.async_get_stream_source", AsyncMock(return_value="rtsp://x")),
        patch(f"{base}.recorder.IpCamRecorder._async_ffmpeg", fake_ffmpeg),
        patch(f"{base}.add_extra_js_url"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set("binary_sensor.person", "on")  # stays on
        for _ in range(200):
            await hass.async_block_till_done(wait_background_tasks=True)
            # follow-ups wait a few seconds after very short recordings
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
            if len(events) >= 2 and not entry.runtime_data.recording:
                break
            await asyncio.sleep(0.01)
        assert len(calls) == 2
        assert [e.data["label"] for e in events] == ["PERSON", "PERSON"]
        assert len({e.data["video_path"] for e in events}) == 2  # no clip overwritten
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_missing_folder_is_never_created(hass: HomeAssistant, tmp_path) -> None:
    """An unmounted network share must not end up on the local disk."""
    from homeassistant.helpers import issue_registry as ir

    hass.config.media_dirs = {"local": str(tmp_path)}
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    folder = tmp_path / "NAS" / "Garden"  # share not mounted
    stream = MagicMock()
    stream.async_record = AsyncMock()
    hass.states.async_set("binary_sensor.motion", "off")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Garden",
        data={"camera_entity": "camera.garden", "folder": str(folder)},
        options={"motion_sensors": ["binary_sensor.motion"], "lookback": 0},
    )
    entry.add_to_hass(hass)
    base = "custom_components.essential_ipcam_recorder"
    issue_id = f"folder_unavailable_{entry.entry_id}"
    with (
        patch(f"{base}.recorder.create_stream", return_value=stream),
        patch(f"{base}.recorder.async_get_stream_source", AsyncMock(return_value="rtsp://x")),
        patch(f"{base}.add_extra_js_url"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
        hass.states.async_set("binary_sensor.motion", "on")
        await hass.async_block_till_done(wait_background_tasks=True)
        hass.states.async_set("binary_sensor.motion", "off")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not stream.async_record.called
        assert not (tmp_path / "NAS").exists()

        folder.mkdir(parents=True)  # share is back
        await entry.runtime_data._async_cleanup_temp()
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
        assert await hass.config_entries.async_unload(entry.entry_id)
