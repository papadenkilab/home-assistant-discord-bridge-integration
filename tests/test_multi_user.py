"""Multi-user (member token) tests for the views, plus member helpers.

Members authenticate with the X-Discord-Bridge-Token header instead of
Home Assistant credentials. Poster members may post to allowlisted
channels and receive only their own messages; readers are read-only;
destructive operations stay owner-only.
"""

import importlib.util
import json
import pathlib
import sys

import pytest
from aiohttp.test_utils import TestClient, TestServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Importing the smoke tests installs the HA stubs and view classes.
from test_views_smoke import FakeDirectHass, FakeHass, FakeRequest, FakeUser  # noqa: E402
from test_bridge_client import StubBridge, TOKEN as QUEUE_TOKEN  # noqa: E402
from test_discord_client import CHANNEL, FORUM, GUILD, StubDiscord  # noqa: E402

from custom_components.discord_bridge import (  # noqa: E402
    AckView,
    DirectChannelView,
    DirectChannelsView,
    DirectEventsView,
    DirectForumPostsView,
    DirectMarkReadView,
    DirectMessageDeleteView,
    DirectMessageEditView,
    DirectMessagesView,
    DirectNewView,
    DirectPinAddView,
    DirectPollView,
    DirectReactionAddView,
    DirectSearchView,
    DirectSendView,
    DOMAIN,
    PendingView,
    SendView,
)
from custom_components.discord_bridge.bridge_client import (  # noqa: E402
    DiscordBridgeClient,
)
from custom_components.discord_bridge.discord_client import (  # noqa: E402
    DiscordClient,
)

# members.py has no HA imports; load it directly like the other clients.
_spec = importlib.util.spec_from_file_location(
    "members",
    ROOT / "custom_components" / "discord_bridge" / "members.py",
)
members_mod = importlib.util.module_from_spec(_spec)
sys.modules["members"] = members_mod
_spec.loader.exec_module(members_mod)

POSTER_TOKEN = "poster-secret-token"
READER_TOKEN = "reader-secret-token"
THREAD = "801"


def make_member(name, author_id, role, token, **overrides):
    member = {
        "name": name,
        "discord_author_id": author_id,
        "role": role,
        "token_hash": members_mod.hash_token(token),
        "watch_channel_ids": [CHANNEL],
        "post_channel_ids": [FORUM],
        "signature": True,
    }
    member.update(overrides)
    return member


def poster(**overrides):
    return make_member("family-a", "222", "poster", POSTER_TOKEN, **overrides)


def reader(**overrides):
    return make_member("family-b", "333", "reader", READER_TOKEN, **overrides)


def member_request(hass, token, **kwargs):
    return FakeRequest(
        hass, None, headers={"X-Discord-Bridge-Token": token}, **kwargs
    )


def direct_hass(client, member_list):
    hass = FakeDirectHass(client)
    hass.data[DOMAIN]["members"] = member_list
    return hass


async def direct_client(http_client):
    base = str(http_client.make_url("/api/v10"))
    return DiscordClient(
        http_client.session, "good-token", author_id="111", api_base=base
    )


# ---------------------------------------------------------------- helpers


def test_token_hash_roundtrip_and_no_plaintext():
    token = members_mod.new_token()
    stored = members_mod.hash_token(token)
    assert token not in stored
    assert stored.startswith("sha256:")
    assert members_mod.verify_token(token, stored)
    assert not members_mod.verify_token(token + "x", stored)
    assert not members_mod.verify_token("", stored)


