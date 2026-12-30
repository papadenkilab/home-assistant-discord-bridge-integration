"""Discord Bridge integration.

Two ways to reach Discord, both exposed through Home Assistant's own
authenticated REST API (no new port is opened):

Bridge (queue) mode - via the local Discord Bridge add-on:
  GET  /api/discord_bridge/health
  GET  /api/discord_bridge/pending   (filtered to the configured author)
  POST /api/discord_bridge/ack       (refuses other authors' message ids)
  POST /api/discord_bridge/send

Direct mode - this integration talks to the Discord REST API itself,
using the same bot token the add-on uses (the token stays in Home
Assistant). Reading history is non-destructive, so it never competes
with the add-on's queue or another assistant:
  GET  /api/discord_bridge/direct/health
  GET  /api/discord_bridge/direct/channels?guild_id=
  GET  /api/discord_bridge/direct/messages?channel_id=&limit=&after=&before=
  GET  /api/discord_bridge/direct/new
       (configured channels, filtered to the configured author,
        messages since the stored cursor; does not advance the cursor)
  POST /api/discord_bridge/direct/mark_read {channel_id, message_id}
  POST /api/discord_bridge/direct/send {channel_id, content, in_reply_to?}
  GET  /api/discord_bridge/direct/search
       ?guild_id=&content=&channel_id=&author_id=&limit=&offset=
       (guild-wide message search; while Discord is still indexing
        this answers 202 with {"indexing": true, "retry_after": ...})
  POST /api/discord_bridge/direct/message/edit
       {channel_id, message_id, content}  (the bot's own messages)
  POST /api/discord_bridge/direct/message/delete {channel_id, message_id}
  POST /api/discord_bridge/direct/reaction/add
       {channel_id, message_id, emoji}  (emoji: 👀 or custom name:id)
  POST /api/discord_bridge/direct/reaction/remove
       {channel_id, message_id, emoji}  (the bot's own reaction)
  GET  /api/discord_bridge/direct/reactions
       ?channel_id=&message_id=&emoji=&limit=
       (users who reacted with that emoji)
  GET  /api/discord_bridge/direct/pins?channel_id=&limit=&before=
       ({pins: [{pinned_at, message}], has_more}, newest pin first)
  POST /api/discord_bridge/direct/pin/add {channel_id, message_id}
  POST /api/discord_bridge/direct/pin/remove {channel_id, message_id}
  GET  /api/discord_bridge/direct/events?guild_id=
  POST /api/discord_bridge/direct/events
       {name, scheduled_start_time, scheduled_end_time?,
        description?, location, guild_id?}
  POST /api/discord_bridge/direct/channels
       {guild_id?, name, type?, parent_id?, topic?,
        available_tags?: [tag name or {name, emoji_name}]}
       Creates a channel (type 15 = forum). Needs the bot's Manage
       Channels permission in Discord; Discord's 403 is passed through.
  GET  /api/discord_bridge/direct/channel?channel_id=
  POST /api/discord_bridge/direct/channel
       {channel_id, name?, topic?, parent_id?, position?,
        tags?: [names] | available_tags?: [...] | applied_tags?: [names],
        archived?: bool, pinned?: bool}
       Modifies a channel (also available as PATCH). ``tags`` replaces
       a forum's tags by name, preserving existing tag ids; use
       ``available_tags`` for the raw Discord form. ``applied_tags``
       replaces the tags on one forum post (thread), resolved by name
       against the parent forum. ``archived`` archives or restores a
       thread; ``pinned`` pins or unpins a forum post in its forum.
       Restoring runs before the other edits, archiving after them,
       so they can be combined with renames and tag changes.
  POST /api/discord_bridge/direct/poll
       {channel_id, question, answers: [text | {text, emoji_name}],
        duration_hours?, allow_multiselect?, content?}
       Creates a poll (needs the bot's Send Polls permission).
  GET  /api/discord_bridge/direct/poll?channel_id=&message_id=
       Current results of that poll.
  GET  /api/discord_bridge/direct/poll/voters?channel_id=&message_id=
       &answer_id=&limit=
       Users who voted for that answer.
  POST /api/discord_bridge/direct/poll/expire {channel_id, message_id}
       Ends the poll early.
  GET  /api/discord_bridge/direct/forum?channel_id=
       (forum channel info, including its available_tags)
  GET  /api/discord_bridge/direct/forum/posts?channel_id=&guild_id=
       (active + archived forum posts of that forum)
  POST /api/discord_bridge/direct/forum/posts
       {channel_id, title, content?, tags?: [tag name or id]}
       Creates one forum post. ``tags`` are resolved against the
       forum's available_tags by name; unknown names are a 400.
       A file can be attached with multipart/form-data instead:
       fields channel_id, title, content (optional), tags
       (comma-separated names) and one file part named ``file``.

Authentication: the owner uses Home Assistant authentication (by
default an admin user is required, see the require_admin option).
Family members instead present an integration-issued token in the
X-Discord-Bridge-Token header; each member has a role (poster/reader),
optional channel allowlists, and receives only their own messages.
A member may also be mapped to a Home Assistant user id: that HA
user then acts as the member (keeping owner rights when admin), so
HA-authenticated posts carry the member signature instead of going
out unsigned. Unmapped HA users are signed with the owner signature
label (options) or their HA user name whenever members are
configured or the owner signature is enabled. With no members
configured and no owner signature the behaviour is exactly the
legacy one.

NOTE: the views set requires_auth=False and authenticate manually, on
the assumption that a request which passed Home Assistant
authentication still carries ``hass_user``. That assumption has not yet
been verified on a real Home Assistant instance.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.storage import Store

from .bridge_client import BridgeError, DiscordBridgeClient
from .const import (
    CONF_AUTHOR_ID,
    CONF_BRIDGE_INTERNAL_TOKEN,
    CONF_BRIDGE_URL,
    CONF_CHANNEL_IDS,
    CONF_DISCORD_TOKEN,
    CONF_GUILD_ID,
    CONF_MEMBERS,
    CONF_OWNER_SIGNATURE,
    CONF_OWNER_SIGNATURE_NAME,
    CONF_QUEUE_TOKEN,
    CONF_REQUIRE_ADMIN,
    DEFAULT_REQUIRE_ADMIN,
    DOMAIN,
    MEMBER_TOKEN_HEADER,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .members import (
    OWNER_KEY,
    apply_signature_label,
    find_member_by_ha_user,
    find_member_by_token,
    migrate_cursors,
    normalize_members,
    signature_label,
)
from .discord_client import DiscordClient, DiscordError

_LOGGER = logging.getLogger(__name__)

# Home Assistant's HTTP server caps request bodies at 16 MiB by default
# (MAX_CLIENT_SIZE in components/http). Discord allows 25 MiB file
# uploads, so the multipart views raise the per-request cap before
# reading the form, the same way HA's own media upload view does.
# Note the reverse proxy in front of HA has its own limit too
# (NGINX add-on: client_max_body_size_megabytes, default 1).
MAX_UPLOAD_BODY_BYTES = 27 * 1024 * 1024


def _data(hass: HomeAssistant) -> dict[str, Any]:
    return hass.data.get(DOMAIN, {})


@dataclass
class Principal:
    """Who is calling: the owner, or one configured member."""

    name: str  # "owner" for the owner, else the member name
    role: str  # "owner" | "poster" | "reader"
    author_id: str | None  # Discord user id whose messages they receive
    member: dict[str, Any] | None = None
    # Footer label appended to posts; "" means no signature. Members
    # get theirs from their settings, HA-authenticated callers from
    # the owner signature settings / their HA user name.
    signature: str = ""
    # Plain member token as presented, forwarded to the add-on on
    # bridge-mode sends so it can attribute the post. Never stored.
    member_token: str | None = None

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    @property
    def key(self) -> str:
        """Cursor/storage key for this principal."""
        return self.name if self.member is not None else OWNER_KEY


# Permission levels, weakest first. "read" also covers receiving one's
# own messages (pending/new/ack/mark_read); "post" adds creating
# content; "owner" is everything else (edit/delete/channel admin/...).
_PERMISSION_ROLES = {
    "read": ("owner", "poster", "reader"),
    "post": ("owner", "poster"),
    "owner": ("owner",),
}


class _BaseView(HomeAssistantView):
    """Base view: owner via HA auth, members via their own token.

    requires_auth is False so member requests (which carry no HA
    credentials, only X-Discord-Bridge-Token) reach the view at all;
    authentication is then done manually in _authorize. This relies on
    Home Assistant still populating ``hass_user`` for requests that did
    pass HA authentication -- not yet verified on a real instance.
    """

    requires_auth = False

    def _authorize(
        self, request: web.Request, permission: str = "read"
    ) -> tuple[Principal | None, web.Response | None]:
        data = _data(request.app["hass"])
        if not data.get("bridge_client") and not data.get("discord_client"):
            return None, self.json(
                {"error": "discord_bridge is not configured"}, status_code=503
            )
        principal = self._authenticate(request, data)
        if isinstance(principal, web.Response):
            return None, principal
        if principal.role not in _PERMISSION_ROLES[permission]:
            return None, self.json(
                {"error": f"{permission} permission required"},
                status_code=403,
            )
        return principal, None

    def _authenticate(
        self, request: web.Request, data: dict[str, Any]
    ) -> Principal | web.Response:
        headers = getattr(request, "headers", None) or {}
        token = headers.get(MEMBER_TOKEN_HEADER)
        if token:
            # A presented member token must match; never fall through
            # to owner auth on a bad token.
            member = find_member_by_token(data.get("members") or [], token)
            if member is None:
                return self.json(
                    {"error": "invalid member token"}, status_code=401
                )
            return Principal(
                name=member["name"],
                role=member["role"],
                author_id=member["discord_author_id"],
                member=member,
                signature=signature_label(member),
                member_token=token,
            )
        user = request.get("hass_user")
        if user is None:
            return self.json(
                {"error": "authentication required"}, status_code=401
            )
        is_admin = bool(getattr(user, "is_admin", False))
        if data.get("require_admin", DEFAULT_REQUIRE_ADMIN) and not is_admin:
            return self.json(
                {"error": "admin user required"}, status_code=403
            )
        members = data.get("members") or []
        mapped = find_member_by_ha_user(members, getattr(user, "id", None))
        if mapped is not None:
            # This HA user is a configured member: act as them (so
            # posts are signed as the member), keeping owner rights
            # when the HA user is an admin.
            return Principal(
                name=mapped["name"],
                role="owner" if is_admin else mapped["role"],
                author_id=mapped["discord_author_id"],
                member=mapped,
                signature=signature_label(mapped),
            )
        # Unmapped HA user. Sign whenever members exist or the owner
        # signature is enabled, so this path cannot post unsigned
        # while member posts are signed. The legacy single-user
        # setup (no members, signature off) stays unsigned.
        label = ""
        if members or data.get("owner_signature"):
            label = (
                str(data.get("owner_signature_name") or "").strip()
                or str(getattr(user, "name", "") or "").strip()
                or OWNER_KEY
            )
        return Principal(
            name=OWNER_KEY,
            role="owner",
            author_id=data.get("author_id"),
            signature=label,
        )

    @staticmethod
    def _audit(
        principal: Principal, action: str, target: Any = None
    ) -> None:
        _LOGGER.info(
            "discord_bridge write: actor=%s action=%s target=%s",
            principal.name,
            action,
            target,
        )

    @staticmethod
    def _signed(principal: Principal, content: Any) -> Any:
        return apply_signature_label(principal.signature, content)

    async def _check_channel(
        self,
        request: web.Request,
        principal: Principal,
        channel_id: Any,
        *,
        kind: str = "post",
        allow_parent: bool = True,
    ) -> web.Response | None:
        """Enforce a member's channel allowlist (owner: unrestricted).

        ``kind="post"`` checks post_channel_ids (empty = unrestricted).
        ``kind="read"`` checks the union of post and watch lists (both
        empty = unrestricted). A thread is allowed when its parent
        channel/forum is on the list, unless allow_parent is False
        (forum post creation is judged by the forum id itself).
        """
        member = principal.member
        if member is None or principal.is_owner or not channel_id:
            return None
        if kind == "post":
            allowed = member["post_channel_ids"]
        else:
            allowed = list(
                dict.fromkeys(
                    member["post_channel_ids"] + member["watch_channel_ids"]
                )
            )
        if not allowed or str(channel_id) in allowed:
            return None
        if allow_parent:
            client = _data(request.app["hass"]).get("discord_client")
            if client is not None:
                try:
                    channel = await client.channel(str(channel_id))
                except DiscordError:
                    channel = {}
                if str(channel.get("parent_id")) in allowed:
                    return None
        return self.json(
            {"error": "channel is not in this member's allowlist"},
            status_code=403,
        )

    @staticmethod
    def _raise_upload_limit(request: web.Request) -> None:
        """Allow a Discord-sized (25 MiB) file in this request's body."""
        try:
            request._client_max_size = MAX_UPLOAD_BODY_BYTES  # noqa: SLF001
        except AttributeError:
            pass

    def _bridge(self, request: web.Request) -> DiscordBridgeClient | web.Response:
        client = _data(request.app["hass"]).get("bridge_client")
        if client is None:
            return self.json(
                {"error": "bridge mode is not configured"}, status_code=503
            )
        return client

    def _discord(self, request: web.Request) -> DiscordClient | web.Response:
        client = _data(request.app["hass"]).get("discord_client")
        if client is None:
            return self.json(
                {"error": "direct mode is not configured"}, status_code=503
            )
        return client

    async def _json_body(
        self, request: web.Request
    ) -> dict[str, Any] | web.Response:
        try:
            body = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return self.json({"error": "invalid JSON body"}, status_code=400)
        return body

    def _require(
        self, body: dict[str, Any], *fields: str
    ) -> web.Response | None:
        missing = [f for f in fields if not body.get(f)]
        if missing:
            return self.json(
                {"error": f"{' and '.join(missing)} are required"}
                if len(missing) > 1
                else {"error": f"{missing[0]} is required"},
                status_code=400,
            )
        return None

    @staticmethod
    def _error_response(err: BridgeError | DiscordError) -> web.Response:
        status = err.status if err.status and 400 <= err.status < 500 else 502
        body: dict[str, Any] = {"error": str(err)}
        retry_after = getattr(err, "retry_after", None)
        if retry_after is not None:
            body["retry_after"] = retry_after
            status = 429
        return web.json_response(body, status=status)


