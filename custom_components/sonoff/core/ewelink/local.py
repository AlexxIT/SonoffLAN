"""This registry can read data from LAN devices and send commands to them.
For non DIY devices data will be encrypted with devicekey. The registry cannot
decode such messages by itself because it does not manage the list of known
devices and their devicekey.
"""

import asyncio
import base64
import errno
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import socket

import aiohttp
from aiohttp import ContentTypeError
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from zeroconf import (
    DNSIncoming,
    DNSOutgoing,
    DNSQuestion,
    DNSText,
    ServiceInfo,
    ServiceStateChange,
    Zeroconf,
)
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .base import SIGNAL_CONNECTED, SIGNAL_UPDATE, XDevice, XRegistryBase

_LOGGER = logging.getLogger(__name__)
EWELINK_SERVICE = "_ewelink._tcp.local."
# Plain DNS values (RFC 1035), zeroconf only exposes them as private names
DNS_FLAGS_QUERY = 0x0000
DNS_TYPE_TXT = 16
DNS_CLASS_IN = 1


async def _query_txt(host: str, deviceid: str, port: int = 5353) -> dict:
    """Request a fresh TXT reply from this peer, without the discovery cache."""
    name = f"eWeLink_{deviceid}.{EWELINK_SERVICE}"
    txid = secrets.randbelow(65535) + 1
    query = DNSOutgoing(DNS_FLAGS_QUERY, False, txid)
    query.add_question(DNSQuestion(name, DNS_TYPE_TXT, DNS_CLASS_IN))
    loop = asyncio.get_running_loop()
    # An ephemeral source port requests a legacy unicast reply with our ID.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        await loop.sock_connect(sock, (str(ipaddress.IPv4Address(host)), port))
        await loop.sock_sendall(sock, query.packets()[0])
        while True:
            reply = DNSIncoming(await loop.sock_recv(sock, 65535))
            if not (reply.valid and reply.is_response() and reply.id == txid):
                continue
            # older zeroconf (0.47 in HA 2023.2) has a list here, newer a method
            answers = reply.answers
            if callable(answers):
                answers = answers()
            for record in answers:
                if not (
                    isinstance(record, DNSText)
                    and record.ttl > 0
                    and record.name.lower() == name.lower()
                ):
                    continue
                props = ServiceInfo(
                    EWELINK_SERVICE, name, properties=record.text
                ).properties
                if (
                    props.get(b"id") == deviceid.encode()
                    and props.get(b"encrypt") == b"true"
                ):
                    return {
                        k.decode(): v.decode()
                        for k, v in props.items()
                        if v is not None
                    }


def encrypt(payload: dict, devicekey: str):
    plaintext = json.dumps(payload["data"], separators=(",", ":")).encode("utf-8")
    key = hashlib.md5(devicekey.encode("utf-8")).digest()
    iv = os.urandom(16)

    padder = padding.PKCS7(128).padder()
    padded_data = padder.update(plaintext) + padder.finalize()

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded_data) + encryptor.finalize()

    payload["encrypt"] = True
    payload["data"] = base64.b64encode(ciphertext).decode("utf-8")
    payload["iv"] = base64.b64encode(iv).decode("utf-8")

    return payload


def decrypt(payload: dict, devicekey: str):
    ciphertext = base64.b64decode(payload["data"])
    key = hashlib.md5(devicekey.encode("utf-8")).digest()
    iv = base64.b64decode(payload["iv"])

    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded_data = decryptor.update(ciphertext) + decryptor.finalize()

    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded_data) + unpadder.finalize()