def test_normalize_members_defaults_and_fail_safe():
    raw = [
        {"name": "a", "token_hash": "sha256:x", "role": "bogus",
         "discord_author_id": "222", "watch_channel_ids": "1, 2"},
        {"name": "owner", "token_hash": "sha256:y"},  # reserved
        {"name": "a", "token_hash": "sha256:z"},  # duplicate
        {"name": "b"},  # no token hash
        "junk",
    ]
    result = members_mod.normalize_members(raw)
    assert [m["name"] for m in result] == ["a"]
    assert result[0]["role"] == "reader"  # unknown role -> least privilege
    assert result[0]["watch_channel_ids"] == ["1", "2"]
    assert result[0]["signature"] is True
    assert result[0]["signature_name"] == ""
    assert result[0]["ha_user_id"] == ""
    assert members_mod.normalize_members(None) == []


def test_cursor_migration_legacy_and_new():
    legacy = {CHANNEL: "102", FORUM: "55"}
    assert members_mod.migrate_cursors(legacy) == {
        "owner": {CHANNEL: "102", FORUM: "55"}
    }
    new = {"owner": {CHANNEL: "102"}, "family-a": {CHANNEL: "101"}}
    assert members_mod.migrate_cursors(new) == new
    assert members_mod.migrate_cursors(None) == {}
    assert members_mod.migrate_cursors("junk") == {}


def test_signature_appending():
    member = poster()
    assert members_mod.apply_signature(member, "hello") == (
        "hello\n\n— family-a"
    )
    # Attachment-only / poll posts: the footer becomes the content.
    assert members_mod.apply_signature(member, "") == "— family-a"
    assert members_mod.apply_signature(member, None) == "— family-a"
    assert members_mod.apply_signature(member, "  ") == "— family-a"
    # Re-applying the same footer never stacks (edit path).
    assert members_mod.apply_signature(
        member, "hello\n\n— family-a"
    ) == "hello\n\n— family-a"
    assert members_mod.apply_signature(poster(signature=False), "hi") == "hi"
    labelled = poster(signature_name="family-a's assistant")
    assert members_mod.apply_signature(labelled, "hi") == (
        "hi\n\n— family-a's assistant"
    )
    assert members_mod.apply_signature(
        poster(signature_name="  "), "hi"
    ) == "hi\n\n— family-a"
    assert members_mod.apply_signature(None, "hi") == "hi"


def test_update_member_preserves_name_and_token():
    members = [poster(), reader()]
    updated = members_mod.update_member(
        members,
        "family-a",
        discord_author_id=" 999 ",
        role="reader",
        watch_channel_ids="1, 2",
        post_channel_ids="",
        signature=False,
        signature_name=" family-a's assistant ",
    )
    assert updated[0] == {
        "name": "family-a",
        "discord_author_id": "999",
        "role": "reader",
        "token_hash": members[0]["token_hash"],
        "watch_channel_ids": ["1", "2"],
        "post_channel_ids": [],
        "signature": False,
        "signature_name": "family-a's assistant",
        "ha_user_id": "",
    }
    # The other member and the input list are untouched.
    assert updated[1] == members[1]
    assert members[0]["role"] == "poster"
    assert members[0]["signature"] is True
    # Unknown member / unknown role handling.
    assert members_mod.update_member(
        members, "nobody", discord_author_id="1", role="poster",
        watch_channel_ids="", post_channel_ids="", signature=True,
    ) is None
    bogus = members_mod.update_member(
        members, "family-a", discord_author_id="", role="bogus",
        watch_channel_ids=None, post_channel_ids=None, signature=True,
    )
    assert bogus[0]["role"] == "reader"  # least privilege
    assert bogus[0]["discord_author_id"] is None