# ---------------------------------------------------------------- bridge


class HealthView(_BaseView):
    url = "/api/discord_bridge/health"
    name = "api:discord_bridge:health"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._bridge(request)
        if isinstance(client, web.Response):
            return client
        try:
            return self.json(await client.health())
        except BridgeError as err:
            return self._error_response(err)


class PendingView(_BaseView):
    url = "/api/discord_bridge/pending"
    name = "api:discord_bridge:pending"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._bridge(request)
        if isinstance(client, web.Response):
            return client
        try:
            messages = await client.pending(principal.author_id)
        except BridgeError as err:
            return self._error_response(err)
        return self.json({"messages": messages, "count": len(messages)})


class AckView(_BaseView):
    url = "/api/discord_bridge/ack"
    name = "api:discord_bridge:ack"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._bridge(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            return self.json(
                {"error": "ids (non-empty list) is required"}, status_code=400
            )
        try:
            result = await client.ack(ids, principal.author_id)
            self._audit(principal, "ack", ids)
            return self.json(result)
        except BridgeError as err:
            return self._error_response(err)


class SendView(_BaseView):
    url = "/api/discord_bridge/send"
    name = "api:discord_bridge:send"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "post")
        if error is not None:
            return error
        client = self._bridge(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        if (error := await self._check_channel(
            request, principal, body.get("channel_id"), kind="post"
        )) is not None:
            return error
        try:
            result = await client.send(
                channel_id=body.get("channel_id", ""),
                content=self._signed(principal, body.get("content", "")),
                dedupe_id=body.get("dedupe_id", ""),
                in_reply_to=body.get("in_reply_to"),
                member_token=principal.member_token,
            )
        except BridgeError as err:
            return self._error_response(err)
        self._audit(principal, "bridge_send", body.get("channel_id"))
        return self.json(result)


# ---------------------------------------------------------------- direct


class DirectHealthView(_BaseView):
    url = "/api/discord_bridge/direct/health"
    name = "api:discord_bridge:direct:health"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            me = await client.me()
            guilds = await client.guilds()
        except DiscordError as err:
            return self._error_response(err)
        return self.json({"bot": me, "guilds": guilds})


class DirectChannelsView(_BaseView):
    url = "/api/discord_bridge/direct/channels"
    name = "api:discord_bridge:direct:channels"

    def _guild_id(self, request: web.Request, body: dict | None = None):
        if body and body.get("guild_id"):
            return str(body["guild_id"])
        return request.query.get("guild_id") or _data(
            request.app["hass"]
        ).get("guild_id")

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        guild_id = self._guild_id(request)
        if not guild_id:
            return self.json(
                {"error": "guild_id is required"}, status_code=400
            )
        try:
            channels = await client.channels(str(guild_id))
        except DiscordError as err:
            return self._error_response(err)
        if principal.member is not None and not principal.is_owner:
            allowed = set(
                principal.member["post_channel_ids"]
                + principal.member["watch_channel_ids"]
            )
            if allowed:
                channels = [
                    c for c in channels if str(c.get("id")) in allowed
                ]
        return self.json({"channels": channels})

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "owner")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        guild_id = self._guild_id(request, body)
        if not guild_id:
            return self.json(
                {"error": "guild_id is required"}, status_code=400
            )
        if not body.get("name"):
            return self.json({"error": "name is required"}, status_code=400)
        try:
            channel_type = int(body.get("type", 0))
        except (TypeError, ValueError):
            return self.json(
                {"error": "type must be a number"}, status_code=400
            )
        try:
            channel = await client.create_channel(
                guild_id=str(guild_id),
                name=str(body["name"]),
                type=channel_type,
                parent_id=body.get("parent_id"),
                topic=body.get("topic"),
                available_tags=body.get("available_tags"),
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "create_channel", channel.get("id"))
        return self.json(channel)


