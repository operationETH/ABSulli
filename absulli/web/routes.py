from datetime import timedelta
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from sqlalchemy import and_, desc, exists, func, or_
from sqlalchemy.orm import Session

from absulli import __version__
from absulli.core.config import get_settings
from absulli.core.abs_url import validate_abs_url
from absulli.core.setup_rate_limit import setup_connection_retry_after
from absulli.core.time import utcnow
from absulli.core.cover_cache import (
    COVER_CACHE_CONTROL,
    NEGATIVE_COVER_CACHE_CONTROL,
    cover_cache_key,
    cover_response_headers,
    read_cover_cache,
    write_cover_cache,
    write_negative_cover_cache,
)
from absulli.database.models import AbsUser, ActivitySession, Library, ListeningHistory, MediaItem, NotificationDelivery, NotificationEvent, Setting
from absulli.database.session import get_db
from absulli.notifiers.manager import NOTIFICATION_TEMPLATE_VARIABLES, WEBHOOK_DEFAULT_PAYLOAD, clean_notification_error, render_webhook_payload, validate_notification_template, validate_webhook_json_template
from absulli.http.abs_client import AudiobookshelfClient, UpstreamResponseTooLarge
from absulli.monitors.history import remember_deleted_history_sessions
from absulli.monitors.scheduler import AbsulliScheduler
from absulli.core.security import (
    clear_csrf_cookie,
    client_key,
    clear_login_failures,
    clear_session_cookie,
    clamp_image_dimension,
    clean_image_format,
    auth_username,
    create_csrf_token,
    is_login_limited,
    login_retry_after_seconds,
    record_login_failure,
    record_login_event,
    read_session_cookie,
    set_csrf_cookie,
    set_session_cookie,
    password_hash,
    rotate_session_version,
    setup_required,
    validate_csrf_token,
    valid_notification_cover_token,
    NOTIFICATION_COVER_WIDTHS,
    verify_login,
)
from absulli.core.setup_state import get_setup_setting, set_setup_settings
from absulli.web.queries import (
    active_sessions_query,
    enrich_active_rows,
    fmt_seconds,
    clamp_days,
    clean_stat_metric,
    clean_recent_type,
    clamp_recent_limit,
    build_home_cards,
    build_library_cards,
    media_history_date,
    media_window_stats,
    media_user_stats,
    resolve_media_title,
    library_icon,
    library_items,
    library_window_stats,
    library_user_stats,
    library_recently_played_items,
    library_top_items,
    author_items,
    author_history_rows,
    author_window_stats,
    author_user_stats,
    user_display_name,
    user_initial,
    resolve_user,
    user_history_count,
    user_history_filter,
    user_history_rows,
    user_window_stats,
    user_player_stats,
    user_library_stats,
    user_top_items,
    user_recently_played_items,
    author_cover_item_id,
    first_author_id_from_books,
    author_payload_value,
    clean_author_description,
)
from absulli.web.graphs import build_graphs, clean_graph_user
from absulli.web.templating import templates
from absulli.web.update_check import update_status

from absulli.web.settings import (
    AGENT_FIELD_CONFIGS,
    NOTIFICATION_EVENT_SETTINGS,
    agent_from_values,
    agent_required_fields_present,
    agent_settings_context,
    agent_values_from_form,
    api_settings_context,
    api_values_from_form,
    clean_settings_tab,
    general_settings_context,
    general_values_from_form,
    gotify_settings_context,
    history_page_size,
    history_page_size_context,
    network_settings_context,
    network_values_from_form,
    notification_library_value_from_form,
    regenerate_api_token,
    regenerate_metrics_token,
    regenerate_rss_feed_token,
    rss_feed_context,
    rss_feed_values_from_form,
    settings_field_from_env,
    settings_tab_context,
    user_settings_context_fields,
    user_values_from_form,
    bool_label,
    about_settings_context,
    about_data_context,
    field_from_env,
)
from absulli.web.rss import (
    RSS_DELIVERY_AGENT,
    RSS_EVENT_TYPES,
    RSS_ENTRY_LIMIT,
    RSS_FEED_ENABLED_SETTING,
    RSS_FEED_TOKEN_SETTING,
    build_rss_feed,
    rss_setting_enabled,
)


router = APIRouter()
log = logging.getLogger(__name__)

COVER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def clean_page_number(value: object) -> int:
    try:
        page = int(str(value or "").strip())
    except (TypeError, ValueError):
        return 1
    return max(page, 1)


def pagination_pages(current_page: int, total_pages: int) -> list[int | None]:
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages = {1, total_pages}
    if current_page <= 2:
        pages.update(range(2, min(3, total_pages) + 1))
    elif current_page == 3:
        pages.update(range(2, min(5, total_pages) + 1))
    elif current_page >= total_pages - 1:
        pages.update(range(max(2, total_pages - 2), total_pages))
    elif current_page == total_pages - 2:
        pages.update(range(max(2, total_pages - 4), total_pages))
    else:
        pages.update(range(current_page - 2, current_page + 3))
    ordered = sorted(page for page in pages if 1 <= page <= total_pages)
    result: list[int | None] = []
    previous = 0
    for page in ordered:
        if previous and page - previous > 1:
            result.append(None)
        result.append(page)
        previous = page
    return result


def pagination_url(request: Request, path: str, page: int, limit: int) -> str:
    params = dict(request.query_params)
    params["limit"] = str(limit)
    params["page"] = str(page)
    return f"{path}?{urlencode(params)}"


def pagination_context(request: Request, total: int, limit: int, item_label: str) -> dict[str, object]:
    total = max(int(total or 0), 0)
    total_pages = max((total + limit - 1) // limit, 1)
    current_page = min(clean_page_number(request.query_params.get("page")), total_pages)
    start = ((current_page - 1) * limit) + 1 if total else 0
    end = min(current_page * limit, total) if total else 0
    path = request.url.path
    return {
        "pagination": {
            "current_page": current_page,
            "total_pages": total_pages,
            "total": total,
            "start": start,
            "end": end,
            "limit": limit,
            "item_label": item_label,
            "pages": pagination_pages(current_page, total_pages) if total else [],
            "page_urls": {
                page: pagination_url(request, path, page, limit)
                for page in pagination_pages(current_page, total_pages)
                if page is not None
            } if total else {},
            "previous_url": pagination_url(request, path, current_page - 1, limit) if current_page > 1 else "",
            "next_url": pagination_url(request, path, current_page + 1, limit) if current_page < total_pages else "",
            "path": path,
        }
    }


def query_offset(page: int, limit: int) -> int:
    return max(page - 1, 0) * limit

def history_user_url(row: ListeningHistory) -> str:
    user_key = (row.abs_user_id or row.username or "").strip()
    if not user_key:
        return ""
    return f"/users/{quote(user_key, safe='')}"


def validate_cover_id(value: str, label: str) -> str:
    value = (value or "").strip()
    if not COVER_ID_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label} ID")
    return value


def media_item_exists(db: Session, item_id: str) -> bool:
    return (
        db.query(MediaItem.id)
        .filter(MediaItem.abs_item_id == item_id)
        .first()
        is not None
    )


def author_exists(db: Session, author_id: str) -> bool:
    return (
        db.query(MediaItem.id)
        .filter(MediaItem.author_id == author_id, MediaItem.author_id != "")
        .first()
        is not None
    )


def cached_cover_response_or_404(cached, detail: str):
    if not cached:
        return None
    if not cached.found:
        raise HTTPException(
            status_code=404,
            detail=detail,
            headers=cover_response_headers(cached.cache_control, hit=True),
        )
    return Response(
        content=cached.content,
        media_type=cached.content_type,
        headers=cover_response_headers(cached.cache_control, hit=True),
    )


async def cache_cover_not_found(settings, cache_key: str) -> None:
    await run_in_threadpool(write_negative_cover_cache, settings.data_dir, cache_key)


def safe_next_url(value: str | None) -> str:
    value = (value or "/").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


@router.get("/favicon.ico")
def favicon():
    return FileResponse(
        Path(__file__).resolve().parent / "static" / "img" / "logo-mark.png",
        media_type="image/png",
    )


