"""Constants for the Discord Bridge integration."""

DOMAIN = "discord_bridge"

# Bridge add-on (queue) mode
CONF_BRIDGE_URL = "bridge_url"
CONF_QUEUE_TOKEN = "queue_token"
# Optional add-on internal token: identifies this integration (owner
# path) to the add-on so queue-token sends can be refused there.
CONF_BRIDGE_INTERNAL_TOKEN = "bridge_internal_token"

# Direct Discord API mode
CONF_DISCORD_TOKEN = "discord_bot_token"
CONF_GUILD_ID = "guild_id"
CONF_CHANNEL_IDS = "channel_ids"

# Shared
CONF_AUTHOR_ID = "author_id"
CONF_REQUIRE_ADMIN = "require_admin"

# Multi-user members (stored in the config entry options; see members.py)
CONF_MEMBERS = "members"
# Owner (HA-authenticated) signature, also stored in options. When
# members are configured the owner path is signed even without this;
# the label then falls back to the HA user name.
CONF_OWNER_SIGNATURE = "owner_signature"
CONF_OWNER_SIGNATURE_NAME = "owner_signature_name"
MEMBER_TOKEN_HEADER = "X-Discord-Bridge-Token"

DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765"
DEFAULT_REQUIRE_ADMIN = True

STORAGE_KEY = f"{DOMAIN}_cursors"
STORAGE_VERSION = 1
