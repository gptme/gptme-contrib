#!/usr/bin/env python3
"""Generate a self-contained HTML slide deck from presentation JSON."""

from __future__ import annotations

import argparse
import base64
import html
import json
import re
import sys
import urllib.parse
from pathlib import Path
from typing import Any, cast

SUPPORTED_SLIDE_TYPES = {
    "title-slide",
    "content",
    "code-reveal",
    "code-and-text",
    "image",
    "gallery",
}
SUPPORTED_ANIMATION_TYPES = {
    "fade-in",
    "slide-in",
    "line-reveal",
    "zoom",
    "spin",
}
DEFAULT_THEME = {
    "background": "#111418",
    "surface": "#F7F4EF",
    "foreground": "#14171A",
    "muted": "#5E6872",
    "accent": "#0F766E",
    "secondary": "#C2410C",
}


def load_presentation(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    validate_presentation(data)
    return cast(dict[str, Any], data)


def validate_presentation(deck: Any) -> None:
    if not isinstance(deck, dict):
        raise ValueError("presentation must be an object")
    if not isinstance(deck.get("title"), str) or not deck["title"].strip():
        raise ValueError("presentation must include a non-empty title")

    metadata = deck.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("presentation metadata must be an object")
    theme = metadata.get("theme", {})
    if not isinstance(theme, dict):
        raise ValueError("presentation theme must be an object")
    for name, value in theme.items():
        if name in DEFAULT_THEME and (
            not isinstance(value, str)
            or re.fullmatch(r"#[0-9A-Fa-f]{6}", value) is None
        ):
            raise ValueError(f"theme {name} must be a six-digit hex color")

    slides = deck.get("slides")
    if not isinstance(slides, list) or not slides:
        raise ValueError("presentation must include at least one slide")

    seen_ids: set[str] = set()
    for index, slide in enumerate(slides, start=1):
        if not isinstance(slide, dict):
            raise ValueError(f"slide {index} must be an object")
        slide_id = slide.get("id")
        if not isinstance(slide_id, str) or not slide_id:
            raise ValueError(f"slide {index} must include id")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slide_id):
            raise ValueError(
                f"slide {index} id {slide_id!r} must match ^[A-Za-z0-9][A-Za-z0-9_-]*$"
            )
        if slide_id in seen_ids:
            raise ValueError(f"duplicate slide id: {slide_id}")
        seen_ids.add(slide_id)

        slide_type = slide.get("type")
        if slide_type not in SUPPORTED_SLIDE_TYPES:
            raise ValueError(f"unsupported slide type for {slide_id}: {slide_type}")
        if not isinstance(slide.get("title"), str) or not slide["title"].strip():
            raise ValueError(f"slide {slide_id} must include title")
        if slide_type == "code-reveal" and not isinstance(slide.get("code"), str):
            raise ValueError(
                f"slide {slide_id} of type code-reveal requires code as a string"
            )
        if slide_type == "code-and-text" and (
            not isinstance(slide.get("code"), str)
            or not isinstance(slide.get("body"), str)
        ):
            raise ValueError(
                f"slide {slide_id} of type code-and-text requires body and code as strings"
            )
        if slide_type in ("content", "code-and-text"):
            bullets = slide.get("bullets")
            if bullets is not None and not isinstance(bullets, list):
                raise ValueError(f"slide {slide_id} bullets must be an array")
        if slide_type == "image":
            _validate_image(slide.get("image"), f"slide {slide_id} image")
        if slide_type == "gallery":
            images = slide.get("images")
            if not isinstance(images, list):
                raise ValueError(f"slide {slide_id} images must be an array")
            for image_index, image in enumerate(images, start=1):
                _validate_image(image, f"slide {slide_id} image {image_index}")

        anims = slide.get("animations")
        if anims is not None and not isinstance(anims, list):
            raise ValueError(f"slide {slide_id} animations must be an array")
        for animation in anims or []:
            animation_type = (
                animation.get("type") if isinstance(animation, dict) else None
            )
            if animation_type not in SUPPORTED_ANIMATION_TYPES:
                raise ValueError(
                    f"slide {slide_id} has unsupported animation: {animation_type}"
                )
            for field in ("duration", "delay", "stagger"):
                if field in animation and (
                    not isinstance(animation[field], int) or animation[field] < 0
                ):
                    raise ValueError(
                        f"slide {slide_id} animation {field} must be a non-negative integer"
                    )


