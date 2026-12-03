"""YoLink device implementation."""

from ..device import YoLinkDevice
from ..device_feature import DeviceFeature
from ..device_net_type import DeviceNetType


# YS7914, YS7984, YS7986
class YoLinkMultiCapsLeakSensor(YoLinkDevice):
    """YoLink multi-capability leak sensor."""

    _supports_battery = True
    _supported_features = frozenset(
        {
            DeviceFeature.TEMPERATURE,
            DeviceFeature.LEAK,
        }
    )

    def supported_features(self) -> frozenset[DeviceFeature]:
        """Return the measurements available on this model."""
        features = super().supported_features()
        if self.model in ("YS7914", "YS7984"):
            features |= {DeviceFeature.HUMIDITY}
        return features

    def get_net_type(self) -> DeviceNetType:
        """Return the device network class."""
        return DeviceNetType.A if self.model == "YS7914" else DeviceNetType.E