@pytest.mark.asyncio
async def test_options_flow_edit_member_keeps_token():
    import types as _types

    from custom_components.discord_bridge.config_flow import (
        DiscordBridgeOptionsFlow,
    )

    flow = DiscordBridgeOptionsFlow()
    flow.config_entry = _types.SimpleNamespace(
        options={"members": [poster(), reader()]}
    )
    menu = await flow.async_step_init()
    assert "edit_member" in menu["menu_options"]

    form = await flow.async_step_edit_member({"name": "family-a"})
    assert form["step_id"] == "edit_member_form"
    assert form["description_placeholders"] == {"name": "family-a"}

    # Empty author ID is rejected and the form is shown again.
    bad = await flow.async_step_edit_member_form(
        {"discord_author_id": "", "role": "poster", "signature": True}
    )
    assert bad["type"] == "form"
    assert bad["errors"] == {"discord_author_id": "required"}

    result = await flow.async_step_edit_member_form(
        {
            "discord_author_id": "222",
            "role": "reader",
            "watch_channel_ids": CHANNEL,
            "post_channel_ids": "",
            "signature": False,
            "signature_name": "family-a's assistant",
        }
    )
    assert result["type"] == "create_entry"
    edited, other = result["data"]["members"]
    assert edited["role"] == "reader"
    assert edited["signature"] is False
    assert edited["signature_name"] == "family-a's assistant"
    assert edited["post_channel_ids"] == []
    assert edited["token_hash"] == poster()["token_hash"]
    assert other == {**reader(), "signature_name": "", "ha_user_id": ""}


# ---------------------------------------------------------------- auth


@pytest.mark.asyncio
async def test_member_token_auth_and_rejections():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])

        # Valid member token, no HA user at all.
        response = await DirectMessagesView().get(
            member_request(hass, POSTER_TOKEN, query={"channel_id": CHANNEL})
        )
        assert response.status == 200

        # Wrong token -> 401, even with an admin HA user present.
        response = await DirectMessagesView().get(
            FakeRequest(
                hass, FakeUser(is_admin=True),
                query={"channel_id": CHANNEL},
                headers={"X-Discord-Bridge-Token": "wrong"},
            )
        )
        assert response.status == 401

        # No credentials at all -> 401.
        response = await DirectMessagesView().get(
            FakeRequest(hass, None, query={"channel_id": CHANNEL})
        )
        assert response.status == 401

        # Non-admin HA user is still rejected (require_admin on).
        response = await DirectMessagesView().get(
            FakeRequest(
                hass, FakeUser(is_admin=False),
                query={"channel_id": CHANNEL},
            )
        )
        assert response.status == 403


@pytest.mark.asyncio
async def test_no_members_keeps_legacy_behaviour():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [])
        admin = FakeUser(is_admin=True)
        response = await DirectNewView().get(FakeRequest(hass, admin))
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == ["100", "102", "103"]
        # A member token means nothing when no members exist.
        response = await DirectNewView().get(
            member_request(hass, POSTER_TOKEN)
        )
        assert response.status == 401


# ------------------------------------------------------- permission matrix


@pytest.mark.asyncio
async def test_reader_cannot_post_but_can_read():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [reader()])

        response = await DirectMessagesView().get(
            member_request(hass, READER_TOKEN, query={"channel_id": CHANNEL})
        )
        assert response.status == 200

        for view, body in [
            (DirectSendView, {"channel_id": FORUM, "content": "hi"}),
            (DirectForumPostsView,
             {"channel_id": FORUM, "title": "t", "content": "c"}),
            (DirectPollView,
             {"channel_id": FORUM, "question": "q", "answers": ["a"]}),
            (DirectReactionAddView,
             {"channel_id": FORUM, "message_id": "100", "emoji": "👀"}),
        ]:
            response = await view().post(
                member_request(hass, READER_TOKEN, body=body)
            )
            assert response.status == 403, view.__name__


@pytest.mark.asyncio
async def test_poster_cannot_do_owner_operations():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])
        admin = FakeUser(is_admin=True)

        owner_ops = [
            (DirectMessageEditView,
             {"channel_id": CHANNEL, "message_id": "100", "content": "x"}),
            (DirectMessageDeleteView,
             {"channel_id": CHANNEL, "message_id": "100"}),
            (DirectPinAddView,
             {"channel_id": CHANNEL, "message_id": "102"}),
            (DirectChannelsView, {"name": "new-chan", "type": 0}),
            (DirectChannelView, {"channel_id": CHANNEL, "name": "renamed"}),
            (DirectEventsView,
             {"name": "trip",
              "scheduled_start_time": "2026-12-20T09:00:00+09:00",
              "location": "Lake"}),
        ]
        for view, body in owner_ops:
            response = await view().post(
                member_request(hass, POSTER_TOKEN, body=body)
            )
            assert response.status == 403, view.__name__
            # The owner can still do it.
            response = await view().post(
                FakeRequest(hass, admin, body=body)
            )
            assert response.status == 200, view.__name__


