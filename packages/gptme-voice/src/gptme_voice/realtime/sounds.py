"""Felt cues for local/browser (PCM16 LE) and Twilio (G.711 μ-law).

gptme's scripts/generate_sounds.py renders the same performances for both
products. Ship the small 8 kHz masters here, so installing an older gptme
or running on a machine without audio libraries cannot change the call.
"""

import audioop
import wave
from importlib.resources import files

SAMPLE_RATE = 8000

# Measured relative to full scale on PCM and after μ-law decoding. Pure
# tones at speech level can dominate a call, even when they don't clip.
DISPATCH_CUE_MAX_PEAK = 0.15
DISPATCH_CUE_MAX_RMS = 0.09
TIMEOUT_CUE_MAX_PEAK = 0.20
TIMEOUT_CUE_MAX_RMS = 0.13


def _load_pcm(name: str) -> bytes:
    asset = files(__package__) / "cues" / f"{name}.wav"
    with asset.open("rb") as stream, wave.open(stream, "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (
            SAMPLE_RATE,
            1,
            2,
        ):
            raise ValueError(f"Expected 8 kHz mono PCM16 for {name}")
        return wav.readframes(wav.getnframes())


PCM_CUES = {
    name: _load_pcm(name)
    for name in (
        "dispatch",
        "timeout",
        "cancel",
        "read",
        "camera",
        "action",
        "success",
        "error",
    )
}
MULAW_CUES = {name: audioop.lin2ulaw(pcm, 2) for name, pcm in PCM_CUES.items()}

# Named exports are also used by embedders.
DISPATCH_CUE_PCM, DISPATCH_CUE_MULAW = PCM_CUES["dispatch"], MULAW_CUES["dispatch"]
TIMEOUT_CUE_PCM, TIMEOUT_CUE_MULAW = PCM_CUES["timeout"], MULAW_CUES["timeout"]
CANCEL_CUE_PCM, CANCEL_CUE_MULAW = PCM_CUES["cancel"], MULAW_CUES["cancel"]
READ_CUE_PCM, READ_CUE_MULAW = PCM_CUES["read"], MULAW_CUES["read"]
CAMERA_CUE_PCM, CAMERA_CUE_MULAW = PCM_CUES["camera"], MULAW_CUES["camera"]
ACTION_CUE_PCM, ACTION_CUE_MULAW = PCM_CUES["action"], MULAW_CUES["action"]
SUCCESS_CUE_PCM, SUCCESS_CUE_MULAW = PCM_CUES["success"], MULAW_CUES["success"]
ERROR_CUE_PCM, ERROR_CUE_MULAW = PCM_CUES["error"], MULAW_CUES["error"]