@router.get("/feeds/new-media/{token}.xml")
def new_books_rss_feed(token: str, request: Request, db: Session = Depends(get_db)):
    enabled = rss_setting_enabled(get_setup_setting(RSS_FEED_ENABLED_SETTING, "false"))
    expected = get_setup_setting(RSS_FEED_TOKEN_SETTING, "").strip()
    if (
        not enabled
        or not expected
        or not secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(status_code=404, detail="Feed not found")

    events = (
        db.query(NotificationEvent)
        .join(NotificationDelivery, NotificationDelivery.event_id == NotificationEvent.id)
        .filter(
            NotificationEvent.event_type.in_(RSS_EVENT_TYPES),
            NotificationDelivery.agent == RSS_DELIVERY_AGENT,
            NotificationDelivery.delivered.is_(True),
        )
        .order_by(NotificationEvent.created_at.desc(), NotificationEvent.id.desc())
        .limit(RSS_ENTRY_LIMIT)
        .all()
    )
    settings = get_settings()
    public_url = (
        settings.effective_setting("public_url").strip().rstrip("/")
        or str(request.base_url).rstrip("/")
    )
    feed_url = f"{public_url}/feeds/new-media/{quote(token, safe='')}.xml"
    content = build_rss_feed(
        events,
        feed_url=feed_url,
        public_url=public_url,
        abs_url=settings.effective_abs_url,
    )
    return Response(
        content=content,
        media_type="application/rss+xml",
        headers={
            "Cache-Control": "private, no-store",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if not setup_required():
        return RedirectResponse(url="/", status_code=303)
    settings = get_settings()
    csrf_token = create_csrf_token()
    response = templates.TemplateResponse(
        request,
        "setup.html",
        {
            "app_name": settings.app_name,
            "abs_url": settings.effective_abs_url if settings.abs_url_from_env else "",
            "abs_url_from_env": settings.abs_url_from_env,
            "abs_api_key_from_env": settings.abs_api_key_from_env,
            "admin_username": auth_username(),
            "admin_login_from_env": bool(settings.auth_password_from_env or settings.auth_password_hash_from_env),
            "csrf_token": csrf_token,
            "error": "",
            "page": "setup",
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


@router.post("/setup/test-connection")
async def setup_test_connection(request: Request):
    if not setup_required():
        return JSONResponse(
            {"ok": False, "message": "Setup is already complete."},
            status_code=409,
        )

    settings = get_settings()
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or request.headers.get("X-CSRF-Token") or "")
    if not validate_csrf_token(request, csrf_token):
        return JSONResponse(
            {"ok": False, "message": "Your setup form expired. Refresh the page and try again."},
            status_code=403,
        )

    abs_url = str(form.get("abs_url") or "").strip().rstrip("/")
    abs_api_key = str(form.get("abs_api_key") or "").strip()

    if settings.abs_url_from_env:
        abs_url = settings.effective_abs_url
    if settings.abs_api_key_from_env:
        abs_api_key = settings.effective_abs_api_key

    try:
        abs_url = validate_abs_url(abs_url)
    except ValueError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    if not abs_api_key or abs_api_key == "change_me":
        return JSONResponse(
            {"ok": False, "message": "Audiobookshelf API key is required."},
            status_code=400,
        )

    retry_after = setup_connection_retry_after(client_key(request))
    if retry_after:
        return JSONResponse(
            {"ok": False, "message": "Too many connection tests. Please try again shortly."},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )

    try:
        async with AudiobookshelfClient(settings) as client:
            await client.test_connection(abs_url, abs_api_key)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            message = "Audiobookshelf rejected the API key."
        elif exc.response.status_code == 404:
            message = "Audiobookshelf responded, but the API endpoint was not found. Check the URL."
        else:
            message = f"Audiobookshelf returned HTTP {exc.response.status_code}."
        return JSONResponse({"ok": False, "message": message}, status_code=400)
    except httpx.ConnectError:
        return JSONResponse(
            {"ok": False, "message": "Could not connect to Audiobookshelf. Check the URL and network."},
            status_code=400,
        )
    except httpx.TimeoutException:
        return JSONResponse(
            {"ok": False, "message": "Connection to Audiobookshelf timed out."},
            status_code=400,
        )
    except httpx.RequestError:
        return JSONResponse(
            {"ok": False, "message": "Audiobookshelf connection failed. Check the URL and SSL setting."},
            status_code=400,
        )

    return {"ok": True, "message": "Connection successful."}


async def run_initial_setup_import() -> None:
    scheduler = None
    try:
        scheduler = AbsulliScheduler(get_settings())
        await scheduler.poll_history()
        await scheduler.poll_activity()
        log.info("Initial setup import completed")
    except Exception as exc:
        log.warning("Initial setup import failed: %s", exc)
    finally:
        if scheduler is not None:
            await scheduler.client.aclose()


@router.post("/setup", response_class=HTMLResponse)
def setup_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    abs_url: str = Form(""),
    abs_api_key: str = Form(""),
    admin_username: str = Form("admin"),
    admin_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf_token: str = Form(""),
):
    if not setup_required():
        return RedirectResponse(url="/", status_code=303)

    settings = get_settings()

    def render_error(message: str, status_code: int = 400):
        new_csrf_token = create_csrf_token()
        response = templates.TemplateResponse(
            request,
            "setup.html",
            {
                "app_name": settings.app_name,
                "abs_url": settings.effective_abs_url if settings.abs_url_from_env else (abs_url or "").strip(),
                "abs_url_from_env": settings.abs_url_from_env,
                "abs_api_key_from_env": settings.abs_api_key_from_env,
                "admin_username": (admin_username or auth_username() or "admin").strip() or "admin",
                "admin_login_from_env": bool(settings.auth_password_from_env or settings.auth_password_hash_from_env),
                "csrf_token": new_csrf_token,
                "error": message,
                "page": "setup",
            },
            status_code=status_code,
        )
        set_csrf_cookie(response, new_csrf_token)
        return response

    if not validate_csrf_token(request, csrf_token):
        return render_error("Your setup form expired. Please try again.", status_code=403)

    abs_url = (abs_url or settings.effective_abs_url or "").strip().rstrip("/")
    abs_api_key = (abs_api_key or "").strip()
    admin_username = (admin_username or auth_username() or "admin").strip() or "admin"

    if settings.abs_url_from_env:
        abs_url = settings.effective_abs_url
    if settings.abs_api_key_from_env:
        abs_api_key = settings.effective_abs_api_key

    admin_login_from_env = bool(settings.auth_password_from_env or settings.auth_password_hash_from_env)

    try:
        abs_url = validate_abs_url(abs_url)
    except ValueError as exc:
        return render_error(str(exc))
    if not abs_api_key or abs_api_key == "change_me":
        return render_error("Audiobookshelf API key is required.")
    if not admin_login_from_env:
        if len(admin_password or "") < 8:
            return render_error("Admin password must be at least 8 characters.")
        if admin_password != confirm_password:
            return render_error("Admin passwords do not match.")

    values = {"setup_complete": "true"}
    if not settings.abs_url_from_env:
        values["abs_url"] = abs_url
    if not settings.abs_api_key_from_env:
        values["abs_api_key"] = abs_api_key
    if not settings.auth_username_from_env:
        values["auth_username"] = admin_username
    if not admin_login_from_env:
        values["auth_password_hash"] = password_hash(admin_password)

    set_setup_settings(values)

    background_tasks.add_task(run_initial_setup_import)

    response = RedirectResponse(url="/", status_code=303)
    set_session_cookie(response, admin_username)
    rotated_csrf_token = create_csrf_token()
    set_csrf_cookie(response, rotated_csrf_token)
    return response


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    settings = get_settings()
    if setup_required():
        return RedirectResponse(url="/setup", status_code=303)
    if not settings.auth_enabled:
        return RedirectResponse(url="/", status_code=303)

    csrf_token = create_csrf_token()
    response = templates.TemplateResponse(
        request,
        "login.html",
        {
            "app_name": settings.app_name,
            "next": safe_next_url(next),
            "csrf_token": csrf_token,
            "error": "",
            "page": "login",
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    csrf_token: str = Form(""),
):
    settings = get_settings()
    target = safe_next_url(next)

    if not validate_csrf_token(request, csrf_token):
        record_login_event(request, username=username, success=False, reason="csrf_failed")
        new_csrf_token = create_csrf_token()
        response = templates.TemplateResponse(
            request,
            "login.html",
            {
                "app_name": settings.app_name,
                "next": target,
                "csrf_token": new_csrf_token,
                "error": "Your login form expired. Please try again.",
                "page": "login",
            },
            status_code=403,
        )
        set_csrf_cookie(response, new_csrf_token)
        return response

    if is_login_limited(request):
        record_login_event(request, username=username, success=False, reason="rate_limited")
        retry_after = login_retry_after_seconds(request)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "app_name": settings.app_name,
                "next": target,
                "csrf_token": csrf_token,
                "error": "Too many failed login attempts. Try again later.",
                "page": "login",
            },
            status_code=429,
            headers={"Retry-After": str(retry_after or 1)},
        )

    if verify_login(username, password):
        clear_login_failures(request)
        record_login_event(request, username=username, success=True, reason="success")
        response = RedirectResponse(url=target, status_code=303)
        set_session_cookie(response, auth_username())
        rotated_csrf_token = create_csrf_token()
        set_csrf_cookie(response, rotated_csrf_token)
        return response

    record_login_failure(request)
    record_login_event(request, username=username, success=False, reason="invalid_credentials")
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "app_name": settings.app_name,
            "next": target,
            "csrf_token": csrf_token,
            "error": "Invalid username or password.",
            "page": "login",
        },
        status_code=401,
    )