# ------------------------------------------------------------- allowlists


@pytest.mark.asyncio
async def test_post_allowlist_and_thread_parent():
    server = StubDiscord()
    server.channel_store[THREAD] = {
        "id": THREAD, "name": "a-work", "type": 11,
        "parent_id": FORUM, "topic": None, "available_tags": [],
    }
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])

        # Forum itself is allowlisted: forum post creation works and
        # gets the signature.
        body = {"channel_id": FORUM, "title": "作品", "content": "作った"}
        response = await DirectForumPostsView().post(
            member_request(hass, POSTER_TOKEN, body=body)
        )
        assert response.status == 200
        assert server.last_forum_body["message"]["content"].endswith(
            "— family-a"
        )

        # A thread under the allowlisted forum: sending works.
        body = {"channel_id": THREAD, "content": "follow-up"}
        response = await DirectSendView().post(
            member_request(hass, POSTER_TOKEN, body=body)
        )
        assert response.status == 200
        assert server.last_send_body["content"].endswith("— family-a")

        # A channel outside the allowlist: posting is refused.
        body = {"channel_id": CHANNEL, "content": "hi"}
        response = await DirectSendView().post(
            member_request(hass, POSTER_TOKEN, body=body)
        )
        assert response.status == 403

        # Forum post creation is judged by the forum id itself, so a
        # thread id (whose parent is allowlisted) does not pass as a
        # forum -- it is refused before the type check.
        body = {"channel_id": THREAD, "title": "t", "content": "c"}
        response = await DirectForumPostsView().post(
            member_request(hass, POSTER_TOKEN, body=body)
        )
        assert response.status == 403


@pytest.mark.asyncio
async def test_read_allowlist_and_member_search_rules():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        # Reads allowed in watch (CHANNEL) + post (FORUM) only.
        hass = direct_hass(await direct_client(http_client), [poster()])

        response = await DirectMessagesView().get(
            member_request(hass, POSTER_TOKEN, query={"channel_id": "556"})
        )
        assert response.status == 403

        # Search needs an explicit, allowed channel for members.
        response = await DirectSearchView().get(
            member_request(hass, POSTER_TOKEN, query={"content": "look"})
        )
        assert response.status == 400
        response = await DirectSearchView().get(
            member_request(
                hass, POSTER_TOKEN,
                query={"content": "look", "channel_id": "556"},
            )
        )
        assert response.status == 403
        response = await DirectSearchView().get(
            member_request(
                hass, POSTER_TOKEN,
                query={"content": "look", "channel_id": CHANNEL},
            )
        )
        assert response.status == 200
        assert json.loads(response.text)["total_results"] == 1


@pytest.mark.asyncio
async def test_empty_allowlists_mean_unrestricted():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        member = poster(watch_channel_ids=[], post_channel_ids=[])
        hass = direct_hass(await direct_client(http_client), [member])
        body = {"channel_id": CHANNEL, "content": "anywhere"}
        response = await DirectSendView().post(
            member_request(hass, POSTER_TOKEN, body=body)
        )
        assert response.status == 200


# ------------------------------------------------------- receiving split


