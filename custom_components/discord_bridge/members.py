"""Member definitions and token helpers for multi-user support.

Members are stored in the config entry's options as a list of dicts::

    {
        "name": "family-a",
        "discord_author_id": "222",
        "role": "poster",            # or "reader"
        "token_hash": "sha256:...",
        "watch_channel_ids": ["555"],
        "post_channel_ids": ["557"],
        "signature": True,
        "signature_name": "",  # signature label; empty = member name
    }

Only the SHA-256 hash of a member token is ever stored. The plain token
is generated in the options flow and shown exactly once there.

This module deliberately has no Home Assistant imports so it can be unit
tested on its own.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

ROLE_POSTER = "poster"
ROLE_READER = "reader"
ROLES = (ROLE_POSTER, ROLE_READER)

# Cursor key for the owner (the HA-authenticated caller). Member names
# must not collide with it.
OWNER_KEY = "owner"


def new_token() -> str:
    """Generate a fresh member token (shown once, never stored)."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Hash a member token for storage."""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def verify_token(token: str, stored_hash: str) -> bool:
    """Constant-time check of a presented token against a stored hash."""
    if not token or not stored_hash:
        return False
    return hmac.compare_digest(hash_token(token), stored_hash)


def parse_id_list(raw: Any) -> list[str]:
    """Normalize a channel-id list given as a list or comma string."""
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    return []


def normalize_member(raw: Any) -> dict[str, Any] | None:
    """Validate/normalize one stored member dict, or None if unusable."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    token_hash = str(raw.get("token_hash") or "").strip()
    if not name or name == OWNER_KEY or not token_hash:
        return None
    role = str(raw.get("role") or ROLE_POSTER).strip()
    if role not in ROLES:
        # Fail safe: an unknown role gets the least privilege.
        role = ROLE_READER
    author_id = str(raw.get("discord_author_id") or "").strip()
    return {
        "name": name,
        "discord_author_id": author_id or None,
        "role": role,
        "token_hash": token_hash,
        "watch_channel_ids": parse_id_list(raw.get("watch_channel_ids")),
        "post_channel_ids": parse_id_list(raw.get("post_channel_ids")),
        "signature": bool(raw.get("signature", True)),
        "signature_name": str(raw.get("signature_name") or "").strip(),
    }


def normalize_members(raw: Any) -> list[dict[str, Any]]:
    """Normalize the stored member list, dropping unusable entries."""
    if not isinstance(raw, list):
        return []
    members = []
    seen: set[str] = set()
    for item in raw:
        member = normalize_member(item)
        if member is None or member["name"] in seen:
            continue
        seen.add(member["name"])
        members.append(member)
    return members


def update_member(
    members: list[dict[str, Any]],
    name: str,
    *,
    discord_author_id: Any,
    role: Any,
    watch_channel_ids: Any,
    post_channel_ids: Any,
    signature: Any,
    signature_name: Any = "",
) -> list[dict[str, Any]] | None:
    """Return a new member list with one member's settings replaced.

    The member's name and token hash are preserved, so editing never
    invalidates the issued token. ``signature_name`` is the label
    shown in the signature footer; empty means the member name.
    Returns None when no member has that name. The input list and
    its dicts are not mutated.
    """
    updated = []
    found = False
    for member in members:
        if member["name"] != name:
            updated.append(dict(member))
            continue
        found = True
        author_id = str(discord_author_id or "").strip()
        new_role = str(role or ROLE_POSTER).strip()
        if new_role not in ROLES:
            # Fail safe: an unknown role gets the least privilege.
            new_role = ROLE_READER
        updated.append(
            {
                **member,
                "discord_author_id": author_id or None,
                "role": new_role,
                "watch_channel_ids": parse_id_list(watch_channel_ids),
                "post_channel_ids": parse_id_list(post_channel_ids),
                "signature": bool(signature),
                "signature_name": str(signature_name or "").strip(),
            }
        )
    return updated if found else None


def find_member_by_token(
    members: list[dict[str, Any]], token: str
) -> dict[str, Any] | None:
    """Return the member whose token hash matches, if any.

    Every member is checked so timing does not reveal which entry (if
    any) was close; each individual check is constant-time.
    """
    found = None
    for member in members:
        if verify_token(token, member["token_hash"]):
            found = member
    return found


def migrate_cursors(raw: Any) -> dict[str, dict[str, str]]:
    """Normalize stored read cursors to ``{member_key: {channel: id}}``.

    The legacy format is a flat ``{channel_id: message_id}`` dict from
    before multi-user support; those cursors belong to the owner. The
    store version is intentionally not bumped: Home Assistant's Store
    drops data whose version does not match unless a migration function
    is provided, so both formats are detected here instead.
    """
    if not isinstance(raw, dict):
        return {}
    cursors: dict[str, dict[str, str]] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            # New format: {member_key: {channel_id: message_id}}
            inner = {
                str(channel): str(message)
                for channel, message in value.items()
                if message is not None
            }
            if inner:
                cursors[str(key)] = inner
        elif value is not None:
            # Legacy flat format: {channel_id: message_id} -> owner.
            cursors.setdefault(OWNER_KEY, {})[str(key)] = str(value)
    return cursors


def apply_signature(member: dict[str, Any] | None, content: Any) -> Any:
    """Append the member signature to post content when enabled.

    Empty content (attachment-only posts) is left untouched.
    """
    if member is None or not member.get("signature", True):
        return content
    if not isinstance(content, str) or not content.strip():
        return content
    label = str(member.get("signature_name") or "").strip()
    return f"{content}\n\n— {label or member['name']}"
