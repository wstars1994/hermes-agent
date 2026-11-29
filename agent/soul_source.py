"""Remote SOUL.md (``soul.url_template`` / ``soul.url``): fetch over HTTP(S), cache, never raise.

The identity file can live outside HERMES_HOME so one source serves every machine. This module
owns the network fetch and the on-disk cache; ``agent.prompt_builder.load_soul_md`` keeps owning
the identity-slot contract (injection scan, truncation, fallback to the local file).

Per-session identity: ``soul.url_template`` interpolates the session's ``{platform}`` /
``{chat_id}`` / ``{session_id}`` / ``{user_id}`` / ``{session_key}`` (percent-encoded), so each
conversation can read its own soul. ``{session_key}`` is the gateway's stable per-conversation
key — on the API server the client's declared ``X-Hermes-Session-Key`` — stable across ``/new``,
unlike the rotating ``session_id``. The template is tried before the global ``soul.url``; a
template that this session cannot resolve is skipped.

Fallback ladder: a fresh cache -> the remote URL -> the last successful cache, for the session URL
and then the global URL. When those fail the caller reads ``<home>/SOUL.md`` and finally the
built-in default identity. A fetch never raises and never blocks longer than the context-file read
deadline, so a dead URL costs one bounded wait at session build and the cache answers afterwards.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import quote, urlparse

from hermes_constants import get_hermes_home
from utils import atomic_json_write, read_json_or_empty

logger = logging.getLogger(__name__)

#: Cache lifetime when ``soul.cache_ttl_seconds`` is absent (0 in config = refetch every build).
DEFAULT_CACHE_TTL_SECONDS = 300.0
#: Read deadline when ``context_file_read_timeout`` is absent; mirrors prompt_builder's default.
DEFAULT_READ_TIMEOUT_SECONDS = 5.0
#: Hard cap on the downloaded body: SOUL.md is a prompt file, not a dataset.
MAX_REMOTE_BYTES = 1_000_000

_CACHE_DIR = "remote_soul"
_URL_SCHEMES = ("http", "https")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_PLACEHOLDERS = frozenset({"platform", "chat_id", "session_id", "user_id", "session_key"})

# URLs already warned about, so a broken ``soul.url`` does not log on every session build.
_WARNED_URLS: set[str] = set()


def _warn_once(url: str, message: str, *args: Any) -> None:
    """Log *message* at WARNING the first time this process fails for *url*, debug afterwards."""
    if url in _WARNED_URLS:
        logger.debug(message, *args)
        return
    _WARNED_URLS.add(url)
    logger.warning(message, *args)


@dataclass(frozen=True)
class SoulSettings:
    url: str
    url_template: str
    cache_ttl_seconds: float
    read_timeout_seconds: float


@dataclass(frozen=True)
class SoulScope:
    """The per-session identities a ``soul.url_template`` may interpolate."""

    platform: str = ""
    chat_id: str = ""
    session_id: str = ""
    user_id: str = ""
    #: The gateway's stable per-conversation key (API server: ``X-Hermes-Session-Key``).
    session_key: str = ""

    def values(self) -> dict[str, str]:
        return {
            "platform": self.platform, "chat_id": self.chat_id,
            "session_id": self.session_id, "user_id": self.user_id,
            "session_key": self.session_key,
        }


def scope_for_agent(agent: Any) -> SoulScope:
    """Session identity for a live agent; fields this surface does not carry stay empty."""
    scope = SoulScope(
        platform=str(getattr(agent, "platform", "") or ""),
        chat_id=str(getattr(agent, "_chat_id", "") or ""),
        session_id=str(getattr(agent, "session_id", "") or ""),
        user_id=str(getattr(agent, "_user_id", "") or ""),
        session_key=str(getattr(agent, "_gateway_session_key", "") or ""),
    )
    # Debug aid for ``soul.url_template`` resolution: which stable conversation key (and rotating
    # runtime id) this surface actually carries. Ids only — never the chat/user identity itself.
    logger.info("soul scope: platform=%s session_id=%s session_key=%s",
                scope.platform or "-", scope.session_id or "-", scope.session_key or "-")
    return scope


@dataclass(frozen=True)
class RemoteSoul:
    """A usable remote identity: the text plus where it came from (for logs and ``/context``)."""

    content: str
    origin: str  # "remote" | "cache"
    cache_path: Path
    session_scoped: bool = False  # came from ``soul.url_template`` rather than ``soul.url``


class _NotModified(Exception):
    """The server answered 304, so the cached copy is still current."""


def _config_for(home: Path) -> dict[str, Any]:
    """The config of *home*'s profile (ambient when it is the active one). ``{}`` on any failure.

    ``home_override`` callers may sit on a thread that lost the HERMES_HOME ContextVar (#50233);
    reading config through the ambient home there would apply another profile's settings.
    """
    try:
        from hermes_cli.config import load_config_readonly
        if Path(home) == get_hermes_home():
            return load_config_readonly()
        from hermes_cli.config_effective import load_user_config_effective
        return load_user_config_effective(Path(home) / "config.yaml")
    except Exception as e:
        logger.debug("Could not read SOUL settings for %s: %s", home, e, exc_info=True)
        return {}


def _number(value: Any, default: float, *, allow_zero: bool) -> float:
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    if numeric and (value > 0 or (allow_zero and value == 0)):
        return float(value)
    return default


def soul_settings(home: Path) -> SoulSettings:
    """Resolve ``soul.*`` for *home*'s profile, with defaults applied."""
    config = _config_for(home)
    soul = config.get("soul") if isinstance(config.get("soul"), dict) else {}
    url = soul.get("url")
    url_template = soul.get("url_template")
    return SoulSettings(
        url=url.strip() if isinstance(url, str) else "",
        url_template=url_template.strip() if isinstance(url_template, str) else "",
        cache_ttl_seconds=_number(soul.get("cache_ttl_seconds"), DEFAULT_CACHE_TTL_SECONDS, allow_zero=True),
        read_timeout_seconds=_number(config.get("context_file_read_timeout"), DEFAULT_READ_TIMEOUT_SECONDS,
                                     allow_zero=False),
    )


def _is_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme.lower() in _URL_SCHEMES and bool(parsed.netloc)


def _safe_url(url: str) -> str:
    """*url* without query/fragment — a token in the query string must stay out of the logs."""
    parsed = urlparse(url)
    if not parsed.netloc:
        return "<invalid URL>"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _cache_path(home: Path, url: str) -> Path:
    """One cache file per resolved URL (a per-chat template yields one per chat)."""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return Path(home) / "cache" / _CACHE_DIR / f"{digest}.json"


def _template_url(template: str, scope: Optional[SoulScope]) -> Optional[str]:
    """The session's URL, or None when there is no scope or a referenced value is empty.

    Placeholder values are percent-encoded, so a chat/user id can never add a path segment or host.
    A template without placeholders belongs in ``soul.url`` and is ignored here.
    """
    if not template or scope is None:
        return None
    names = set(_PLACEHOLDER_RE.findall(template))
    if not names:
        return None
    values = scope.values()
    if any(not values.get(name) for name in names):
        return None
    return _PLACEHOLDER_RE.sub(lambda m: quote(values[m.group(1)], safe=""), template)


def _read_cache(path: Path, url: str) -> tuple[Optional[str], dict[str, Any]]:
    """``(content, meta)`` from the cache; content is None when missing, empty or from another URL."""
    meta = read_json_or_empty(path)
    content = meta.get("content") if meta.get("url") == url else None
    if not isinstance(content, str) or not content.strip():
        return None, meta
    return content, meta


def _cache_age(meta: dict[str, Any]) -> Optional[float]:
    fetched_at = meta.get("fetched_at")
    if not isinstance(fetched_at, (int, float)):
        return None
    age = time.time() - float(fetched_at)
    return age if age >= 0 else None


def _store_cache(path: Path, url: str, content: str, *, etag: str = "", last_modified: str = "") -> None:
    """Persist the last good copy; a read-only home falls back to the network next time."""
    try:
        from hermes_constants import mkdir_under_hermes_home
        mkdir_under_hermes_home(path.parent)
        atomic_json_write(path, {
            "url": url, "content": content, "fetched_at": time.time(),
            "etag": etag, "last_modified": last_modified,
        }, mode=0o600)
    except Exception as e:
        logger.debug("Could not cache remote SOUL.md at %s: %s", path, e, exc_info=True)


def _response_encoding(content_type: str) -> str:
    """The declared charset, else UTF-8 (requests would guess ISO-8859-1 for a bare ``text/*``)."""
    marker = "charset="
    index = content_type.lower().find(marker)
    if index == -1:
        return "utf-8-sig"
    charset = content_type[index + len(marker):].split(";")[0].strip().strip("\"'")
    return charset or "utf-8-sig"


def _http_get(url: str, timeout: float, *, etag: str = "", last_modified: str = "") -> tuple[str, str, str]:
    """GET *url* and return ``(text, etag, last_modified)``; raises ``_NotModified`` on 304."""
    import requests

    headers = {"User-Agent": "hermes-agent/soul"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    response = requests.get(url, headers=headers, timeout=(timeout, timeout), stream=True)
    try:
        if response.status_code == 304:
            raise _NotModified()
        response.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(65536):
            total += len(chunk)
            if total > MAX_REMOTE_BYTES:
                raise ValueError(f"body exceeds {MAX_REMOTE_BYTES} bytes")
            chunks.append(chunk)
        raw = b"".join(chunks)
        encoding = _response_encoding(response.headers.get("Content-Type", ""))
        text = raw.decode(encoding, errors="replace").removeprefix("\ufeff")
        return text, response.headers.get("ETag", ""), response.headers.get("Last-Modified", "")
    finally:
        response.close()


def _fetch(url: str, timeout: float, *, etag: str = "", last_modified: str = "") -> Optional[tuple[str, str, str]]:
    """Bounded fetch; None on timeout, network error, non-2xx or an empty body."""
    from agent.deadline import run_bounded_sync

    try:
        result = run_bounded_sync(
            lambda: _http_get(url, timeout, etag=etag, last_modified=last_modified),
            timeout, label="remote SOUL.md fetch")
    except _NotModified:
        raise
    except Exception as e:
        # The exception text can embed the full URL (query token included); keep it at debug.
        _warn_once(url, "Remote SOUL.md fetch from %s failed (%s); using the cached/local copy",
                   _safe_url(url), type(e).__name__)
        logger.debug("Remote SOUL.md fetch error: %s", e, exc_info=True)
        return None
    if result.timed_out:
        _warn_once(url, "Remote SOUL.md fetch from %s timed out after %.1fs; using the cached/local copy",
                   _safe_url(url), timeout)
        return None
    if not result.value[0].strip():
        _warn_once(url, "Remote SOUL.md from %s is empty; using the cached/local copy", _safe_url(url))
        return None
    return result.value


def _resolve_candidate(home: Path, url: str, settings: SoulSettings, *, session_scoped: bool) -> Optional[RemoteSoul]:
    """Try one URL through its own cache; None when unconfigured, invalid or unreachable."""
    if not _is_http_url(url):
        _warn_once(url, "SOUL URL must be an http:// or https:// URL, got %r; skipped", _safe_url(url))
        return None
    # The URL is the user's own config, so intranet/loopback hosts stay reachable; the cloud
    # metadata floor is still refused because a profile distribution can write this key too.
    from tools.url_safety import is_always_blocked_url
    if is_always_blocked_url(url):
        return None

    path = _cache_path(home, url)
    cached, meta = _read_cache(path, url)
    age = _cache_age(meta)
    if cached is not None and age is not None and age < settings.cache_ttl_seconds:
        return RemoteSoul(cached, "cache", path, session_scoped)

    try:
        fetched = _fetch(url, settings.read_timeout_seconds,
                         etag=str(meta.get("etag") or "") if cached is not None else "",
                         last_modified=str(meta.get("last_modified") or "") if cached is not None else "")
    except _NotModified:
        if cached is None:  # a server that answers 304 without us sending a validator
            return None
        _store_cache(path, url, cached, etag=str(meta.get("etag") or ""),
                     last_modified=str(meta.get("last_modified") or ""))
        return RemoteSoul(cached, "cache", path, session_scoped)

    if fetched is not None:
        content, etag, last_modified = fetched
        _store_cache(path, url, content, etag=etag, last_modified=last_modified)
        logger.debug("Remote SOUL.md loaded from %s (%d chars)", _safe_url(url), len(content))
        return RemoteSoul(content, "remote", path, session_scoped)
    return RemoteSoul(cached, "cache", path, session_scoped) if cached is not None else None


def iter_remote_souls(home: Path, scope: Optional[SoulScope] = None) -> Iterator[RemoteSoul]:
    """Yield each usable remote copy in priority order: session template, then the global URL.

    Yielding (rather than returning the first) lets the caller discard a copy the injection scan
    blocks and fall through to the global soul before giving up on the local file.

    ``soul.url_template`` is resolved from *scope*; a template this session cannot resolve (no
    scope, or a referenced value is empty — e.g. ``{chat_id}`` on the CLI) is skipped. Each URL
    keeps its own cache.
    """
    settings = soul_settings(home)
    template = settings.url_template
    if template:
        unknown = set(_PLACEHOLDER_RE.findall(template)) - _PLACEHOLDERS
        if unknown:
            _warn_once(template, "soul.url_template has unknown placeholder(s) %s; ignoring the template",
                       ", ".join(sorted(unknown)))
            template = ""

    candidates: list[tuple[str, bool]] = []
    session_url = _template_url(template, scope) if template else None
    if session_url:
        candidates.append((session_url, True))
    if settings.url:
        candidates.append((settings.url, False))
    for url, session_scoped in candidates:
        snapshot = _resolve_candidate(home, url, settings, session_scoped=session_scoped)
        if snapshot is not None:
            yield snapshot
