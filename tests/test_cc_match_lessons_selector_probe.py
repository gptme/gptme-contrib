"""The opt-in selector must not make every emission import ``gptme.config`` (~90 ms)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK_PATH = (
    Path(__file__).parent.parent / "scripts" / "claude-code-hooks" / "match-lessons.py"
)

_PROBE = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("ml", sys.argv[1])
ml = importlib.util.module_from_spec(spec); sys.modules["ml"] = ml
spec.loader.exec_module(ml)
before = "gptme.config" in sys.modules
settings = ml._selector_settings()
print(json.dumps({"settings": settings, "config_loaded": "gptme.config" in sys.modules, "before": before}))
"""


def _run(tmp_path: Path, layers: dict[str, str]) -> dict:
    cfg = tmp_path / ".config" / "gptme"
    cfg.mkdir(parents=True)
    for name, text in layers.items():
        (cfg / name).write_text(text)
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(HOOK_PATH)],
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": "",
        },
        cwd=tmp_path,
        timeout=60,
    )
    out: dict = json.loads(result.stdout.strip().splitlines()[-1])
    return out


def test_no_selector_key_skips_gptme_config_import(tmp_path):
    out = _run(tmp_path, {"config.toml": '[env]\nFOO = "bar"\n'})
    assert out["before"] is False
    assert out["config_loaded"] is False
    assert out["settings"] == {}


def test_guards_only_config_still_loads_settings(tmp_path):
    # Measurement-only setup: the precision path reads GUARDS without a COMMAND.
    out = _run(tmp_path, {"config.toml": "[env]\nLESSONS_SELECTOR_GUARDS = 'a,b'\n"})
    assert out["settings"].get("LESSONS_SELECTOR_GUARDS") == "a,b"


@pytest.mark.parametrize(
    "layer", ["config.toml", "config.local.toml", "config.runtime.toml"]
)
def test_selector_key_in_any_layer_still_loads_settings(tmp_path, layer):
    layers = {"config.toml": "[env]\nFOO = 'bar'\n"}
    layers[layer] = "[env]\nLESSONS_SELECTOR_COMMAND = '[\"x\"]'\n"
    out = _run(tmp_path, layers)
    assert out["settings"].get("LESSONS_SELECTOR_COMMAND") == '["x"]'


@pytest.mark.parametrize(
    "toml",
    [
        '[env]\n"LESSONS\\u005fSELECTOR_COMMAND" = \'["x"]\'\n',
        '[env]\n"LESSONS\\U0000005fSELECTOR_COMMAND" = \'["x"]\'\n',
    ],
)
def test_toml_unicode_escaped_selector_key_still_loads_settings(tmp_path, toml):
    # tomlkit/tomllib decode those quoted keys to LESSONS_SELECTOR_COMMAND.
    # A literal byte scan of LESSONS_SELECTOR_ misses them and would skip the loader.
    out = _run(tmp_path, {"config.toml": toml})
    assert out["settings"].get("LESSONS_SELECTOR_COMMAND") == '["x"]'
    assert out["config_loaded"] is True


def test_missing_config_falls_through_to_loader(tmp_path):
    out = _run(tmp_path, {})  # no config.toml: loader keeps first-run behaviour
    assert out["config_loaded"] is True
    assert (tmp_path / ".config" / "gptme" / "config.toml").exists()
