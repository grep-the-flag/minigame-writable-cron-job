"""Provision bodies as the framework sends them (SDK contract §4.3), for both test suites."""

import base64
import secrets
import uuid
from typing import Any


def public_key() -> str:
    blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + secrets.token_bytes(32)
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


def flag() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def body(players: int = 2, *, key: str | None = None, team: str | None = None) -> dict[str, Any]:
    tag = secrets.token_hex(3)
    return {
        "team_id": team or str(uuid.uuid4()),
        "team_handle": f"team-{tag}",
        "players": [
            {"user_id": str(uuid.uuid4()), "handle": f"p-{tag}{n}"} for n in range(players)
        ],
        "rewards": {
            "player_ssh_keypair": {
                "type": "ssh_keypair",
                "direction": "consumes",
                "value": {"public_key": key or public_key()},
            },
            "cron_flag_token": {"type": "token", "direction": "produces", "value": flag()},
        },
    }
