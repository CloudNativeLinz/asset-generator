from pathlib import Path

import pytest
from jinja2.sandbox import SecurityError
from PIL import Image

from imagegen.config import Event, Template, TextElement
from imagegen.loader import find_event, load_events, load_template
from imagegen.promotions import promotion_context
from imagegen.renderer import (
    MAX_RENDER_WIDTH,
    _jinja_env,
    _render_template_string,
    render_event,
)
from imagegen.text import load_font, resolve_font_path


def test_render_polygon_image_uses_template_coordinates(tmp_path: Path) -> None:
    background = tmp_path / "background.png"
    portrait = tmp_path / "portrait.png"
    Image.new("RGB", (100, 60), "white").save(background)
    Image.new("RGB", (40, 60), "red").save(portrait)
    template = Template.model_validate(
        {
            "name": "polygon-test",
            "background": str(background),
            "elements": [
                {
                    "id": "portrait",
                    "type": "image",
                    "source": str(portrait),
                    "box": {"x": 10, "y": 0, "w": 40, "h": 60},
                    "shape": "polygon",
                    "polygon_points": [[10, 0], [40, 0], [30, 60], [0, 60]],
                }
            ],
        }
    )

    rendered = render_event(template, Event(id=1), output_format="png")

    assert rendered.getpixel((11, 1))[:3] == (255, 255, 255)
    assert rendered.getpixel((25, 1))[:3] == (255, 0, 0)
    assert rendered.getpixel((15, 58))[:3] == (255, 0, 0)
    assert rendered.getpixel((49, 58))[:3] == (255, 255, 255)


def test_image_templates_do_not_force_uppercase() -> None:
    for template_path in Path("assets/templates").glob("*.yaml"):
        template_source = template_path.read_text(encoding="utf-8")
        assert "| upper" not in template_source, f"{template_path} forces uppercase text"


@pytest.mark.parametrize("template_path", sorted(Path("assets/templates").glob("*.yaml")))
def test_shipped_template_uses_bundled_inter_fonts(template_path: Path) -> None:
    template = load_template(str(template_path))
    allowed_fonts = {
        f"assets/fonts/Inter-{weight}.ttf" for weight in ("Regular", "SemiBold", "Bold")
    }
    assert template.defaults.font == "assets/fonts/Inter-Regular.ttf"
    for element in template.elements:
        if isinstance(element, TextElement):
            font_path = element.font or template.defaults.font
            assert font_path in allowed_fonts, f"{template_path}: {element.id} uses {font_path}"
            assert Path(font_path).is_file()


