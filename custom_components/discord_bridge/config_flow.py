"""Config flow for the Discord Bridge integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession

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
    DEFAULT_BRIDGE_URL,
    DEFAULT_REQUIRE_ADMIN,
    DOMAIN,
)
from .discord_client import DiscordClient, DiscordError
from .members import (
    OWNER_KEY,
    ROLE_POSTER,
    ROLES,
    hash_token,
    new_token,
    normalize_members,
    parse_id_list,
    update_member,
)

_LOGGER = logging.getLogger(__name__)


def _schema(user_input: dict[str, Any] | None = None) -> vol.Schema:
    values = user_input or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_BRIDGE_URL,
                default=values.get(CONF_BRIDGE_URL, DEFAULT_BRIDGE_URL),
            ): str,
            vol.Optional(
                CONF_QUEUE_TOKEN, default=values.get(CONF_QUEUE_TOKEN, "")
            ): str,
            vol.Optional(
                CONF_BRIDGE_INTERNAL_TOKEN,
                default=values.get(CONF_BRIDGE_INTERNAL_TOKEN, ""),
            ): str,
            vol.Optional(
                CONF_DISCORD_TOKEN, default=values.get(CONF_DISCORD_TOKEN, "")
            ): str,
            vol.Optional(CONF_GUILD_ID, default=values.get(CONF_GUILD_ID, "")): str,
            vol.Optional(
                CONF_CHANNEL_IDS, default=values.get(CONF_CHANNEL_IDS, "")
            ): str,
            vol.Optional(
                CONF_AUTHOR_ID, default=values.get(CONF_AUTHOR_ID, "")
            ): str,
            vol.Optional(
                CONF_REQUIRE_ADMIN,
                default=values.get(CONF_REQUIRE_ADMIN, DEFAULT_REQUIRE_ADMIN),
            ): bool,
        }
    )


class DiscordBridgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Discord Bridge."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        """Return the options flow handler (member management)."""
        return DiscordBridgeOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if self.hass.config_entries.async_entries(DOMAIN):
            return self.async_abort(reason="single_instance_allowed")

        errors: dict[str, str] = {}
        if user_input is not None:
            session = async_get_clientsession(self.hass)
            queue_token = (user_input.get(CONF_QUEUE_TOKEN) or "").strip()
            discord_token = (user_input.get(CONF_DISCORD_TOKEN) or "").strip()

            if not queue_token and not discord_token:
                errors["base"] = "no_mode"

            if queue_token and not errors:
                bridge = DiscordBridgeClient(
                    session=session,
                    base_url=user_input.get(CONF_BRIDGE_URL) or DEFAULT_BRIDGE_URL,
                    queue_token=queue_token,
                    internal_token=(
                        user_input.get(CONF_BRIDGE_INTERNAL_TOKEN) or ""
                    ).strip()
                    or None,
                )
                try:
                    await bridge.pending_raw()
                except BridgeError as err:
                    errors["base"] = (
                        "invalid_auth" if err.status in (401, 403) else "cannot_connect"
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error validating bridge")
                    errors["base"] = "unknown"

            if discord_token and not errors:
                discord = DiscordClient(session=session, bot_token=discord_token)
                try:
                    await discord.me()
                except DiscordError as err:
                    errors["base"] = (
                        "invalid_auth_discord"
                        if err.status in (401, 403)
                        else "cannot_connect_discord"
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error validating Discord token")
                    errors["base"] = "unknown"

            if not errors:
                data = {
                    CONF_BRIDGE_URL: (
                        user_input.get(CONF_BRIDGE_URL) or DEFAULT_BRIDGE_URL
                    ).rstrip("/"),
                    CONF_QUEUE_TOKEN: queue_token,
                    CONF_BRIDGE_INTERNAL_TOKEN: (
                        user_input.get(CONF_BRIDGE_INTERNAL_TOKEN) or ""
                    ).strip(),
                    CONF_DISCORD_TOKEN: discord_token,
                    CONF_GUILD_ID: (user_input.get(CONF_GUILD_ID) or "").strip(),
                    CONF_CHANNEL_IDS: (user_input.get(CONF_CHANNEL_IDS) or "").strip(),
                    CONF_AUTHOR_ID: (user_input.get(CONF_AUTHOR_ID) or "").strip(),
                    CONF_REQUIRE_ADMIN: user_input.get(
                        CONF_REQUIRE_ADMIN, DEFAULT_REQUIRE_ADMIN
                    ),
                }
                return self.async_create_entry(title="Discord Bridge", data=data)

        return self.async_show_form(
            step_id="user", data_schema=_schema(user_input), errors=errors
        )


class DiscordBridgeOptionsFlow(config_entries.OptionsFlow):
    """Manage multi-user members (stored in the entry options).

    Adding a member or reissuing a token generates a fresh token and
    shows it exactly once (the show_token step); only its SHA-256 hash
    is saved. The change is only persisted when that step is submitted,
    so abandoning the flow leaves the old state untouched.
    """

    def __init__(self) -> None:
        self._pending_options: dict[str, Any] | None = None
        self._pending_token: str | None = None
        self._pending_name: str | None = None
        self._edit_name: str | None = None

    @property
    def _entry(self):
        # Modern HA exposes config_entry on the options flow; older
        # versions need the handler id lookup.
        entry = getattr(self, "config_entry", None)
        if entry is None:
            entry = self.hass.config_entries.async_get_entry(self.handler)
        return entry

    def _members(self) -> list[dict[str, Any]]:
        return normalize_members((self._entry.options or {}).get(CONF_MEMBERS))

    def _options_with(self, members: list[dict[str, Any]]) -> dict[str, Any]:
        options = dict(self._entry.options or {})
        options[CONF_MEMBERS] = members
        return options

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "add_member",
                "edit_member",
                "list_members",
                "remove_member",
                "reissue_token",
                "owner_signature",
            ],
        )

    async def async_step_owner_signature(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Owner (HA-authenticated) signature and add-on internal token.

        With members configured, HA-authenticated posts are signed
        even when this is off (label: the name below, else the HA
        user name); turning it on also signs the single-user setup.
        The internal token identifies this integration to the add-on
        so its queue-token sends can be refused there.
        """
        options = dict(self._entry.options or {})
        if user_input is not None:
            options[CONF_OWNER_SIGNATURE] = bool(
                user_input.get(CONF_OWNER_SIGNATURE, False)
            )
            options[CONF_OWNER_SIGNATURE_NAME] = (
                user_input.get(CONF_OWNER_SIGNATURE_NAME) or ""
            ).strip()
            options[CONF_BRIDGE_INTERNAL_TOKEN] = (
                user_input.get(CONF_BRIDGE_INTERNAL_TOKEN) or ""
            ).strip()
            return self.async_create_entry(title="", data=options)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_OWNER_SIGNATURE,
                    default=bool(options.get(CONF_OWNER_SIGNATURE, False)),
                ): bool,
                vol.Optional(
                    CONF_OWNER_SIGNATURE_NAME,
                    default=options.get(CONF_OWNER_SIGNATURE_NAME, ""),
                ): str,
                vol.Optional(
                    CONF_BRIDGE_INTERNAL_TOKEN,
                    default=options.get(CONF_BRIDGE_INTERNAL_TOKEN, ""),
                ): str,
            }
        )
        return self.async_show_form(
            step_id="owner_signature", data_schema=schema
        )

    async def async_step_add_member(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            name = (user_input.get("name") or "").strip()
            author_id = (user_input.get("discord_author_id") or "").strip()
            members = self._members()
            if not name or name == OWNER_KEY:
                errors["name"] = "invalid_name"
            elif any(m["name"] == name for m in members):
                errors["name"] = "duplicate_name"
            if not author_id:
                errors["discord_author_id"] = "required"
            if not errors:
                token = new_token()
                members.append(
                    {
                        "name": name,
                        "discord_author_id": author_id,
                        "role": user_input.get("role") or ROLE_POSTER,
                        "token_hash": hash_token(token),
                        "watch_channel_ids": parse_id_list(
                            user_input.get("watch_channel_ids")
                        ),
                        "post_channel_ids": parse_id_list(
                            user_input.get("post_channel_ids")
                        ),
                        "signature": bool(user_input.get("signature", True)),
                        "signature_name": (
                            user_input.get("signature_name") or ""
                        ).strip(),
                        "ha_user_id": (
                            user_input.get("ha_user_id") or ""
                        ).strip(),
                    }
                )
                self._pending_options = self._options_with(members)
                self._pending_token = token
                self._pending_name = name
                return await self.async_step_show_token()
        schema = vol.Schema(
            {
                vol.Required("name"): str,
                vol.Required("discord_author_id"): str,
                vol.Required("role", default=ROLE_POSTER): vol.In(ROLES),
                vol.Optional("watch_channel_ids", default=""): str,
                vol.Optional("post_channel_ids", default=""): str,
                vol.Optional("signature", default=True): bool,
                vol.Optional("signature_name", default=""): str,
                vol.Optional("ha_user_id", default=""): str,
            }
        )
        return self.async_show_form(
            step_id="add_member", data_schema=schema, errors=errors
        )

    async def async_step_edit_member(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        members = self._members()
        if not members:
            return self.async_abort(reason="no_members")
        if user_input is not None:
            self._edit_name = user_input.get("name")
            return await self.async_step_edit_member_form()
        schema = vol.Schema(
            {vol.Required("name"): vol.In([m["name"] for m in members])}
        )
        return self.async_show_form(step_id="edit_member", data_schema=schema)

    async def async_step_edit_member_form(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        member = next(
            (m for m in self._members() if m["name"] == self._edit_name),
            None,
        )
        if member is None:
            return self.async_abort(reason="no_members")
        errors: dict[str, str] = {}
        if user_input is not None:
            if not (user_input.get("discord_author_id") or "").strip():
                errors["discord_author_id"] = "required"
            if not errors:
                updated = update_member(
                    self._members(),
                    member["name"],
                    discord_author_id=user_input.get("discord_author_id"),
                    role=user_input.get("role"),
                    watch_channel_ids=user_input.get("watch_channel_ids"),
                    post_channel_ids=user_input.get("post_channel_ids"),
                    signature=user_input.get("signature", True),
                    signature_name=user_input.get("signature_name"),
                    ha_user_id=user_input.get("ha_user_id"),
                )
                if updated is None:
                    return self.async_abort(reason="no_members")
                return self.async_create_entry(
                    title="", data=self._options_with(updated)
                )
        # Prefill from the submitted values on error, else the member.
        values = user_input or {}
        schema = vol.Schema(
            {
                vol.Required(
                    "discord_author_id",
                    default=values.get(
                        "discord_author_id", member["discord_author_id"] or ""
                    ),
                ): str,
                vol.Required(
                    "role", default=values.get("role", member["role"])
                ): vol.In(ROLES),
                vol.Optional(
                    "watch_channel_ids",
                    default=values.get(
                        "watch_channel_ids",
                        ",".join(member["watch_channel_ids"]),
                    ),
                ): str,
                vol.Optional(
                    "post_channel_ids",
                    default=values.get(
                        "post_channel_ids",
                        ",".join(member["post_channel_ids"]),
                    ),
                ): str,
                vol.Optional(
                    "signature",
                    default=values.get("signature", member["signature"]),
                ): bool,
                vol.Optional(
                    "signature_name",
                    default=values.get(
                        "signature_name", member.get("signature_name", "")
                    ),
                ): str,
                vol.Optional(
                    "ha_user_id",
                    default=values.get(
                        "ha_user_id", member.get("ha_user_id", "")
                    ),
                ): str,
            }
        )
        return self.async_show_form(
            step_id="edit_member_form",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": member["name"]},
        )

    async def async_step_show_token(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None and self._pending_options is not None:
            options = self._pending_options
            self._pending_options = None
            self._pending_token = None
            return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="show_token",
            data_schema=vol.Schema({}),
            description_placeholders={
                "name": self._pending_name or "",
                "token": self._pending_token or "",
            },
        )

    async def async_step_list_members(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_init()
        lines = []
        for m in self._members():
            if m["signature"]:
                label = m.get("signature_name") or m["name"]
                signature = f"signature on ({label})"
            else:
                signature = "signature off"
            mapped = (
                f", HA user {m['ha_user_id']}" if m.get("ha_user_id") else ""
            )
            lines.append(
                f"- {m['name']} ({m['role']}, Discord ID "
                f"{m['discord_author_id']}, {signature}{mapped})"
            )
        return self.async_show_form(
            step_id="list_members",
            data_schema=vol.Schema({}),
            description_placeholders={
                "members": "\n".join(lines) if lines else "(none)"
            },
        )

    async def async_step_remove_member(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        members = self._members()
        if not members:
            return self.async_abort(reason="no_members")
        if user_input is not None:
            name = user_input.get("name")
            remaining = [m for m in members if m["name"] != name]
            return self.async_create_entry(
                title="", data=self._options_with(remaining)
            )
        schema = vol.Schema(
            {vol.Required("name"): vol.In([m["name"] for m in members])}
        )
        return self.async_show_form(
            step_id="remove_member", data_schema=schema
        )

    async def async_step_reissue_token(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        members = self._members()
        if not members:
            return self.async_abort(reason="no_members")
        if user_input is not None:
            name = user_input.get("name")
            token = new_token()
            for member in members:
                if member["name"] == name:
                    member["token_hash"] = hash_token(token)
            self._pending_options = self._options_with(members)
            self._pending_token = token
            self._pending_name = name
            return await self.async_step_show_token()
        schema = vol.Schema(
            {vol.Required("name"): vol.In([m["name"] for m in members])}
        )
        return self.async_show_form(
            step_id="reissue_token", data_schema=schema
        )
