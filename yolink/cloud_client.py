"""YoLink home manager."""

from __future__ import annotations

import logging
from asyncio import Lock
from typing import Any

from .abstract_client import YoLinkClinet
from .auth_mgr import YoLinkAuthMgr
from .config import config
from .const import (
    ATTR_DEVICE_HUB,
    ATTR_DEVICE_TH_SENSOR_V2,
    ATTR_DEVICE_WATER_DEPTH_SENSOR,
)
from .device import YoLinkDevice, YoLinkDeviceMode
from .devices import create_device
from .endpoint import Endpoint, Endpoints
from .exception import (
    YoLinkApiCode,
    YoLinkClientError,
    YoLinkConfigError,
    YoLinkError,
)
from .http_client import YoLinkHttpClient

# from .hub_status_checker import HubStatusChecker
from .message_listener import MessageListener
from .model import BRDP
from .mqtt_client import YoLinkMqttClient

_LOGGER = logging.getLogger(__name__)

has_external_data_devices = [ATTR_DEVICE_WATER_DEPTH_SENSOR]


class YoLinkCloudClinet(YoLinkClinet):
    """YoLink home manager."""

    _UNSUPPORTED_TYPES = frozenset({ATTR_DEVICE_HUB, ATTR_DEVICE_TH_SENSOR_V2})

    def __init__(self, auth_mgr: YoLinkAuthMgr) -> None:
        """Init YoLink Home Manager."""
        if not auth_mgr:
            raise YoLinkConfigError("setup failed, auth_mgr is required!")
        self._auth_mgr = auth_mgr
        self._home_devices: dict[str, YoLinkDevice] = {}
        self._http_client = YoLinkHttpClient(auth_mgr)
        self._endpoints: dict[str, Endpoint] = {}
        self._mqtt_clients: dict[str, YoLinkMqttClient] = {}
        self._message_listener: MessageListener
        self._lifecycle_lock = Lock()
        # self._hub_status_checker = HubStatusChecker()

    async def async_setup(self, listener: MessageListener) -> None:
        """Init YoLink home."""
        if not listener:
            raise YoLinkConfigError("setup failed, message listener is required!")
        async with self._lifecycle_lock:
            await self._async_setup(listener)

    async def _async_setup(self, listener: MessageListener) -> None:
        """Initialize the home with lifecycle operations serialized."""
        endpoint = Endpoints.DEV if config.dev_enable else Endpoints.US
        _LOGGER.debug(
            "[Cloud] Starting setup: api_region=%s existing_mqtt_clients=%s",
            endpoint.value.name,
            len(self._mqtt_clients),
        )
        self._http_client = YoLinkHttpClient(self._auth_mgr)
        home_id: str = await self.async_get_home_id()
        # load home devices
        await self.async_load_home_devices()
        # await self._hub_status_checker.stop()
        await self._async_disconnect_mqtt_clients()
        # setup yolink mqtt connection
        self._message_listener = listener
        # setup yolink mqtt clients
        for endpoint in self._endpoints.values():
            endpoint_mqtt_client = YoLinkMqttClient(
                auth_manager=self._auth_mgr,
                endpoint=endpoint,
                broker_host=endpoint.mqtt_broker_host,
                broker_port=endpoint.mqtt_broker_port,
                devices=self._home_devices,
            )
            await endpoint_mqtt_client.connect(
                f"yl-home/{home_id}/+/report", self._message_listener
            )
            self._mqtt_clients[endpoint.name] = endpoint_mqtt_client
        # Hub status polling is temporarily disabled.
        # self._hub_status_checker.start(self._home_devices, listener)
        _LOGGER.info(
            "[Cloud] Setup complete: devices=%s mqtt_listeners_scheduled=%s regions=%s",
            len(self._home_devices),
            len(self._mqtt_clients),
            ",".join(self._mqtt_clients) or "none",
        )

    async def async_unload(self) -> None:
        """Unload YoLink home."""
        async with self._lifecycle_lock:
            # await self._hub_status_checker.stop()
            _LOGGER.info(
                "Unloading YoLink Client: mqtt_clients=%s", len(self._mqtt_clients)
            )
            await self._async_disconnect_mqtt_clients()
            self._home_devices = {}
            self._http_client = None  # type: ignore
            self._message_listener = None  # type: ignore
            _LOGGER.info("YoLink Client unloaded")

    async def _async_disconnect_mqtt_clients(self) -> None:
        """Stop MQTT listeners before removing their clients."""
        for name, client in list(self._mqtt_clients.items()):
            await client.disconnect()
            del self._mqtt_clients[name]

    async def async_get_home_info(self, **kwargs: Any) -> BRDP:
        """Get home general information."""
        return await self._http_client.execute(
            url=(Endpoints.DEV if config.dev_enable else Endpoints.US).value.url,
            bsdp={"method": "Home.getGeneralInfo"},
            **kwargs,
        )

    async def async_get_home_id(self) -> str:
        """Get the home identifier without setting up devices or MQTT."""
        response = await self.async_get_home_info()
        home_id = response.data.get("id") if isinstance(response.data, dict) else None
        if not isinstance(home_id, str) or not home_id:
            raise YoLinkClientError("invalid_response", "Invalid home ID")
        return home_id

    async def async_load_home_devices(self, **kwargs: Any) -> dict[str, YoLinkDevice]:
        """Load the cloud client's supported home devices."""
        response: BRDP = await self._http_client.execute(
            url=(Endpoints.DEV if config.dev_enable else Endpoints.US).value.url,
            bsdp={"method": "Home.getDeviceList"},
            **kwargs,
        )
        device_list = response.data["devices"]
        devices = [
            device
            for device_data in device_list
            if (
                device := create_device(
                    YoLinkDeviceMode(**device_data), self._http_client
                )
            )
            is not None
            and device.type not in self._UNSUPPORTED_TYPES
        ]
        await self._async_sync_eu_tokens(devices, **kwargs)
        loaded_devices: dict[str, YoLinkDevice] = {}
        for device in devices:
            if device.type in has_external_data_devices:
                await self._async_load_external_data(device)
            loaded_devices[device.id] = device

        self._home_devices.clear()
        self._home_devices.update(loaded_devices)
        self._endpoints = {
            device.endpoint.name: device.endpoint for device in loaded_devices.values()
        }

        _LOGGER.debug(
            "[Cloud] Loaded devices: returned=%s loaded=%s regions=%s",
            len(device_list),
            len(self._home_devices),
            ",".join(self._endpoints) or "none",
        )
        return self._home_devices

    async def _async_sync_eu_tokens(
        self, devices: list[YoLinkDevice], **kwargs: Any
    ) -> None:
        """Synchronize EU tokens, retaining original tokens when unavailable."""
        eu_devices = [
            device for device in devices if device.endpoint == Endpoints.EU.value
        ]
        if not eu_devices:
            return

        try:
            response = await self._http_client.execute(
                url=Endpoints.EU.value.url,
                bsdp={"method": "Home.getDeviceList"},
                **kwargs,
            )
            tokens = {}
            for item in response.data["devices"]:
                if not isinstance(item, dict):
                    _LOGGER.warning("Ignoring invalid EU device list entry")
                    continue
                device_id = item.get("deviceId")
                token = item.get("token")
                if (
                    not isinstance(device_id, str)
                    or not device_id
                    or not isinstance(token, str)
                    or not token
                ):
                    _LOGGER.warning(
                        "Ignoring EU device list entry with invalid ID or token"
                    )
                    continue
                tokens[device_id] = token
        except (YoLinkError, KeyError, TypeError, ValueError) as err:
            _LOGGER.warning(
                "Failed to sync EU device tokens; keeping existing tokens for %s devices: "
                "error=%s code=%s",
                len(eu_devices),
                type(err).__name__,
                getattr(err, "code", None),
            )
            return

        for device in eu_devices:
            if token := tokens.get(device.id):
                device.token = token
            else:
                _LOGGER.warning(
                    "EU token unavailable for device %s; keeping its original token",
                    device.id,
                )

    async def _async_load_external_data(self, device: YoLinkDevice) -> None:
        """Load settings needed to interpret device data."""
        try:
            response = await device.get_external_data()
            device.attrs = response.data.get("extData")
        except YoLinkError as err:
            if (
                isinstance(err, YoLinkClientError)
                and err.code == YoLinkApiCode.UNSUPPORTED_METHOD
            ):
                _LOGGER.debug(
                    "[%s] getExternalData is not supported: device=%s type=%s",
                    device.endpoint.name,
                    device.id,
                    device.type,
                )
                return
            if device.endpoint != Endpoints.EU.value:
                raise
            _LOGGER.warning(
                "[EU] Failed to load external data: device=%s type=%s error=%s code=%s",
                device.id,
                device.type,
                type(err).__name__,
                getattr(err, "code", None),
            )

    def get_devices(self) -> list[YoLinkDevice]:
        """Get home devices."""
        return list(self._home_devices.values())

    def get_device(self, device_id: str) -> YoLinkDevice | None:
        """Get home device via device id."""
        return self._home_devices.get(device_id)
