from __future__ import annotations

from datetime import datetime, timezone
import html
import re

from absulli.core.time import utcnow
from typing import Any



def first_present(data: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def safe_float(value: Any, default: float = 0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def safe_text(value: Any, *preferred_keys: str) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for key in preferred_keys:
            nested = value.get(key)
            if nested not in (None, ""):
                return safe_text(nested)
        for key in ("displayName", "username", "deviceName", "clientName", "name", "model", "manufacturer", "ipAddress", "id"):
            nested = value.get(key)
            if nested not in (None, ""):
                return safe_text(nested)
        return ""
    if isinstance(value, list):
        parts = [safe_text(v) for v in value]
        return ", ".join(part for part in parts if part)
    return str(value)




def display_language(value: Any) -> str:
    language = safe_text(value).strip()
    if not language:
        return ""
    names = {
        "en": "English",
        "en-us": "English (US)",
        "en-gb": "English (UK)",
        "es": "Spanish",
        "fr": "French",
        "de": "German",
        "it": "Italian",
        "pt": "Portuguese",
        "nl": "Dutch",
        "pl": "Polish",
        "ja": "Japanese",
        "ko": "Korean",
        "zh": "Chinese",
        "ru": "Russian",
    }
    return names.get(language.casefold(), language)

def parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        if value > 10_000_000_000:
            value = value / 1000
        return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def clamp_percent(value: float) -> float:
    if value < 0:
        return 0
    if value > 100:
        return 100
    return value


def extract_author(row: dict[str, Any], item: dict[str, Any], media: dict[str, Any]) -> str:
    metadata = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
    authors = metadata.get("authors") or media.get("authors") or item.get("authors") or row.get("authors")
    if isinstance(authors, list):
        names = []
        for author in authors:
            if isinstance(author, dict):
                names.append(safe_text(author, "name", "authorName"))
            else:
                names.append(safe_text(author))
        return ", ".join(name for name in names if name)
    return safe_text(
        first_present(
            row,
            "author",
            "authorName",
            default=first_present(
                item,
                "author",
                "authorName",
                default=first_present(metadata, "author", "authorName", default=first_present(media, "author", "authorName", default="")),
            ),
        )
    )



def extract_author_id(row: dict[str, Any], item: dict[str, Any], media: dict[str, Any]) -> str:
    metadata = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
    authors = metadata.get("authors") or media.get("authors") or item.get("authors") or row.get("authors")
    if isinstance(authors, list) and authors:
        first = authors[0]
        if isinstance(first, dict):
            return safe_text(first.get("id") or first.get("authorId") or first.get("asin") or "")
    author = metadata.get("author") or media.get("author") or item.get("author") or row.get("author")
    if isinstance(author, dict):
        return safe_text(author.get("id") or author.get("authorId") or "")
    return safe_text(
        first_present(
            row,
            "authorId",
            default=first_present(item, "authorId", default=first_present(metadata, "authorId", default=first_present(media, "authorId", default=""))),
        )
    )

def extract_library_id(row: dict[str, Any], item: dict[str, Any]) -> str:
    library = row.get("library") or item.get("library") or {}
    return safe_text(first_present(row, "libraryId", default=first_present(item, "libraryId", default=first_present(library, "id", default=""))))


def extract_library_name(row: dict[str, Any], item: dict[str, Any]) -> str:
    library = row.get("library") or item.get("library") or {}
    return safe_text(first_present(row, "libraryName", default=first_present(item, "libraryName", default=first_present(library, "name", default=""))))


def extract_device_fields(row: dict[str, Any]) -> dict[str, str]:
    device_obj = first_present(row, "device", "deviceInfo", default={})
    client_obj = first_present(row, "client", "player", default={})
    device_name = safe_text(device_obj, "deviceName", "name")
    model = safe_text(device_obj, "model", "deviceName", "name")
    client = safe_text(client_obj, "clientName", "name")
    if not client:
        client = safe_text(device_obj, "clientName")
    device = device_name or model or safe_text(device_obj)
    return {
        "device": device,
        "device_name": device_name or device,
        "model": model or "unknown",
        "client": client or "unknown",
    }


UNKNOWN_TEXTS = {"", "unknown", "none", "null"}


def is_unknown_text(value: Any) -> bool:
    return safe_text(value).strip().casefold() in UNKNOWN_TEXTS


def _has_playback_shape(row: dict[str, Any]) -> bool:
    item = row.get("libraryItem") or row.get("mediaItem") or row.get("item") or {}
    media = item.get("media") if isinstance(item, dict) else None
    if row.get("media"):
        media = row.get("media")

    if isinstance(item, dict) and item:
        return True
    if isinstance(media, dict) and media:
        return True
    if first_present(row, "libraryItemId", "mediaItemId", "itemId", default=""):
        return True

    title = safe_text(first_present(row, "displayTitle", "title", default=""))
    media_type = safe_text(first_present(row, "mediaType", "type", default=""))
    has_timing = any(
        safe_float(first_present(row, key, default=0)) > 0
        for key in ("duration", "currentTime", "timeListening", "durationListening")
    )
    return (not is_unknown_text(title) or not is_unknown_text(media_type)) and has_timing


def _merge_user_context(session: dict[str, Any], user_row: dict[str, Any]) -> dict[str, Any]:
    merged = dict(session)
    user = merged.get("user") if isinstance(merged.get("user"), dict) else {}
    merged["user"] = {**user_row, **user}
    for source_key, target_key in (("id", "userId"), ("username", "username"), ("name", "username")):
        if not merged.get(target_key) and user_row.get(source_key):
            merged[target_key] = user_row[source_key]
    return merged


def _online_rows(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        candidates = payload
    else:
        candidates = (
            payload.get("openSessions")
            or payload.get("sessions")
            or payload.get("activeSessions")
            or payload.get("listeningSessions")
            or payload.get("usersOnline")
            or []
        )

    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        nested_session = first_present(
            candidate,
            "currentListeningSession",
            "listeningSession",
            "currentSession",
            "session",
            default={},
        )
        if isinstance(nested_session, dict) and nested_session:
            rows.append(_merge_user_context(nested_session, candidate))
            continue

        if _has_playback_shape(candidate):
            rows.append(candidate)

    return rows


def _normalized_is_playback_session(session: dict[str, Any]) -> bool:
    if session.get("abs_item_id"):
        return True
    if safe_float(session.get("duration")) > 0 or safe_float(session.get("current_time")) > 0:
        return True
    if safe_float(session.get("time_listening")) > 0:
        return True
    if not is_unknown_text(session.get("title")) and not is_unknown_text(session.get("media_type")):
        return True
    return False


def normalize_online_payload(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    rows = _online_rows(payload)
    now = utcnow()
    normalized: list[dict[str, Any]] = []
    for row in rows:
        item = row.get("libraryItem") or row.get("mediaItem") or row.get("item") or {}
        media = item.get("media") or row.get("media") or {}
        user = row.get("user") or {}
        title = safe_text(first_present(row, "displayTitle", "title", default=first_present(item, "title", "name", default=first_present(media, "title", default="Unknown"))))
        duration = safe_float(first_present(row, "duration", default=first_present(media, "duration", default=0)))
        current_time = safe_float(first_present(row, "currentTime", "progress", default=0))
        time_listening = safe_float(first_present(row, "timeListening", "durationListening", default=0))
        progress = clamp_percent(round((current_time / duration) * 100, 4)) if duration else 0
        user_id = safe_text(first_present(row, "userId", default=first_present(user, "id", default="unknown")))
        session_id = safe_text(first_present(row, "id", "sessionId", "socketId", default=f"{user_id}:{title}"))
        started = parse_ts(first_present(row, "startedAt", "startTime", "createdAt", default=None))
        updated = parse_ts(first_present(row, "updatedAt", "lastUpdate", default=None))
        device_fields = extract_device_fields(row)
        session = {
            "session_key": session_id,
            "abs_user_id": user_id,
            "username": safe_text(first_present(row, "username", default=first_present(user, "username", "name", default=user_id))),
            "abs_item_id": safe_text(first_present(row, "libraryItemId", "mediaItemId", "itemId", default=first_present(item, "id", default=""))),
            "title": title,
            "author": extract_author(row, item, media),
            "media_type": safe_text(first_present(row, "mediaType", default=first_present(item, "mediaType", "type", default="unknown"))),
            "library_id": extract_library_id(row, item),
            "library_name": extract_library_name(row, item),
            **device_fields,
            "ip_address": safe_text(first_present(row, "ipAddress", "ip", default=""), "ipAddress", "ip"),
            "started_at": started or now,
            "updated_at": updated,
            "current_time": current_time,
            "duration": duration,
            "time_listening": time_listening,
            "progress": progress,
            "last_seen_at": now,
        }
        if _normalized_is_playback_session(session):
            normalized.append(session)
    return normalized


def normalize_user_payload(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    rows = payload if isinstance(payload, list) else payload.get("users", [])
    normalized = []
    for row in rows:
        if isinstance(row, dict):
            normalized.append(
                {
                    "abs_user_id": safe_text(row.get("id") or row.get("userId") or row.get("username")),
                    "username": safe_text(row.get("username") or row.get("name") or "unknown"),
                    "display_name": safe_text(row.get("displayName") or row.get("name") or ""),
                    "is_active": not row.get("isDisabled", False),
                }
            )
    return normalized


def normalize_library_payload(payload: dict[str, Any] | list[Any]) -> list[dict[str, Any]]:
    rows = payload if isinstance(payload, list) else payload.get("libraries", [])
    normalized = []
    for row in rows:
        if isinstance(row, dict):
            library = {
                "abs_library_id": safe_text(row.get("id") or ""),
                "name": safe_text(row.get("name") or "Unknown"),
                "media_type": safe_text(row.get("mediaType") or row.get("type") or "unknown"),
                "display_order": int(row.get("displayOrder") or 0),
            }
            for count_key in ("numItems", "itemCount", "items"):
                count = row.get(count_key)
                if count is None or isinstance(count, (dict, list)):
                    continue
                try:
                    library["item_count"] = max(int(count), 0)
                except (ValueError, TypeError):
                    pass
                break
            normalized.append(library)
    return [row for row in normalized if row["abs_library_id"]]



def _plain_text(value: Any) -> str:
    raw = safe_text(value)
    if not raw:
        return ""
    raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    raw = re.sub(r"</p\s*>", "\n\n", raw, flags=re.IGNORECASE)
    raw = re.sub(r"<[^>]+>", "", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r"\n[ \t]+", "\n", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return raw.strip()


def normalize_item_notification_context(payload: dict[str, Any]) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    row = payload.get("libraryItem") if isinstance(payload.get("libraryItem"), dict) else payload
    media = row.get("media") or {}
    metadata = media.get("metadata") or row.get("metadata") or {}
    series = ""
    series_items = metadata.get("series") or media.get("series") or row.get("series")
    if isinstance(series_items, list) and series_items:
        first = series_items[0]
        series = safe_text(first.get("name") or first.get("series") or "") if isinstance(first, dict) else safe_text(first)
    elif series_items:
        series = safe_text(series_items)
    if not series:
        series = safe_text(
            metadata.get("seriesName")
            or media.get("seriesName")
            or row.get("seriesName")
            or ""
        )
    authors = metadata.get("authors")
    narrators = metadata.get("narrators")
    author = extract_author(row, row, media) or safe_text(metadata.get("authorName") or metadata.get("author") or "")
    if not author and isinstance(authors, list):
        author = ", ".join(safe_text(item.get("name") if isinstance(item, dict) else item) for item in authors if item)
    narrator = safe_text(metadata.get("narratorName") or metadata.get("narrator") or "")
    if not narrator and isinstance(narrators, list):
        narrator = ", ".join(safe_text(item.get("name") if isinstance(item, dict) else item) for item in narrators if item)
    title = safe_text(row.get("title") or media.get("title") or metadata.get("title") or "")
    return {
        "title": title,
        "subtitle": safe_text(metadata.get("subtitle") or ""),
        "author": author,
        "narrator": narrator,
        "series": series,
        "publisher": safe_text(metadata.get("publisher") or ""),
        "description": _plain_text(metadata.get("description") or ""),
        "isbn": safe_text(metadata.get("isbn") or ""),
        "asin": safe_text(metadata.get("asin") or ""),
        "language": display_language(metadata.get("language") or ""),
        "itunes_id": safe_text(metadata.get("itunesId") or metadata.get("itunesID") or metadata.get("itunes_id") or ""),
        "year": safe_text(metadata.get("publishedYear") or metadata.get("releaseDate") or metadata.get("publishedDate") or ""),
        "podcast": safe_text(metadata.get("title") or "") if safe_text(row.get("mediaType") or row.get("type") or "").lower() == "podcast" else "",
        "podcast_description": _plain_text(metadata.get("description") or "") if safe_text(row.get("mediaType") or row.get("type") or "").lower() == "podcast" else "",
    }

def normalize_podcast_playback_context(payload: dict[str, Any], episode_title: str = "", episode_id: str = "") -> dict[str, str]:
    context = normalize_item_notification_context(payload)
    if not context:
        return {}
    row = payload.get("libraryItem") if isinstance(payload.get("libraryItem"), dict) else payload
    media = row.get("media") or {}
    episodes = media.get("episodes") if isinstance(media.get("episodes"), list) else []
    wanted_id = safe_text(episode_id)
    wanted_title = safe_text(episode_title)
    selected = None
    if wanted_id:
        selected = next((episode for episode in episodes if isinstance(episode, dict) and safe_text(episode.get("id")) == wanted_id), None)
    if selected is None and wanted_title:
        folded = wanted_title.casefold()
        selected = next((episode for episode in episodes if isinstance(episode, dict) and safe_text(episode.get("title")).casefold() == folded), None)
    podcast_title = context.get("podcast") or context.get("title") or ""
    episode_name = safe_text(selected.get("title") if isinstance(selected, dict) else wanted_title) or wanted_title
    episode_description = _plain_text(
        (selected.get("description") or selected.get("subtitle") or "") if isinstance(selected, dict) else ""
    )
    context["podcast"] = podcast_title
    context["podcast_description"] = context.get("podcast_description") or context.get("description") or ""
    context["episode"] = episode_name
    context["episode_description"] = episode_description
    context["title"] = episode_name or podcast_title
    context["description"] = episode_description
    return context


def normalize_media_item_payload(payload: dict[str, Any] | list[Any], library_id: str = "", library_name: str = "") -> list[dict[str, Any]]:
    rows = payload if isinstance(payload, list) else payload.get("results") or payload.get("items") or payload.get("libraryItems") or []
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        media = row.get("media") or {}
        metadata = media.get("metadata") or row.get("metadata") or {}
        title = safe_text(row.get("title") or media.get("title") or metadata.get("title") or "Unknown")
        added_at = parse_ts(row.get("addedAt") or row.get("createdAt") or row.get("ctime"))
        series = ""
        series_id = ""
        series_items = metadata.get("series") or media.get("series") or row.get("series")
        if isinstance(series_items, list) and series_items:
            first = series_items[0]
            if isinstance(first, dict):
                series = safe_text(first.get("name") or first.get("series") or "")
                series_id = safe_text(first.get("id") or first.get("seriesId") or "")
            else:
                series = safe_text(first)
        elif series_items:
            series = safe_text(series_items)
        if not series:
            series = safe_text(
                metadata.get("seriesName")
                or media.get("seriesName")
                or row.get("seriesName")
                or ""
            )
        normalized.append(
            {
                "abs_item_id": safe_text(row.get("id") or row.get("libraryItemId") or ""),
                "library_id": safe_text(row.get("libraryId") or library_id),
                "library_name": library_name,
                "media_type": safe_text(row.get("mediaType") or row.get("type") or "unknown"),
                "title": title,
                "author": extract_author(row, row, media) or safe_text(metadata.get("authorName") or metadata.get("author") or ""),
                "author_id": extract_author_id(row, row, media),
                "narrator": safe_text(metadata.get("narratorName") or metadata.get("narrator") or ""),
                "series": series,
                "series_id": series_id,
                "subtitle": safe_text(metadata.get("subtitle") or ""),
                "publisher": safe_text(metadata.get("publisher") or ""),
                "description": _plain_text(metadata.get("description") or ""),
                "isbn": safe_text(metadata.get("isbn") or ""),
                "asin": safe_text(metadata.get("asin") or ""),
                "language": display_language(metadata.get("language") or ""),
                "itunes_id": safe_text(metadata.get("itunesId") or metadata.get("itunesID") or metadata.get("itunes_id") or ""),
                "year": safe_text(metadata.get("publishedYear") or metadata.get("releaseDate") or metadata.get("publishedDate") or ""),
                "duration": safe_float(media.get("duration") or row.get("duration")),
                "size_bytes": safe_float(row.get("size") or row.get("sizeBytes") or media.get("size")),
                "added_at": added_at,
            }
        )
    return [row for row in normalized if row["abs_item_id"]]


def normalize_history_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("sessions") or payload.get("listeningSessions") or payload.get("results") or []
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = row.get("libraryItem") or row.get("item") or {}
        media = item.get("media") or row.get("media") or {}
        user = row.get("user") or {}
        duration_seconds = safe_float(first_present(row, "timeListening", "duration", default=0))
        current_time = safe_float(first_present(row, "currentTime", default=0))
        item_duration = safe_float(first_present(row, "duration", default=first_present(media, "duration", default=0)))
        progress = safe_float(first_present(row, "progress", default=0))
        if not progress and item_duration and current_time:
            progress = (current_time / item_duration) * 100
        device_fields = extract_device_fields(row)
        normalized.append(
            {
                "abs_session_id": safe_text(first_present(row, "id", "sessionId", default="")),
                "abs_user_id": safe_text(first_present(row, "userId", default=first_present(user, "id", default="unknown"))),
                "username": safe_text(first_present(row, "username", default=first_present(user, "username", "name", default="unknown"))),
                "abs_item_id": safe_text(first_present(row, "libraryItemId", default=first_present(item, "id", default=""))),
                "title": safe_text(first_present(row, "displayTitle", "title", default=first_present(item, "title", "name", default="Unknown"))),
                "author": extract_author(row, item, media),
                "media_type": safe_text(first_present(row, "mediaType", default=first_present(item, "mediaType", "type", default="unknown"))),
                "library_id": extract_library_id(row, item),
                "library_name": extract_library_name(row, item),
                "started_at": parse_ts(first_present(row, "startedAt", "startTime", "createdAt", default=None)),
                "updated_at": parse_ts(first_present(row, "updatedAt", "lastUpdate", default=None)),
                "duration_seconds": duration_seconds,
                "current_time": current_time,
                "progress": clamp_percent(progress),
                **device_fields,
            }
        )
    return [row for row in normalized if row["abs_session_id"]]
