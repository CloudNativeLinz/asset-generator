from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, ParamSpec, TypeVar
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from ..animate import ANIMATION_PRESETS
from ..bundle import generate_event_bundle
from ..config import CTAVariants, Event, SocialContentBundle
from ..github_publish import (
    GitHubPublishError,
    build_website_image_path,
    github_configuration_value,
    github_publishing_enabled,
    publish_file,
)
from ..google_slides import (
    DEFAULT_GOOGLE_SLIDES_TEMPLATE,
    GoogleSlidesError,
    generate_google_slides,
    google_configuration_value,
)
from ..loader import find_event, load_events, load_template
from ..promotions import (
    PROMOTION_FORMATS,
    PROMOTION_SIZES,
    PROMOTION_VARIANTS,
    PromotionFormat,
    PromotionVariant,
    generate_promotions,
    render_promotion,
)
from ..renderer import MAX_RENDER_WIDTH, render_event
from ..slides import generate_slide_deck
from ..social import generate_social_bundle

P = ParamSpec("P")
T = TypeVar("T")

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
ARTIFACTS_ROOT = Path("artifacts")
TEMPLATES_ROOT = Path("assets/templates")
TEMPLATE_SUFFIXES = {".yaml", ".yml"}
TEMPLATE_ERROR = "template must be the configured template or a YAML file in assets/templates"
MAX_CONCURRENT_RENDERS = 2
WEBSITE_IMAGE_REPO = (
    github_configuration_value("WEBSITE_IMAGE_REPO") or "CloudNativeLinz/cloudnativelinz.github.io"
)
WEBSITE_IMAGE_BRANCH = github_configuration_value("WEBSITE_IMAGE_BRANCH") or "main"
WEBSITE_IMAGE_PATH_PREFIX = (
    github_configuration_value("WEBSITE_IMAGE_PATH_PREFIX") or "images/events"
)


class BundleRequest(BaseModel):
    id: int
    template: str | None = None
    speaker_template: str = "assets/templates/speaker.yaml"
    width: int | None = Field(default=None, ge=1, le=MAX_RENDER_WIDTH)
    format: str | None = None
    out: str = "artifacts"
    include_social: bool = True
    include_slides: bool = True
    animation_presets: list[str] = Field(default_factory=list, max_length=len(ANIMATION_PRESETS))
    promotion_formats: list[PromotionFormat] | None = None
    promotion_variant: PromotionVariant = "auto"


class PromotionsRequest(BaseModel):
    id: int
    presets: list[PromotionFormat] | None = None
    variant: PromotionVariant = "auto"
    format: Literal["jpg", "png"] | None = None
    out: str = "artifacts"


class SlidesRequest(BaseModel):
    id: int
    width: int | None = Field(default=None, ge=1, le=MAX_RENDER_WIDTH)
    out: str = "artifacts"


class RegenerateRequest(BaseModel):
    id: int
    kind: str
    talk_index: int | None = None


class SocialRequest(BaseModel):
    id: int


class GoogleSlidesRequest(BaseModel):
    id: int
    out: str = "artifacts"


class SaveSocialRequest(BaseModel):
    id: int
    social: SocialContentBundle
    out: str = "artifacts"


class PublishImageRequest(BaseModel):
    id: int
    name: str


class StudioSettings(BaseModel):
    cta_register: str = "Reserve your spot today."
    cta_attend: str = "Join us at the meetup and bring your questions."
    cta_recap: str = "Follow for recap highlights after the event."
    width: int | None = Field(default=None, ge=320, le=MAX_RENDER_WIDTH)
    image_format: Literal["jpg", "png"] = "jpg"
    google_slides_template: str = DEFAULT_GOOGLE_SLIDES_TEMPLATE
    github_repo: str = WEBSITE_IMAGE_REPO
    github_branch: str = WEBSITE_IMAGE_BRANCH
    github_path_prefix: str = WEBSITE_IMAGE_PATH_PREFIX


def _default_settings() -> StudioSettings:
    return StudioSettings()


def _load_settings(path: Path) -> StudioSettings:
    if not path.exists() or not path.is_file():
        return _default_settings()

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return _default_settings()

    try:
        return StudioSettings.model_validate(payload)
    except ValidationError:
        return _default_settings()


