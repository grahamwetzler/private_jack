"""Explorer 1000 v2 tests against a fake unit, using made-up identifiers."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.components import bluetooth
from homeassistant.config_entries import SOURCE_BLUETOOTH, ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.private_jack import coordinator as coordinator_module
from custom_components.private_jack.diagnostics import async_get_config_entry_diagnostics
from custom_components.private_jack.lib.ble_client import BleUUIDs, JackeryBleClient
from custom_components.private_jack.lib.crypto import PortableRC4Encryption
from custom_components.private_jack.lib.key_derivation import derive_encryption_key, rc4_crypt
from custom_components.private_jack.lib.crc import crc16_bytes
from custom_components.private_jack.select import SELECT_DESCRIPTIONS, JackeryBleSelect

ADDRESS = "AA:BB:CC:DD:EE:FF"
SERIAL = "ABC123456789012"
GUID = bytes.fromhex("010203040506")
KEY = derive_encryption_key(SERIAL, GUID)
# Read from an Explorer 1000 v2 on 2026-12-19
STATUS = {
    "ip": 0, "it": 0, "op": 0, "ot": 999, "pal": 0, "rb": 100, "bs": 0, "bt": 190,
    "acip": 0, "cip": 0, "acov": 0, "acohz": 0, "ec": 0, "ta": 0, "pm": 720, "pmb": 0,
    "odc": 0, "sltb": 2, "ast": 120, "cs": 0, "lps": 0, "oac": 0, "lm": 0, "acpss": 0,
    "acpsp": 0, "sfc": 0,
}


def advertisement():
    body = (8).to_bytes(2, "big") + GUID + bytes([100, 0, 3])
    masked = bytes(b ^ 0x5A for b in body) + b"\x5a"
    sealed = rc4_crypt(masked + bytes.fromhex(crc16_bytes(masked)), b"ABC89012LYx*G!6u9#")
    company = int.from_bytes(b"\x02" + SERIAL[:1].encode(), "little")
    return {company: SERIAL[1:].encode()}, {BleUUIDs.SERVICE_DATA: sealed}


class FakeUnit:
    """Answers like the battery, in pages split over 20-byte notifications."""

    def __init__(self):
        self.status = dict(STATUS)
        self.crypto = PortableRC4Encryption(KEY, key_is_base64=True)
        self.silent = False
        self.split_status = False
        self.ignore_next = 0
        self.ignore_settings = False
        self.clients = []
        self.settings = []

    async def connect(self, *args, **kwargs):
        client = MagicMock(is_connected=True)
        client.start_notify = AsyncMock(side_effect=lambda _, cb: setattr(client, "notify", cb))
        client.stop_notify = AsyncMock()
        client.write_gatt_char = AsyncMock(
            side_effect=lambda _, data, response: self.receive(client, data)
        )

        async def disconnect():
            client.is_connected = False

        client.disconnect = AsyncMock(side_effect=disconnect)
        self.clients.append(client)
        return client

    def send(self, client, header, payload):
        frame = bytes.fromhex(self.crypto.encrypt((b"\xdf\xec" + header + payload).hex()))
        for i in range(0, len(frame), 20):
            client.notify(None, bytearray(frame[i : i + 20]))

    def receive(self, client, data):
        if self.silent:
            return
        if self.ignore_next:
            self.ignore_next -= 1
            return
        command = bytes.fromhex(self.crypto.decrypt(data))
        action, kind, body = command[1], command[2], command[4:]
        if kind == 4:
            changes = json.loads(body)
            self.settings.append((action, changes))
            if "slt" in changes:
                changes = {"sltb": {0: 1, 2: 2, 120: 3}[changes["slt"]]}
            if not self.ignore_settings:
                self.status.update(changes)
            self.send(client, bytes([0, action, 4, len(body)]), body)
            push = b'{"op":1}'
            self.send(client, bytes([0, 0, 4, len(push)]), push)
        elif kind == 3:
            items = list(self.status.items())
            middle = len(items) // 2 if self.split_status else len(items)
            self.send_status(client, action, dict(items[:middle]))
            if self.split_status:
                asyncio.get_running_loop().call_later(
                    0.02, self.send_status, client, action, dict(items[middle:])
                )

    def send_status(self, client, action, status):
        payload = json.dumps(status, separators=(",", ":")).encode()
        pages = [payload[i : i + 100] for i in range(0, len(payload), 100)]
        for number, page in enumerate(pages, 1):
            head = bytes([0x80, action, 3, len(page)])
            self.send(client, head + number.to_bytes(2, "big") + len(pages).to_bytes(2, "big"), page)


@pytest.fixture
def unit():
    fake = FakeUnit()
    manufacturer, service = advertisement()
    info = MagicMock(manufacturer_data=manufacturer, service_data=service)
    with (
        patch.object(coordinator_module, "establish_connection", fake.connect),
        patch.object(coordinator_module, "async_ble_device_from_address", return_value=MagicMock()),
        patch.object(coordinator_module, "async_last_service_info", return_value=info),
        patch.object(coordinator_module, "REPLY_TIMEOUT", 0.8),
        patch.object(coordinator_module, "RESEND_EVERY", 0.05),
        patch.object(coordinator_module, "ECHO_TIMEOUT", 0.2),
        patch.object(coordinator_module, "COLLECT_TIME", 0.1, create=True),
        patch.object(coordinator_module, "CONFIRM_DELAY", 0),
    ):
        yield fake


@pytest.fixture
async def entry(hass, unit):
    hass.config.components.add("bluetooth")
    config = MockConfigEntry(
        domain="private_jack",
        unique_id=ADDRESS,
        data={
            "device_address": ADDRESS, "device_name": "HT", "device_sn": SERIAL,
            "device_type": "portable", "encryption_key": KEY, "model_code": 8,
        },
    )
    config.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config.entry_id)
    await hass.async_block_till_done()
    yield config
    if config.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config.entry_id)


def coordinator_of(hass, entry):
    return hass.data["private_jack"][entry.entry_id]


def state(hass, platform, key):
    entity_id = er.async_get(hass).async_get_entity_id(platform, "private_jack", f"{ADDRESS}_{key}")
    return hass.states.get(entity_id).state if entity_id else None


async def test_reads_status(hass, entry):
    assert state(hass, "sensor", "rb") == "100"
    assert state(hass, "sensor", "bt") == "19.0"
    assert state(hass, "sensor", "ot") == "unknown"
    assert state(hass, "select", "energy_saving") == "12 hours"
    assert state(hass, "select", "screen_auto_off") == "2 minutes"
    assert state(hass, "select", "unit_auto_off") == "2 hours"
    assert state(hass, "switch", "ac_output") == "off"
    assert state(hass, "switch", "ups_mode") is None


async def test_silent_connection_is_replaced(hass, entry, unit):
    coordinator = coordinator_of(hass, entry)
    assert len(unit.clients) == 1
    unit.clients[0].write_gatt_char.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.misses == 0
    assert len(unit.clients) == 2
    assert not unit.clients[0].is_connected


async def test_ignored_request_is_resent_on_the_same_connection(hass, entry, unit):
    coordinator = coordinator_of(hass, entry)
    unit.ignore_next = 2
    unit.status["rb"] = 99
    await coordinator.async_refresh()
    assert state(hass, "sensor", "rb") == "99"
    assert len(unit.clients) == 1


async def test_status_split_over_replies_is_merged_on_other_models(hass, entry, unit):
    coordinator = coordinator_of(hass, entry)
    coordinator._model_code = 9
    unit.split_status = True
    unit.status.update(ip=5, sltb=3)  # One from each half
    await coordinator.async_refresh()
    assert coordinator.data == unit.status


async def test_unavailable_after_three_misses_then_recovers(hass, entry, unit):
    coordinator = coordinator_of(hass, entry)
    unit.silent = True
    for expected in (True, True, False):
        await coordinator.async_refresh()
        assert coordinator.last_update_success is expected
    assert not any(client.is_connected for client in unit.clients)
    unit.silent = False
    await coordinator.async_refresh()
    assert coordinator.last_update_success


@pytest.mark.parametrize(
    ("platform", "key", "service", "data", "prop", "value"),
    [
        ("switch", "ac_output", "turn_on", {}, "oac", 1),
        ("switch", "dc_output", "turn_on", {}, "odc", 1),
        ("select", "light_mode", "select_option", {"option": "low"}, "lm", 1),
    ],
)
async def test_controls(hass, entry, unit, platform, key, service, data, prop, value):
    entity_id = er.async_get(hass).async_get_entity_id(platform, "private_jack", f"{ADDRESS}_{key}")
    call = {"entity_id": entity_id, **data}
    await hass.services.async_call(platform, service, call, blocking=True)
    assert unit.status[prop] == value
    assert state(hass, platform, key) == data.get("option", "on")

    unit.status[prop] = 0
    unit.ignore_settings = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(platform, service, call, blocking=True)
    assert state(hass, platform, key) == "off"

    unit.silent = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(platform, service, call, blocking=True)


@pytest.mark.parametrize(
    ("key", "option", "action", "body", "prop", "value"),
    [
        ("screen_auto_off", "Always off", 8, {"slt": 0}, "sltb", 1),
        ("screen_auto_off", "2 minutes", 8, {"slt": 2}, "sltb", 2),
        ("screen_auto_off", "2 hours", 8, {"slt": 120}, "sltb", 3),
        ("unit_auto_off", "Never", 9, {"ast": 0}, "ast", 0),
        ("unit_auto_off", "24 hours", 9, {"ast": 1440}, "ast", 1440),
    ],
)
async def test_auto_off(hass, entry, unit, key, option, action, body, prop, value):
    unit.status[prop] = 99
    entity_id = er.async_get(hass).async_get_entity_id("select", "private_jack", f"{ADDRESS}_{key}")
    call = {"entity_id": entity_id, "option": option}
    await hass.services.async_call("select", "select_option", call, blocking=True)
    assert unit.settings == [(action, body)]
    assert unit.status[prop] == value
    assert state(hass, "select", key) == option

    unit.status[prop] = 99
    unit.ignore_settings = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("select", "select_option", call, blocking=True)
    assert state(hass, "select", key) == "unknown"


@pytest.mark.parametrize(
    ("key", "options"),
    [("charge_mode", ["fast", "silent"]), ("battery_save", ["full", "save"])],
)
async def test_custom_is_only_hidden_on_this_model(hass, entry, key, options):
    entity_id = er.async_get(hass).async_get_entity_id("select", "private_jack", f"{ADDRESS}_{key}")
    assert hass.states.get(entity_id).attributes["options"] == options

    coordinator = coordinator_of(hass, entry)
    coordinator._model_code = 9
    description = next(d for d in SELECT_DESCRIPTIONS if d.key == key)
    other = JackeryBleSelect(coordinator, description, entry)
    assert other.options == [*options, "custom"]


async def test_unload_disconnects(hass, entry, unit):
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not any(client.is_connected for client in unit.clients)


async def test_diagnostics_hide_identifiers(hass, entry):
    text = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
    assert '"rb": 100' in text
    assert not any(secret in text for secret in (ADDRESS, SERIAL, KEY))


def test_damaged_advertisement_gives_no_key():
    manufacturer, service = advertisement()
    extract = JackeryBleClient()._extract_key_from_advertisement
    assert extract(manufacturer, service) == (KEY, SERIAL, 8)
    data = service[BleUUIDs.SERVICE_DATA]
    broken = {BleUUIDs.SERVICE_DATA: bytes([data[0] ^ 1]) + data[1:]}
    assert extract(manufacturer, broken) == (None, None, None)


@pytest.mark.parametrize("name", ["HT", ADDRESS, ""])
async def test_discovery(hass, unit, name):
    hass.config.components.add("bluetooth")
    manufacturer, service = advertisement()
    info = MagicMock(
        spec=bluetooth.BluetoothServiceInfoBleak, address=ADDRESS,
        manufacturer_data=manufacturer, service_data=service,
    )
    info.name = name
    flow = await hass.config_entries.flow.async_init(
        "private_jack", context={"source": SOURCE_BLUETOOTH}, data=info
    )
    assert flow["step_id"] == "confirm"
    with patch("custom_components.private_jack.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert result["data"]["encryption_key"] == KEY
    assert result["data"]["model_code"] == 8
    assert result["title"] == result["data"]["device_name"] == "HT"


def seen(name="HT", connectable=True, complete=True):
    manufacturer, service = advertisement()
    info = MagicMock(
        address=ADDRESS, connectable=connectable, rssi=-60, source="proxy", service_uuids=[],
        # Home Assistant merges packets, so unrelated entries can come first
        manufacturer_data={0x004C: b"xx", **manufacturer},
        service_data=service if complete else {},
    )
    info.name = name
    return info


@pytest.fixture
def radio(hass):
    """Control what Home Assistant's Bluetooth has seen, before and after a scan."""
    hass.config.components.add("bluetooth")
    fake = MagicMock(before=[], after=[], scanners=1)

    async def scan(*_):
        fake.before = fake.after

    def discovered(_, connectable=True):
        return [i for i in fake.before if i.connectable or not connectable]

    flow = "custom_components.private_jack.config_flow"
    with (
        patch(f"{flow}.scan_devices", AsyncMock(return_value=[])),
        patch.object(bluetooth, "async_request_active_scan", scan),
        patch.object(bluetooth, "async_discovered_service_info", discovered),
        patch.object(bluetooth, "async_scanner_count", lambda *_, **__: fake.scanners),
        patch("custom_components.private_jack.async_setup_entry", return_value=True),
    ):
        yield fake