@pytest.mark.asyncio
async def test_pending_and_ack_are_per_member():
    bridge = StubBridge()
    async with TestClient(TestServer(bridge.app)) as http_client:
        base_url = str(http_client.make_url("/")).rstrip("/")
        client = DiscordBridgeClient(
            http_client.session, base_url, QUEUE_TOKEN, author_id="111"
        )
        hass = FakeHass(client)
        hass.data[DOMAIN]["members"] = [poster()]

        # Member (author 222) sees only their own queued message.
        response = await PendingView().get(
            member_request(hass, POSTER_TOKEN)
        )
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == [2]

        # Acking the owner's ids is refused; their own id goes through.
        response = await AckView().post(
            member_request(hass, POSTER_TOKEN, body={"ids": [1, 2, 3]})
        )
        payload = json.loads(response.text)
        assert payload == {"acked": 1, "skipped_ids": [1, 3]}
        assert bridge.done == {2}

        # The owner's queue is untouched.
        response = await PendingView().get(
            FakeRequest(hass, FakeUser(is_admin=True))
        )
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == [1, 3]


@pytest.mark.asyncio
async def test_new_and_cursors_are_per_member():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])
        admin = FakeUser(is_admin=True)

        # Member receives only author 222's message in their watch list.
        response = await DirectNewView().get(
            member_request(hass, POSTER_TOKEN)
        )
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == ["101"]

        # Member marks read up to 103; only their cursor moves.
        response = await DirectMarkReadView().post(
            member_request(
                hass, POSTER_TOKEN,
                body={"channel_id": CHANNEL, "message_id": "103"},
            )
        )
        assert json.loads(response.text)["cursor"] == "103"
        assert hass.store.saved == {"family-a": {CHANNEL: "103"}}

        response = await DirectNewView().get(
            member_request(hass, POSTER_TOKEN)
        )
        assert json.loads(response.text)["messages"] == []

        # The owner still sees all of their own messages.
        response = await DirectNewView().get(FakeRequest(hass, admin))
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == ["100", "102", "103"]

        # Owner mark_read lands under the owner key, member's is kept.
        await DirectMarkReadView().post(
            FakeRequest(
                hass, admin,
                body={"channel_id": CHANNEL, "message_id": "102"},
            )
        )
        assert hass.store.saved == {
            "family-a": {CHANNEL: "103"},
            "owner": {CHANNEL: "102"},
        }


@pytest.mark.asyncio
async def test_legacy_cursor_is_read_as_owner():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])
        # Pre-multi-user stored format, as loaded before migration.
        hass.data[DOMAIN]["cursors"] = members_mod.migrate_cursors(
            {CHANNEL: "102"}
        )
        response = await DirectNewView().get(
            FakeRequest(hass, FakeUser(is_admin=True))
        )
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == ["103"]
        # The member's cursor is independent of the legacy owner one.
        response = await DirectNewView().get(
            member_request(hass, POSTER_TOKEN)
        )
        payload = json.loads(response.text)
        assert [m["id"] for m in payload["messages"]] == ["101"]


@pytest.mark.asyncio
async def test_member_watch_channels_override_global():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        # Member watches only the forum (no messages there in the stub),
        # so the global watch channel must not leak into their new().
        member = poster(watch_channel_ids=[FORUM])
        server.messages = []  # stub does not filter by channel
        hass = direct_hass(await direct_client(http_client), [member])
        response = await DirectNewView().get(
            member_request(hass, POSTER_TOKEN)
        )
        payload = json.loads(response.text)
        assert payload["messages"] == []
        assert list(payload["latest"]) == [FORUM]


# ------------------------------------------------------------ options flow


class FakeEntry:
    def __init__(self, options=None):
        self.options = options or {}