def render_html(deck: dict[str, Any]) -> str:
    theme = _theme(deck)
    title = _escape(deck["title"])
    metadata = deck.get("metadata", {})
    author = _escape(metadata.get("author", ""))
    date = _escape(metadata.get("date", ""))
    slides = deck["slides"]
    rendered_slides = "\n".join(
        _render_slide(slide, index, len(slides)) for index, slide in enumerate(slides)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <style>
{_css(theme)}
  </style>
</head>
<body>
  <main class="deck" data-slide-count="{len(slides)}">
{rendered_slides}
  </main>
  <nav class="controls" aria-label="Presentation controls">
    <button type="button" class="icon-button" id="prev" aria-label="Previous slide">‹</button>
    <output id="counter" aria-live="polite">1 / {len(slides)}</output>
    <button type="button" class="icon-button" id="next" aria-label="Next slide">›</button>
  </nav>
  <footer class="meta">{author}{" · " if author and date else ""}{date}</footer>
  <script>
{_javascript()}
  </script>
</body>
</html>
"""


def _theme(deck: dict[str, Any]) -> dict[str, str]:
    metadata = deck.get("metadata", {})
    custom = metadata.get("theme", {}) if isinstance(metadata, dict) else {}
    return {**DEFAULT_THEME, **{k: v for k, v in custom.items() if k in DEFAULT_THEME}}


def _render_slide(slide: dict[str, Any], index: int, total: int) -> str:
    slide_type = slide["type"]
    title = _escape(slide["title"])
    subtitle = _escape(slide.get("subtitle", ""))
    active_class = " active" if index == 0 else ""
    animations = _animation_payload(slide)
    content = _render_slide_content(slide)

    return f"""    <section class="slide slide-{slide_type}{active_class}" id="{_attr(slide["id"])}" data-index="{index}" data-animations='{animations}' aria-label="Slide {index + 1} of {total}">
      <div class="slide-inner">
        <p class="kicker">{index + 1:02d} / {total:02d}</p>
        <h1 data-role="title">{title}</h1>
        {f'<p class="subtitle" data-role="subtitle">{subtitle}</p>' if subtitle else ""}
        {content}
      </div>
    </section>"""


def _render_slide_content(slide: dict[str, Any]) -> str:
    slide_type = slide["type"]
    if slide_type == "title-slide":
        return ""
    if slide_type == "content":
        return _render_body_and_bullets(slide)
    if slide_type == "code-reveal":
        return _render_code(slide)
    if slide_type == "code-and-text":
        return f"""<div class="split">
          <div>{_render_body_and_bullets(slide)}</div>
          {_render_code(slide)}
        </div>"""
    if slide_type == "image":
        return _render_image(slide["image"])
    if slide_type == "gallery":
        return _render_gallery(slide.get("images", []))
    raise ValueError(f"unsupported slide type: {slide_type}")


def _render_body_and_bullets(slide: dict[str, Any]) -> str:
    body = _escape(slide.get("body", ""))
    bullets = slide.get("bullets", [])
    bullet_html = ""
    if bullets:
        items = "\n".join(
            f'            <li class="reveal-line" style="--line-index: {index}">{_escape(item)}</li>'
            for index, item in enumerate(bullets)
        )
        bullet_html = f"""          <ul class="bullets" data-role="bullets">
{items}
          </ul>"""
    body_html = f'<p class="body" data-role="body">{body}</p>' if body else ""
    return f"""{body_html}
{bullet_html}"""


def _render_code(slide: dict[str, Any]) -> str:
    language = _escape(slide.get("language", "text"))
    lines = str(slide.get("code", "")).splitlines() or [""]
    # The newline goes inside the span: between two block-level spans, <pre> would
    # show it as an extra empty line.
    rendered = "".join(
        f'<span class="code-line reveal-line" style="--line-index: {index}">{_escape(line)}\n</span>'
        for index, line in enumerate(lines)
    )
    return f"""<figure class="code-panel" data-role="code">
          <figcaption>{language}</figcaption>
          <pre><code>{rendered}</code></pre>
        </figure>"""


def _render_image(image: dict[str, Any]) -> str:
    caption = _escape(image.get("caption", ""))
    return f"""<figure class="image-panel" data-role="image">
          <img src="{_attr(image["src"])}" alt="{_attr(image.get("alt", ""))}">
          {f"<figcaption>{caption}</figcaption>" if caption else ""}
        </figure>"""


def _render_gallery(images: list[dict[str, Any]]) -> str:
    rendered = "\n".join(_render_image(image) for image in images)
    return f'<div class="gallery" data-role="gallery">\n{rendered}\n        </div>'


def _animation_payload(slide: dict[str, Any]) -> str:
    anims = slide.get("animations")
    animations = anims if anims is not None else [{"type": "fade-in", "duration": 350}]
    return _attr(json.dumps(animations, separators=(",", ":")))


def _css(theme: dict[str, str]) -> str:
    return f"""    :root {{
      --background: {theme["background"]};
      --surface: {theme["surface"]};
      --foreground: {theme["foreground"]};
      --muted: {theme["muted"]};
      --accent: {theme["accent"]};
      --secondary: {theme["secondary"]};
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      overflow: hidden;
      background: var(--background);
      color: var(--foreground);
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      letter-spacing: 0;
    }}
    .deck {{ min-height: 100vh; position: relative; }}
    .slide {{
      display: none;
      height: 100vh;
      overflow-y: auto;
      padding: clamp(1.5rem, 4vw, 4rem);
      padding-bottom: 5.25rem;
    }}
    .slide.active {{ display: flex; }}
    .slide-inner {{
      flex: 0 0 auto;
      width: min(1080px, 100%);
      height: max-content;
      margin: auto;
      min-height: min(680px, calc(100vh - 9.25rem));
      display: grid;
      align-content: center;
      gap: 1.25rem;
      padding: clamp(1.25rem, 4vw, 3rem);
      background: var(--surface);
      border: 1px solid color-mix(in srgb, var(--foreground) 14%, transparent);
      border-radius: 8px;
      box-shadow: 0 24px 80px rgba(0, 0, 0, 0.28);
    }}
    .kicker {{
      margin: 0;
      color: var(--accent);
      font-size: 0.8rem;
      font-weight: 700;
      text-transform: uppercase;
    }}
    h1 {{
      margin: 0;
      max-width: 14ch;
      font-size: clamp(2.8rem, 8vw, 5.8rem);
      line-height: 0.98;
      letter-spacing: 0;
    }}
    .slide-content h1, .slide-code-reveal h1, .slide-code-and-text h1,
    .slide-image h1, .slide-gallery h1 {{
      font-size: clamp(2rem, 5vw, 4rem);
      max-width: 18ch;
    }}
    .subtitle, .body {{
      max-width: 70ch;
      margin: 0;
      color: var(--muted);
      font-size: clamp(1.05rem, 2.4vw, 1.55rem);
      line-height: 1.5;
    }}
    .bullets {{
      display: grid;
      gap: 0.7rem;
      margin: 0;
      padding-left: 1.4rem;
      color: var(--foreground);
      font-size: clamp(1rem, 2vw, 1.35rem);
      line-height: 1.45;
    }}
    .split {{
      display: grid;
      grid-template-columns: minmax(0, 0.9fr) minmax(280px, 1.1fr);
      gap: clamp(1rem, 4vw, 2.5rem);
      align-items: start;
    }}
    .code-panel {{
      margin: 0;
      width: 100%;
      overflow: hidden;
      border-radius: 8px;
      background: #15191E;
      color: #F3F5F7;
      border: 1px solid rgba(255, 255, 255, 0.12);
    }}
    .code-panel figcaption {{
      padding: 0.7rem 1rem;
      color: #A7B0BA;
      border-bottom: 1px solid rgba(255, 255, 255, 0.1);
      font-size: 0.82rem;
    }}
    pre {{
      margin: 0;
      padding: 1rem;
      overflow: auto;
      font: 0.95rem/1.55 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }}
    .code-line {{ display: block; white-space: pre; }}
    .image-panel {{ margin: 0; }}
    .image-panel img {{
      display: block;
      width: 100%;
      max-height: 58vh;
      object-fit: contain;
      border-radius: 8px;
    }}
    figcaption {{ color: var(--muted); margin-top: 0.5rem; }}
    .gallery {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 1rem;
    }}
    .controls {{
      position: fixed;
      left: 50%;
      bottom: 1.5rem;
      display: flex;
      align-items: center;
      gap: 0.75rem;
      padding: 0.35rem;
      border-radius: 999px;
      background: var(--background);
      transform: translateX(-50%);
      color: var(--surface);
    }}
    .icon-button {{
      width: 2.5rem;
      height: 2.5rem;
      border: 1px solid rgba(255, 255, 255, 0.35);
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.12);
      color: var(--surface);
      font-size: 1.5rem;
      cursor: pointer;
    }}
    .icon-button:focus-visible {{ outline: 3px solid var(--secondary); }}
    #counter {{
      min-width: 4.5rem;
      text-align: center;
      font-variant-numeric: tabular-nums;
    }}
    .meta {{
      position: fixed;
      right: 1.5rem;
      bottom: 1.9rem;
      color: rgba(255, 255, 255, 0.62);
      font-size: 0.82rem;
    }}
    .animate-fade-in {{ opacity: 0; }}
    .animate-fade-in.is-visible {{
      opacity: 1;
      transition: opacity var(--duration, 450ms) ease var(--delay, 0ms);
    }}
    .animate-slide-in {{ opacity: 0; transform: translateY(1rem); }}
    .animate-slide-in.is-visible {{
      opacity: 1;
      transform: translateY(0);
      transition:
        opacity var(--duration, 450ms) ease var(--delay, 0ms),
        transform var(--duration, 450ms) ease var(--delay, 0ms);
    }}
    .animate-line-reveal .reveal-line {{
      opacity: 0;
      transform: translateY(0.35rem);
    }}
    .animate-line-reveal.is-visible .reveal-line {{
      opacity: 1;
      transform: translateY(0);
      transition:
        opacity var(--duration, 220ms) ease calc(var(--delay, 0ms) + (var(--line-index, 0) * var(--stagger, 80ms))),
        transform var(--duration, 220ms) ease calc(var(--delay, 0ms) + (var(--line-index, 0) * var(--stagger, 80ms)));
    }}
    .animate-zoom {{ opacity: 0; transform: scale(0.96); }}
    .animate-zoom.is-visible {{
      opacity: 1;
      transform: scale(1);
      transition:
        opacity var(--duration, 450ms) ease var(--delay, 0ms),
        transform var(--duration, 450ms) ease var(--delay, 0ms);
    }}
    .animate-spin {{ transform: rotate(-2deg); }}
    .animate-spin.is-visible {{
      transform: rotate(0);
      transition: transform var(--duration, 450ms) ease var(--delay, 0ms);
    }}
    @media (max-width: 760px) {{
      .slide {{ padding: 1rem 1rem 5.25rem; }}
      .slide-inner {{ min-height: calc(100vh - 7rem); }}
      .split {{ grid-template-columns: 1fr; }}
      .meta {{ display: none; }}
      .controls {{ bottom: 0.85rem; }}
    }}"""


def _javascript() -> str:
    return """    const slides = Array.from(document.querySelectorAll('.slide'));
    const counter = document.querySelector('#counter');
    let current = 0;

    function selectedTarget(slide, target) {
      if (!target) return slide.querySelector('.slide-inner');
      return slide.querySelector(`[data-role="${CSS.escape(target)}"]`) || slide.querySelector('.slide-inner');
    }

    function prepareAnimations(slide) {
      const animations = JSON.parse(slide.dataset.animations || '[]');
      slide.querySelectorAll('[class*="animate-"]').forEach((node) => {
        node.classList.remove('animate-fade-in', 'animate-slide-in', 'animate-line-reveal', 'animate-zoom', 'animate-spin', 'is-visible');
      });
      animations.forEach((animation) => {
        const target = selectedTarget(slide, animation.target);
        target.classList.add(`animate-${animation.type}`);
        target.style.setProperty('--duration', `${animation.duration ?? 450}ms`);
        target.style.setProperty('--delay', `${animation.delay ?? 0}ms`);
        target.style.setProperty('--stagger', `${animation.stagger ?? 80}ms`);
      });
      requestAnimationFrame(() => {
        animations.forEach((animation) => {
          selectedTarget(slide, animation.target).classList.add('is-visible');
        });
      });
    }

    function showSlide(index) {
      current = (index + slides.length) % slides.length;
      slides.forEach((slide, slideIndex) => {
        slide.classList.toggle('active', slideIndex === current);
      });
      slides[current].scrollTop = 0;
      counter.value = `${current + 1} / ${slides.length}`;
      prepareAnimations(slides[current]);
    }

    document.querySelector('#prev').addEventListener('click', () => showSlide(current - 1));
    document.querySelector('#next').addEventListener('click', () => showSlide(current + 1));
    document.addEventListener('keydown', (event) => {
      if (event.key === 'ArrowLeft') {
        event.preventDefault();
        showSlide(current - 1);
      }
      if (event.key === 'ArrowRight' || event.key === ' ' || event.key === 'Enter') {
        event.preventDefault();
        showSlide(current + 1);
      }
      const page = window.innerHeight * 0.8;
      const scroll = { ArrowDown: 60, ArrowUp: -60, PageDown: page, PageUp: -page }[event.key];
      if (scroll) {
        event.preventDefault();
        slides[current].scrollBy(0, scroll);
      }
    });
    showSlide(0);"""


_SAFE_URL_SCHEMES = {"", "http", "https"}


def _validate_image(image: Any, context: str) -> None:
    if not isinstance(image, dict):
        raise ValueError(f"{context} must be an object")
    if not isinstance(image.get("src"), str) or not image["src"]:
        raise ValueError(f"{context} must include src")
    scheme = urllib.parse.urlparse(image["src"]).scheme.lower()
    if scheme not in _SAFE_URL_SCHEMES:
        raise ValueError(
            f"{context} src has unsafe scheme '{scheme}'"
            " — only http/https and relative URLs are allowed"
        )
    if not isinstance(image.get("alt"), str):
        raise ValueError(f"{context} must include alt")


_IMAGE_TYPES = {
    ".avif": "image/avif",
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}


def embed_local_images(deck: dict[str, Any], base_dir: Path) -> list[str]:
    """Replace local image paths in *deck* with data URIs, so the deck is one file.

    Paths are relative to *base_dir*, the folder of the deck JSON. Files outside it
    are not embedded: a deck written from someone else's notes must not put private
    images into a file that gets shared. Web images are left alone. Returns the
    local paths that were not embedded.
    """
    base_dir = base_dir.resolve()
    skipped = []
    for slide in deck["slides"]:
        images = {"image": [slide.get("image")], "gallery": slide.get("images")}
        for image in images.get(slide["type"]) or []:
            url = urllib.parse.urlparse(image["src"])
            if url.scheme or url.netloc:
                continue
            media_type = _IMAGE_TYPES.get(Path(url.path).suffix.lower())
            # "my%20chart.png" may be the file's real name or an encoded space.
            names = (image["src"], url.path, urllib.parse.unquote(url.path))
            paths = [(base_dir / name).resolve() for name in names]
            path = next(
                (p for p in paths if p.is_relative_to(base_dir) and p.is_file()), None
            )
            try:
                content = path.read_bytes() if media_type and path else None
            except OSError:
                content = None
            if content is None:
                skipped.append(image["src"])
                continue
            data = base64.b64encode(content).decode("ascii")
            image["src"] = f"data:{media_type};base64,{data}"
    return skipped


def _escape(value: Any) -> str:
    return html.escape(str(value), quote=False)


def _attr(value: Any) -> str:
    return html.escape(str(value), quote=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="presentation JSON file")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("index.html"),
        help="output HTML path (default: index.html)",
    )
    parser.add_argument(
        "--max-kb",
        type=int,
        default=500,
        help="fail if generated HTML, without embedded images, exceeds this size (default: 500)",
    )
    args = parser.parse_args(argv)

    try:
        deck = load_presentation(args.input)
    except (OSError, ValueError) as error:  # ValueError includes invalid JSON
        raise SystemExit(f"cannot read {args.input}: {error}") from None

    size = len(render_html(deck).encode("utf-8"))
    if size > args.max_kb * 1024:
        raise SystemExit(f"generated HTML is {size} bytes, above {args.max_kb}KB limit")

    for src in embed_local_images(deck, args.input.parent):
        print(
            f"warning: not embedded, no readable image in the deck's folder: {src}",
            file=sys.stderr,
        )
    output = render_html(deck).encode("utf-8")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(output)
    print(f"wrote {args.output} ({len(output)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
