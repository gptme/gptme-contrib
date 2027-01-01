#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "fastapi>=0.109.0",
#   "uvicorn>=0.27.0",
#   "click",
#   "gradio-client",
#   "kokoro>=0.9.0",
#   "kittentts",
#   "scipy",
#   "pip",
# ]
# [tool.uv]
# exclude-newer = "2025-06-01T00:00:00Z"
# exclude-newer-package = { kittentts = "2026-06-01T00:00:00Z" }
# ///
"""
Multi-backend TTS server supporting Kokoro and Chatterbox TTS.
Usage:
    ./tts_server.py --backend kokoro
    ./tts_server.py --backend chatterbox
    ./tts_server.py --backend kittentts
API Endpoints:
    GET /tts?text=Hello&voice=af_heart&speed=1.0 - Convert text to speech
    GET /health - Check server health and backend info
    GET /voices - List available voices
    GET /backends - List available backends
"""

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from textwrap import shorten
from typing import Literal

import click
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from starlette.middleware.cors import CORSMiddleware

# Setup logging
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

KITTENTTS_WHEEL_URL = (
    "https://github.com/KittenML/KittenTTS/releases/download/0.8.1/"
    "kittentts-0.8.1-py3-none-any.whl"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize backend on startup and teardown on shutdown."""
    global current_backend
    try:
        if backend_name == "kokoro":
            current_backend = TTSBackendLoader.load_kokoro_backend(
                lang_code=os.getenv("TTS_LANG", "a"),
                voice=os.getenv("TTS_VOICE", "af_heart"),
            )
        elif backend_name == "chatterbox":
            current_backend = TTSBackendLoader.load_chatterbox_backend(
                voice_sample_dir=os.getenv("TTS_VOICE_DIR"),
                voice=os.getenv("TTS_VOICE"),
            )
        elif backend_name == "kittentts":
            current_backend = TTSBackendLoader.load_kittentts_backend(
                model=os.getenv("TTS_MODEL", "KittenML/kitten-tts-micro-0.8"),
                voice=os.getenv("TTS_VOICE", "Jasper"),
            )
        else:
            raise ValueError(f"Unknown backend: {backend_name}")
        log.info(f"Successfully initialized {backend_name} backend")
    except Exception as e:
        log.error(f"Failed to initialize backend: {e}")
        raise
    yield
    # Cleanup backend on shutdown
    if current_backend is not None:
        try:
            current_backend.close()
            log.info(f"Cleaned up {backend_name} backend")
        except Exception as e:
            log.error(f"Error during backend cleanup: {e}")
        finally:
            current_backend = None


# Initialize FastAPI app
app = FastAPI(title="Multi-Backend TTS Server", lifespan=lifespan)
# Global variables
current_backend = None
backend_name = "kokoro"  # Default backend


class TTSBackendLoader:
    """Dynamic backend loader for TTS backends."""

    @staticmethod
    def load_kokoro_backend(lang_code: str = "a", voice: str = "af_heart"):
        """Load and initialize Kokoro TTS backend."""
        try:
            # Import the module
            sys.path.insert(0, str(Path(__file__).parent))
            from tts_kokoro import KokoroTTSBackend  # fmt: skip

            backend = KokoroTTSBackend(lang_code=lang_code, voice=voice)
            backend.initialize(voice)
            return backend
        except ImportError as e:
            raise ImportError(
                f"Failed to import Kokoro backend: {e}. Install dependencies with: pip install kokoro scipy soundfile numpy"
            ) from e
        except Exception as e:
            raise RuntimeError(f"Failed to initialize Kokoro backend: {e}") from e

    @staticmethod
    def load_chatterbox_backend(
        voice_sample_dir: str | None = None, voice: str | None = None
    ):
        """Load and initialize Chatterbox TTS backend."""
        try:
            # Import the module
            sys.path.insert(0, str(Path(__file__).parent))
            from tts_chatterbox import ChatterboxTTSBackend  # fmt: skip

            backend = ChatterboxTTSBackend(voice_sample_dir=voice_sample_dir)
            backend.initialize(voice)
            return backend
        except ImportError as e:
            raise ImportError(
                f"Failed to import Chatterbox backend: {e}. Install dependencies with: pip install gradio-client"
            ) from e
        except Exception as e:
            raise RuntimeError(f"Failed to initialize Chatterbox backend: {e}") from e

    @staticmethod
    def load_kittentts_backend(
        model: str = "KittenML/kitten-tts-micro-0.8", voice: str = "Jasper"
    ):
        """Load and initialize KittenTTS backend."""
        try:
            sys.path.insert(0, str(Path(__file__).parent))
            from tts_kittentts import KittenTTSBackend  # fmt: skip

            backend = KittenTTSBackend(model=model, voice=voice)
            backend.initialize()
            return backend
        except ImportError as e:
            raise ImportError(
                f"Failed to import KittenTTS backend: {e}. "
                f"Install KittenTTS: pip install {KITTENTTS_WHEEL_URL}. "
                "Also install: pip install soundfile numpy scipy"
            ) from e
        except Exception as e:
            raise RuntimeError(f"Failed to initialize KittenTTS backend: {e}") from e

    @staticmethod
    def get_available_backends() -> list[str]:
        """Get list of available backends."""
        backends = []
        # Check if Kokoro is available
        if find_spec("kokoro"):
            backends.append("kokoro")
        # Check if KittenTTS is available (pip package must be installed)
        if find_spec("kittentts"):
            backends.append("kittentts")
        # Check if Chatterbox is available
        if os.getenv("GRADIO_SRC", "").count("/") > 1:
            # Not using HF_TOKEN for local dev versions
            if not os.getenv("HF_TOKEN"):
                log.info("Using local Gradio source for Chatterbox backend")
                os.environ.setdefault("HF_TOKEN", "local-dev")
        if os.getenv("HF_TOKEN"):
            if find_spec("gradio_client"):
                log.info("Chatterbox backend is available")
                backends.append("chatterbox")
        return backends


def get_backend():
    """Get the current backend instance."""
    global current_backend
    if current_backend is None:
        raise HTTPException(status_code=500, detail="Backend not initialized")
    return current_backend


@app.get("/")
async def root():
    """Root endpoint with server information."""
    return {
        "message": "Multi-Backend TTS Server",
        "backend": backend_name,
        "endpoints": {
            "tts": "/tts?text=Hello&voice=af_heart&speed=1.0",
            "health": "/health",
            "voices": "/voices",
            "backends": "/backends",
        },
    }


@app.get("/health")
async def health():
    """Health check endpoint with backend information."""
    backend = get_backend()
    try:
        backend_info = backend.get_info()
        return {"status": "healthy", "backend": backend_name, **backend_info}
    except Exception as e:
        log.error(f"Health check failed: {e}")
        raise HTTPException(
            status_code=500, detail=f"Backend health check failed: {e}"
        ) from e


@app.get("/voices")
async def list_voices():
    """List available voices for the current backend."""
    backend = get_backend()
    try:
        if hasattr(backend, "list_voices"):
            voices = backend.list_voices()
        else:
            voices = []
        return {"backend": backend_name, "voices": voices, "count": len(voices)}
    except Exception as e:
        log.error(f"Failed to list voices: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to list voices: {e}"
        ) from e


@app.get("/backends")
async def list_backends():
    """List available TTS backends."""
    try:
        available = TTSBackendLoader.get_available_backends()
        return {
            "current": backend_name,
            "available": available,
            "descriptions": {
                "kokoro": "Local neural TTS with multiple languages and voices",
                "chatterbox": "Cloud-based TTS with voice cloning capabilities",
                "kittentts": "Ultra-lightweight ONNX TTS with 25-80MB models",
            },
        }
    except Exception as e:
        log.error(f"Failed to list backends: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to list backends: {e}"
        ) from e


@app.get("/tts")
async def text_to_speech(
    text: str,
    voice: str | None = None,
    speed: float = 1.0,
    # Chatterbox-specific parameters
    exaggeration: float = 0.5,
    temperature: float = 0.8,
    seed: int = 0,
    cfgw: float = 0.5,
) -> StreamingResponse:
    """Convert text to speech and return audio stream."""
    backend = get_backend()
    if not text.strip():
        raise HTTPException(status_code=400, detail="Text parameter cannot be empty")
    # Note: server accepts 0–3.0; the gptme plugin client enforces 0.5–2.0 for
    # typical voice quality. The wider server range allows direct API use with
    # experimental speeds outside the plugin's recommended range.
    if speed <= 0 or speed > 3.0:
        raise HTTPException(
            status_code=400, detail="Speed must be greater than 0 and at most 3.0"
        )
    try:
        log.info(
            f"Generating audio: {shorten(text, 50, placeholder='...')} (backend: {backend_name})"
        )
        # Prepare synthesis parameters based on backend
        if backend_name in {"kokoro", "kittentts"}:
            audio_buffer = await asyncio.to_thread(
                backend.synthesize, text=text, voice=voice, speed=speed
            )
        elif backend_name == "chatterbox":
            audio_buffer = await asyncio.to_thread(
                backend.synthesize,
                text=text,
                voice=voice,
                speed=speed,
                exaggeration=exaggeration,
                temperature=temperature,
                seed=seed,
                cfgw=cfgw,
            )
        else:
            raise HTTPException(
                status_code=500, detail=f"Unknown backend: {backend_name}"
            )
        # Save audio to outputs directory with timestamp
        timestamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[
            :-3
        ]  # Remove last 3 digits of microseconds
        outputs_dir = Path("outputs")
        outputs_dir.mkdir(exist_ok=True)
        output_path = outputs_dir / f"{timestamp}.wav"
        # Save audio buffer to file
        audio_data = audio_buffer.getvalue()
        with open(output_path, "wb") as f:
            f.write(audio_data)
        log.info(f"Saved audio to {output_path}")
        # Reset buffer position for streaming
        audio_buffer.seek(0)
        return StreamingResponse(
            audio_buffer,
            media_type="audio/wav",
            headers={"Content-Disposition": 'attachment; filename="speech.wav"'},
        )
    except ValueError as e:
        log.error(f"Invalid input: {e}")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        log.error(f"Failed to generate speech: {e}")
        raise HTTPException(
            status_code=500, detail=f"Speech generation failed: {e}"
        ) from e


@click.command()
@click.option("--port", default=8765, help="Port to run the server on")
@click.option("--host", default="127.0.0.1", help="Host to run the server on")
@click.option(
    "--backend",
    type=click.Choice(["kokoro", "chatterbox", "kittentts"]),
    default="kokoro",
    help="TTS backend to use",
)
@click.option("--voice", help="Default voice to use")
@click.option(
    "--lang",
    default="a",
    help="Language code for Kokoro (a=American English, b=British English, etc)",
)
@click.option("--voice-dir", help="Directory containing voice samples for Chatterbox")
@click.option("--list-voices", is_flag=True, help="List available voices and exit")
@click.option("--list-backends", is_flag=True, help="List available backends and exit")
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose logging")
@click.option(
    "--cors-origin",
    envvar="TTS_CORS_ORIGIN",
    default=None,
    help=(
        "CORS origin(s) to allow, comma separated (or TTS_CORS_ORIGIN). "
        "For the hosted web UI, use https://chat.gptme.org. "
        "Use '*' to allow all origins."
    ),
)
def main(
    port: int,
    host: str,
    backend: Literal["kokoro", "chatterbox", "kittentts"],
    voice: str | None,
    lang: str,
    voice_dir: str | None,
    list_voices: bool,
    list_backends: bool,
    verbose: bool,
    cors_origin: str | None = None,
):
    """Run the multi-backend TTS server."""
    global backend_name, current_backend
    if verbose:
        logging.getLogger().setLevel(logging.DEBUG)
    backend_name = backend
    # Set environment variables for backend configuration
    if voice:
        os.environ["TTS_VOICE"] = voice
    if lang:
        os.environ["TTS_LANG"] = lang
    if voice_dir:
        os.environ["TTS_VOICE_DIR"] = voice_dir
    if list_backends:
        available = TTSBackendLoader.get_available_backends()
        click.echo("Available TTS backends:")
        for b in available:
            click.echo(f"  - {b}")
        if not available:
            click.echo(
                "  No backends available. Install dependencies for kokoro, chatterbox, or kittentts."
            )
        return
    if list_voices:
        try:
            # Initialize the specified backend temporarily
            if backend == "kokoro":
                temp_backend = TTSBackendLoader.load_kokoro_backend(
                    lang, voice or "af_heart"
                )
            elif backend == "chatterbox":
                temp_backend = TTSBackendLoader.load_chatterbox_backend(
                    voice_dir, voice
                )
            elif backend == "kittentts":
                temp_backend = TTSBackendLoader.load_kittentts_backend(
                    model=os.getenv("TTS_MODEL", "KittenML/kitten-tts-micro-0.8"),
                    voice=voice or "Jasper",
                )
            else:
                click.echo(f"Unknown backend: {backend}", err=True)
                sys.exit(1)
            voices = temp_backend.list_voices()
            click.echo(f"Available voices for {backend}:")
            for v in voices:
                click.echo(f"  - {v}")
            return
        except Exception as e:
            click.echo(f"Error listing voices: {e}", err=True)
            sys.exit(1)
        finally:
            try:
                temp_backend.close()
            except NameError:
                pass
            except Exception:
                pass
    # Check if the selected backend is available
    available_backends = TTSBackendLoader.get_available_backends()
    if backend not in available_backends:
        click.echo(f"Backend '{backend}' is not available.", err=True)
        click.echo(f"Available backends: {available_backends}", err=True)
        if backend == "kokoro":
            click.echo(
                "Install Kokoro dependencies: pip install kokoro scipy soundfile numpy",
                err=True,
            )
        elif backend == "chatterbox":
            click.echo(
                "Install Chatterbox dependencies: pip install gradio-client", err=True
            )
            click.echo("Set HF_TOKEN environment variable", err=True)
        elif backend == "kittentts":
            click.echo(
                f"Install KittenTTS: pip install {KITTENTTS_WHEEL_URL}",
                err=True,
            )
            click.echo(
                "Also install: pip install soundfile numpy scipy",
                err=True,
            )
        sys.exit(1)
    log.info(f"Starting TTS server on {host}:{port}")
    log.info(f"Using backend: {backend}")
    if voice:
        log.info(f"Default voice: {voice}")
    if backend == "kokoro":
        log.info(f"Language: {lang}")
    if backend == "kittentts":
        log.info(f"Model: {os.getenv('TTS_MODEL', 'KittenML/kitten-tts-micro-0.8')}")
    if voice_dir:
        log.info(f"Voice directory: {voice_dir}")
    server_app = app
    origins = [
        origin.strip() for origin in (cors_origin or "").split(",") if origin.strip()
    ]
    if origins:
        server_app = CORSMiddleware(app, allow_origins=origins, allow_methods=["GET"])
    uvicorn.run(server_app, host=host, port=port)


if __name__ == "__main__":
    main()