@router.get("/logout")
def logout():
    response = RedirectResponse(url="/login", status_code=303)
    clear_session_cookie(response)
    clear_csrf_cookie(response)
    return response


@router.get("/covers/items/{item_id}")
async def item_cover(
    item_id: str,
    width: int = 300,
    height: int | None = None,
    fmt: str = "webp",
    db: Session = Depends(get_db),
):
    item_id = validate_cover_id(item_id, "item")
    try:
        item_found = media_item_exists(db, item_id)
    finally:
        db.close()
    if not item_found:
        raise HTTPException(status_code=404, detail="Cover not found")

    width = clamp_image_dimension(width, default=300) or 300
    height = clamp_image_dimension(height)
    fmt = clean_image_format(fmt)
    settings = get_settings()
    cache_key = cover_cache_key("item", item_id, width, height, fmt)

    cached_response = cached_cover_response_or_404(read_cover_cache(settings.data_dir, cache_key), "Cover not found")
    if cached_response:
        return cached_response

    try:
        async with AudiobookshelfClient(settings) as client:
            content, content_type, _cache_control = await client.get_item_cover(
                item_id=item_id,
                width=width,
                height=height,
                image_format=fmt,
            )
    except UpstreamResponseTooLarge as exc:
        raise HTTPException(status_code=502, detail="Audiobookshelf response exceeds the size limit") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            await cache_cover_not_found(settings, cache_key)
            raise HTTPException(
                status_code=404,
                detail="Cover not found",
                headers=cover_response_headers(NEGATIVE_COVER_CACHE_CONTROL, hit=False),
            ) from exc
        raise HTTPException(status_code=502, detail="Audiobookshelf cover request failed") from exc

    await run_in_threadpool(write_cover_cache, settings.data_dir, cache_key, content, content_type, COVER_CACHE_CONTROL)
    return Response(
        content=content,
        media_type=content_type,
        headers=cover_response_headers(COVER_CACHE_CONTROL, hit=False),
    )


@router.get("/notification-covers/items/{item_id}")
async def notification_item_cover(
    item_id: str,
    token: str,
    request: Request,
    width: int = 900,
    db: Session = Depends(get_db),
):
    if (
        width not in NOTIFICATION_COVER_WIDTHS
        or set(request.query_params) - {"token", "width"}
        or len(request.query_params.getlist("token")) != 1
        or len(request.query_params.getlist("width")) > 1
        or not valid_notification_cover_token(item_id, token, width)
    ):
        raise HTTPException(status_code=404, detail="Cover not found")
    response = await item_cover(item_id=item_id, width=width, height=None, fmt="webp", db=db)
    response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    return response


@router.get("/covers/authors/by-name/{author_name:path}")
async def author_cover_by_name(
    author_name: str,
    width: int = 420,
    height: int | None = None,
    fmt: str = "webp",
    db: Session = Depends(get_db),
):
    author_name = " ".join((author_name or "").split())
    if not author_name:
        raise HTTPException(status_code=404, detail="Author image not found")

    width = clamp_image_dimension(width, default=420) or 420
    height = clamp_image_dimension(height)
    fmt = clean_image_format(fmt)
    settings = get_settings()
    cache_key = cover_cache_key("author-name", author_name.casefold(), width, height, fmt)

    cached_response = cached_cover_response_or_404(read_cover_cache(settings.data_dir, cache_key), "Author image not found")
    if cached_response:
        return cached_response

    try:
        library_ids = [
            row[0]
            for row in (
                db.query(Library.abs_library_id)
                .filter(Library.is_active.is_(True))
                .all()
            )
        ]
    finally:
        db.close()

    try:
        async with AudiobookshelfClient(settings) as client:
            author_payload = await client.find_author_in_libraries(author_name, library_ids)
            author_id = author_payload_value(author_payload, "id", "authorId", "_id", "asin")
            if not author_id:
                await cache_cover_not_found(settings, cache_key)
                raise HTTPException(
                    status_code=404,
                    detail="Author image not found",
                    headers=cover_response_headers(NEGATIVE_COVER_CACHE_CONTROL, hit=False),
                )
            content, content_type, _cache_control = await client.get_author_image(
                author_id=author_id,
                width=width,
                height=height,
                image_format=fmt,
            )
    except HTTPException:
        raise
    except UpstreamResponseTooLarge as exc:
        raise HTTPException(status_code=502, detail="Audiobookshelf response exceeds the size limit") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            await cache_cover_not_found(settings, cache_key)
            raise HTTPException(
                status_code=404,
                detail="Author image not found",
                headers=cover_response_headers(NEGATIVE_COVER_CACHE_CONTROL, hit=False),
            ) from exc
        raise HTTPException(status_code=502, detail="Audiobookshelf author image request failed") from exc

    await run_in_threadpool(write_cover_cache, settings.data_dir, cache_key, content, content_type, COVER_CACHE_CONTROL)
    return Response(
        content=content,
        media_type=content_type,
        headers=cover_response_headers(COVER_CACHE_CONTROL, hit=False),
    )


@router.get("/covers/authors/{author_id}")
async def author_cover(
    author_id: str,
    width: int = 420,
    height: int | None = None,
    fmt: str = "webp",
    db: Session = Depends(get_db),
):
    author_id = validate_cover_id(author_id, "author")
    try:
        author_found = author_exists(db, author_id)
    finally:
        db.close()
    if not author_found:
        raise HTTPException(status_code=404, detail="Author image not found")

    width = clamp_image_dimension(width, default=420) or 420
    height = clamp_image_dimension(height)
    fmt = clean_image_format(fmt)
    settings = get_settings()
    cache_key = cover_cache_key("author", author_id, width, height, fmt)

    cached_response = cached_cover_response_or_404(read_cover_cache(settings.data_dir, cache_key), "Author image not found")
    if cached_response:
        return cached_response

    try:
        async with AudiobookshelfClient(settings) as client:
            content, content_type, _cache_control = await client.get_author_image(
                author_id=author_id,
                width=width,
                height=height,
                image_format=fmt,
            )
    except UpstreamResponseTooLarge as exc:
        raise HTTPException(status_code=502, detail="Audiobookshelf response exceeds the size limit") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            await cache_cover_not_found(settings, cache_key)
            raise HTTPException(
                status_code=404,
                detail="Author image not found",
                headers=cover_response_headers(NEGATIVE_COVER_CACHE_CONTROL, hit=False),
            ) from exc
        raise HTTPException(status_code=502, detail="Audiobookshelf author image request failed") from exc

    await run_in_threadpool(write_cover_cache, settings.data_dir, cache_key, content, content_type, COVER_CACHE_CONTROL)
    return Response(
        content=content,
        media_type=content_type,
        headers=cover_response_headers(COVER_CACHE_CONTROL, hit=False),
    )


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db)):
    settings = get_settings()
    stat_metric = clean_stat_metric(request.query_params.get("metric"))
    stat_days = clamp_days(request.query_params.get("days"), default=30)
    recent_type = clean_recent_type(request.query_params.get("recent_type"))
    recent_limit = clamp_recent_limit(request.query_params.get("recent_limit"), default=20)
    active = active_sessions_query(db).order_by(desc(ActivitySession.last_seen_at)).all()
    enrich_active_rows(db, active)
    since = utcnow() - timedelta(days=stat_days)
    history_count = db.query(ListeningHistory).filter(ListeningHistory.imported_at >= since).count()
    total_seconds = db.query(func.coalesce(func.sum(ListeningHistory.duration_seconds), 0)).scalar() or 0
    users = db.query(AbsUser).count()
    recent = db.query(ListeningHistory).order_by(desc(ListeningHistory.imported_at)).limit(10).all()
    recent_items_query = db.query(MediaItem)
    if recent_type != "all":
        recent_items_query = recent_items_query.filter(MediaItem.media_type == recent_type)
    recent_items = (
        recent_items_query
        .order_by(desc(MediaItem.added_at), desc(MediaItem.updated_at))
        .limit(recent_limit)
        .all()
    )
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "app_name": settings.app_name,
            "active": active,
            "history_count": history_count,
            "total_time": fmt_seconds(total_seconds),
            "users": users,
            "recent": recent,
            "recent_items": recent_items,
            "stat_cards": build_home_cards(db, stat_metric, stat_days),
            "library_cards": build_library_cards(db),
            "stat_metric": stat_metric,
            "stat_days": stat_days,
            "recent_type": recent_type,
            "recent_limit": recent_limit,
            "page": "dashboard",
        },
    )


