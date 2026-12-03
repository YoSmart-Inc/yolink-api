"""YoLink device implementation."""

from ..device import YoLinkDevice
from ..device_feature import DeviceFeature
from ..device_net_type import DeviceNetType


class YoLinkMotionSensor(YoLinkDevice):
    """YoLink motion sensor."""

    _supports_battery = True
    _supported_features = frozenset(
        {
            DeviceFeature.ESTIMATED_TEMPERATURE,
            DeviceFeature.MOTION,
        }
    )

    def get_net_type(self) -> DeviceNetType:
        """Return the device network class."""
        return DeviceNetType.E if self.model == "YS7884" else DeviceNetType.A
