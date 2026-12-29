from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCHEMA = SKILL_ROOT / "presentation.schema.json"
DEMO = SKILL_ROOT / "examples" / "agentic-presentation-demo.json"

sys.path.insert(0, str(SKILL_ROOT))

import generate_presentation_html as generator  # noqa: E402


def _sample_deck() -> dict:
    return {
        "title": "Example",
        "metadata": {
            "author": "Example Author",
            "date": "2026-08-13",
            "theme": {"accent": "#0F766E", "secondary": "#C2410C"},
        },
        "slides": [
            {
                "id": "intro",
                "type": "title-slide",
                "title": "Example",
                "subtitle": "A tiny deck",
                "animations": [{"type": "fade-in", "duration": 300}],
            },
            {
                "id": "content",
                "type": "content",
                "title": "What matters",
                "body": "Structured input, deterministic output.",
                "bullets": ["Validates first", "Renders offline"],
                "animations": [{"type": "slide-in", "target": "body"}],
            },
            {
                "id": "code",
                "type": "code-reveal",
                "title": "Code reveal",
                "language": "python",
                "code": "print('hello')\nprint('world')",
                "animations": [{"type": "line-reveal", "target": "code"}],
            },
        ],
    }


def test_schema_accepts_sample_and_demo_decks():
    # Rendering needs only the stdlib; the schema tests need jsonschema.
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text())

    jsonschema.validate(_sample_deck(), schema)
    jsonschema.validate(json.loads(DEMO.read_text()), schema)


def test_schema_rejects_code_reveal_without_code():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text())
    deck = _sample_deck()
    del deck["slides"][2]["code"]

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(deck, schema)


def test_render_html_is_self_contained_and_escapes_content():
    deck = _sample_deck()
    deck["slides"][1]["body"] = "<script>alert(1)</script>"

    html = generator.render_html(deck)

    assert "<!DOCTYPE html>" in html
    assert "stylesheet" not in html
    assert "https://cdn" not in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "function showSlide" in html


def test_render_html_includes_three_mvp_animation_primitives():
    html = generator.render_html(_sample_deck())

    assert "animate-fade-in" in html
    assert "animate-slide-in" in html
    assert "animate-line-reveal" in html
    assert "requestAnimationFrame" in html
    assert "data-animations=" in html


def test_generator_writes_single_file_under_500kb(tmp_path: Path):
    input_path = tmp_path / "deck.json"
    output_path = tmp_path / "deck.html"
    input_path.write_text(json.dumps(_sample_deck()), encoding="utf-8")

    assert (
        generator.main([str(input_path), "-o", str(output_path), "--max-kb", "500"])
        == 0
    )

    output = output_path.read_text(encoding="utf-8")
    assert output_path.stat().st_size < 500 * 1024
    assert "<style>" in output
    assert "<script>" in output
    assert output.count('<section class="slide') == 3


def test_generator_keeps_twenty_slide_deck_under_500kb(tmp_path: Path):
    deck = _sample_deck()
    content_slide = deck["slides"][1]
    deck["slides"] = [
        {
            **content_slide,
            "id": f"slide-{index:02d}",
            "title": f"Slide {index:02d}",
        }
        for index in range(20)
    ]
    input_path = tmp_path / "twenty.json"
    output_path = tmp_path / "twenty.html"
    input_path.write_text(json.dumps(deck), encoding="utf-8")

    assert (
        generator.main([str(input_path), "-o", str(output_path), "--max-kb", "500"])
        == 0
    )

    assert output_path.stat().st_size < 500 * 1024


def test_animation_target_is_not_interpolated_into_javascript():
    deck = _sample_deck()
    deck["slides"][1]["animations"][0]["target"] = 'body"];alert(1)//'

    html = generator.render_html(deck)

    assert 'slide.querySelector(`[data-role="${target}"]`)' not in html
    assert "CSS.escape(target)" in html