class XRegistryLocal(XRegistryBase):
    browser: AsyncServiceBrowser = None
    online: bool = False

    def start(self, zeroconf: Zeroconf):
        self.browser = AsyncServiceBrowser(
            zeroconf, "_ewelink._tcp.local.", [self._handler1]
        )
        self.online = True
        self.dispatcher_send(SIGNAL_CONNECTED)

    async def stop(self):
        if not self.online:
            return
        self.online = False
        await self.browser.async_cancel()

    def _handler1(
        self,
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ):
        """Step 1. Receive change event from zeroconf."""
        if state_change == ServiceStateChange.Removed:
            return
        # accept: eWeLink_1000xxxxxx and eWelink_1000xxxxxx (from uiid 104)
        # skip: ihost-1001xxxxxx, zbbridgeu-100xxxxxxx, zbbridgeu-100xxxxxxx-wlan0
        if not name.lower().startswith("ewelink"):
            return

        asyncio.create_task(self._handler2(zeroconf, service_type, name))

    async def _handler2(self, zeroconf: Zeroconf, service_type: str, name: str):
        """Step 2. Request additional info about add and update event from device."""
        deviceid = name[8:18]
        try:
            info = AsyncServiceInfo(service_type, name)

            # TXT is usually already in the cache from the announcement itself;
            # some S60TPF units never send an A record, so async_request() fails
            # https://github.com/AlexxIT/SonoffLAN/issues/1871
            info.load_from_cache(zeroconf)
            if not info.properties:
                await info.async_request(zeroconf, 3000)
                if not info.properties:
                    _LOGGER.debug(f"{deviceid} <= Local0 | Can't get zeroconf info")
                    return

            # support update with empty host and host without port
            for addr in info.addresses:
                # zeroconf lib should return IPv4, but better check anyway
                addr = ipaddress.IPv4Address(addr)
                host = f"{addr}:{info.port}" if info.port else str(addr)
                break
            else:
                if info.server and info.port:
                    host = f"{info.server}:{info.port}"
                else:
                    host = None

            data = {
                k.decode(): v.decode() if isinstance(v, bytes) else v
                for k, v in info.properties.items()
            }

            self._handler3(deviceid, host, data)

        except Exception as e:
            _LOGGER.debug(f"{deviceid} <= Local0 | Zeroconf error", exc_info=e)

    def _handler3(self, deviceid: str, host: str, data: dict):
        """Step 3. Process new data from device."""
        self.dispatcher_send(SIGNAL_UPDATE, self._service_message(deviceid, host, data))

    @staticmethod
    def _service_message(deviceid: str, host: str | None, data: dict) -> dict:
        raw = "".join([data[f"data{i}"] for i in range(1, 5, 1) if f"data{i}" in data])

        msg = {
            "deviceid": deviceid,
            "subdevid": data["id"],
            "localtype": data["type"],
            "seq": data.get("seq"),
        }

        if host:
            msg["host"] = host

        if data.get("encrypt") == "true":
            msg["data"] = raw
            msg["iv"] = data["iv"]
        elif raw:  # no data field from zbbridgeu
            msg["params"] = json.loads(raw)

        return msg

    async def _probe_state(self, device: XDevice, timeout: float) -> str:
        log = f"{device['deviceid']} => Local4 | {device.get('host')} | mDNS TXT"
        try:
            props = await asyncio.wait_for(
                _query_txt(device["host"].split(":")[0], device["deviceid"]),
                min(timeout, 2),
            )
            msg = self._service_message(device["deviceid"], None, props)
            params = self.decrypt_msg(msg, device["devicekey"])
            if not isinstance(params, dict) or not any(
                isinstance(channel, dict)
                and channel.get("outlet") == 0
                and channel.get("switch") in ("on", "off")
                for channel in params.get("switches", [])
            ):
                _LOGGER.debug(f"{log} !! No relay state in reply")
                return "error"
        except asyncio.TimeoutError:
            _LOGGER.debug(f"{log} !! Timeout")
            return "timeout"
        except (OSError, KeyError, TypeError, ValueError) as e:
            _LOGGER.debug(f"{log} !! Error: {e!r}")
            return "error"

        # Use the normal encrypted update path, including entity availability.
        self.dispatcher_send(SIGNAL_UPDATE, msg)
        return "online"

    async def send(
        self,
        device: XDevice,
        params: dict = None,
        command: str = None,
        sequence: str = None,
        timeout: int = 5,
        cre_retry_counter: int = 10,
    ):
        # known commands for DIY: switch, startup, pulse, sledonline
        # other commands: switch, switches, transmit, dimmable, light, fan

        if (
            not params
            and command in (None, "getState")
            and device.get("lan_state_probe") == "mdns"
            and device.get("productModel") == "WS01TPF-E"
        ):
            return await self._probe_state(device, timeout)

        # If the command is empty, we try to retrieve it from the parameters
        if command is None:
            # If the parameters are empty, use the dummy command
            # Even if the device doesn't support it, it will still respond in some way
            command = next(iter(params)) if params else "getState"

        payload = {
            "sequence": sequence or await self.sequence(),
            "deviceid": device["deviceid"],
            "selfApikey": "123",
            "data": params or {},
        }

        if "devicekey" in device:
            payload = encrypt(payload, device["devicekey"])

        host = device["host"]
        if ":" not in host:
            host += ":8081"  # default port, some devices may have another

        log = f"{device['deviceid']} => Local4 | {host} | {command} {params or {}}"

        try:
            # noinspection HttpUrlsUsage
            r = await self.session.post(
                f"http://{host}/zeroconf/{command}",
                json=payload,
                headers={"Connection": "close"},
                timeout=timeout,
            )

            try:
                resp: dict = await r.json()
                _LOGGER.debug(f"{log} <= {resp}")
                if resp["error"] == 0:
                    if "iv" in resp:
                        msg = {
                            "deviceid": device["deviceid"],
                            "localtype": device.get("localtype"),
                            "seq": resp["seq"],
                            "data": resp["data"],
                            "iv": resp["iv"],
                        }
                        if params and params.get("subDevId"):
                            msg["subdevid"] = params["subDevId"]
                        self.dispatcher_send(SIGNAL_UPDATE, msg)

                    return "online"

                elif command == "getState":
                    return "online"

                else:
                    return "error"

            except Exception as e:
                # some devices don't support getState command
                # https://github.com/AlexxIT/SonoffLAN/issues/1442
                # https://github.com/AlexxIT/SonoffLAN/issues/1907
                if command == "getState":
                    _LOGGER.debug(f"{log} <= OK, but: {e}")
                    return "online"

                _LOGGER.debug(f"{log} !! Error: {e}")
                return "error"

        except asyncio.TimeoutError:
            _LOGGER.debug(f"{log} !! Timeout {timeout}")
            return "timeout"

        except aiohttp.ClientConnectorError as e:
            _LOGGER.debug(f"{log} !! Can't connect: {e}")
            return "E#CON"

        except aiohttp.ClientOSError as e:
            if e.errno != errno.ECONNRESET:
                _LOGGER.debug(log, exc_info=e)
                return "E#COE"  # ClientOSError

            # This happens because the device's web server is not multi-threaded
            # and can only process one request at a time. Therefore, if the
            # device is busy processing another request, it will close the
            # connection for the new request and we will get this error.
            #
            # It appears that the device takes some time to process a new request
            # after the previous one was closed, which caused a locking approach
            # to not work across different devices. Simply retrying on this error
            # a few times seems to fortunately work reliably, so we'll do that.

            _LOGGER.debug(f"{log} !! ConnectionResetError")
            if cre_retry_counter > 0:
                await asyncio.sleep(0.1)
                return await self.send(
                    device, params, command, sequence, timeout, cre_retry_counter - 1
                )

            return "E#CRE"  # ConnectionResetError

        except (aiohttp.ServerDisconnectedError, asyncio.CancelledError) as e:
            _LOGGER.debug(log, exc_info=e)
            return "E#COS"

        except Exception as e:
            _LOGGER.error(log, exc_info=e)
            return "E#???"

    @staticmethod
    def decrypt_msg(msg: dict, devicekey: str = None) -> dict:
        # Fix Sonoff SPM-Main empty message {'seq': ***, 'data': '', 'iv': '***'}
        # Fix Sonoff ZbBridge-U without any message
        if not msg.get("data"):
            return {}

        data = decrypt(msg, devicekey)

        # Fix Sonoff RF Bridge sintax bug
        if data and data.startswith(b'{"rf'):
            data = data.replace(b'"="', b'":"')

        # Fix https://github.com/AlexxIT/SonoffLAN/issues/1160
        data = data.rstrip(b"\x02")

        return json.loads(data)