@pytest.mark.asyncio
async def test_options_flow_add_show_remove_reissue():
    from custom_components.discord_bridge.config_flow import (
        DiscordBridgeOptionsFlow,
    )

    flow = DiscordBridgeOptionsFlow()
    flow.config_entry = FakeEntry()

    menu = await flow.async_step_init()
    assert menu["type"] == "menu"
    assert "add_member" in menu["menu_options"]

    # Duplicate/reserved names and missing author are form errors.
    result = await flow.async_step_add_member(
        {"name": "owner", "discord_author_id": "", "role": "poster"}
    )
    assert result["type"] == "form"
    assert result["errors"]["name"] == "invalid_name"
    assert result["errors"]["discord_author_id"] == "required"

    result = await flow.async_step_add_member(
        {
            "name": "family-a",
            "discord_author_id": "222",
            "role": "poster",
            "watch_channel_ids": CHANNEL,
            "post_channel_ids": FORUM,
            "signature": True,
        }
    )
    assert result["step_id"] == "show_token"
    token = result["description_placeholders"]["token"]
    assert token

    created = await flow.async_step_show_token({})
    members = created["data"]["members"]
    assert len(members) == 1
    assert members[0]["name"] == "family-a"
    assert members[0]["watch_channel_ids"] == [CHANNEL]
    # Only the hash is stored, and it matches the shown token.
    assert token not in json.dumps(created["data"])
    assert members_mod.verify_token(token, members[0]["token_hash"])

    # Reissue: new token, old one no longer verifies.
    flow.config_entry = FakeEntry(created["data"])
    result = await flow.async_step_reissue_token({"name": "family-a"})
    new_token = result["description_placeholders"]["token"]
    assert new_token != token
    created = await flow.async_step_show_token({})
    members = created["data"]["members"]
    assert members_mod.verify_token(new_token, members[0]["token_hash"])
    assert not members_mod.verify_token(token, members[0]["token_hash"])

    # Remove, then removing again aborts with no_members.
    flow.config_entry = FakeEntry(created["data"])
    created = await flow.async_step_remove_member({"name": "family-a"})
    assert created["data"]["members"] == []
    flow.config_entry = FakeEntry(created["data"])
    result = await flow.async_step_remove_member({"name": "family-a"})
    assert result == {"type": "abort", "reason": "no_members"}


# ------------------------------------------------------- signature routes


@pytest.mark.asyncio
async def test_owner_path_signed_when_members_exist():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])
        admin = FakeUser(is_admin=True, user_id="ha-owner", name="Owner Name")
        response = await DirectSendView().post(
            FakeRequest(
                hass, admin, body={"channel_id": CHANNEL, "content": "hi"}
            )
        )
        assert response.status == 200
        assert server.last_send_body["content"] == "hi\n\n— Owner Name"

        # A configured owner label wins over the HA user name.
        hass.data[DOMAIN]["owner_signature_name"] = "owner-label"
        response = await DirectSendView().post(
            FakeRequest(
                hass, admin, body={"channel_id": CHANNEL, "content": "hi"}
            )
        )
        assert response.status == 200
        assert server.last_send_body["content"] == "hi\n\n— owner-label"


@pytest.mark.asyncio
async def test_owner_path_legacy_unsigned_without_members():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [])
        admin = FakeUser(is_admin=True, user_id="ha-owner", name="Owner Name")
        response = await DirectSendView().post(
            FakeRequest(
                hass, admin, body={"channel_id": CHANNEL, "content": "hi"}
            )
        )
        assert response.status == 200
        assert server.last_send_body["content"] == "hi"

        # Opting in signs even the single-user setup.
        hass.data[DOMAIN]["owner_signature"] = True
        response = await DirectSendView().post(
            FakeRequest(
                hass, admin, body={"channel_id": CHANNEL, "content": "hi"}
            )
        )
        assert response.status == 200
        assert server.last_send_body["content"] == "hi\n\n— Owner Name"