@pytest.mark.parametrize(
    ("slide_type", "field", "value", "message"),
    [
        ("image", "image", "not-an-object", "image must be an object"),
        ("gallery", "images", "not-an-array", "images must be an array"),
        ("gallery", "images", ["not-an-object"], "image 1 must be an object"),
    ],
)
def test_validate_presentation_rejects_malformed_images(
    slide_type: str, field: str, value: object, message: str
):
    deck = _sample_deck()
    deck["slides"][1] = {
        "id": "media",
        "type": slide_type,
        "title": "Media",
        field: value,
    }

    with pytest.raises(ValueError, match=message):
        generator.validate_presentation(deck)


@pytest.mark.parametrize(
    "src",
    [
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
    ],
)
def test_validate_image_rejects_unsafe_src_scheme(src: str):
    deck = _sample_deck()
    deck["slides"][1] = {
        "id": "media",
        "type": "image",
        "title": "Media",
        "image": {"src": src, "alt": ""},
    }
    with pytest.raises(ValueError, match="unsafe scheme"):
        generator.validate_presentation(deck)


def test_validate_image_allows_safe_src_schemes():
    deck = _sample_deck()
    for src in (
        "https://example.com/img.png",
        "http://example.com/img.png",
        "/img.png",
        "./img.png",
    ):
        deck["slides"][1] = {
            "id": "media",
            "type": "image",
            "title": "Media",
            "image": {"src": src, "alt": ""},
        }
        generator.validate_presentation(deck)  # must not raise


def test_validate_presentation_rejects_duplicate_slide_ids():
    deck = _sample_deck()
    deck["slides"][1]["id"] = "intro"

    with pytest.raises(ValueError, match="duplicate slide id"):
        generator.validate_presentation(deck)


def test_validate_presentation_rejects_non_object_deck():
    with pytest.raises(ValueError, match="presentation must be an object"):
        generator.validate_presentation([])


def test_validate_presentation_rejects_unsafe_theme_color():
    deck = _sample_deck()
    deck["metadata"]["theme"]["accent"] = "red; } body { display: none"

    with pytest.raises(ValueError, match="theme accent must be a six-digit hex color"):
        generator.validate_presentation(deck)


def test_content_body_and_bullets_have_distinct_animation_targets():
    html = generator.render_html(_sample_deck())

    assert html.count('data-role="body"') == 1
    assert 'data-role="bullets"' in html


def test_runtime_animation_types_match_schema():
    schema = json.loads(SCHEMA.read_text())
    schema_types = set(schema["definitions"]["animation"]["properties"]["type"]["enum"])

    assert generator.SUPPORTED_ANIMATION_TYPES == schema_types


def test_animation_timing_preserves_zero_values():
    javascript = generator._javascript()

    assert "animation.duration ?? 450" in javascript
    assert "animation.delay ?? 0" in javascript
    assert "animation.stagger ?? 80" in javascript


def test_keyboard_navigation_prevents_button_default_click():
    javascript = generator._javascript()

    assert javascript.count("event.preventDefault();") == 3


def test_live_wrapper_defaults_to_durable_index_html():
    source = (SKILL_ROOT / "present.py").read_text()

    assert 'output = args.output or Path("index.html")' in source
    assert "mkdtemp" not in source


def test_empty_animations_list_produces_no_animation():
    deck = _sample_deck()
    deck["slides"][0]["animations"] = []

    html = generator.render_html(deck)

    payload_start = html.index("data-animations='") + len("data-animations='")
    payload_end = html.index("'", payload_start)

    raw = html[payload_start:payload_end]
    # The attribute value is HTML-escaped; unescape to get the JSON
    import html as html_module

    animations = json.loads(html_module.unescape(raw))
    assert animations == [], f"expected empty animations, got {animations!r}"


def test_validate_presentation_rejects_invalid_slide_id():
    deck = _sample_deck()
    deck["slides"][0]["id"] = "bad id!"  # space and ! not in pattern

    with pytest.raises(ValueError, match="must match"):
        generator.validate_presentation(deck)


