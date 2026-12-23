"""
Telegram Forum Topic Auto-Router
===================================
When a Telegram supergroup has Topics (forum mode) enabled, automatically
routes bot commands and responses to appropriate forum topics so that
different categories of output stay neatly organised.

  /briefing, /status, /plans  →  "Status & Briefing"
  /db, /query                 →  "Database"
  /run, /shell, /act          →  "Commands"
  /docker, /compose           →  "Docker"
  /ask, /reason, /code        →  "AI Responses"
  anything else               →  General (no thread)

Topics are created on demand, cached in memory, and their ids persisted to
``<data_dir>/telegram_forum_topics.json`` so a restart reuses them instead of creating
duplicates (the Bot API has no method that lists a forum's topics). The forum group
detection result is cached in memory so we only call ``getChat`` once per group.

Configuration:
  ``telegram.forum_routing_enabled: false`` (opt-in — off by default)

For production use, enable in ``.navig/config.yaml``:
  telegram:
    forum_routing_enabled: true
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from navig.core.coerce import coerce_bool

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level constants — single source of truth for routing categories
# ---------------------------------------------------------------------------

# Maps slash-command verb (without /) → topic name
_COMMAND_TOPIC_MAP: dict[str, str] = {
    "briefing": "Status & Briefing",
    "status": "Status & Briefing",
    "plans": "Status & Briefing",
    "plan": "Status & Briefing",
    "db": "Database",
    "query": "Database",
    "sql": "Database",
    "run": "Commands",
    "shell": "Commands",
    "act": "Commands",
    "exec": "Commands",
    "docker": "Docker",
    "compose": "Docker",
    "ask": "AI Responses",
    "reason": "AI Responses",
    "code": "AI Responses",
    "think": "AI Responses",
}

# Icon emojis for each topic (used when creating topics)
_TOPIC_EMOJI_IDS: dict[str, str] = {
    "Status & Briefing": "5417915203100613993",
    "Database": "5282843764451195532",
    "Commands": "5350978914221082782",
    "Docker": "5472354042316922083",
    "AI Responses": "5312536423851630001",
}


_TOPICS_FILE = "telegram_forum_topics.json"


def _topics_path() -> Path:
    from navig.platform import paths

    return paths.data_dir() / _TOPICS_FILE


def _load_persisted_topic(chat_id: int, topic_name: str) -> int | None:
    """The thread id this bot created for *topic_name* in *chat_id*, if it recorded one."""
    from navig.core.json_io import load_json_safe

    data = load_json_safe(_topics_path(), default={})
    if not isinstance(data, dict):
        return None
    chat = data.get(str(chat_id))
    if not isinstance(chat, dict):
        return None
    tid = chat.get(topic_name)
    try:
        return int(tid) if tid is not None else None
    except (TypeError, ValueError):
        return None


def _persist_topic(chat_id: int, topic_name: str, thread_id: int) -> None:
    """Record a created topic so the next process reuses it. Never wipes the store."""
    from navig.core.json_io import JsonReadError, atomic_write_json, load_json_for_update

    path = _topics_path()
    try:
        data = load_json_for_update(path, default={})
        if not isinstance(data, dict):
            logger.warning("forum topic store %s is not a mapping; not overwriting it", path)
            return
        chat = data.get(str(chat_id))
        if not isinstance(chat, dict):
            chat = {}
        chat[topic_name] = int(thread_id)
        data[str(chat_id)] = chat
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(data, path, sort_keys=True)
    except JsonReadError as exc:
        logger.warning("forum topic store unreadable, topic id not persisted: %s", exc)
    except OSError as exc:
        logger.warning("could not persist forum topic id for chat=%s: %s", chat_id, exc)


class TelegramForumMixin:
    """Mixin — route messages to forum topics in supergroups.

    Requires ``TelegramChannel`` to provide:
    - ``self._api_call(method, data)``

    Usage in handlers::

        thread_id = await self._get_thread_for_command("/briefing", chat_id)
        await self.send_message(chat_id, text, message_thread_id=thread_id)
    """

    # {chat_id: bool} — whether chat is a forum (cached after first getChat)
    _forum_group_cache: dict[int, bool]

    # {(chat_id, topic_name): thread_id} — topic id cache
    _forum_topic_cache: dict[tuple[int, str], int]

    def _ensure_forum_caches(self) -> None:
        """Lazily initialise the cache dicts on first use."""
        if not hasattr(self, "_forum_group_cache"):
            self._forum_group_cache = {}
        if not hasattr(self, "_forum_topic_cache"):
            self._forum_topic_cache = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def _get_thread_for_command(self, command: str, chat_id: int) -> int | None:
        """Return the ``message_thread_id`` for *command* in *chat_id*.

        Returns ``None`` if:
        - Forum routing is disabled in config
        - *chat_id* is not a forum supergroup
        - Topic creation fails

        The returned value can be passed directly as ``message_thread_id`` to
        any send API call.
        """
        cfg = self._get_forum_config()
        if not coerce_bool(cfg.get("forum_routing_enabled", False), default=False):
            return None

        if not await self._is_forum_group(chat_id):
            return None

        verb = command.lstrip("/").split()[0].lower() if command else ""
        topic_name = _COMMAND_TOPIC_MAP.get(verb)
        if not topic_name:
            return None  # goes to General

        return await self._ensure_topic(chat_id, topic_name)

    async def _is_forum_group(self, chat_id: int) -> bool:
        """Return True if *chat_id* is a supergroup with forum topics enabled."""
        self._ensure_forum_caches()
        cached = self._forum_group_cache.get(chat_id)
        if cached is not None:
            return cached

        try:
            chat_info = await self._api_call("getChat", {"chat_id": chat_id})
            is_forum = bool(
                chat_info
                and chat_info.get("type") == "supergroup"
                and chat_info.get("is_forum")
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("getChat failed for forum check (chat=%s): %s", chat_id, exc)
            is_forum = False

        self._forum_group_cache[chat_id] = is_forum
        return is_forum

    async def _ensure_topic(self, chat_id: int, topic_name: str) -> int | None:
        """Return the thread_id for *topic_name*, creating the topic if needed.

        Returns ``None`` if the topic cannot be found or created.
        """
        self._ensure_forum_caches()
        cache_key = (chat_id, topic_name)
        cached_id = self._forum_topic_cache.get(cache_key)
        if cached_id is not None:
            return cached_id

        # A topic this bot created earlier (possibly in a previous process) is reused;
        # only a never-seen topic is created, and its id is recorded for next time.
        thread_id = await self._find_existing_topic(chat_id, topic_name)
        if thread_id is None:
            thread_id = await self._create_topic(chat_id, topic_name)
            if thread_id is not None:
                _persist_topic(chat_id, topic_name, thread_id)

        if thread_id is not None:
            self._forum_topic_cache[cache_key] = thread_id

        return thread_id

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _find_existing_topic(self, chat_id: int, topic_name: str) -> int | None:
        """Return the persisted thread_id of a topic this bot created, if any.

        The Bot API exposes no method that lists a forum's topics (there is no
        ``getForumTopics``), so the only reliable record is the one we wrote when the
        topic was created.
        """
        try:
            return _load_persisted_topic(chat_id, topic_name)
        except Exception as exc:  # noqa: BLE001 - a lookup miss only means "create"
            logger.debug("forum topic store lookup failed for chat=%s: %s", chat_id, exc)
            return None

    async def _create_topic(self, chat_id: int, topic_name: str) -> int | None:
        """Create a new forum topic and return its thread_id."""
        payload: dict = {"chat_id": chat_id, "name": topic_name}
        emoji_id = _TOPIC_EMOJI_IDS.get(topic_name)
        if emoji_id:
            payload["icon_custom_emoji_id"] = emoji_id

        try:
            result = await self._api_call("createForumTopic", payload)
            if result and isinstance(result, dict):
                tid = result.get("message_thread_id")
                if tid:
                    logger.info(
                        "Created forum topic %r (thread_id=%s) in chat %s",
                        topic_name,
                        tid,
                        chat_id,
                    )
                    return int(tid)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "createForumTopic %r failed for chat=%s: %s", topic_name, chat_id, exc
            )
        return None

    def _invalidate_forum_cache(self, chat_id: int) -> None:
        """Purge cached data for *chat_id* (call when bot is added/removed from group)."""
        self._ensure_forum_caches()
        self._forum_group_cache.pop(chat_id, None)
        stale = [k for k in self._forum_topic_cache if k[0] == chat_id]
        for k in stale:
            del self._forum_topic_cache[k]

    def _get_forum_config(self) -> dict:
        """Return forum routing config (best-effort)."""
        try:
            from navig.config import get_config_manager
            from navig.core.coerce import coerce_bool

            cm = get_config_manager()
            tg = cm.get("telegram") or {}
            # coerce_bool: `navig config set telegram.forum_routing_enabled true/false`
            # stores a raw string; without coercion "false" reads truthy and a raw
            # "true" the operator set would still gate on the wrong type.
            # AND with the Groups & forums extension: the per-feature key keeps
            # meaning exactly what it meant before, so a feature that is off
            # today stays off for two independent reasons.
            from navig.gateway.channels.telegram_extensions import is_enabled

            return {
                "forum_routing_enabled": coerce_bool(
                    tg.get("forum_routing_enabled", False), default=False
                )
                and is_enabled("groups")
            }
        except Exception:  # noqa: BLE001
            return {"forum_routing_enabled": False}