class DirectChannelView(_BaseView):
    url = "/api/discord_bridge/direct/channel"
    name = "api:discord_bridge:direct:channel"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        if not channel_id:
            return self.json(
                {"error": "channel_id is required"}, status_code=400
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            channel = await client.channel(str(channel_id))
        except DiscordError as err:
            return self._error_response(err)
        return self.json(channel)

    async def _edit(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "owner")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        channel_id = body.get("channel_id")
        if not channel_id:
            return self.json(
                {"error": "channel_id is required"}, status_code=400
            )
        archived = body.get("archived")
        pinned = body.get("pinned")
        for key, value in (("archived", archived), ("pinned", pinned)):
            if value is not None and not isinstance(value, bool):
                return self.json(
                    {"error": f"{key} must be a boolean"}, status_code=400
                )
        try:
            channel = None
            # Plain edits go first. Restoring an archived thread is
            # part of this step so later tag edits are accepted;
            # archiving is deferred to the end for the same reason.
            plain: dict[str, Any] = {
                key: body.get(key)
                for key in ("name", "topic", "parent_id", "position")
                if body.get(key) is not None
            }
            if archived is False:
                plain["archived"] = False
            if pinned is not None and archived is not True:
                plain["pinned"] = pinned
            if (
                body.get("available_tags") is not None
                and body.get("applied_tags") is None
                and body.get("tags") is None
            ):
                plain["available_tags"] = body["available_tags"]
            if plain:
                channel = await client.edit_channel(
                    str(channel_id), **plain
                )
            if body.get("applied_tags") is not None:
                # A forum post (thread): replace its tags, resolving
                # names against the parent forum.
                channel = await client.set_thread_tags(
                    str(channel_id), body["applied_tags"]
                )
            elif body.get("tags") is not None:
                channel = await client.set_forum_tags(
                    str(channel_id), body["tags"]
                )
            if archived is True:
                final: dict[str, Any] = {"archived": True}
                if pinned is not None:
                    final["pinned"] = pinned
                channel = await client.edit_channel(
                    str(channel_id), **final
                )
            if channel is None:
                # Nothing usable was given; let edit_channel raise
                # its "nothing to change" error.
                channel = await client.edit_channel(str(channel_id))
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "edit_channel", channel_id)
        return self.json(channel)

    async def post(self, request: web.Request) -> web.Response:
        return await self._edit(request)

    async def patch(self, request: web.Request) -> web.Response:
        return await self._edit(request)


