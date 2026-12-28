#!/usr/bin/env python3
"""
Local testing mode for voice interface.

Allows testing the real-time voice interface without Twilio by using
the microphone and speaker directly.
"""

import asyncio
import audioop
import base64
import json
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Add parent to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    import pyaudio

    PYAUDIO_AVAILABLE = True
except ImportError:
    PYAUDIO_AVAILABLE = False
    print("Warning: pyaudio not available. Install with: pip install pyaudio")

import click
import websockets

# Same as in local_caller.py, not imported: this file also runs as a plain script.
MAX_CLIENT_CONTEXT_CHARS = 500


def _with_context(server_url: str, context: str) -> str:
    """Add a note for the agent to the server URL."""
    parts = urlsplit(server_url)
    query = [
        *parse_qsl(parts.query, keep_blank_values=True),
        ("context", context[:MAX_CLIENT_CONTEXT_CHARS]),
    ]
    return urlunsplit(parts._replace(query=urlencode(query)))


class LocalVoiceTest:
    """
    Local test client for voice interface.

    Connects to the voice server via WebSocket and streams audio
    from microphone to speaker.

    Feedback loop prevention: mic input is suppressed while audio is
    playing and for a short cooldown after, to prevent speaker output
    from being picked up by the mic. This means you can't interrupt
    mid-sentence — use headphones if you need that.
    """

    SAMPLE_RATE = 24000
    CHUNK_SIZE = 1024
    CHANNELS = 1
    # How long after playback ends to keep mic muted (seconds)
    PLAYBACK_COOLDOWN = 0.5

    def __init__(self, server_url: str = "ws://localhost:8080/local"):
        self.server_url = server_url
        self.running = False
        self._playing = False
        self._play_ended_at: float = 0.0

        if PYAUDIO_AVAILABLE:
            self.audio = pyaudio.PyAudio()
        else:
            self.audio = None

    async def run(self):
        """Run the local voice test."""
        if not self.audio:
            print("Error: pyaudio not available")
            return

        print(f"Connecting to {self.server_url}...")
        print("Speak into your microphone. Press Ctrl+C to exit.\n")

        self.running = True

        try:
            async with websockets.connect(self.server_url) as ws:
                # Start audio tasks
                send_task = asyncio.create_task(self._send_audio(ws))
                receive_task = asyncio.create_task(self._receive_audio(ws))

                # Wait for either task to complete
                done, pending = await asyncio.wait(
                    [send_task, receive_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # Stop the other direction and collect both results, so a
                # closed connection isn't reported as an unhandled exception.
                for task in pending:
                    task.cancel()
                results = await asyncio.gather(*done, *pending, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception) and not isinstance(
                        result, websockets.ConnectionClosedOK
                    ):
                        raise result
                print("Call ended.")

        except Exception as e:
            print(f"Error: {e}")
        finally:
            self.running = False

    def _is_mic_muted(self) -> bool:
        """Check if mic should be muted (playing or in cooldown)."""
        if self._playing:
            return True
        if time.monotonic() - self._play_ended_at < self.PLAYBACK_COOLDOWN:
            return True
        return False

    async def _send_audio(self, ws):
        """Send audio from microphone to server."""
        stream = self.audio.open(
            format=pyaudio.paInt16,
            channels=self.CHANNELS,
            rate=self.SAMPLE_RATE,
            input=True,
            frames_per_buffer=self.CHUNK_SIZE,
        )

        try:
            while self.running:
                # Read audio chunk (always read to keep buffer drained)
                audio_data = stream.read(self.CHUNK_SIZE, exception_on_overflow=False)

                # Only send when not playing back to prevent feedback loops
                if not self._is_mic_muted():
                    message = {
                        "type": "audio",
                        "audio": base64.b64encode(audio_data).decode("utf-8"),
                    }
                    await ws.send(json.dumps(message))

                # Small delay to prevent overwhelming
                await asyncio.sleep(0.01)

        except asyncio.CancelledError:
            pass
        finally:
            stream.stop_stream()
            stream.close()

    async def _receive_audio(self, ws):
        """Receive audio from server and play to speaker."""
        stream = self.audio.open(
            format=pyaudio.paInt16,
            channels=self.CHANNELS,
            rate=self.SAMPLE_RATE,
            output=True,
            frames_per_buffer=self.CHUNK_SIZE,
        )

        try:
            while self.running:
                # Receive message
                message = await ws.recv()
                data = json.loads(message)

                if data.get("type") == "audio":
                    # Decode and play
                    audio_b64 = data.get("audio", "")
                    if audio_b64:
                        self._playing = True
                        audio_data = base64.b64decode(audio_b64)
                        stream.write(audio_data)
                elif data.get("type") == "sound_cue":
                    audio_b64 = data.get("audio", "")
                    if audio_b64:
                        # Cues are complete PCM16 clips, usually 8 kHz. Writing
                        # these directly to the speech stream plays at 3x speed.
                        pcm = base64.b64decode(audio_b64)
                        rate = data.get("sample_rate", self.SAMPLE_RATE)
                        if rate == 8000:
                            pcm, _ = audioop.ratecv(
                                pcm, 2, self.CHANNELS, 8000, self.SAMPLE_RATE, None
                            )
                        elif rate != self.SAMPLE_RATE:
                            continue
                        was_playing = self._playing
                        self._playing = True
                        try:
                            stream.write(pcm)
                        finally:
                            self._playing = was_playing
                            if not was_playing:
                                self._play_ended_at = time.monotonic()
                elif data.get("type") == "audio_end":
                    self._playing = False
                    self._play_ended_at = time.monotonic()

        except asyncio.CancelledError:
            pass
        finally:
            stream.stop_stream()
            stream.close()

    def cleanup(self):
        """Clean up audio resources."""
        if self.audio:
            self.audio.terminate()


@click.command()
@click.option(
    "--server", default="ws://localhost:8080/local", help="Server WebSocket URL"
)
@click.option(
    "--context",
    help="A short note for the agent before the call starts, for example where "
    "you are calling from. Nothing is sent without it.",
)
def main(server: str, context: str | None):
    """Local voice interface test client."""
    test = LocalVoiceTest(
        server_url=_with_context(server, context) if context else server
    )

    async def _run():
        try:
            await test.run()
        except KeyboardInterrupt:
            print("\nExiting...")
        finally:
            test.cleanup()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