def _save_settings(path: Path, settings: StudioSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(settings.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _settings_cta_defaults(settings: StudioSettings) -> CTAVariants:
    return CTAVariants(
        register_cta=settings.cta_register,
        attend=settings.cta_attend,
        recap=settings.cta_recap,
    )


def _event_summary(event) -> dict:
    return {
        "id": event.id,
        "title": event.title,
        "date": str(event.date or ""),
        "host": event.host,
        "talk_count": len(event.talks),
    }


def _artifact_url(path_text: str) -> str:
    cleaned = path_text.replace("\\", "/")
    marker = "artifacts/"
    idx = cleaned.find(marker)
    if idx >= 0:
        return "/" + cleaned[idx:]
    return "/" + Path(cleaned).name


def _read_json_file(path: Path) -> dict | None:
    if not path.exists() or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def _resolve_output_dir(out: str) -> str:
    """Confine a client-supplied output directory to the artifacts tree."""
    try:
        relative = Path(out).resolve().relative_to(ARTIFACTS_ROOT.resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail="out must be a directory inside artifacts"
        ) from exc
    return (ARTIFACTS_ROOT / relative).as_posix()


def _resolve_template(requested: str, configured: str) -> str:
    """Allow only the operator-configured template or YAML files bundled under assets/templates."""
    candidate = requested.strip()
    try:
        resolved = Path(candidate).resolve()
        configured_path = Path(configured).resolve()
        templates_root = TEMPLATES_ROOT.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=TEMPLATE_ERROR) from exc

    is_bundled = resolved.suffix.lower() in TEMPLATE_SUFFIXES and templates_root in resolved.parents
    if resolved != configured_path and not is_bundled:
        raise HTTPException(status_code=400, detail=TEMPLATE_ERROR)
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="template not found")
    return candidate


def _resolve_event_image(artifacts_dir: Path, event_id: int, name: str) -> Path:
    requested = name.strip()
    if not requested or requested != Path(requested).name:
        raise HTTPException(status_code=400, detail="name must be a plain file name")

    event_dir = artifacts_dir / str(int(event_id))
    if not event_dir.is_dir():
        raise HTTPException(status_code=404, detail="image not found for this event")

    for item in sorted(event_dir.iterdir()):
        if not item.is_file() or item.name != requested:
            continue
        if item.suffix.lower() not in IMAGE_SUFFIXES:
            raise HTTPException(status_code=400, detail="name must reference an image file")
        return item

    raise HTTPException(status_code=404, detail="image not found for this event")


def _bundle_snapshot(
    event_id: int, out_dir: str = "artifacts", settings: StudioSettings | None = None
) -> dict:
    event_dir = Path(out_dir) / str(event_id)
    images: list[dict] = []

    if event_dir.exists() and event_dir.is_dir():
        for item in sorted(event_dir.iterdir()):
            if item.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            asset = {"name": item.name, "url": _artifact_url(item.as_posix())}
            for preset, label in PROMOTION_FORMATS.items():
                if item.name.startswith(f"{event_id}-{preset}-"):
                    asset.update({"preset": preset, "label": label})
                    break
            images.append(asset)

    social = _read_json_file(event_dir / "social-edited.json")
    if social is None:
        social = _read_json_file(event_dir / "social.json")

    return {
        "event_id": event_id,
        "output_dir": event_dir.as_posix(),
        "current_image": _current_website_image(event_id, settings or _default_settings()),
        "images": images,
        "slides": _slides_snapshot(event_dir),
        "google_slides": _read_json_file(event_dir / "google-slides.json"),
        "animations": _animations_snapshot(event_dir),
        "social": social,
    }


def _current_website_image(event_id: int, settings: StudioSettings) -> dict[str, str]:
    repo_path = build_website_image_path(settings.github_path_prefix, event_id)
    encoded_path = quote(repo_path, safe="/")
    return {
        "name": f"{event_id}.jpg",
        "url": (
            f"https://raw.githubusercontent.com/{settings.github_repo}/"
            f"{settings.github_branch}/{encoded_path}"
        ),
        "page_url": "https://cloudnativelinz.at/",
        "repository": settings.github_repo,
        "path": repo_path,
    }


def _publish_website_image(source: Path, settings: StudioSettings, event_id: int) -> dict:
    repo_path = build_website_image_path(settings.github_path_prefix, event_id)

    with Image.open(source) as image, TemporaryDirectory() as temporary_dir:
        image.load()
        upload_source = source
        if image.format != "JPEG":
            upload_source = Path(temporary_dir) / f"{event_id}.jpg"
            background = Image.new("RGBA", image.size, "white")
            background.alpha_composite(image.convert("RGBA"))
            background.convert("RGB").save(upload_source, format="JPEG", quality=95)

        return publish_file(
            upload_source,
            repository=settings.github_repo,
            branch=settings.github_branch,
            repo_path=repo_path,
            message=f"Use generated asset {source.name} for event {event_id}",
        )