class DirectMessagesView(_BaseView):
    url = "/api/discord_bridge/direct/messages"
    name = "api:discord_bridge:direct:messages"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        if not channel_id:
            return self.json(
                {"error": "channel_id is required"}, status_code=400
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            limit = int(request.query.get("limit", 50))
        except ValueError:
            return self.json({"error": "limit must be a number"}, status_code=400)
        try:
            messages = await client.messages(
                channel_id,
                limit=limit,
                after=request.query.get("after"),
                before=request.query.get("before"),
            )
        except DiscordError as err:
            return self._error_response(err)
        return self.json({"messages": messages, "count": len(messages)})


class DirectNewView(_BaseView):
    url = "/api/discord_bridge/direct/new"
    name = "api:discord_bridge:direct:new"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        data = _data(request.app["hass"])
        channel_ids: list[str] = []
        if principal.member is not None:
            channel_ids = principal.member["watch_channel_ids"]
        if not channel_ids:
            channel_ids = data.get("channel_ids") or []
        if not channel_ids:
            return self.json(
                {"error": "no watch channels configured"}, status_code=400
            )
        cursors: dict[str, str] = (data.get("cursors") or {}).get(
            principal.key, {}
        )
        collected: list[dict[str, Any]] = []
        latest: dict[str, str | None] = {}
        try:
            for channel_id in channel_ids:
                fresh = await client.new_messages(
                    channel_id, cursors.get(channel_id)
                )
                latest[channel_id] = fresh[-1]["id"] if fresh else cursors.get(
                    channel_id
                )
                collected.extend(
                    client.filter_author(fresh, principal.author_id)
                )
        except DiscordError as err:
            return self._error_response(err)
        collected.sort(key=lambda m: int(m["id"]))
        return self.json(
            {"messages": collected, "count": len(collected), "latest": latest}
        )


class DirectMarkReadView(_BaseView):
    url = "/api/discord_bridge/direct/mark_read"
    name = "api:discord_bridge:direct:mark_read"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        channel_id = body.get("channel_id")
        message_id = body.get("message_id")
        if not channel_id or not message_id:
            return self.json(
                {"error": "channel_id and message_id are required"},
                status_code=400,
            )
        data = _data(request.app["hass"])
        all_cursors: dict[str, dict[str, str]] = migrate_cursors(
            data.setdefault("cursors", {})
        )
        data["cursors"] = all_cursors
        cursors = all_cursors.setdefault(principal.key, {})
        current = cursors.get(str(channel_id))
        if current is None or int(str(message_id)) > int(current):
            cursors[str(channel_id)] = str(message_id)
        store: Store | None = data.get("store")
        if store is not None:
            await store.async_save(all_cursors)
        self._audit(principal, "mark_read", channel_id)
        return self.json(
            {"channel_id": str(channel_id), "cursor": cursors[str(channel_id)]}
        )


class DirectSendView(_BaseView):
    url = "/api/discord_bridge/direct/send"
    name = "api:discord_bridge:direct:send"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "post")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        if (request.content_type or "").startswith("multipart/form-data"):
            return await self._post_file(request, client, principal)
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        if not body.get("channel_id") or not body.get("content"):
            return self.json(
                {"error": "channel_id and content are required"},
                status_code=400,
            )
        if (error := await self._check_channel(
            request, principal, body["channel_id"], kind="post"
        )) is not None:
            return error
        try:
            result = await client.send(
                channel_id=str(body["channel_id"]),
                content=self._signed(principal, body["content"]),
                in_reply_to=body.get("in_reply_to"),
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "send", body["channel_id"])
        return self.json(result)

    async def _post_file(
        self, request: web.Request, client, principal: Principal
    ) -> web.Response:
        """Handle a multipart upload: fields channel_id, content,
        in_reply_to and one file part named ``file``."""
        self._raise_upload_limit(request)
        try:
            form = await request.post()
        except web.HTTPRequestEntityTooLarge:
            return self.json(
                {"error": "file too large (25 MiB max)"}, status_code=413
            )
        except ValueError:
            return self.json({"error": "invalid form data"}, status_code=400)
        channel_id = form.get("channel_id")
        upload = form.get("file")
        if not channel_id or upload is None or not hasattr(upload, "file"):
            return self.json(
                {"error": "channel_id and a file part are required"},
                status_code=400,
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="post"
        )) is not None:
            return error
        data = upload.file.read()
        try:
            result = await client.send_file(
                channel_id=str(channel_id),
                filename=upload.filename or "file",
                data=data,
                content=self._signed(principal, form.get("content") or None),
                content_type=upload.content_type,
                in_reply_to=form.get("in_reply_to") or None,
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "send_file", channel_id)
        return self.json(result)