@router.get("/activity", response_class=HTMLResponse)
def activity(request: Request, db: Session = Depends(get_db)):
    rows = active_sessions_query(db).order_by(desc(ActivitySession.last_seen_at)).limit(100).all()
    enrich_active_rows(db, rows)
    return templates.TemplateResponse(request, "activity.html", {"rows": rows, "page": "activity"})


@router.get("/history", response_class=HTMLResponse)
def history(request: Request, db: Session = Depends(get_db)):
    limit = history_page_size(request)
    selected_user_key = (request.query_params.get("user") or "").strip()
    selected_user = resolve_user(db, selected_user_key) if selected_user_key else None
    history_query = db.query(ListeningHistory)
    if selected_user_key:
        history_query = history_query.filter(user_history_filter(selected_user, selected_user_key))
    total = history_query.count()
    pagination = pagination_context(request, total, limit, "history entries")
    current_page = pagination["pagination"]["current_page"]
    rows = (
        history_query
        .order_by(desc(media_history_date()))
        .offset(query_offset(current_page, limit))
        .limit(limit)
        .all()
    )
    user_options = db.query(AbsUser).order_by(func.lower(func.coalesce(AbsUser.display_name, AbsUser.username)), AbsUser.username).all()
    context = {
        "rows": rows,
        "page": "history",
        "fmt_seconds": fmt_seconds,
        "history_user_url": history_user_url,
        "user_options": user_options,
        "selected_user_key": selected_user_key,
        "history_page_size_hidden_params": [("user", selected_user_key)] if selected_user_key else [],
    }
    context.update(history_page_size_context(limit))
    context.update(pagination)
    return templates.TemplateResponse(request, "history.html", context)