def test_validate_presentation_accepts_valid_slide_id_patterns():
    for valid_id in ("a", "slide-01", "MySlide_2", "A1"):
        deck = _sample_deck()
        deck["slides"][0]["id"] = valid_id
        generator.validate_presentation(deck)  # must not raise


def test_validate_presentation_rejects_non_list_animations():
    # animations: null or a non-list value must raise a clear ValueError,
    # not an unhandled TypeError from iterating over None/int.
    for bad_value in (None, 5, "fade-in", {"type": "fade-in"}):
        deck = _sample_deck()
        deck["slides"][0]["animations"] = bad_value
        if bad_value is None:
            # null is allowed (treated as absent); validate must not crash
            generator.validate_presentation(deck)
        else:
            with pytest.raises(ValueError, match="animations must be an array"):
                generator.validate_presentation(deck)


def test_validate_presentation_rejects_non_list_bullets():
    # bullets: 5 or a dict must raise a clear ValueError during validation,
    # not a TypeError crash inside _render_body_and_bullets.
    for bad_value in (5, "bullet text", {"item": "x"}):
        deck = _sample_deck()
        # Use the content slide (index 1) which supports bullets
        deck["slides"][1]["bullets"] = bad_value
        with pytest.raises(ValueError, match="bullets must be an array"):
            generator.validate_presentation(deck)


def _cat_deck(code: object = "print('hello')", body: object = "Explanation.") -> dict:
    """Return a minimal deck whose last slide is a code-and-text slide."""
    deck = _sample_deck()
    deck["slides"][2] = {
        "id": "cat",
        "type": "code-and-text",
        "title": "Side by side",
        "code": code,
        "body": body,
    }
    return deck


def test_validate_presentation_rejects_non_string_code_fields():
    # code-reveal: code must be a string, not a number or dict.
    for reveal_bad in (123, {"lines": ["a", "b"]}, None):
        deck = _sample_deck()
        deck["slides"][2]["code"] = reveal_bad  # slide 2 is code-reveal
        with pytest.raises(ValueError, match="requires code as a string"):
            generator.validate_presentation(deck)

    # code-and-text: valid baseline must not raise.
    generator.validate_presentation(_cat_deck())

    # code-and-text: non-string code must raise.
    for cat_bad_code in (42, None, ["line1"]):
        with pytest.raises(ValueError, match="requires body and code as strings"):
            generator.validate_presentation(_cat_deck(code=cat_bad_code))

    # code-and-text: non-string body must raise.
    for cat_bad_body in (42, None, {"text": "x"}):
        with pytest.raises(ValueError, match="requires body and code as strings"):
            generator.validate_presentation(_cat_deck(body=cat_bad_body))


def test_validate_presentation_rejects_non_integer_animation_timing():
    # duration, delay, stagger must be non-negative integers per the schema.
    for field in ("duration", "delay", "stagger"):
        for bad_val in ("1; } body { display: none; }", -1, 1.5, [450]):
            deck = _sample_deck()
            deck["slides"][0]["animations"][0][field] = bad_val
            with pytest.raises(
                ValueError, match=f"{field} must be a non-negative integer"
            ):
                generator.validate_presentation(deck)

    # Zero is allowed (explicit immediate animation).
    deck = _sample_deck()
    deck["slides"][0]["animations"][0]["duration"] = 0
    generator.validate_presentation(deck)  # must not raise


def _build(tmp_path: Path, deck: dict, *options: str) -> str:
    """Render *deck* from deck/deck.json to another folder, as the command does."""
    (tmp_path / "deck").mkdir(exist_ok=True)
    source = tmp_path / "deck" / "deck.json"
    source.write_text(json.dumps(deck), encoding="utf-8")
    output = tmp_path / "out" / "deck.html"
    assert generator.main([str(source), "-o", str(output), *options]) == 0
    return output.read_text(encoding="utf-8")


