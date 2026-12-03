"""Periodic status checker for Hub devices."""

import asyncio
import logging
from collections.abc import Mapping

from .device import YoLinkDevice
from .message_listener import MessageListener

_LOGGER = logging.getLogger(__name__)
HUB_STATUS_POLL_INTERVAL_SECONDS = 300


class HubStatusChecker:
    """Check Hub status until stopped by the client."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None

    def start(
        self, devices: Mapping[str, YoLinkDevice], listener: MessageListener
    ) -> None:
        """Check the client's current device table on each interval."""
        self._task = asyncio.create_task(self._run(devices, listener))
        _LOGGER.debug(
            "Hub status polling started: interval=%ss",
            HUB_STATUS_POLL_INTERVAL_SECONDS,
        )

    async def stop(self) -> None:
        if self._task is not None:
            task = self._task
            self._task = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            _LOGGER.debug("Hub status polling stopped")

    async def _run(
        self, devices: Mapping[str, YoLinkDevice], listener: MessageListener
    ) -> None:
        while True:
            await asyncio.sleep(HUB_STATUS_POLL_INTERVAL_SECONDS)
            for device in list(devices.values()):
                if not device.is_hub:
                    continue
                _LOGGER.debug(
                    "Checking Hub status: device=%s type=%s", device.id, device.type
                )
                try:
                    response = await device.fetch_state()
                    state = response.data.get("state")
                    has_state = isinstance(state, dict)
                    if has_state:
                        listener.on_message(device, state)
                    _LOGGER.debug(
                        "Hub status check completed: device=%s has_state=%s",
                        device.id,
                        has_state,
                    )
                except Exception:
                    _LOGGER.exception("Failed to check Hub status: device=%s", device.id)