class DirectSearchView(_BaseView):
    url = "/api/discord_bridge/direct/search"
    name = "api:discord_bridge:direct:search"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        if principal.member is not None and not principal.is_owner:
            if not request.query.get("channel_id"):
                return self.json(
                    {"error": "channel_id is required for members"},
                    status_code=400,
                )
            if (error := await self._check_channel(
                request,
                principal,
                request.query.get("channel_id"),
                kind="read",
            )) is not None:
                return error
        guild_id = request.query.get("guild_id") or _data(
            request.app["hass"]
        ).get("guild_id")
        if not guild_id:
            return self.json(
                {"error": "guild_id is required"}, status_code=400
            )
        try:
            limit = int(request.query.get("limit", 25))
            offset = int(request.query.get("offset", 0))
        except ValueError:
            return self.json(
                {"error": "limit and offset must be numbers"},
                status_code=400,
            )
        try:
            result = await client.search_messages(
                str(guild_id),
                content=request.query.get("content"),
                channel_id=request.query.get("channel_id"),
                author_id=request.query.get("author_id"),
                limit=limit,
                offset=offset,
            )
        except DiscordError as err:
            return self._error_response(err)
        # Still indexing is not an error and not "no matches": pass
        # Discord's 202 through so the caller waits and retries.
        return self.json(result, status_code=202 if result["indexing"] else 200)


