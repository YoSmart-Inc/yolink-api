"""SVR info."""

from dataclasses import dataclass
from enum import Enum


@dataclass(repr=True)
class Endpoint:
    """SVR endpoint."""

    name: str
    host: str
    url: str
    mqtt_broker_host: str
    mqtt_broker_port: int = 8003

    def __init__(self, name: str, host: str, url: str, mqtt_host: str, mqtt_port: int):
        """Init SVR Endpoint."""
        self.name = name
        self.host = host
        self.url = url
        self.mqtt_broker_host = mqtt_host
        self.mqtt_broker_port = mqtt_port


class Endpoints(Enum):
    """YoLink SVR Endpoints."""

    US: Endpoint = Endpoint(
        name="US",
        host="api.yosmart.com",
        url="https://api.yosmart.com/open/yolink/v2/api",
        mqtt_host="mqtt.api.yosmart.com",
        mqtt_port=8003,
    )
    EU: Endpoint = Endpoint(
        name="EU",
        host="api-eu.yosmart.com",
        url="https://api-eu.yosmart.com/open/yolink/v2/api",
        mqtt_host="api-eu.yosmart.com",
        mqtt_port=8003,
    )
    DEV: Endpoint = Endpoint(
        name="DEV",
        host="http://192.168.30.126:1081",
        url="http://192.168.30.126:1081/open/yolink/v2/api",
        mqtt_host="192.168.30.126",
        mqtt_port=8003,
    )
