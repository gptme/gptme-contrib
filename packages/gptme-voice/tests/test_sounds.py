"""Level and structure regression tests for the voice audio cues.

Guards against cue gain creeping back to a level that dominates speech: the
original 0.45 amplitude was reported as "very loud" on a real call
(Erik, 2026-08-31). ``sounds.py`` carries the enforced peak/RMS ceilings.
"""

import audioop
import cmath
import itertools
import math
import struct

import pytest
from gptme_voice.realtime import sounds

SAMPLE_RATE = sounds.SAMPLE_RATE

# Cues must stay above this floor so a future "fix" cannot silence them.
_MIN_AUDIBLE_RMS = 0.02
_PHONE_BANDS = range(300, 3400, 200)


def _peak(pcm: bytes) -> float:
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    return float(max(abs(s) for s in samples)) / 32767.0


def _rms(pcm: bytes) -> float:
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    return math.sqrt(sum(s * s for s in samples) / len(samples)) / 32767.0


def _speech_reference_pcm(
    peak: float = 0.7, duration_s: float = 1.0, f0: float = 120.0
) -> bytes:
    """Deterministic broadband voiced-speech proxy at a representative TTS level.

    A harmonic stack under a formant envelope with 4 Hz syllabic amplitude
    modulation. Not a recording, but a stable stand-in for the speech the cue
    shares the transport with. Peak 0.7 ≈ a loud TTS turn, which is the
    loudest speech the cue is expected to sit under.
    """
    n = int(SAMPLE_RATE * duration_s)
    formants = ((700.0, 1.0, 120.0), (1220.0, 0.6, 150.0), (2600.0, 0.35, 200.0))
    raw: list[float] = []
    for i in range(n):
        t = i / SAMPLE_RATE
        env = 0.6 + 0.4 * math.sin(2 * math.pi * 4.0 * t)
        value = 0.0
        for k in range(1, 41):
            freq = f0 * k
            if freq >= SAMPLE_RATE / 2:
                break
            gain = sum(g / (1 + ((freq - fc) / bw) ** 2) for fc, g, bw in formants)
            value += gain * math.sin(2 * math.pi * freq * t)
        raw.append(value * env)
    norm = max(abs(x) for x in raw)
    return struct.pack(f"<{n}h", *[int(32767 * peak * x / norm) for x in raw])


class TestDispatchCueLevel:
    def test_pcm_peak_and_rms_within_ceiling(self) -> None:
        assert _peak(sounds.DISPATCH_CUE_PCM) <= sounds.DISPATCH_CUE_MAX_PEAK
        assert _rms(sounds.DISPATCH_CUE_PCM) <= sounds.DISPATCH_CUE_MAX_RMS

    def test_mulaw_transport_within_ceiling(self) -> None:
        decoded = audioop.ulaw2lin(sounds.DISPATCH_CUE_MULAW, 2)
        assert _peak(decoded) <= sounds.DISPATCH_CUE_MAX_PEAK
        assert _rms(decoded) <= sounds.DISPATCH_CUE_MAX_RMS

    def test_quieter_than_speech_reference(self) -> None:
        speech_rms = _rms(_speech_reference_pcm())
        assert _rms(sounds.DISPATCH_CUE_PCM) < speech_rms

    def test_remains_audible(self) -> None:
        assert _rms(sounds.DISPATCH_CUE_PCM) >= _MIN_AUDIBLE_RMS

    def test_two_tone_structure_preserved(self) -> None:
        """The cue is still the rising two-tone blip, not silence or noise."""
        pcm = sounds.DISPATCH_CUE_PCM
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        mid = len(samples) // 2
        # A ~30 ms silent gap separates the two 80 ms tones near the midpoint.
        gap = samples[mid - 100 : mid + 100]
        assert max(abs(s) for s in gap) < _peak(pcm) * 32767 * 0.35


class TestTimeoutCueLevel:
    def test_pcm_peak_and_rms_within_ceiling(self) -> None:
        assert _peak(sounds.TIMEOUT_CUE_PCM) <= sounds.TIMEOUT_CUE_MAX_PEAK
        assert _rms(sounds.TIMEOUT_CUE_PCM) <= sounds.TIMEOUT_CUE_MAX_RMS

    def test_mulaw_transport_within_ceiling(self) -> None:
        decoded = audioop.ulaw2lin(sounds.TIMEOUT_CUE_MULAW, 2)
        assert _peak(decoded) <= sounds.TIMEOUT_CUE_MAX_PEAK
        assert _rms(decoded) <= sounds.TIMEOUT_CUE_MAX_RMS

    def test_quieter_than_speech_reference(self) -> None:
        speech_rms = _rms(_speech_reference_pcm())
        assert _rms(sounds.TIMEOUT_CUE_PCM) < speech_rms

    def test_remains_audible(self) -> None:
        assert _rms(sounds.TIMEOUT_CUE_PCM) >= _MIN_AUDIBLE_RMS


def test_pcm_cues_mapping_matches_named_cues() -> None:
    assert sounds.PCM_CUES["dispatch"] == sounds.DISPATCH_CUE_PCM
    assert sounds.PCM_CUES["timeout"] == sounds.TIMEOUT_CUE_PCM


