"""YoLink device implementation."""

from __future__ import annotations

from math import log2
from typing import Any

from ..device import YoLinkDevice
from ..device_net_type import DeviceNetType


class YoLinkSmartRemoter(YoLinkDevice):
    """YoLink smart remote."""

    _supports_battery = True

    def get_net_type(self) -> DeviceNetType:
        """Return the device network class."""
        return DeviceNetType.A

    def is_online(self) -> bool:
        """Treat models without periodic check-ins as always online."""
        if self.model in ("YS3603", "YS3604", "YS3606", "YS3607"):
            return True
        return super().is_online()

    def _resolve_message(
        self, data: dict[str, Any] | None, event_type: str | None = None
    ) -> None:
        """Resolve this device's message in place."""
        if event_type is None:
            return
        if data is not None:
            btn_press_event = data.get("event")
            if btn_press_event is not None:
                if event_type == "Report":
                    data["event"] = None
                else:
                    key_mask = btn_press_event["keyMask"]
                    button_sequence = 0 if key_mask == 0 else (int(log2(key_mask)) + 1)
                    if self.model == "YS3605" and button_sequence > 0:
                        # The On/Off Fob has an on key and an off key per channel (A, B)
                        # but reports both keys of a channel with the same keyMask: on
                        # as "Press", off as "LongPress". It has no real long press
                        # (holding a key starts garage door opener pairing). Report each
                        # key as its own button: A on = 1, A off = 2, B on = 3, B off = 4.
                        is_off = btn_press_event.get("type") == "LongPress"
                        button_sequence = (button_sequence - 1) * 2 + (2 if is_off else 1)
                        data["event"]["type"] = "Press"
                    # replace with button sequence
                    data["event"]["keyMask"] = button_sequence