@router.get("/libraries", response_class=HTMLResponse)
def libraries(request: Request, db: Session = Depends(get_db)):
    limit = history_page_size(request)
    total = db.query(Library).filter(Library.is_active.is_(True)).count()
    pagination = pagination_context(request, total, limit, "active libraries")
    current_page = pagination["pagination"]["current_page"]
    rows = []
    libraries_query = (
        db.query(Library)
        .filter(Library.is_active.is_(True))
        .order_by(Library.display_order.asc(), Library.name.asc())
        .offset(query_offset(current_page, limit))
        .limit(limit)
        .all()
    )
    for library in libraries_query:
        imported_count = db.query(MediaItem).filter(MediaItem.library_id == library.abs_library_id).count()
        item_count = max(int(library.item_count or 0), int(imported_count or 0))
        recent_play = (
            db.query(func.max(media_history_date()))
            .filter(ListeningHistory.library_id == library.abs_library_id)
            .scalar()
        )
        rows.append(
            {
                "library": library,
                "icon": library_icon(library.media_type),
                "item_count": item_count,
                "recent_play": recent_play,
                "url": f"/libraries/{quote(library.abs_library_id, safe='')}",
            }
        )

    archived_rows = []
    archived_libraries = (
        db.query(Library)
        .filter(Library.is_active.is_(False))
        .order_by(Library.archived_at.desc(), Library.name.asc())
        .all()
    )
    for library in archived_libraries:
        cached_items = db.query(MediaItem).filter(MediaItem.library_id == library.abs_library_id).count()
        history_entries = (
            db.query(ListeningHistory)
            .filter(ListeningHistory.library_id == library.abs_library_id)
            .count()
        )
        archived_rows.append(
            {
                "library": library,
                "icon": library_icon(library.media_type),
                "cached_items": cached_items,
                "history_entries": history_entries,
                "url": f"/libraries/{quote(library.abs_library_id, safe='')}",
                "remove_url": f"/libraries/{quote(library.abs_library_id, safe='')}/remove",
            }
        )

    csrf_token = create_csrf_token()
    removed = str(request.query_params.get("removed") or "")
    removed_message = {
        "cache": "Cached library data removed. Listening history was kept.",
        "all": "Library and listening history permanently deleted.",
    }.get(removed, "")
    error_message = {
        "name": "Library name confirmation did not match.",
    }.get(str(request.query_params.get("error") or ""), "")

    response = templates.TemplateResponse(
        request,
        "libraries.html",
        {
            "page": "libraries",
            "libraries": rows,
            "archived_libraries": archived_rows,
            "library_total": total,
            "removed_message": removed_message,
            "error_message": error_message,
            "csrf_token": csrf_token,
            "fmt_seconds": fmt_seconds,
            **history_page_size_context(limit),
            **pagination,
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


@router.post("/libraries/{library_id}/remove", response_class=HTMLResponse)
async def remove_archived_library(library_id: str, request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your library form expired. Refresh and try again.")

    library = db.query(Library).filter(Library.abs_library_id == library_id).first()
    if not library:
        raise HTTPException(status_code=404, detail="Library not found")
    if library.is_active:
        raise HTTPException(status_code=409, detail="Active libraries cannot be removed from ABSulli")

    mode = str(form.get("mode") or "")
    if mode not in {"cache", "all"}:
        raise HTTPException(status_code=400, detail="Invalid library removal mode")
    if mode == "all" and str(form.get("confirm_name") or "").strip() != library.name:
        return RedirectResponse("/libraries?error=name", status_code=303)

    item_ids = {
        row[0]
        for row in (
            db.query(MediaItem.abs_item_id)
            .filter(MediaItem.library_id == library.abs_library_id)
            .all()
        )
        if row[0]
    }
    activity_filter = ActivitySession.library_id == library.abs_library_id
    if item_ids:
        activity_filter = or_(activity_filter, ActivitySession.abs_item_id.in_(item_ids))
    db.query(ActivitySession).filter(activity_filter).delete(synchronize_session=False)

    if mode == "all":
        history_filter = ListeningHistory.library_id == library.abs_library_id
        if item_ids:
            history_filter = or_(history_filter, ListeningHistory.abs_item_id.in_(item_ids))
        deleted_session_ids = [
            row[0]
            for row in db.query(ListeningHistory.abs_session_id).filter(history_filter).all()
            if row[0]
        ]
        remember_deleted_history_sessions(db, deleted_session_ids)
        db.query(ListeningHistory).filter(history_filter).delete(synchronize_session=False)

    db.query(MediaItem).filter(MediaItem.library_id == library.abs_library_id).delete(
        synchronize_session=False
    )
    digest = hashlib.sha256(library.abs_library_id.encode("utf-8")).hexdigest()[:24]
    baseline_keys = {
        f"notify_new_book_baseline_{digest}",
        f"notify_new_series_baseline_{digest}",
        f"notify_new_series_baseline_v2_{digest}",
        f"notify_series_membership_baseline_{digest}",
        f"notify_series_membership_baseline_v2_{digest}",
        f"notify_new_podcast_baseline_{digest}",
    }
    baseline_keys.update(
        f"notify_podcast_episode_baseline_{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:24]}"
        for item_id in item_ids
    )
    db.query(Setting).filter(Setting.key.in_(baseline_keys)).delete(synchronize_session=False)
    if mode == "all":
        db.delete(library)
    else:
        library.item_count = 0
    db.commit()
    return RedirectResponse(f"/libraries?removed={mode}", status_code=303)


@router.get("/libraries/{library_id}", response_class=HTMLResponse)
def library_detail(library_id: str, request: Request, db: Session = Depends(get_db)):
    library = db.query(Library).filter(Library.abs_library_id == library_id).first()
    if not library:
        raise HTTPException(status_code=404, detail="Library not found")

    limit = history_page_size(request)
    selected_user_key = (request.query_params.get("user") or "").strip()
    selected_user = resolve_user(db, selected_user_key) if selected_user_key else None
    library_filter = or_(
        ListeningHistory.library_id == library.abs_library_id,
        ListeningHistory.library_name == library.name,
    )
    history_query = db.query(ListeningHistory).filter(library_filter)
    if selected_user_key:
        history_query = history_query.filter(user_history_filter(selected_user, selected_user_key))
    total = history_query.count()
    pagination = pagination_context(request, total, limit, "history entries")
    pagination_data = pagination["pagination"]
    pagination_data["page_urls"] = {
        page: f"{url}#history"
        for page, url in pagination_data["page_urls"].items()
    }
    if pagination_data["previous_url"]:
        pagination_data["previous_url"] = f"{pagination_data['previous_url']}#history"
    if pagination_data["next_url"]:
        pagination_data["next_url"] = f"{pagination_data['next_url']}#history"
    current_page = pagination_data["current_page"]
    rows = (
        history_query
        .order_by(desc(media_history_date()))
        .offset(query_offset(current_page, limit))
        .limit(limit)
        .all()
    )
    user_options = db.query(AbsUser).order_by(
        func.lower(func.coalesce(AbsUser.display_name, AbsUser.username)),
        AbsUser.username,
    ).all()
    items = library_items(db, library.abs_library_id, limit=60)
    item_count = max(int(library.item_count or 0), db.query(MediaItem).filter(MediaItem.library_id == library.abs_library_id).count())

    return templates.TemplateResponse(
        request,
        "library_detail.html",
        {
            "page": "dashboard",
            "library": library,
            "library_icon": library_icon(library.media_type),
            "item_count": item_count,
            "items": items,
            "rows": rows,
            "history_user_url": history_user_url,
            "user_options": user_options,
            "selected_user_key": selected_user_key,
            "history_page_size_action": f"{request.url.path}#history",
            "history_page_size_hidden_params": [("user", selected_user_key)] if selected_user_key else [],
            **history_page_size_context(limit),
            **pagination,
            "recently_played": library_recently_played_items(db, library),
            "top_items": library_top_items(db, library),
            "window_stats": library_window_stats(db, library),
            "user_stats": library_user_stats(db, library),
            "fmt_seconds": fmt_seconds,
        },
    )


@router.get("/authors/{author_name:path}", response_class=HTMLResponse)
async def author_detail(author_name: str, request: Request, db: Session = Depends(get_db)):
    author_name = author_name.strip()
    if not author_name:
        raise HTTPException(status_code=404, detail="Author not found")

    limit = history_page_size(request)
    books = author_items(db, author_name)
    rows = author_history_rows(db, author_name, limit=limit)
    if not books and not rows:
        raise HTTPException(status_code=404, detail="Author not found")

    settings = get_settings()
    author_payload = None
    author_id = first_author_id_from_books(books)
    try:
        async with AudiobookshelfClient(settings) as client:
            if author_id:
                author_payload = await client.get_author(author_id)
            if not author_payload:
                library_ids = [
                    row[0]
                    for row in (
                        db.query(Library.abs_library_id)
                        .filter(Library.is_active.is_(True))
                        .all()
                    )
                ]
                author_payload = await client.find_author_in_libraries(author_name, library_ids)
                author_id = author_payload_value(author_payload, "id", "authorId", "_id", "asin") or author_id
            if author_id and (not author_payload or not author_payload_value(author_payload, "description", "desc", "bio", "biography", "summary")):
                author_payload = await client.get_author(author_id) or author_payload
    except Exception as exc:
        log.warning("Failed to enrich author %r from Audiobookshelf: %s", author_name, exc)
        author_payload = None

    description = clean_author_description(
        author_payload_value(author_payload, "description", "desc", "bio", "biography", "summary")
    )

    cover_item_id = author_cover_item_id(db, author_name)
    fallback_author_cover_url = f"/covers/items/{quote(cover_item_id, safe='')}" if cover_item_id else ""
    author_cover_url = f"/covers/authors/by-name/{quote(author_name, safe='')}"

    return templates.TemplateResponse(
        request,
        "author_detail.html",
        {
            "page": "history",
            "author": author_name,
            "author_id": author_id,
            "author_cover_url": author_cover_url,
            "fallback_author_cover_url": fallback_author_cover_url,
            "author_description": description,
            "books": books,
            "rows": rows,
            "history_user_url": history_user_url,
            **history_page_size_context(limit),
            "cover_item_id": cover_item_id,
            "window_stats": author_window_stats(db, author_name),
            "user_stats": author_user_stats(db, author_name),
            "fmt_seconds": fmt_seconds,
        },
    )

@router.get("/media/{item_id}", response_class=HTMLResponse)
def media_detail(item_id: str, request: Request, db: Session = Depends(get_db)):
    media_item = db.query(MediaItem).filter(MediaItem.abs_item_id == item_id).first()
    latest_history = (
        db.query(ListeningHistory)
        .filter(ListeningHistory.abs_item_id == item_id)
        .order_by(desc(ListeningHistory.imported_at))
        .first()
    )
    if not media_item and not latest_history:
        raise HTTPException(status_code=404, detail="Media item not found")

    limit = history_page_size(request)
    rows = (
        db.query(ListeningHistory)
        .filter(ListeningHistory.abs_item_id == item_id)
        .order_by(desc(media_history_date()))
        .limit(limit)
        .all()
    )
    title = resolve_media_title(media_item, latest_history, item_id)
    author = (media_item.author if media_item else "") or (latest_history.author if latest_history else "")
    media_type = (media_item.media_type if media_item else "") or (latest_history.media_type if latest_history else "unknown")
    library_name = (media_item.library_name if media_item else "") or (latest_history.library_name if latest_history else "")
    duration = (media_item.duration if media_item else 0) or 0

    return templates.TemplateResponse(
        request,
        "media_detail.html",
        {
            "page": "history",
            "item_id": item_id,
            "title": title,
            "author": author,
            "author_url": f"/authors/{quote(author, safe='')}" if author else "",
            "media_type": media_type,
            "library_name": library_name,
            "duration": duration,
            "media_item": media_item,
            "rows": rows,
            "history_user_url": history_user_url,
            **history_page_size_context(limit),
            "window_stats": media_window_stats(db, item_id),
            "user_stats": media_user_stats(db, item_id),
            "fmt_seconds": fmt_seconds,
        },
    )


@router.get("/users", response_class=HTMLResponse)
def users(request: Request, db: Session = Depends(get_db)):
    limit = history_page_size(request)
    total = db.query(AbsUser).count()
    pagination = pagination_context(request, total, limit, "active users")
    current_page = pagination["pagination"]["current_page"]
    rows = (
        db.query(AbsUser)
        .order_by(AbsUser.username)
        .offset(query_offset(current_page, limit))
        .limit(limit)
        .all()
    )
    summary_rows = db.query(AbsUser).order_by(AbsUser.username).limit(5).all()
    return templates.TemplateResponse(
        request,
        "users.html",
        {
            "rows": rows,
            "summary_rows": summary_rows,
            "page": "users",
            **history_page_size_context(limit),
            **pagination,
        },
    )


@router.get("/users/{user_key:path}", response_class=HTMLResponse)
def user_detail(user_key: str, request: Request, db: Session = Depends(get_db)):
    user_key = user_key.strip()
    user = resolve_user(db, user_key)
    limit = history_page_size(request)
    total = user_history_count(db, user, user_key)
    if not user and not total:
        raise HTTPException(status_code=404, detail="User not found")
    pagination = pagination_context(request, total, limit, "history entries")
    pagination_data = pagination["pagination"]
    pagination_data["page_urls"] = {
        page: f"{url}#history"
        for page, url in pagination_data["page_urls"].items()
    }
    if pagination_data["previous_url"]:
        pagination_data["previous_url"] = f"{pagination_data['previous_url']}#history"
    if pagination_data["next_url"]:
        pagination_data["next_url"] = f"{pagination_data['next_url']}#history"
    current_page = pagination_data["current_page"]
    rows = user_history_rows(
        db,
        user,
        user_key,
        limit=limit,
        offset=query_offset(current_page, limit),
    )

    display_name = user_display_name(user, user_key)
    return templates.TemplateResponse(
        request,
        "user_detail.html",
        {
            "page": "users",
            "user": user,
            "user_key": user_key,
            "display_name": display_name,
            "initial": user_initial(display_name),
            "rows": rows,
            "global_history_url": f"/history?{urlencode({'user': user.abs_user_id if user and user.abs_user_id else user_key})}",
            "history_page_size_action": f"{request.url.path}#history",
            **history_page_size_context(limit),
            **pagination,
            "window_stats": user_window_stats(db, user, user_key),
            "player_stats": user_player_stats(db, user, user_key),
            "library_stats": user_library_stats(db, user, user_key),
            "top_items": user_top_items(db, user, user_key),
            "recently_played": user_recently_played_items(db, user, user_key),
            "fmt_seconds": fmt_seconds,
        },
    )

@router.get("/search", response_class=HTMLResponse)
def search(request: Request, q: str = "", db: Session = Depends(get_db)):
    query = " ".join((q or "")[:200].split())
    like = f"%{query}%"
    media_items = []
    users = []
    libraries = []
    authors = []
    history_rows = []

    if query:
        media_items = (
            db.query(MediaItem)
            .filter(
                or_(
                    MediaItem.title.ilike(like),
                    MediaItem.author.ilike(like),
                    MediaItem.series.ilike(like),
                    MediaItem.library_name.ilike(like),
                )
            )
            .order_by(MediaItem.title.asc())
            .limit(30)
            .all()
        )
        users = (
            db.query(AbsUser)
            .filter(or_(AbsUser.username.ilike(like), AbsUser.display_name.ilike(like)))
            .order_by(AbsUser.username.asc())
            .limit(20)
            .all()
        )
        libraries = (
            db.query(Library)
            .filter(or_(Library.name.ilike(like), Library.media_type.ilike(like)))
            .order_by(Library.display_order.asc(), Library.name.asc())
            .limit(20)
            .all()
        )
        authors = (
            db.query(MediaItem.author, func.count(MediaItem.id).label("items"))
            .filter(MediaItem.author.ilike(like), MediaItem.author != "")
            .group_by(MediaItem.author)
            .order_by(desc("items"), MediaItem.author.asc())
            .limit(20)
            .all()
        )
        history_rows = (
            db.query(ListeningHistory)
            .filter(
                or_(
                    ListeningHistory.title.ilike(like),
                    ListeningHistory.author.ilike(like),
                    ListeningHistory.username.ilike(like),
                    ListeningHistory.library_name.ilike(like),
                    ListeningHistory.client.ilike(like),
                    ListeningHistory.device.ilike(like),
                    ListeningHistory.device_name.ilike(like),
                    ListeningHistory.model.ilike(like),
                )
            )
            .order_by(desc(media_history_date()))
            .limit(50)
            .all()
        )

    return templates.TemplateResponse(
        request,
        "search.html",
        {
            "page": "search",
            "search_query": query,
            "media_items": media_items,
            "users": users,
            "libraries": libraries,
            "authors": authors,
            "history_rows": history_rows,
            "fmt_seconds": fmt_seconds,
        },
    )


@router.get("/graphs", response_class=HTMLResponse)
def graphs(request: Request, db: Session = Depends(get_db)):
    stat_metric = clean_stat_metric(request.query_params.get("metric"))
    stat_days = clamp_days(request.query_params.get("days"), default=30)
    selected_user = clean_graph_user(request.query_params.get("user"))
    users = db.query(AbsUser).order_by(AbsUser.username.asc()).all()
    graph_data = build_graphs(db, stat_metric, stat_days, selected_user)
    return templates.TemplateResponse(
        request,
        "graphs.html",
        {
            "page": "graphs",
            "stat_metric": stat_metric,
            "stat_days": stat_days,
            "selected_user": selected_user,
            "users": users,
            "graph_data": graph_data,
        },
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db)):
    settings = get_settings()
    libraries = (
        db.query(Library)
        .filter(Library.is_active.is_(True))
        .order_by(Library.display_order.asc(), Library.name.asc())
        .all()
    )
    agent_context = agent_settings_context(settings, libraries)
    safe = {
        "ABS_URL": settings.effective_abs_url,
        "ABS_POLL_INTERVAL": settings.effective_abs_poll_interval,
        "ABS_HISTORY_POLL_INTERVAL": settings.effective_abs_history_poll_interval,
        "NOTIFICATION_AGENTS_ENABLED": sum(1 for agent in agent_context if agent["enabled"]),
    }
    active_tab = clean_settings_tab(request.query_params.get("tab") or ("notifications" if request.query_params.get("agent") else "general"))
    csrf_token = create_csrf_token()
    response = templates.TemplateResponse(
        request,
        "settings.html",
        {
            "settings": safe,
            "settings_tabs": settings_tab_context(active_tab),
            "settings_active_tab": active_tab,
            "network_settings": {
                "ABSULLI_HOST": settings.host,
                "ABSULLI_PORT": settings.port,
                "ABSULLI_TRUST_PROXY": bool_label(settings.effective_trust_proxy),
                "ABSULLI_COOKIE_SECURE": bool_label(settings.session_cookie_secure),
                "ABSULLI_SECURITY_CSP_ENABLED": bool_label(settings.effective_security_csp_enabled),
                "ABSULLI_SECURITY_HSTS_ENABLED": bool_label(settings.effective_security_hsts_enabled),
                "ABSULLI_METRICS_TOKEN": "Configured" if settings.effective_metrics_token else "Not configured",
                "ABS_VERIFY_SSL": bool_label(settings.effective_abs_verify_ssl),
                "ABS_REQUEST_TIMEOUT": settings.effective_abs_request_timeout,
            },
            "user_settings": [
                {"label": "Authentication", "value": "Enabled" if settings.auth_enabled else "Disabled"},
                {"label": "Admin Username", "value": auth_username()},
                {"label": "Session Length", "value": f"{settings.effective_auth_session_minutes} minutes"},
                {
                    "label": "Login Protection",
                    "value": (
                        f"{settings.effective_auth_login_max_attempts} attempts, "
                        f"{settings.effective_auth_login_window_seconds} second window, "
                        f"{settings.effective_auth_login_lockout_seconds} second lockout"
                    ),
                },
            ],
            "user_fields": user_settings_context_fields(settings),
            "about_settings": about_settings_context(settings, db, update_status(settings, __version__)),
            "about_data": about_data_context(db),
            "general_fields": general_settings_context(settings),
            "network_fields": network_settings_context(settings),
            "trusted_proxy_warning": settings.effective_trust_proxy and not settings.trusted_proxy_networks,
            "api_settings": api_settings_context(settings),
            "rss_feed": rss_feed_context(settings, str(request.base_url)),
            "gotify": gotify_settings_context(settings),
            "notification_agents": agent_context,
            "settings_saved": bool(request.query_params.get("saved")),
            "settings_error": request.query_params.get("error") or "",
            "page": "settings",
            "app_version": __version__,
            "csrf_token": csrf_token,
        },
    )
    set_csrf_cookie(response, csrf_token)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/settings/secret")
async def settings_secret(request: Request):
    form = await request.form()
    if not validate_csrf_token(request, str(form.get("csrf_token") or "")):
        return JSONResponse({"detail": "Invalid CSRF token"}, status_code=403, headers={"Cache-Control": "no-store"})
    settings = get_settings()
    if settings.auth_enabled and not read_session_cookie(request):
        return JSONResponse({"detail": "Session required"}, status_code=403, headers={"Cache-Control": "no-store"})
    kind = str(form.get("kind") or "")
    if kind == "api":
        value = settings.effective_api_token
    elif kind == "metrics":
        value = settings.effective_metrics_token
    elif kind == "rss":
        value = rss_feed_context(settings, str(request.base_url))["url"]
    else:
        raise HTTPException(status_code=404, detail="Unknown secret")
    return JSONResponse({"value": value or ""}, headers={"Cache-Control": "no-store"})


@router.get("/api/v1/jobs", response_class=JSONResponse)
def jobs_status(request: Request):
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="Scheduler is not available.")
    return {"jobs": scheduler.jobs()}


@router.post("/api/v1/jobs/{job_id}/run", response_class=JSONResponse)
async def jobs_run(request: Request, job_id: str):
    csrf_token = request.headers.get("X-CSRF-Token", "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings session expired. Refresh and try again.")
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="Scheduler is not available.")
    try:
        started = scheduler.run_now(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Job not found.")
    if not started:
        raise HTTPException(status_code=409, detail="Job is already running.")
    return {"started": True, "job_id": job_id}


@router.post("/api/v1/jobs/{job_id}/schedule", response_class=JSONResponse)
async def jobs_schedule(request: Request, job_id: str):
    csrf_token = request.headers.get("X-CSRF-Token", "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings session expired. Refresh and try again.")
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(status_code=503, detail="Scheduler is not available.")
    try:
        payload = await request.json()
        interval_seconds = payload.get("interval_seconds")
        if not isinstance(interval_seconds, int) or isinstance(interval_seconds, bool):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Select a valid schedule option.")
    try:
        job = scheduler.update_schedule(job_id, interval_seconds)
    except KeyError:
        raise HTTPException(status_code=404, detail="Job not found.")
    except PermissionError:
        raise HTTPException(status_code=409, detail="This schedule is managed by an environment variable.")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"updated": True, "job": job}