@pytest.mark.asyncio
async def test_ha_user_mapped_to_member_signs_as_member():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        member = poster(ha_user_id="ha-family-a")
        hass = direct_hass(await direct_client(http_client), [member])

        # Admin HA user mapped to the member: signed as the member,
        # owner operations still allowed, allowlist not applied.
        admin = FakeUser(is_admin=True, user_id="ha-family-a", name="Whoever")
        response = await DirectSendView().post(
            FakeRequest(
                hass, admin, body={"channel_id": CHANNEL, "content": "hi"}
            )
        )
        assert response.status == 200
        assert server.last_send_body["content"] == "hi\n\n— family-a"
        response = await DirectMessageEditView().post(
            FakeRequest(
                hass, admin,
                body={"channel_id": CHANNEL, "message_id": "100",
                      "content": "fixed"},
            )
        )
        assert response.status == 200
        assert server.last_patch_body["content"] == "fixed\n\n— family-a"

        # Non-admin mapped user (require_admin off) gets member role
        # and the member allowlist.
        hass.data[DOMAIN]["require_admin"] = False
        plain = FakeUser(is_admin=False, user_id="ha-family-a")
        response = await DirectSendView().post(
            FakeRequest(
                hass, plain, body={"channel_id": CHANNEL, "content": "hi"}
            )
        )
        assert response.status == 403  # CHANNEL not in post allowlist
        response = await DirectMessageDeleteView().post(
            FakeRequest(
                hass, plain,
                body={"channel_id": CHANNEL, "message_id": "100"},
            )
        )
        assert response.status == 403  # owner-only operation


@pytest.mark.asyncio
async def test_poll_and_edit_and_empty_content_are_signed():
    server = StubDiscord()
    async with TestClient(TestServer(server.app)) as http_client:
        hass = direct_hass(await direct_client(http_client), [poster()])

        # Poll without content: signature becomes the message text.
        response = await DirectPollView().post(
            member_request(
                hass, POSTER_TOKEN,
                body={"channel_id": FORUM, "question": "q?",
                      "answers": ["a", "b"]},
            )
        )
        assert response.status == 200
        assert server.last_send_body["content"] == "— family-a"

        # Forum post without content likewise.
        response = await DirectForumPostsView().post(
            member_request(
                hass, POSTER_TOKEN,
                body={"channel_id": FORUM, "title": "t"},
            )
        )
        assert response.status == 200
        assert server.last_forum_body["message"]["content"] == "— family-a"

        # Owner edit keeps/appends the owner signature exactly once.
        admin = FakeUser(is_admin=True, user_id="ha-owner", name="Owner Name")
        for content in ("fixed", "fixed\n\n— Owner Name"):
            response = await DirectMessageEditView().post(
                FakeRequest(
                    hass, admin,
                    body={"channel_id": CHANNEL, "message_id": "100",
                          "content": content},
                )
            )
            assert response.status == 200
            assert server.last_patch_body["content"] == (
                "fixed\n\n— Owner Name"
            )


@pytest.mark.asyncio
async def test_bridge_send_signs_and_forwards_member_token():
    bridge = StubBridge()
    async with TestClient(TestServer(bridge.app)) as http_client:
        base_url = str(http_client.make_url("/")).rstrip("/")
        client = DiscordBridgeClient(
            http_client.session, base_url, QUEUE_TOKEN, author_id="111"
        )
        hass = FakeHass(client)
        hass.data[DOMAIN]["members"] = [poster()]

        response = await SendView().post(
            member_request(
                hass, POSTER_TOKEN,
                body={"channel_id": FORUM, "content": "hi",
                      "dedupe_id": "d-member"},
            )
        )
        assert response.status == 200
        assert bridge.last_send_body["content"] == "hi\n\n— family-a"
        assert bridge.last_send_headers["X-Discord-Bridge-Token"] == (
            POSTER_TOKEN
        )

        # Owner bridge send is signed too, with no member token.
        admin = FakeUser(is_admin=True, user_id="ha-owner", name="Owner Name")
        response = await SendView().post(
            FakeRequest(
                hass, admin,
                body={"channel_id": CHANNEL, "content": "hi",
                      "dedupe_id": "d-owner"},
            )
        )
        assert response.status == 200
        assert bridge.last_send_body["content"] == "hi\n\n— Owner Name"
        assert "X-Discord-Bridge-Token" not in bridge.last_send_headers