def test_cancel_cue_is_short_quiet_and_distinct() -> None:
    pcm = sounds.CANCEL_CUE_PCM
    assert 0 < len(pcm) / (SAMPLE_RATE * 2) <= 0.18
    assert pcm not in (sounds.DISPATCH_CUE_PCM, sounds.TIMEOUT_CUE_PCM)
    assert sounds.PCM_CUES["cancel"] == pcm
    for audio in (pcm, audioop.ulaw2lin(sounds.CANCEL_CUE_MULAW, 2)):
        assert _peak(audio) <= sounds.DISPATCH_CUE_MAX_PEAK
        assert _MIN_AUDIBLE_RMS <= _rms(audio) <= sounds.DISPATCH_CUE_MAX_RMS
    # A falling pair distinguishes deliberate cancellation from rising activity.
    first = struct.unpack("<560h", pcm[:1120])
    second = struct.unpack("<560h", pcm[-1120:])

    def crossings(samples):
        return sum(a <= 0 < b for a, b in zip(samples, samples[1:]))

    assert crossings(first) > crossings(second)


def test_read_cue_is_short_quiet_and_distinct_from_dispatch() -> None:
    # 2026-12-14 caller: the file-read sound was "the same sound effect" as
    # subagent startup; reads now get a soft rustle, not the rising tone pair.
    pcm = sounds.READ_CUE_PCM
    assert pcm not in (
        sounds.DISPATCH_CUE_PCM,
        sounds.TIMEOUT_CUE_PCM,
        sounds.CANCEL_CUE_PCM,
    )
    assert sounds.PCM_CUES["read"] == pcm
    for audio in (pcm, audioop.ulaw2lin(sounds.READ_CUE_MULAW, 2)):
        assert _peak(audio) <= sounds.DISPATCH_CUE_MAX_PEAK
        assert _MIN_AUDIBLE_RMS <= _rms(audio) <= sounds.DISPATCH_CUE_MAX_RMS


@pytest.mark.parametrize("name", sorted(sounds.PCM_CUES))
def test_voice_assets_and_wire_format(name: str) -> None:
    pcm = sounds.PCM_CUES[name]
    mulaw = sounds.MULAW_CUES[name]
    assert pcm == getattr(sounds, f"{name.upper()}_CUE_PCM") == sounds._load_pcm(name)
    assert mulaw == getattr(sounds, f"{name.upper()}_CUE_MULAW")
    assert mulaw == audioop.lin2ulaw(pcm, 2)
    bounds = (0.34, 0.45) if name == "read" else (0.08, 0.25)
    assert bounds[0] <= len(mulaw) / SAMPLE_RATE <= bounds[1]
    assert len(pcm) == 2 * len(mulaw)
    for audio in (pcm, audioop.ulaw2lin(mulaw, 2)):
        assert audio[:2] == audio[-2:] == b"\0\0"
        assert _peak(audio) <= sounds.DISPATCH_CUE_MAX_PEAK
        assert _MIN_AUDIBLE_RMS <= _rms(audio) <= 0.05


def _phone_profile(mulaw: bytes) -> list[float]:
    """Fraction of energy in each time/frequency cell heard on a phone.

    Use 20 ms frames and coarse 200 Hz bands. Ignore phase, absolute gain
    and energy outside 300–3400 Hz, which can't reliably distinguish cues.
    """
    samples = struct.unpack(f"<{len(mulaw)}h", audioop.ulaw2lin(mulaw, 2))
    frame_size = SAMPLE_RATE // 50
    cells = []
    for start in range(0, len(samples), frame_size):
        frame = samples[start : start + frame_size]
        for band in _PHONE_BANDS:
            energy = 0.0
            for hz in range(band, min(band + 200, 3400), 50):
                step = cmath.exp(-2j * math.pi * hz / SAMPLE_RATE)
                value = 0j
                for sample in frame:
                    value = sample + step * value
                energy += abs(value) ** 2
            cells.append(energy)
    total = sum(cells)
    # One side of the real signal's spectrum. Even the rustle must survive.
    assert 2 * total / frame_size > 0.8 * sum(x * x for x in samples)
    return [cell / total for cell in cells]


def test_read_rustle_is_soft_after_phone_encoding() -> None:
    # The raspy version put 26% of its phone-band energy above 1.5 kHz
    # and 85% there in the first 40 ms. Check the paper edge separately
    # so a longer, darker sweep can't mask a scratchy attack.
    def upper_fraction(mulaw: bytes) -> float:
        return sum(
            energy
            for band, energy in zip(
                itertools.cycle(_PHONE_BANDS), _phone_profile(mulaw)
            )
            if band >= 1500
        )

    read = sounds.READ_CUE_MULAW
    assert upper_fraction(read) < 0.08
    assert upper_fraction(read[: SAMPLE_RATE * 40 // 1000]) < 0.20


def test_camera_release_and_return_survive_phone_encoding() -> None:
    pcm = audioop.ulaw2lin(sounds.CAMERA_CUE_MULAW, 2)

    def level(start_ms: int, end_ms: int) -> float:
        stride = 2 * SAMPLE_RATE // 1000
        return _rms(pcm[start_ms * stride : end_ms * stride])

    # A short release, quiet exposure, then the curtain and mirror return.
    release = level(0, 45)
    assert level(45, 75) < 0.25 * release
    assert min(release, level(75, 120), level(120, 180)) >= _MIN_AUDIBLE_RMS


def test_distinct_after_phone_encoding() -> None:
    profiles = {name: _phone_profile(data) for name, data in sounds.MULAW_CUES.items()}
    for a, b in itertools.combinations(profiles, 2):
        overlap = sum(min(x, y) for x, y in zip(profiles[a], profiles[b]))
        # A camera look and a subagent start must both stand out from a read.
        pair = {a, b}
        limit = 0.20 if pair in ({"read", "dispatch"}, {"read", "camera"}) else 0.65
        assert overlap < limit, (a, b, overlap)