def _slides_snapshot(event_dir: Path) -> dict:
    pdf_path = event_dir / "slides.pdf"
    slides_dir = event_dir / "slides"
    pages: list[dict] = []

    if slides_dir.exists() and slides_dir.is_dir():
        for item in sorted(slides_dir.iterdir()):
            if item.suffix.lower() != ".png":
                continue
            pages.append({"name": item.name, "url": _artifact_url(item.as_posix())})

    return {
        "pdf": _artifact_url(pdf_path.as_posix()) if pdf_path.exists() else None,
        "pages": pages,
    }


def _animations_snapshot(event_dir: Path) -> list[dict]:
    animations_dir = event_dir / "animations"
    clips: list[dict] = []

    if animations_dir.exists() and animations_dir.is_dir():
        for item in sorted(animations_dir.iterdir()):
            if item.suffix.lower() not in {".mp4", ".gif"}:
                continue
            clips.append({"name": item.name, "url": _artifact_url(item.as_posix())})

    return clips


def create_app(
    template_path: str, events_file: str, initial_event_id: int | None = None
) -> FastAPI:
    app = FastAPI(
        title="imagegen social studio",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    artifacts_dir = ARTIFACTS_ROOT
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    settings_file = artifacts_dir / "studio-settings.json"
    app.mount("/artifacts", StaticFiles(directory=str(artifacts_dir)), name="artifacts")

    templates_dir = Path(__file__).parent / "templates"
    templates = Jinja2Templates(directory=str(templates_dir))
    render_slots = asyncio.Semaphore(MAX_CONCURRENT_RENDERS)

    async def run_render_job(func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """Run CPU/memory-heavy work off the event loop with bounded concurrency."""
        async with render_slots:
            return await run_in_threadpool(func, *args, **kwargs)

    async def lookup_event(event_id: int) -> Event:
        return await run_in_threadpool(lambda: find_event(load_events(events_file), event_id))

    async def current_settings() -> StudioSettings:
        return await run_in_threadpool(_load_settings, settings_file)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        events = await run_in_threadpool(load_events, events_file)
        selected = initial_event_id or (events[0].id if events else None)
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "events": events,
                "template": template_path,
                "speaker_template": "assets/templates/speaker.yaml",
                "selected": selected,
                "events_file": events_file,
                "promotion_formats": PROMOTION_FORMATS,
                "promotion_sizes": PROMOTION_SIZES,
                "promotion_variants": PROMOTION_VARIANTS,
            },
        )

    @app.get("/settings", response_class=RedirectResponse)
    async def settings_page() -> RedirectResponse:
        return RedirectResponse(url="/#settings")

    @app.get("/api/settings")
    async def get_settings_api() -> JSONResponse:
        settings = await current_settings()
        return JSONResponse(
            {
                "settings": settings.model_dump(),
                "github_enabled": github_publishing_enabled(),
            }
        )

    @app.post("/api/settings")
    async def save_settings_api(payload: StudioSettings) -> JSONResponse:
        await run_in_threadpool(_save_settings, settings_file, payload)
        return JSONResponse(
            {
                "saved": True,
                "settings": payload.model_dump(),
                "github_enabled": github_publishing_enabled(),
            }
        )

    @app.get("/api/events")
    async def list_events_api() -> JSONResponse:
        events = await run_in_threadpool(load_events, events_file)
        return JSONResponse({"events": [_event_summary(event) for event in events]})

    @app.get("/api/events/{event_id}")
    async def event_details_api(event_id: int) -> JSONResponse:
        event = await lookup_event(event_id)
        return JSONResponse(event.model_dump())

    @app.get("/api/bundle/{event_id}")
    async def bundle_snapshot_api(
        event_id: int, out: str = Query(default="artifacts")
    ) -> JSONResponse:
        out_dir = _resolve_output_dir(out)
        settings = await current_settings()
        snapshot = await run_in_threadpool(_bundle_snapshot, event_id, out_dir, settings)
        return JSONResponse(snapshot)

    @app.get("/render")
    async def render(
        id: int = Query(..., description="Event ID"),
        template: str = Query(default=template_path),
        width: int | None = Query(default=None, ge=1, le=MAX_RENDER_WIDTH),
        format: str = Query(default="png"),
    ) -> StreamingResponse:
        fmt = format.lower()
        if fmt not in {"png", "jpg"}:
            raise HTTPException(status_code=400, detail="format must be png or jpg")

        template_file = _resolve_template(template, template_path)
        event = await lookup_event(id)

        def render_image() -> BytesIO:
            template_obj = load_template(template_file)
            rendered = render_event(template_obj, event, width=width, output_format=fmt)
            buffer = BytesIO()
            rendered.save(buffer, format="JPEG" if fmt == "jpg" else "PNG", quality=95)
            buffer.seek(0)
            return buffer

        buffer = await run_render_job(render_image)
        media = "image/png" if fmt == "png" else "image/jpeg"
        return StreamingResponse(buffer, media_type=media)

    @app.post("/api/generate-bundle")
    async def generate_bundle_api(payload: BundleRequest) -> JSONResponse:
        settings = await current_settings()
        fmt = (payload.format or settings.image_format).lower()
        if fmt not in {"png", "jpg"}:
            raise HTTPException(status_code=400, detail="format must be png or jpg")

        out_dir = _resolve_output_dir(payload.out)
        meetup_template = _resolve_template(payload.template or template_path, template_path)
        speaker_template = _resolve_template(payload.speaker_template, template_path)
        event = await lookup_event(payload.id)
        bundle = await run_render_job(
            generate_event_bundle,
            event,
            meetup_template_path=meetup_template,
            speaker_template_path=speaker_template,
            output_dir=out_dir,
            width=payload.width if payload.width is not None else settings.width,
            output_format=fmt,
            include_social=payload.include_social,
            include_slides=payload.include_slides,
            animation_presets=payload.animation_presets,
            cta_defaults=_settings_cta_defaults(settings),
            promotion_formats=payload.promotion_formats,
            promotion_variant=payload.promotion_variant,
        )
        response = bundle.model_dump(by_alias=True)
        response["snapshot"] = await run_in_threadpool(
            _bundle_snapshot, event.id, out_dir, settings
        )
        return JSONResponse(response)

    @app.get("/render-promotion")
    async def preview_promotion(
        id: int,
        preset: PromotionFormat = "meetup-website",
        variant: PromotionVariant = "auto",
    ) -> StreamingResponse:
        def render_preview() -> BytesIO:
            event = find_event(load_events(events_file), id)
            image = render_promotion(event, preset, variant)
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            buffer.seek(0)
            return buffer

        try:
            buffer = await run_render_job(render_preview)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return StreamingResponse(buffer, media_type="image/png")

    @app.post("/api/generate-promotions")
    async def generate_promotions_api(payload: PromotionsRequest) -> JSONResponse:
        settings = await current_settings()
        out_dir = _resolve_output_dir(payload.out)

        def generate() -> list:
            event = find_event(load_events(events_file), payload.id)
            return generate_promotions(
                event,
                presets=payload.presets,
                variant=payload.variant,
                output_dir=out_dir,
                output_format=payload.format or settings.image_format,
            )

        try:
            images = await run_render_job(generate)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(
            {
                "images": [image.model_dump() for image in images],
                "snapshot": await run_in_threadpool(
                    _bundle_snapshot, payload.id, out_dir, settings
                ),
            }
        )

    @app.post("/api/generate-slides")
    async def generate_slides_api(payload: SlidesRequest) -> JSONResponse:
        settings = await current_settings()
        out_dir = _resolve_output_dir(payload.out)
        event = await lookup_event(payload.id)
        deck = await run_render_job(
            generate_slide_deck,
            event,
            output_dir=out_dir,
            width=payload.width if payload.width is not None else settings.width,
        )
        return JSONResponse(
            {
                "event_id": event.id,
                "slides": deck.model_dump(),
                "snapshot": await run_in_threadpool(_bundle_snapshot, event.id, out_dir, settings),
            }
        )

    @app.post("/api/generate-google-slides")
    async def generate_google_slides_api(payload: GoogleSlidesRequest) -> JSONResponse:
        settings = await current_settings()
        if not settings.google_slides_template.strip():
            raise HTTPException(
                status_code=400,
                detail="Configure a Google Slides template URL or ID in Studio Settings",
            )

        out_dir = _resolve_output_dir(payload.out)
        event = await lookup_event(payload.id)
        try:
            deck = await run_in_threadpool(
                generate_google_slides,
                event,
                template=settings.google_slides_template,
                output_dir=out_dir,
                folder_id=google_configuration_value("GOOGLE_DRIVE_FOLDER_ID") or None,
            )
        except GoogleSlidesError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        return JSONResponse(
            {
                "event_id": event.id,
                "google_slides": deck.model_dump(),
                "snapshot": await run_in_threadpool(_bundle_snapshot, event.id, out_dir, settings),
            }
        )

    @app.post("/api/generate-social")
    async def generate_social_api(payload: SocialRequest) -> JSONResponse:
        event = await lookup_event(payload.id)
        settings = await current_settings()
        social = await run_in_threadpool(
            generate_social_bundle, event, cta_defaults=_settings_cta_defaults(settings)
        )
        return JSONResponse(
            {
                "event_id": event.id,
                "social": social.model_dump(by_alias=True),
            }
        )

    @app.post("/api/generate-images")
    async def generate_images_api(payload: BundleRequest) -> JSONResponse:
        settings = await current_settings()
        fmt = (payload.format or settings.image_format).lower()
        if fmt not in {"png", "jpg"}:
            raise HTTPException(status_code=400, detail="format must be png or jpg")

        out_dir = _resolve_output_dir(payload.out)
        meetup_template = _resolve_template(payload.template or template_path, template_path)
        speaker_template = _resolve_template(payload.speaker_template, template_path)
        event = await lookup_event(payload.id)
        bundle = await run_render_job(
            generate_event_bundle,
            event,
            meetup_template_path=meetup_template,
            speaker_template_path=speaker_template,
            output_dir=out_dir,
            width=payload.width if payload.width is not None else settings.width,
            output_format=fmt,
            include_social=False,
            include_slides=False,
            promotion_formats=payload.promotion_formats,
            promotion_variant=payload.promotion_variant,
        )
        return JSONResponse(
            {
                "event_id": event.id,
                "images": bundle.images.model_dump(),
                "snapshot": await run_in_threadpool(_bundle_snapshot, event.id, out_dir, settings),
            }
        )

    @app.post("/api/save-social")
    async def save_social_api(payload: SaveSocialRequest) -> JSONResponse:
        out_dir = _resolve_output_dir(payload.out)
        settings = await current_settings()

        def save() -> Path:
            event_dir = Path(out_dir) / str(payload.id)
            event_dir.mkdir(parents=True, exist_ok=True)
            destination = event_dir / "social-edited.json"
            destination.write_text(
                json.dumps(payload.social.model_dump(by_alias=True), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return destination

        destination = await run_in_threadpool(save)
        return JSONResponse(
            {
                "saved": True,
                "path": destination.as_posix(),
                "snapshot": await run_in_threadpool(
                    _bundle_snapshot, payload.id, out_dir, settings
                ),
            }
        )

    @app.post("/api/publish-image")
    async def publish_image_api(payload: PublishImageRequest) -> JSONResponse:
        settings = await current_settings()
        source = await run_in_threadpool(
            _resolve_event_image, artifacts_dir, payload.id, payload.name
        )

        try:
            result = await run_in_threadpool(
                _publish_website_image,
                source,
                settings,
                payload.id,
            )
        except GitHubPublishError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail="Unable to read the generated image. Regenerate it and retry.",
            ) from exc

        return JSONResponse({"published": True, **result})

    @app.post("/api/regenerate-social")
    async def regenerate_social_api(payload: RegenerateRequest) -> JSONResponse:
        event = await lookup_event(payload.id)
        settings = await current_settings()
        social = await run_in_threadpool(
            generate_social_bundle, event, cta_defaults=_settings_cta_defaults(settings)
        )

        kind = payload.kind.strip().lower()
        if kind == "meetup":
            return JSONResponse(
                {"kind": "meetup", "draft": social.meetup.model_dump(by_alias=True)}
            )

        if kind == "talk":
            if payload.talk_index is None:
                raise HTTPException(
                    status_code=400, detail="talk_index is required for talk regeneration"
                )
            if payload.talk_index < 0 or payload.talk_index >= len(social.talks):
                raise HTTPException(status_code=404, detail="talk_index out of range")
            return JSONResponse(
                {
                    "kind": "talk",
                    "draft": social.talks[payload.talk_index].model_dump(by_alias=True),
                }
            )

        raise HTTPException(status_code=400, detail="kind must be meetup or talk")

    return app