def _image_deck(*sources: str) -> dict:
    images = [{"src": src, "alt": "x"} for src in sources]
    return {
        "title": "Images",
        "slides": [
            {"id": "one", "type": "image", "title": "One", "image": images[0]},
            {"id": "all", "type": "gallery", "title": "All", "images": images[1:]},
        ],
    }


def test_local_images_are_embedded_from_the_folder_of_the_deck(tmp_path: Path):
    (tmp_path / "deck").mkdir()
    (tmp_path / "deck" / "a.png").write_bytes(b"image a")
    (tmp_path / "deck" / "my chart.SVG").write_bytes(b"image b")

    output = _build(tmp_path, _image_deck("a.png", "my%20chart.SVG", "my chart.SVG"))

    assert output.count('src="data:image/png;base64,aW1hZ2UgYQ=="') == 1
    assert output.count('src="data:image/svg+xml;base64,aW1hZ2UgYg=="') == 2


def test_web_images_missing_images_and_other_files_are_not_embedded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    (tmp_path / "deck").mkdir()
    (tmp_path / "deck" / "notes.txt").write_text("private")
    sources = ("https://example.com/a.png", "//example.com/b.png", "gone.png")

    output = _build(tmp_path, _image_deck(*sources, "notes.txt"))

    assert "data:" not in output
    for src in (*sources, "notes.txt"):
        assert f'src="{src}"' in output
    warnings = capsys.readouterr().err.splitlines()
    assert [line.rpartition(" ")[2] for line in warnings] == ["gone.png", "notes.txt"]


def test_images_outside_the_folder_of_the_deck_are_not_embedded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    (tmp_path / "deck").mkdir()
    private = tmp_path / "private.png"
    private.write_bytes(b"private")
    (tmp_path / "deck" / "link.png").symlink_to(private)
    sources = (str(private), "../private.png", "%2e%2e/private.png", "link.png")

    output = _build(tmp_path, _image_deck(*sources))

    assert "data:" not in output
    assert len(capsys.readouterr().err.splitlines()) == len(sources)


def test_an_unreadable_image_does_not_stop_the_deck(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    (tmp_path / "deck").mkdir()
    (tmp_path / "deck" / "a.png").write_bytes(b"x")

    def refuse(path: Path) -> bytes:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(Path, "read_bytes", refuse)

    assert 'src="a.png"' in _build(tmp_path, _image_deck("a.png"))
    assert "a.png" in capsys.readouterr().err


def test_embedded_images_do_not_count_towards_the_size_limit(tmp_path: Path):
    (tmp_path / "deck").mkdir()
    (tmp_path / "deck" / "a.png").write_bytes(b"x" * 100_000)

    output = _build(tmp_path, _image_deck("a.png"), "--max-kb", "50")

    assert len(output) > 100_000


def test_code_lines_have_no_newline_between_them():
    # <pre> shows a newline between two block-level spans as an empty line.
    rendered = generator._render_code({"code": "a = 1\n\nb = 2"})

    assert "</span>\n<span" not in rendered
    assert rendered.count("\n</span>") == 3


def test_bullets_are_revealed_one_after_another():
    rendered = generator._render_body_and_bullets({"bullets": ["a", "b", "c"]})

    assert [f"--line-index: {i}" in rendered for i in range(4)] == [True] * 3 + [False]


def test_a_slide_longer_than_the_screen_scrolls():
    slide_css = generator._css(generator.DEFAULT_THEME).split(".slide {")[1]

    assert "overflow-y: auto" in slide_css.split("}")[0]


@pytest.mark.parametrize("text", [None, '{"title": ', '{"title": "x"}'])
def test_unusable_input_is_reported_without_a_traceback(
    tmp_path: Path, text: str | None
):
    source = tmp_path / "deck.json"
    if text is not None:
        source.write_text(text)

    with pytest.raises(SystemExit) as error:
        generator.main([str(source), "-o", str(tmp_path / "out.html")])

    assert str(error.value).startswith(f"cannot read {source}: ")
    assert not (tmp_path / "out.html").exists()