class DirectMessageEditView(_BaseView):
    url = "/api/discord_bridge/direct/message/edit"
    name = "api:discord_bridge:direct:message:edit"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "owner")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        body = await self._json_body(request)
        if isinstance(body, web.Response):
            return body
        if (error := self._require(
            body, "channel_id", "message_id", "content"
        )) is not None:
            return error
        try:
            result = await client.edit_message(
                str(body["channel_id"]),
                str(body["message_id"]),
                # Editing must not strip the signature: re-apply the
                # editor's footer (a no-op when already present).
                self._signed(principal, str(body["content"])),
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "edit_message", body["message_id"])
        return self.json(result)


class DirectMessageDeleteView(_BaseView):
    url = "/api/discord_bridge/direct/message/delete"
    name = "api:discord_bridge:direct:message:delete"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "owner")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        body = await self._json_body(request)
        if isinstance(body, web.Response):
            return body
        if (error := self._require(
            body, "channel_id", "message_id"
        )) is not None:
            return error
        try:
            result = await client.delete_message(
                str(body["channel_id"]), str(body["message_id"])
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "delete_message", body["message_id"])
        return self.json(result)


class _DirectReactionView(_BaseView):
    """Shared body handling for reaction add/remove."""

    _action = "add_reaction"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "post")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        body = await self._json_body(request)
        if isinstance(body, web.Response):
            return body
        if (error := self._require(
            body, "channel_id", "message_id", "emoji"
        )) is not None:
            return error
        if (error := await self._check_channel(
            request, principal, body["channel_id"], kind="post"
        )) is not None:
            return error
        try:
            result = await getattr(client, self._action)(
                str(body["channel_id"]),
                str(body["message_id"]),
                str(body["emoji"]),
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, self._action, body["message_id"])
        return self.json(result)


class DirectReactionAddView(_DirectReactionView):
    url = "/api/discord_bridge/direct/reaction/add"
    name = "api:discord_bridge:direct:reaction:add"
    _action = "add_reaction"


class DirectReactionRemoveView(_DirectReactionView):
    url = "/api/discord_bridge/direct/reaction/remove"
    name = "api:discord_bridge:direct:reaction:remove"
    _action = "remove_reaction"


class DirectReactionsView(_BaseView):
    url = "/api/discord_bridge/direct/reactions"
    name = "api:discord_bridge:direct:reactions"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        message_id = request.query.get("message_id")
        emoji = request.query.get("emoji")
        if not channel_id or not message_id or not emoji:
            return self.json(
                {
                    "error": "channel_id, message_id and emoji "
                    "are required"
                },
                status_code=400,
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            limit = int(request.query.get("limit", 100))
        except ValueError:
            return self.json(
                {"error": "limit must be a number"}, status_code=400
            )
        try:
            users = await client.reactions(
                str(channel_id), str(message_id), str(emoji), limit=limit
            )
        except DiscordError as err:
            return self._error_response(err)
        return self.json({"users": users, "count": len(users)})


class DirectPinsView(_BaseView):
    url = "/api/discord_bridge/direct/pins"
    name = "api:discord_bridge:direct:pins"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        if not channel_id:
            return self.json(
                {"error": "channel_id is required"}, status_code=400
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            limit = int(request.query.get("limit", 50))
        except ValueError:
            return self.json(
                {"error": "limit must be a number"}, status_code=400
            )
        try:
            result = await client.pins(
                str(channel_id),
                limit=limit,
                before=request.query.get("before"),
            )
        except DiscordError as err:
            return self._error_response(err)
        return self.json(result)


class _DirectPinView(_BaseView):
    """Shared body handling for pin add/remove."""

    _action = "pin_message"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "owner")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        body = await self._json_body(request)
        if isinstance(body, web.Response):
            return body
        if (error := self._require(
            body, "channel_id", "message_id"
        )) is not None:
            return error
        try:
            result = await getattr(client, self._action)(
                str(body["channel_id"]), str(body["message_id"])
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, self._action, body["message_id"])
        return self.json(result)


class DirectPinAddView(_DirectPinView):
    url = "/api/discord_bridge/direct/pin/add"
    name = "api:discord_bridge:direct:pin:add"
    _action = "pin_message"


class DirectPinRemoveView(_DirectPinView):
    url = "/api/discord_bridge/direct/pin/remove"
    name = "api:discord_bridge:direct:pin:remove"
    _action = "unpin_message"


class DirectEventsView(_BaseView):
    url = "/api/discord_bridge/direct/events"
    name = "api:discord_bridge:direct:events"

    def _guild_id(self, request: web.Request, body: dict | None = None) -> str | None:
        if body and body.get("guild_id"):
            return str(body["guild_id"])
        return request.query.get("guild_id") or _data(request.app["hass"]).get(
            "guild_id"
        )

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        guild_id = self._guild_id(request)
        if not guild_id:
            return self.json(
                {"error": "guild_id is required"}, status_code=400
            )
        try:
            events = await client.list_events(str(guild_id))
        except DiscordError as err:
            return self._error_response(err)
        return self.json({"events": events, "count": len(events)})

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "owner")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        guild_id = self._guild_id(request, body)
        if not guild_id:
            return self.json(
                {"error": "guild_id is required"}, status_code=400
            )
        try:
            event = await client.create_event(
                guild_id=str(guild_id),
                name=body.get("name", ""),
                scheduled_start_time=body.get("scheduled_start_time", ""),
                scheduled_end_time=body.get("scheduled_end_time"),
                description=body.get("description"),
                location=body.get("location"),
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "create_event", event.get("id"))
        return self.json(event)