@pytest.mark.parametrize("template_path", sorted(Path("assets/templates").glob("*.yaml")))
@pytest.mark.parametrize("long_text", [False, True], ids=["sample", "long-german-text"])
def test_template_text_stays_inside_boxes(
    template_path: Path, long_text: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = find_event(load_events("_data/sample-events.yml"), 44)
    if long_text:
        event = Event(
            id=100,
            title="Cloud Native für alle: Plattformen, Sicherheit und Developer Experience",
            date="2026-09-16",
            time="17:30",
            host="Cloud Native Community Linz",
            address="Europaplatz 2, 4020 Linz, Österreich",
            talks=[
                {
                    "title": "Zuverlässige Kubernetes-Plattformen: Von der Idee bis zum Betrieb",
                    "speaker": "Jürgen Groß & Alexandra Müller-Schönberger",
                }
            ]
            * 5,
        )
    monkeypatch.setattr("imagegen.text._download_emoji_asset", lambda emoji, cache_dir: None)
    template = load_template(str(template_path))
    context = {
        **promotion_context(event),
        "talk_index": 0,
        "diamond_title": event.talks[0].title,
        "diamond_speaker_names": event.talks[0].speaker,
        "diamond_images": [],
    }
    for element in template.elements:
        if not isinstance(element, TextElement):
            continue
        probe = template.model_copy(
            update={"background": None, "background_color": "#00000000", "elements": [element]}
        )
        image = render_event(probe, event, output_format="png", extra_context=context)
        bounds = image.getbbox()
        if bounds is None:
            continue
        left, top, right, bottom = bounds
        box = element.box
        assert left >= box.x and top >= box.y, f"{template_path}: {element.id}: {bounds}"
        assert right <= box.x + box.w, f"{template_path}: {element.id}: {bounds}"
        assert bottom <= box.y + box.h, f"{template_path}: {element.id}: {bounds}"


@pytest.mark.parametrize("template_path", sorted(Path("assets/templates").glob("*.yaml")))
def test_shipped_template_background_is_available(template_path: Path) -> None:
    template = load_template(str(template_path))
    if template.background is None:
        assert template.size is not None, f"{template_path} requires an explicit canvas size"
        Image.new("RGBA", (1, 1), template.background_color)
        return
    background = Path(template.background)

    assert background.is_file(), f"{template_path} references missing background {background}"
    with Image.open(background) as image:
        image.verify()


@pytest.mark.parametrize("output_format", ["png", "jpg"])
def test_render_solid_background_without_image(output_format: str) -> None:
    template = Template.model_validate(
        {
            "name": "solid-background",
            "background_color": "#26272B",
            "size": {"width": 100, "height": 60},
            "elements": [
                {
                    "id": "header",
                    "type": "rectangle",
                    "box": {"x": 0, "y": 0, "w": 100, "h": 20},
                    "color": "#FFFFFF",
                }
            ],
        }
    )
    image = render_event(template, Event(id=1), output_format=output_format)

    assert image.size == (100, 60)
    assert image.mode == ("RGBA" if output_format == "png" else "RGB")
    assert image.getpixel((50, 10))[:3] == (255, 255, 255)
    assert image.getpixel((50, 40))[:3] == (38, 39, 43)
    resized = render_event(template, Event(id=1), width=50)
    assert resized.size == (50, 30)


def test_solid_background_requires_size() -> None:
    with pytest.raises(ValueError, match="require an explicit size"):
        Template(name="missing-size", elements=[])


def test_explicit_missing_background_is_not_silently_replaced(tmp_path: Path) -> None:
    template = Template(
        name="missing-image",
        background=str(tmp_path / "missing.png"),
        elements=[],
    )
    with pytest.raises(FileNotFoundError):
        render_event(template, Event(id=1))


def test_render_sample_event(tmp_path: Path) -> None:
    template = load_template("assets/templates/meetup.yaml")
    event = find_event(load_events("_data/sample-events.yml"), 32)

    rendered = render_event(template=template, event=event, width=1200, output_format="jpg")
    output = tmp_path / "32-1200.jpg"
    rendered.save(output, format="JPEG")

    assert output.exists()
    assert output.stat().st_size > 0


def test_render_event_with_no_confirmed_talks(tmp_path: Path) -> None:
    template = load_template("assets/templates/meetup.yaml")
    events_file = tmp_path / "events.yml"
    events_file.write_text(
        """
- id: 88
  title: "Event still booking speakers"
  host: null
  talks: []
""".strip(),
        encoding="utf-8",
    )

    event = find_event(load_events(str(events_file)), 88)
    rendered = render_event(template=template, event=event, width=1200, output_format="jpg")

    assert rendered.size[0] > 0
    assert rendered.size[1] > 0


@pytest.mark.parametrize("weight", ["Regular", "SemiBold", "Bold"])
def test_bundled_inter_font_loads(weight: str) -> None:
    font = load_font(f"assets/fonts/Inter-{weight}.ttf", 48)

    assert font.getname() == ("Inter", weight)
    assert "SIL OPEN FONT LICENSE" in Path("assets/fonts/LICENSE.txt").read_text()
    missing_glyph = bytes(font.getmask("\u0378"))
    for character in "ÄÖÜäöüß":
        assert bytes(font.getmask(character)) != missing_glyph


def test_bundled_font_inventory_has_license_notices() -> None:
    fonts_dir = Path("assets/fonts")
    licenses = {
        **{f"Inter-{weight}.ttf": "LICENSE.txt" for weight in ("Regular", "SemiBold", "Bold")},
        "DejaVuSans.ttf": "DejaVu-LICENSE.txt",
        "DejaVuSans-Bold.ttf": "DejaVu-LICENSE.txt",
    }
    assert {
        path.name for path in fonts_dir.iterdir() if path.suffix.lower() in {".ttf", ".otf"}
    } == set(licenses)
    for notice in set(licenses.values()):
        assert "Permission" in (fonts_dir / notice).read_text(encoding="utf-8")


def test_emoji_title_preserves_selected_font() -> None:
    font_path = resolve_font_path("assets/fonts/Inter-Bold.ttf", "🚀 Cloud Native Linz")

    assert font_path == "assets/fonts/Inter-Bold.ttf"


def test_render_save_the_date_template(monkeypatch) -> None:
    sponsor_image = Image.new("RGBA", (300, 300), "#000066")
    monkeypatch.setattr(
        "imagegen.renderer.load_source_image", lambda source, cache_dir: sponsor_image
    )
    monkeypatch.setattr("imagegen.text._download_emoji_asset", lambda emoji, cache_dir: None)

    template = load_template("assets/templates/save-the-date.yaml")
    event = Event(
        id=100,
        title="Save the Date",
        date="2026-09-16",
        time="17:30",
        venue="Netcetera",
        address="Example Street 1, 4020 Linz",
        host="Netcetera",
        sponsor_logo="sponsor.png",
    )

    rendered = render_event(template=template, event=event, output_format="png")

    assert rendered.size == (1200, 1200)
    assert rendered.getpixel((251, 803))[:3] == (0, 0, 0)
    assert rendered.getpixel((376, 899))[:3] == (0, 0, 0)
    assert rendered.getpixel((850, 500))[:3] == (0, 0, 102)


def test_render_speaking_at_template(monkeypatch) -> None:
    speaker_portrait = Image.new("RGBA", (586, 727), (0, 0, 102, 255))
    monkeypatch.setattr(
        "imagegen.renderer.load_source_image",
        lambda source, cache_dir: speaker_portrait if source else None,
    )
    monkeypatch.setattr("imagegen.text._download_emoji_asset", lambda emoji, cache_dir: None)

    template = load_template("assets/templates/speaker.yaml")
    event = Event(
        id=101,
        title="Speaker Event",
        date="2026-05-26",
        time="17:30",
        host="Dynatrace",
        talks=[
            {
                "title": "SBOBs: Shipping Intended Behavior",
                "speaker": "Constanze B. Roedig",
                "image": "speaker.jpg",
            }
        ],
    )

    rendered = render_event(
        template=template,
        event=event,
        output_format="png",
        extra_context={"talk_index": 0},
    )

    assert rendered.size == (1200, 1200)
    assert rendered.getpixel((650, 360))[:3] == (0, 0, 102)
    assert rendered.getpixel((298, 803))[:3] == (0, 0, 0)


def test_render_speaking_at_template_with_regular_portrait(monkeypatch) -> None:
    portrait = Image.new("RGBA", (400, 400), (0, 0, 102, 255))
    monkeypatch.setattr(
        "imagegen.renderer.load_source_image",
        lambda source, cache_dir: portrait if source else None,
    )
    monkeypatch.setattr("imagegen.text._download_emoji_asset", lambda emoji, cache_dir: None)

    template = load_template("assets/templates/speaker.yaml")
    event = Event(
        id=102,
        title="Speaker Event",
        date="2026-04-21",
        time="17:30",
        host="karriere.at",
        talks=[
            {
                "title": "What Going Cloud Native Taught Us About Developer Experience",
                "speaker": "Thomas Schuetz",
                "image": "speaker.jpg",
            }
        ],
    )

    rendered = render_event(
        template=template,
        event=event,
        output_format="png",
        extra_context={"talk_index": 0},
    )

    assert rendered.getpixel((650, 360))[:3] == (0, 0, 102)
    assert rendered.getpixel((500, 200))[:3] == (255, 255, 255)


def test_render_single_speaker_diamond_template(monkeypatch) -> None:
    portrait = Image.new("RGBA", (400, 400), (0, 0, 102, 255))
    monkeypatch.setattr(
        "imagegen.renderer.load_source_image",
        lambda source, cache_dir: portrait if source else None,
    )
    monkeypatch.setattr("imagegen.text._download_emoji_asset", lambda emoji, cache_dir: None)
    template = load_template("assets/templates/speaker-diamond-1.yaml")
    event = Event(id=104, title="Event", date="2026-04-21", talks=[])

    rendered = render_event(
        template=template,
        event=event,
        output_format="png",
        extra_context={
            "diamond_title": "A talk",
            "diamond_speaker_names": "A speaker",
            "diamond_images": ["speaker.jpg"],
        },
    )

    assert rendered.getpixel((700, 350))[:3] == (0, 0, 102)
    assert rendered.getpixel((500, 350))[:3] != (0, 0, 102)
    assert rendered.getpixel((160, 803))[:3] == (0, 0, 0)


def test_render_two_speaker_diamond_template(monkeypatch) -> None:
    portraits = {
        "first.jpg": Image.new("RGBA", (400, 400), (102, 0, 0, 255)),
        "second.jpg": Image.new("RGBA", (400, 400), (0, 0, 102, 255)),
    }
    monkeypatch.setattr(
        "imagegen.renderer.load_source_image",
        lambda source, cache_dir: portraits.get(source),
    )
    monkeypatch.setattr("imagegen.text._download_emoji_asset", lambda emoji, cache_dir: None)
    template = load_template("assets/templates/speaker-diamond-2.yaml")
    event = Event(id=105, title="Event", date="2026-04-21", talks=[])

    rendered = render_event(
        template=template,
        event=event,
        output_format="png",
        extra_context={
            "diamond_title": "A shared talk",
            "diamond_speaker_names": "First & Second",
            "diamond_images": ["first.jpg", "second.jpg"],
        },
    )

    assert rendered.getpixel((650, 350))[:3] == (102, 0, 0)
    assert rendered.getpixel((930, 350))[:3] == (0, 0, 102)
    assert rendered.getpixel((870, 350))[:3] != (102, 0, 0)


def test_template_expressions_run_in_a_sandbox() -> None:
    env = _jinja_env()

    assert _render_template_string("{{ title | upper }}", {"title": "ok"}, env) == "OK"
    for expression in ("{{ ''.__class__.__mro__ }}", "{{ cycler.__init__.__globals__ }}"):
        with pytest.raises(SecurityError):
            _render_template_string(expression, {}, env)


def test_render_event_rejects_widths_above_the_limit() -> None:
    template = Template.model_validate(
        {"name": "tiny", "size": {"width": 10, "height": 10}, "elements": []}
    )

    with pytest.raises(ValueError, match="width must not exceed"):
        render_event(template, Event(id=1), width=MAX_RENDER_WIDTH + 1)
