"""Session configuration for the realtime clients.

Split out of ``openai_client`` so that module stays under the file-size limit;
``SessionConfig`` is the public per-session contract shared by the OpenAI and
xAI clients, so it lives on its own.
"""

from dataclasses import dataclass, field
from typing import Literal

_DEFAULT_INSTRUCTIONS = "You are a helpful assistant with access to tools via gptme."


@dataclass
class SessionConfig:
    """Configuration for OpenAI Realtime API session."""

    model: str = "gpt-realtime-2"
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None
    # Per-response output token cap (OpenAI GA ``max_output_tokens``). Covers
    # text output too (reasoning, tool-call arguments), which the gateway's
    # audio-byte budget does not see. None leaves the provider default ("inf").
    max_output_tokens: int | None = None
    # Input context bound after the instructions (OpenAI GA ``truncation``
    # ``token_limits.post_instructions``). None leaves ``truncation: auto``,
    # i.e. up to the model's whole context window per response.
    input_token_limit: int | None = None
    voice: str = "echo"
    output_speed: float | None = None
    instructions: str = ""
    initial_response_instructions: str = ""
    input_format: str = "pcm16"
    output_format: str = "pcm16"
    input_sample_rate: int = 24000
    output_sample_rate: int = 24000
    turn_detection: str = "server_vad"
    vad_threshold: float = 0.7
    vad_silence_duration_ms: int = 500
    vad_prefix_padding_ms: int = 300
    available_agents: list[str] = field(default_factory=list)
    # Extra function-tool schemas appended to the built-in tool set —
    # e.g. capability-gated body_* tools from gptme_voice.body.
    extra_tools: list[dict] = field(default_factory=list)
    exclusive_tools: list[dict] | None = None
    # When True, configure the OpenAI session to send/receive G.711 μ-law at
    # 8kHz directly. The Twilio bridge uses this to skip an otherwise-required
    # PCM16 ↔ μ-law and 8k ↔ 24k resampling round on the OpenAI branch.
    # Has no effect on the xAI/Grok client (Grok requires PCM).
    g711_passthrough: bool = False
    # Recorded in the call record's session block only; never sent to the
    # provider. Names the context blocks injected into ``instructions``.
    context_sources: list[str] = field(default_factory=list)
    # Model-directed turn-taking: VAD commits a turn without a reply
    # (``create_response: false``); the client asks the model out-of-band
    # whether to speak and requests the audio reply only on SPEAK, so "please
    # don't reply" is honoured before any reply starts.
    speech_gate: bool = False

    @property
    def effective_instructions(self) -> str:
        """The session instructions sent to the provider, including the default."""
        return self.instructions or _DEFAULT_INSTRUCTIONS

    @property
    def effective_initial_response_instructions(self) -> str:
        """The normalized startup-response instructions sent to the provider."""
        return self.initial_response_instructions.strip()

    def __post_init__(self) -> None:
        if self.g711_passthrough:
            self.input_format = "g711_ulaw"
            self.output_format = "g711_ulaw"
            self.input_sample_rate = 8000
            self.output_sample_rate = 8000
