"""YoLink device implementation."""

from ..client_request import ClientRequest
from ..device_feature import DeviceFeature
from ..model import BRDP
from .hub import YoLinkHub


class YoLinkSpeakerHub(YoLinkHub):
    """YoLink speaker hub."""

    _supported_features = frozenset({DeviceFeature.SPEAKER_HUB, DeviceFeature.VOLUME})

    async def set_volume(self, volume: float) -> BRDP:
        """Set the speaker's default volume."""
        return await self.call_device(ClientRequest("setOption", {"volume": volume}))

    async def play_audio(
        self,
        message: str,
        *,
        repeat: int = 0,
        volume: int | None = None,
        tone: str | None = None,
    ) -> BRDP:
        """Play a text message with optional playback settings."""
        params: dict[str, str | int] = {"message": message, "repeat": repeat}
        if volume is not None:
            params["volume"] = volume
        if tone is not None:
            params["tone"] = tone.capitalize()
        return await self.call_device(ClientRequest("playAudio", params))

    async def play_audio_url(
        self,
        url: str,
        *,
        repeat: int = 0,
        volume: int | None = None,
    ) -> BRDP:
        """Play an audio file that the hub downloads from a URL.

        The hub must be able to reach the URL. Keep it short: long URLs are cut off
        (seen at 131 characters), and the call still succeeds.
        """
        params: dict[str, str | int] = {"uri": url, "repeat": repeat}
        if volume is not None:
            params["volume"] = volume
        return await self.call_device(ClientRequest("playAudio", params))