class DirectPollView(_BaseView):
    url = "/api/discord_bridge/direct/poll"
    name = "api:discord_bridge:direct:poll"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        message_id = request.query.get("message_id")
        if not channel_id or not message_id:
            return self.json(
                {"error": "channel_id and message_id are required"},
                status_code=400,
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            result = await client.poll_results(
                str(channel_id), str(message_id)
            )
        except DiscordError as err:
            return self._error_response(err)
        return self.json(result)

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "post")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        if not body.get("channel_id") or not body.get("question"):
            return self.json(
                {"error": "channel_id and question are required"},
                status_code=400,
            )
        if not isinstance(body.get("answers"), list):
            return self.json(
                {"error": "answers (list) is required"}, status_code=400
            )
        if (error := await self._check_channel(
            request, principal, body["channel_id"], kind="post"
        )) is not None:
            return error
        try:
            result = await client.send_poll(
                channel_id=str(body["channel_id"]),
                question=str(body["question"]),
                answers=body["answers"],
                duration_hours=body.get("duration_hours", 24),
                allow_multiselect=bool(body.get("allow_multiselect")),
                content=self._signed(principal, body.get("content")),
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "send_poll", body["channel_id"])
        return self.json(result)


class DirectPollVotersView(_BaseView):
    url = "/api/discord_bridge/direct/poll/voters"
    name = "api:discord_bridge:direct:poll:voters"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        message_id = request.query.get("message_id")
        answer_id = request.query.get("answer_id")
        if not channel_id or not message_id or answer_id is None:
            return self.json(
                {
                    "error": "channel_id, message_id and answer_id "
                    "are required"
                },
                status_code=400,
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            limit = int(request.query.get("limit", 100))
        except ValueError:
            return self.json(
                {"error": "limit must be a number"}, status_code=400
            )
        try:
            users = await client.poll_voters(
                str(channel_id), str(message_id), answer_id, limit=limit
            )
        except DiscordError as err:
            return self._error_response(err)
        return self.json({"users": users, "count": len(users)})


class DirectPollExpireView(_BaseView):
    url = "/api/discord_bridge/direct/poll/expire"
    name = "api:discord_bridge:direct:poll:expire"

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "post")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        try:
            body: dict[str, Any] = await request.json()
        except ValueError:
            return self.json({"error": "invalid JSON body"}, status_code=400)
        if not body.get("channel_id") or not body.get("message_id"):
            return self.json(
                {"error": "channel_id and message_id are required"},
                status_code=400,
            )
        if (error := await self._check_channel(
            request, principal, body["channel_id"], kind="post"
        )) is not None:
            return error
        try:
            result = await client.expire_poll(
                str(body["channel_id"]), str(body["message_id"])
            )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "expire_poll", body["message_id"])
        return self.json(result)