@router.post("/settings/users/revoke-sessions", response_class=HTMLResponse)
async def settings_users_revoke_sessions(request: Request):
    form = await request.form()
    if not validate_csrf_token(request, str(form.get("csrf_token") or "")):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")
    if getattr(request.state, "absulli_auth_method", "") != "session":
        raise HTTPException(status_code=403, detail="Browser session required.")
    rotate_session_version()
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response)
    clear_csrf_cookie(response)
    return response


@router.post("/settings/users", response_class=HTMLResponse)
async def settings_users_save(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    try:
        values, password_changed = user_values_from_form(settings, form)
    except ValueError as exc:
        return RedirectResponse(f"/settings?tab=users&error={quote(str(exc))}", status_code=303)

    previous_username = auth_username()
    set_setup_settings(values)
    username_changed = values.get("auth_username", previous_username) != previous_username
    revoke_sessions = bool(password_changed or username_changed)

    response = RedirectResponse("/settings?tab=users&saved=users", status_code=303)
    if revoke_sessions:
        rotate_session_version()
        set_session_cookie(response, values.get("auth_username") or auth_username())
    return response


@router.post("/settings/api", response_class=HTMLResponse)
async def settings_api_save(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    values = api_values_from_form(settings, form)
    if values:
        set_setup_settings(values)
    return RedirectResponse("/settings?tab=general&saved=api", status_code=303)


@router.post("/settings/api/regenerate", response_class=HTMLResponse)
async def settings_api_regenerate(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    try:
        regenerate_api_token(settings)
    except ValueError as exc:
        return RedirectResponse(f"/settings?tab=general&error={quote(str(exc))}", status_code=303)
    return RedirectResponse("/settings?tab=general&saved=api", status_code=303)


@router.post("/settings/rss", response_class=HTMLResponse)
async def settings_rss_save(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    set_setup_settings(rss_feed_values_from_form(form))
    return RedirectResponse("/settings?tab=notifications&saved=rss", status_code=303)


@router.post("/settings/rss/regenerate", response_class=HTMLResponse)
async def settings_rss_regenerate(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    regenerate_rss_feed_token()
    return RedirectResponse("/settings?tab=notifications&saved=rss", status_code=303)


@router.post("/settings/network/metrics-token/regenerate", response_class=HTMLResponse)
async def settings_metrics_token_regenerate(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    try:
        regenerate_metrics_token(settings)
    except ValueError as exc:
        return RedirectResponse(f"/settings?tab=network&error={quote(str(exc))}", status_code=303)
    return RedirectResponse("/settings?tab=network&saved=network", status_code=303)


@router.post("/settings/network", response_class=HTMLResponse)
async def settings_network_save(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    try:
        values = network_values_from_form(settings, form)
    except ValueError as exc:
        return RedirectResponse(f"/settings?tab=network&error={quote(str(exc))}", status_code=303)

    saved_values = {
        key: value
        for key, value in values.items()
        if not settings_field_from_env(settings, key)
    }
    set_setup_settings(saved_values)
    return RedirectResponse("/settings?tab=network&saved=network", status_code=303)


@router.post("/settings/general", response_class=HTMLResponse)
async def settings_general_save(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    try:
        values = general_values_from_form(settings, form)
    except ValueError as exc:
        return RedirectResponse(f"/settings?tab=general&error={quote(str(exc))}", status_code=303)

    saved_values = {
        key: value
        for key, value in values.items()
        if not settings_field_from_env(settings, key)
    }
    set_setup_settings(saved_values)
    return RedirectResponse("/settings?tab=general&saved=general", status_code=303)


@router.post("/settings/general/test")
async def settings_general_test(request: Request):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        return JSONResponse({"ok": False, "message": "Your settings form expired. Refresh and try again."}, status_code=403)

    settings = get_settings()
    try:
        values = general_values_from_form(settings, form)
    except ValueError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)

    try:
        async with AudiobookshelfClient(settings) as client:
            await client.test_connection(values["abs_url"], values["abs_api_key"])
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403}:
            message = "Audiobookshelf rejected the API key."
        elif exc.response.status_code == 404:
            message = "Audiobookshelf responded, but the API endpoint was not found. Check the URL."
        else:
            message = f"Audiobookshelf returned HTTP {exc.response.status_code}."
        return JSONResponse({"ok": False, "message": message}, status_code=400)
    except httpx.ConnectError:
        return JSONResponse({"ok": False, "message": "Could not connect to Audiobookshelf. Check the URL and network."}, status_code=400)
    except httpx.TimeoutException:
        return JSONResponse({"ok": False, "message": "Audiobookshelf connection timed out."}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        log.warning("Audiobookshelf settings test failed: %s", exc)
        return JSONResponse({"ok": False, "message": "Connection test failed. Check the URL and API key."}, status_code=400)

    return {"ok": True, "message": "Audiobookshelf connection successful."}


def webhook_custom_headers_from_form(form) -> str:
    names = [str(value or "").strip() for value in form.getlist("webhook_custom_header_name")]
    values = [str(value or "").strip() for value in form.getlist("webhook_custom_header_value")]
    if len(names) != len(values):
        raise ValueError("Webhook custom headers are incomplete")
    headers = {}
    try:
        previous = json.loads(get_setup_setting("webhook_custom_headers_json", "") or "{}")
    except (ValueError, TypeError):
        previous = {}
    authorization = "" if form.get("remove_webhook_authorization_header") == "on" else (str(form.get("webhook_authorization_header") or "").strip() or get_setup_setting("webhook_authorization_header", ""))
    for name, value in zip(names, values):
        if not name and not value:
            continue
        if name and not value:
            value = previous.get(name, "")
        if not name or not value:
            raise ValueError("Each webhook custom header needs both a name and value")
        if name.lower() == "authorization" and authorization:
            raise ValueError("Cannot use Authorization Header and a custom Authorization header together")
        headers[name] = value
    return json.dumps(headers, separators=(",", ":")) if headers else ""


@router.post("/settings/notifications/{agent_id}", response_class=HTMLResponse)
async def settings_notification_agent_save(request: Request, agent_id: str, db: Session = Depends(get_db)):
    if agent_id not in AGENT_FIELD_CONFIGS:
        raise HTTPException(status_code=404, detail="Unknown notification agent")

    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your settings form expired. Refresh and try again.")

    settings = get_settings()
    values: dict[str, str] = {}
    is_enabled = form.get("enabled") == "on"

    for meta in NOTIFICATION_EVENT_SETTINGS.values():
        setting_name = f"{agent_id}_{meta['setting']}"
        values[setting_name] = "true" if form.get(setting_name) == "on" else "false"

    values[f"{agent_id}_enabled"] = "true" if is_enabled else "false"
    values[f"{agent_id}_advanced_open"] = "true" if form.get(f"{agent_id}_advanced_open") == "true" else "false"
    libraries = (
        db.query(Library)
        .filter(Library.is_active.is_(True))
        .order_by(Library.display_order.asc(), Library.name.asc())
        .all()
    )
    values[f"{agent_id}_notification_libraries"] = notification_library_value_from_form(agent_id, form, libraries)
    if agent_id == "webhook":
        for event_type in NOTIFICATION_EVENT_SETTINGS:
            values[f"webhook_{event_type}_title_template"] = ""
            values[f"webhook_{event_type}_body_template"] = ""
    else:
        try:
            for event_type in NOTIFICATION_EVENT_SETTINGS:
                title_key = f"{agent_id}_{event_type}_title_template"
                body_key = f"{agent_id}_{event_type}_body_template"
                values[title_key] = validate_notification_template(str(form.get(title_key) or "").strip())
                values[body_key] = validate_notification_template(str(form.get(body_key) or "").strip())
        except ValueError as exc:
            return RedirectResponse(f"/settings?tab=notifications&agent={quote(agent_id)}&error={quote(str(exc))}", status_code=303)

    if agent_id == "webhook":
        try:
            values["webhook_authorization_header"] = "" if form.get("remove_webhook_authorization_header") == "on" else (str(form.get("webhook_authorization_header") or "").strip() or get_setup_setting("webhook_authorization_header", ""))
            values["webhook_custom_headers_json"] = webhook_custom_headers_from_form(form)
            values["webhook_payload_template"] = validate_webhook_json_template(str(form.get("webhook_payload_template") or WEBHOOK_DEFAULT_PAYLOAD))
            values["webhook_headers_json"] = ""
            values["webhook_send_full_context"] = "false"
            for event_type in NOTIFICATION_EVENT_SETTINGS:
                values[f"webhook_{event_type}_payload_template"] = ""
        except ValueError as exc:
            return RedirectResponse(f"/settings?tab=notifications&agent={quote(agent_id)}&error={quote(str(exc))}", status_code=303)

    if not is_enabled:
        if agent_id == "webhook":
            values["webhook_authorization_header"] = ""
            values["webhook_custom_headers_json"] = ""
        for field in AGENT_FIELD_CONFIGS[agent_id]["fields"]:
            field_name = str(field["name"])
            if not field_from_env(settings, field_name):
                values[field_name] = ""
        set_setup_settings(values)
        return RedirectResponse(f"/settings?tab=notifications&saved={quote(agent_id)}&agent={quote(agent_id)}", status_code=303)

    try:
        agent_values = agent_values_from_form(settings, agent_id, form)
    except ValueError as exc:
        return RedirectResponse(f"/settings?tab=notifications&agent={quote(agent_id)}&error={quote(str(exc))}", status_code=303)

    if not agent_required_fields_present(agent_id, agent_values):
        return RedirectResponse(f"/settings?tab=notifications&agent={quote(agent_id)}&error={quote(AGENT_FIELD_CONFIGS[agent_id]['label'] + ' required fields are missing')}", status_code=303)

    for field in AGENT_FIELD_CONFIGS[agent_id]["fields"]:
        field_name = str(field["name"])
        if not field_from_env(settings, field_name):
            values[field_name] = agent_values.get(field_name, "")

    set_setup_settings(values)
    return RedirectResponse(f"/settings?tab=notifications&saved={quote(agent_id)}&agent={quote(agent_id)}", status_code=303)


@router.post("/settings/notifications/{agent_id}/test")
async def settings_notification_agent_test(request: Request, agent_id: str):
    if agent_id not in AGENT_FIELD_CONFIGS:
        return JSONResponse({"ok": False, "message": "Unknown notification agent."}, status_code=404)

    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        return JSONResponse({"ok": False, "message": "Your settings form expired. Refresh and try again."}, status_code=403)

    if form.get("enabled") != "on":
        return JSONResponse({"ok": False, "message": f"{AGENT_FIELD_CONFIGS[agent_id]['label']} is disabled."}, status_code=400)

    try:
        values = agent_values_from_form(get_settings(), agent_id, form)
        if agent_id == "webhook":
            values["webhook_authorization_header"] = "" if form.get("remove_webhook_authorization_header") == "on" else (str(form.get("webhook_authorization_header") or "").strip() or get_setup_setting("webhook_authorization_header", ""))
            values["webhook_custom_headers_json"] = webhook_custom_headers_from_form(form)
            values["webhook_payload_template"] = validate_webhook_json_template(str(form.get("webhook_payload_template") or WEBHOOK_DEFAULT_PAYLOAD))
    except ValueError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)

    if not agent_required_fields_present(agent_id, values):
        return JSONResponse({"ok": False, "message": f"{AGENT_FIELD_CONFIGS[agent_id]['label']} required fields are missing."}, status_code=400)

    try:
        extra = {"event_type": "test"}
        if agent_id == "webhook":
            test_values = {name: "test" for name in NOTIFICATION_TEMPLATE_VARIABLES}
            test_values.update({
                "event_type": "test",
                "notification_title": "ABSulli test notification",
                "notification_body": "Webhook notifications are configured correctly.",
            })
            extra["webhook_payload"] = render_webhook_payload(values["webhook_payload_template"], test_values)
        await agent_from_values(agent_id, values).send(
            "ABSulli test notification",
            f"{AGENT_FIELD_CONFIGS[agent_id]['label']} notifications are configured correctly.",
            extra,
        )
    except Exception as exc:
        log.warning("%s test notification failed: %s", AGENT_FIELD_CONFIGS[agent_id]["label"], clean_notification_error(exc))
        return JSONResponse({"ok": False, "message": f"{AGENT_FIELD_CONFIGS[agent_id]['label']} test failed. Check the settings and network."}, status_code=502)

    return {"ok": True, "message": f"{AGENT_FIELD_CONFIGS[agent_id]['label']} test notification sent."}


@router.get("/notifications", response_class=HTMLResponse)
def notifications(request: Request, db: Session = Depends(get_db)):
    limit = history_page_size(request)
    selected_type = (request.query_params.get("type") or "").strip()
    selected_agent = (request.query_params.get("agent") or "").strip()
    selected_status = (request.query_params.get("status") or "").strip().lower()
    if selected_status not in {"delivered", "failed"}:
        selected_status = ""

    event_query = db.query(NotificationEvent)
    if selected_type:
        event_query = event_query.filter(NotificationEvent.event_type == selected_type)

    matching_delivery = exists().where(NotificationDelivery.event_id == NotificationEvent.id)
    failed_delivery = exists().where(
        and_(
            NotificationDelivery.event_id == NotificationEvent.id,
            NotificationDelivery.delivered.is_(False),
        )
    )

    if selected_agent:
        agent_delivery = exists().where(
            and_(
                NotificationDelivery.event_id == NotificationEvent.id,
                NotificationDelivery.agent == selected_agent,
            )
        )
        event_query = event_query.filter(agent_delivery)
        if selected_status:
            agent_status = exists().where(
                and_(
                    NotificationDelivery.event_id == NotificationEvent.id,
                    NotificationDelivery.agent == selected_agent,
                    NotificationDelivery.delivered.is_(selected_status == "delivered"),
                )
            )
            event_query = event_query.filter(agent_status)
    elif selected_status == "failed":
        event_query = event_query.filter(
            or_(
                failed_delivery,
                and_(~matching_delivery, NotificationEvent.delivered.is_(False)),
            )
        )
    elif selected_status == "delivered":
        event_query = event_query.filter(
            or_(
                and_(matching_delivery, ~failed_delivery),
                and_(~matching_delivery, NotificationEvent.delivered.is_(True)),
            )
        )

    total = event_query.count()
    pagination = pagination_context(request, total, limit, "notification entries")
    current_page = pagination["pagination"]["current_page"]
    events = (
        event_query
        .order_by(desc(NotificationEvent.created_at), desc(NotificationEvent.id))
        .offset(query_offset(current_page, limit))
        .limit(limit)
        .all()
    )

    event_ids = [event.id for event in events]
    delivery_map = {}
    if event_ids:
        deliveries = (
            db.query(NotificationDelivery)
            .filter(NotificationDelivery.event_id.in_(event_ids))
            .order_by(NotificationDelivery.id)
            .all()
        )
        for delivery in deliveries:
            delivery_map.setdefault(delivery.event_id, []).append(
                {
                    "agent": delivery.agent,
                    "label": AGENT_FIELD_CONFIGS.get(delivery.agent, {}).get(
                        "label",
                        "RSS" if delivery.agent == RSS_DELIVERY_AGENT else delivery.agent,
                    ),
                    "delivered": delivery.delivered,
                    "error": clean_notification_error(delivery.error),
                }
            )

    type_values = [value for value, in db.query(NotificationEvent.event_type).distinct().order_by(NotificationEvent.event_type).all()]
    type_options = [
        {
            "value": value,
            "label": NOTIFICATION_EVENT_SETTINGS.get(value, {}).get("label", value.replace("_", " ").title()),
        }
        for value in type_values
    ]
    agent_values = [value for value, in db.query(NotificationDelivery.agent).distinct().order_by(NotificationDelivery.agent).all()]
    agent_options = [
        {
            "value": value,
            "label": AGENT_FIELD_CONFIGS.get(value, {}).get(
                "label",
                "RSS" if value == RSS_DELIVERY_AGENT else value,
            ),
        }
        for value in agent_values
    ]
    rows = [{"event": event, "deliveries": delivery_map.get(event.id, [])} for event in events]
    notification_log_has_entries = db.query(NotificationEvent.id).first() is not None
    context = {
        "rows": rows,
        "page": "notifications",
        "type_options": type_options,
        "agent_options": agent_options,
        "selected_type": selected_type,
        "selected_agent": selected_agent,
        "selected_status": selected_status,
        "notification_log_has_entries": notification_log_has_entries,
        "history_page_size_hidden_params": [
            (name, value)
            for name, value in (("type", selected_type), ("agent", selected_agent), ("status", selected_status))
            if value
        ],
    }
    csrf_token = create_csrf_token()
    context["csrf_token"] = csrf_token
    context.update(history_page_size_context(limit))
    context.update(pagination)
    response = templates.TemplateResponse(request, "notifications.html", context)
    set_csrf_cookie(response, csrf_token)
    return response


@router.post("/notifications/clear", response_class=HTMLResponse)
async def notifications_clear(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    csrf_token = str(form.get("csrf_token") or "")
    if not validate_csrf_token(request, csrf_token):
        raise HTTPException(status_code=403, detail="Your notification log form expired. Refresh and try again.")

    db.query(NotificationDelivery).delete(synchronize_session=False)
    db.query(NotificationEvent).delete(synchronize_session=False)
    db.commit()
    return RedirectResponse("/notifications", status_code=303)
