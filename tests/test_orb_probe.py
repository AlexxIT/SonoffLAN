import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from zeroconf import DNSIncoming, DNSOutgoing, DNSText, ServiceInfo

from custom_components.sonoff.core.ewelink import XRegistry
from custom_components.sonoff.core.ewelink import local

DEVICE = "1000abcdef"
KEY = "synthetic-test-key"
NAME = f"eWeLink_{DEVICE}.{local.EWELINK_SERVICE}"
DNS_FLAGS_RESPONSE = 0x8400  # QR (response) + AA (authoritative answer)


def properties(state="on", key=KEY, outlet=0):
    data = {"switches": [{"outlet": outlet, "switch": state}]}
    payload = local.encrypt({"data": data}, key)
    return {
        "id": DEVICE,
        "encrypt": "true",
        "type": "plug",
        "seq": "7",
        "iv": payload["iv"],
        "data1": payload["data"],
    }


class TestOrbProbe(IsolatedAsyncioTestCase):
    def setUp(self):
        self.reg = XRegistry(Mock())
        self.reg.local.online = True
        self.device = self.reg.devices[DEVICE] = {
            "deviceid": DEVICE,
            "devicekey": KEY,
            "productModel": "WS01TPF-E",
            "host": "192.0.2.1:8081",
            "lan_state_probe": "mdns",
            "online": False,
            "local": False,
            "localfail": 0,
            "params": {},
        }

    async def test_fresh_state_and_recovery(self):
        seen = []
        self.reg.dispatcher_connect(DEVICE, lambda params=None: seen.append(params))
        with patch.object(
            local, "_query_txt", AsyncMock(return_value=properties())
        ) as query:
            await self.reg.send_local(self.device)
            await self.reg.send_local(self.device)
            self.assertEqual(query.await_count, 2)  # unchanged device sequence
        self.assertTrue(self.reg.can_local(self.device))
        self.assertFalse(self.reg.can_cloud(self.device))
        self.assertEqual([p["switches"][0]["switch"] for p in seen], ["on", "on"])
        self.assertEqual(self.device["devicekey"], KEY)
        with patch.object(
            local, "_query_txt", AsyncMock(side_effect=asyncio.TimeoutError)
        ):
            for _ in range(3):
                await self.reg.send_local(self.device)
        self.assertFalse(self.reg.can_local(self.device))
        with patch.object(
            local, "_query_txt", AsyncMock(return_value=properties("off"))
        ):
            await self.reg.send_local(self.device)
        self.assertTrue(self.reg.can_local(self.device))
        self.assertEqual(self.device["params"]["switches"][0]["switch"], "off")
        self.assertEqual(self.device["localfail"], 0)

    async def test_invalid_payload_does_not_make_device_available(self):
        for props in (
            properties(key="wrong-key"),
            properties(outlet=1),
            properties("unknown"),
            {},
            {"id": DEVICE, "type": "plug"},
        ):
            with self.subTest(props=list(props)), patch.object(
                local, "_query_txt", AsyncMock(return_value=props)
            ):
                self.assertNotEqual(await self.reg.local.send(self.device), "online")
                self.assertFalse(self.device["local"])

    async def test_other_devices_and_writes_keep_their_http_path(self):
        self.reg.local.session.post = post = AsyncMock()
        post.return_value.json = AsyncMock(return_value={"error": 0})
        for device in (
            dict(self.device, productModel="other"),
            {k: v for k, v in self.device.items() if k != "lan_state_probe"},
        ):
            self.assertEqual(await self.reg.local.send(device), "online")
            self.assertTrue(post.await_args.args[0].endswith("/getState"))
        self.assertEqual(
            await self.reg.local.send(
                self.device, {"switches": [{"outlet": 0, "switch": "off"}]}
            ),
            "online",
        )
        self.assertTrue(post.await_args.args[0].endswith("/switches"))

    async def test_udp_ignores_unrelated_records_and_transactions(self):
        query_ids = []

        class Peer(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, raw, addr):
                txid = DNSIncoming(raw).id
                query_ids.append(txid)
                for tid, name, ttl, changes in (
                    (txid ^ 1, NAME, 32, {}),
                    (txid, "other." + local.EWELINK_SERVICE, 32, {}),
                    (txid, NAME, 0, {}),
                    (txid, NAME, 32, {"id": "other"}),
                    (txid, NAME, 32, {"encrypt": "false"}),
                    (txid, NAME, 32, {"seq": "8"}),
                ):
                    props = dict(properties(), **changes)
                    txt = ServiceInfo(
                        local.EWELINK_SERVICE, name, properties=props
                    ).text
                    packet = DNSOutgoing(DNS_FLAGS_RESPONSE, False, tid)
                    record = DNSText(
                        name, local.DNS_TYPE_TXT, local.DNS_CLASS_IN, ttl, txt
                    )
                    packet.add_answer_at_time(record, 0)
                    self.transport.sendto(packet.packets()[0], addr)

        # Older tests in the suite replace asyncio.get_running_loop globally.
        with patch.object(asyncio, "get_running_loop", asyncio.events.get_running_loop):
            loop = asyncio.get_running_loop()
            transport, _ = await loop.create_datagram_endpoint(
                Peer, local_addr=("127.0.0.1", 0)
            )
            try:
                port = transport.get_extra_info("sockname")[1]
                reply = await asyncio.wait_for(
                    local._query_txt("127.0.0.1", DEVICE, port), 1
                )
            finally:
                transport.close()
        self.assertEqual(reply["seq"], "8")
        self.assertEqual(len(query_ids), 1)
