import asyncio
import json

from custom_components.sonoff.core.devices import spec
from custom_components.sonoff.core.ewelink import (
    SIGNAL_UPDATE,
    XDevice,
    XRegistry,
    XRegistryLocal,
)
from custom_components.sonoff.core.ewelink.local import decrypt, encrypt
from custom_components.sonoff.fan import XFan
from custom_components.sonoff.light import XLightL1
from . import DEVICEID, save_to


def test_bulk():
    registry_send = []

    device = XDevice()
    loop = asyncio.new_event_loop()
    # noinspection PyTypeChecker
    registry: XRegistry = XRegistry(None)
    registry.send = save_to(registry_send)

    loop.create_task(
        registry.send_bulk(device, {"switches": [{"outlet": 1, "switch": "off"}]})
    )
    loop.create_task(
        registry.send_bulk(device, {"switches": [{"outlet": 2, "switch": "off"}]})
    )
    loop.run_until_complete(asyncio.sleep(0))
    assert device["params_bulk"]["switches"] == [
        {"outlet": 1, "switch": "off"},
        {"outlet": 2, "switch": "off"},
    ]

    loop.create_task(
        registry.send_bulk(device, {"switches": [{"outlet": 2, "switch": "off"}]})
    )
    loop.create_task(
        registry.send_bulk(device, {"switches": [{"outlet": 1, "switch": "on"}]})
    )

    loop.run_until_complete(asyncio.sleep(0.1))
    assert registry_send[0][1] == {
        "switches": [{"outlet": 1, "switch": "on"}, {"outlet": 2, "switch": "off"}]
    }

    loop.close()


def test_issue_1160():
    payload = XRegistryLocal.decrypt_msg(
        {
            "iv": "MTA4MDc1MTQ5NzE5ODE2Ng==",
            "data": "D85ho6GLI5uFX2b1+vohUIb+Xt99f55wxsBsNhqpPQdQ/WNc3ZTlCi1UVFiFU5cnaCPjvXPG6pqfHqXdtCO2fA==",
        },
        "9b0810bc-557a-406c-8266-614767890531",
    )
    assert payload == {"switches": [{"outlet": 0, "switch": "off"}]}


def test_issue_1885():
    updates = []
    registry = XRegistryLocal(None)
    registry.dispatcher_connect(SIGNAL_UPDATE, updates.append)

    registry._handler3(
        DEVICEID,
        "192.168.1.2:8081",
        {
            "id": DEVICEID,
            "type": "plug",
            "encrypt": "false",
            "data1": '{"temperature":"25.6","humidity":"54.8","co2":520}',
        },
    )

    assert updates[0]["params"] == {
        "temperature": "25.6",
        "humidity": "54.8",
        "co2": 520,
    }


def test_issue_1333():
    assert spec(XLightL1, base="light")


def test_issus_1313():
    assert spec(XFan, base="fan")


def test_cryptography():
    params = {"switch": "on"}
    key = "9b0810bc-557a-406c-8266-614767890531"

    payload = encrypt({"data": params}, key)
    assert payload["encrypt"] and payload["data"] and payload["iv"]

    raw = decrypt(payload, key)
    assert json.loads(raw) == params


def test_cloud_zigbee_offline():
    device: XDevice = {
        "online": False,
    }

    # noinspection PyTypeChecker
    registry: XRegistry = XRegistry(None)
    registry.devices = {DEVICEID: device}

    registry.cloud_update({"deviceid": DEVICEID, "params": {"subDevRssi": 127}})
    assert registry.devices[DEVICEID]["online"] is False

    registry.cloud_update({"deviceid": DEVICEID, "params": {"temperature": 0}})
    assert registry.devices[DEVICEID]["online"] is True


def test_send_returns_status():
    # XCloudEnergyPOWR3.get_update() checks the result of XRegistry.send(),
    # without it the energy request repeats on every poll instead of hourly
    # and the cloud query after it brings back stale power values
    async def ok(*args, **kwargs):
        return "online"

    async def fail(*args, **kwargs):
        return "timeout"

    # noinspection PyTypeChecker
    reg = XRegistry(None)
    reg.cloud.online = True
    reg.local.online = True
    device: XDevice = {"deviceid": DEVICEID, "online": True, "local": True}

    loop = asyncio.new_event_loop()

    reg.local.send, reg.cloud.send = ok, fail
    assert loop.run_until_complete(reg.send(device, {"getHoursKwh": {}})) == "online"

    reg.local.send, reg.cloud.send = fail, ok
    assert loop.run_until_complete(reg.send(device, {"getHoursKwh": {}})) == "online"

    reg.local.send, reg.cloud.send = fail, fail
    assert loop.run_until_complete(reg.send(device, {"getHoursKwh": {}})) == "timeout"

    device["online"] = device["local"] = False
    assert loop.run_until_complete(reg.send(device, {"getHoursKwh": {}})) is None

    loop.close()


def test_local_update_configured_host():
    registry = XRegistry(None)
    host = "192.0.2.1"
    registry.config = {"devices": {DEVICEID: {"host": host}}}
    device = registry.devices[DEVICEID] = {"host": host, "params": {}}
    msg = {"deviceid": DEVICEID, "localtype": "plug", "host": "plug.local:8081"}

    registry.local_update({**msg, "params": {"power": 0}})
    assert device["host"] == host
    assert device["localtype"] == "plug"
    assert device["params"]["power"] == 0
    assert device["local"]

    registry.config = {"devices": {}}
    registry.local_update({**msg, "params": {"power": 1}})
    assert device["host"] == msg["host"]