@pytest.mark.parametrize("name", ["HT", ADDRESS, ""])
@pytest.mark.parametrize("needs_scan", [False, True])
async def test_manual_setup_does_not_need_the_name(hass, radio, name, needs_scan):
    radio.after = [seen(name)]
    if not needs_scan:
        radio.before = radio.after
    flow = await hass.config_entries.flow.async_init("private_jack", context={"source": "user"})
    assert not flow["errors"]
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"device": ADDRESS})
    assert result["data"]["encryption_key"] == KEY
    assert result["data"]["device_name"] == "HT"


@pytest.mark.parametrize(
    ("devices", "scanners", "error"),
    [
        ([], 0, "no_connectable_adapter"),
        ([], 1, "no_devices_found"),
        ([{"connectable": False}], 1, "not_connectable"),
        ([{"complete": False}], 1, "incomplete_data"),
    ],
)
async def test_manual_setup_explains_failure_and_can_retry(hass, radio, devices, scanners, error):
    radio.after = [seen(**kwargs) for kwargs in devices]
    radio.scanners = scanners
    flow = await hass.config_entries.flow.async_init("private_jack", context={"source": "user"})
    assert flow["errors"] == {"base": error}
    assert error in json.loads(
        open("custom_components/private_jack/translations/en.json").read()
    )["config"]["error"]

    radio.after = [seen()]
    radio.scanners = 1
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert flow["step_id"] == "user" and not flow["errors"]


@pytest.mark.parametrize(
    ("local_fails", "active_fails", "error"),
    [
        (True, True, "scan_failed"),
        (True, False, "no_devices_found"),
        (False, True, "no_devices_found"),
    ],
)
async def test_manual_setup_reports_failed_scans(hass, radio, local_fails, active_fails, error):
    failure = OSError("adapter is stuck")
    with (
        patch(
            "custom_components.private_jack.config_flow.scan_devices",
            AsyncMock(return_value=[], side_effect=failure if local_fails else None),
        ),
        patch.object(
            bluetooth, "async_request_active_scan",
            AsyncMock(side_effect=failure if active_fails else None),
        ),
    ):
        flow = await hass.config_entries.flow.async_init("private_jack", context={"source": "user"})
    assert flow["errors"] == {"base": error}