class DirectForumView(_BaseView):
    url = "/api/discord_bridge/direct/forum"
    name = "api:discord_bridge:direct:forum"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        if not channel_id:
            return self.json(
                {"error": "channel_id is required"}, status_code=400
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            channel = await client.channel(str(channel_id))
        except DiscordError as err:
            return self._error_response(err)
        return self.json(channel)


class DirectForumPostsView(_BaseView):
    url = "/api/discord_bridge/direct/forum/posts"
    name = "api:discord_bridge:direct:forum:posts"

    async def get(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "read")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        channel_id = request.query.get("channel_id")
        if not channel_id:
            return self.json(
                {"error": "channel_id is required"}, status_code=400
            )
        guild_id = request.query.get("guild_id") or _data(
            request.app["hass"]
        ).get("guild_id")
        if not guild_id:
            return self.json(
                {"error": "guild_id is required"}, status_code=400
            )
        if (error := await self._check_channel(
            request, principal, channel_id, kind="read"
        )) is not None:
            return error
        try:
            posts = await client.list_forum_posts(
                str(guild_id), str(channel_id)
            )
        except DiscordError as err:
            return self._error_response(err)
        return self.json({"posts": posts, "count": len(posts)})

    async def post(self, request: web.Request) -> web.Response:
        principal, error = self._authorize(request, "post")
        if error is not None:
            return error
        client = self._discord(request)
        if isinstance(client, web.Response):
            return client
        upload = None
        if (request.content_type or "").startswith("multipart/form-data"):
            self._raise_upload_limit(request)
            try:
                form = await request.post()
            except web.HTTPRequestEntityTooLarge:
                return self.json(
                    {"error": "file too large (25 MiB max)"}, status_code=413
                )
            except ValueError:
                return self.json(
                    {"error": "invalid form data"}, status_code=400
                )
            raw_tags = form.get("tags") or ""
            tags = [
                part.strip()
                for part in str(raw_tags).split(",")
                if part.strip()
            ]
            body: dict[str, Any] = {
                "channel_id": form.get("channel_id"),
                "title": form.get("title"),
                "content": form.get("content") or None,
                "tags": tags,
            }
            upload = form.get("file")
            if upload is not None and not hasattr(upload, "file"):
                upload = None
        else:
            try:
                body = await request.json()
            except ValueError:
                return self.json(
                    {"error": "invalid JSON body"}, status_code=400
                )
        channel_id = body.get("channel_id")
        title = body.get("title")
        if not channel_id or not title:
            return self.json(
                {"error": "channel_id and title are required"},
                status_code=400,
            )
        if (error := await self._check_channel(
            request,
            principal,
            channel_id,
            kind="post",
            allow_parent=False,
        )) is not None:
            return error
        tags = body.get("tags") or []
        if not isinstance(tags, list):
            return self.json(
                {"error": "tags must be a list of tag names or ids"},
                status_code=400,
            )
        try:
            channel = await client.channel(str(channel_id))
            if channel.get("type") != 15:
                return self.json(
                    {
                        "error": "channel is not a forum channel "
                        f"(type {channel.get('type')})"
                    },
                    status_code=400,
                )
            tag_ids = client.resolve_tag_ids(channel, [str(t) for t in tags])
            if upload is not None:
                result = await client.create_forum_post(
                    channel_id=str(channel_id),
                    title=str(title),
                    content=self._signed(principal, body.get("content")),
                    applied_tags=tag_ids,
                    filename=upload.filename or "file",
                    data=upload.file.read(),
                    content_type=upload.content_type,
                )
            else:
                result = await client.create_forum_post(
                    channel_id=str(channel_id),
                    title=str(title),
                    content=self._signed(principal, body.get("content")),
                    applied_tags=tag_ids,
                )
        except DiscordError as err:
            return self._error_response(err)
        self._audit(principal, "create_forum_post", result.get("id"))
        return self.json(result)


_VIEWS = (
    HealthView,
    PendingView,
    AckView,
    SendView,
    DirectHealthView,
    DirectChannelsView,
    DirectChannelView,
    DirectMessagesView,
    DirectNewView,
    DirectMarkReadView,
    DirectSendView,
    DirectSearchView,
    DirectMessageEditView,
    DirectMessageDeleteView,
    DirectReactionAddView,
    DirectReactionRemoveView,
    DirectReactionsView,
    DirectPinsView,
    DirectPinAddView,
    DirectPinRemoveView,
    DirectEventsView,
    DirectPollView,
    DirectPollVotersView,
    DirectPollExpireView,
    DirectForumView,
    DirectForumPostsView,
)


def _parse_channel_ids(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    return []


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Discord Bridge from a config entry (both modes optional)."""
    session = async_get_clientsession(hass)
    data = entry.data
    domain_data = hass.data.setdefault(DOMAIN, {})

    if data.get(CONF_BRIDGE_URL) and data.get(CONF_QUEUE_TOKEN):
        domain_data["bridge_client"] = DiscordBridgeClient(
            session=session,
            base_url=data[CONF_BRIDGE_URL],
            queue_token=data[CONF_QUEUE_TOKEN],
            author_id=data.get(CONF_AUTHOR_ID) or None,
            internal_token=(
                (entry.options or {}).get(CONF_BRIDGE_INTERNAL_TOKEN)
                or data.get(CONF_BRIDGE_INTERNAL_TOKEN)
                or None
            ),
        )
    else:
        domain_data.pop("bridge_client", None)

    if data.get(CONF_DISCORD_TOKEN):
        domain_data["discord_client"] = DiscordClient(
            session=session,
            bot_token=data[CONF_DISCORD_TOKEN],
            author_id=data.get(CONF_AUTHOR_ID) or None,
        )
    else:
        domain_data.pop("discord_client", None)

    domain_data["require_admin"] = data.get(
        CONF_REQUIRE_ADMIN, DEFAULT_REQUIRE_ADMIN
    )
    domain_data["guild_id"] = data.get(CONF_GUILD_ID) or None
    domain_data["channel_ids"] = _parse_channel_ids(data.get(CONF_CHANNEL_IDS))
    domain_data["author_id"] = data.get(CONF_AUTHOR_ID) or None
    # Members live in options so they can be managed without
    # reconfiguring the tokens in data.
    domain_data["members"] = normalize_members(
        (entry.options or {}).get(CONF_MEMBERS)
    )
    domain_data["owner_signature"] = bool(
        (entry.options or {}).get(CONF_OWNER_SIGNATURE, False)
    )
    domain_data["owner_signature_name"] = str(
        (entry.options or {}).get(CONF_OWNER_SIGNATURE_NAME) or ""
    ).strip()

    store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    domain_data["store"] = store
    stored = await store.async_load()
    # Legacy flat {channel_id: message_id} cursors become the owner's.
    domain_data["cursors"] = migrate_cursors(stored)

    # Reload when options (members) change.
    if hasattr(entry, "add_update_listener") and hasattr(
        entry, "async_on_unload"
    ):
        entry.async_on_unload(
            entry.add_update_listener(_async_update_listener)
        )

    if not domain_data.get("views_registered"):
        for view in _VIEWS:
            hass.http.register_view(view())
        domain_data["views_registered"] = True

    if not domain_data.get("bridge_client") and not domain_data.get(
        "discord_client"
    ):
        _LOGGER.error(
            "Discord Bridge integration has neither bridge settings nor a "
            "Discord bot token; all endpoints will return 503"
        )
    return True


async def _async_update_listener(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Reload the entry when its options (members) change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry (views stay registered but return 503)."""
    domain_data = hass.data.get(DOMAIN, {})
    for key in (
        "bridge_client",
        "discord_client",
        "guild_id",
        "channel_ids",
        "author_id",
        "members",
        "owner_signature",
        "owner_signature_name",
    ):
        domain_data.pop(key, None)
    return True
