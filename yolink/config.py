"""Runtime configuration for the YoLink library."""

from dataclasses import dataclass


@dataclass
class YoLinkConfig:
    """Library behavior options."""

    enable_message_conversion: bool = True
    dev_enable: bool = False


config = YoLinkConfig()
