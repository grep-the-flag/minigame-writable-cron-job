"""What a request may say (SDK contract §4.3, §6). The whole body is checked before anything is
touched, and a refusal names the field and never its value. A field this game does not know is
ignored and never stored."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import cast

UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
TEAM_HANDLE = re.compile(r"team-[a-z0-9-]{0,23}")
PLAYER_HANDLE = re.compile(r"p-[a-z0-9-]{0,26}")
PUBLIC_KEY = re.compile(r"ssh-ed25519 ([A-Za-z0-9+/]+={0,2})")
FLAG = re.compile(r"[A-Z2-7]{32}")

# One Ed25519 key in the SSH wire format: the algorithm's name and 32 bytes, each with its length.
KEY_HEADER = b"\0\0\0\x0bssh-ed25519\0\0\0\x20"
KEY_BYTES = len(KEY_HEADER) + 32

REWARDS = {"player_ssh_keypair", "cron_flag_token"}


class Invalid(ValueError):
    """The request is refused for good: `400`."""


@dataclass(frozen=True)
class Provision:
    team_id: str
    team_handle: str
    players: tuple[tuple[str, str], ...]  # (user_id, handle)
    public_key: str
    flag: str


def parse(raw: bytes) -> dict[str, object]:
    try:
        return _object(json.loads(raw), "body")
    except Invalid:
        raise
    except ValueError, RecursionError:
        raise Invalid("body: not JSON") from None


def team_id(value: object) -> str:
    return _match(UUID, value, "team_id").lower()


def provision(body: dict[str, object]) -> Provision:
    if "callback" in body:
        raise Invalid("callback: a flag game is handed none")
    rewards = _object(body.get("rewards"), "rewards")
    if rewards.keys() != REWARDS:
        raise Invalid("rewards: exactly player_ssh_keypair and cron_flag_token")
    return Provision(
        team_id=team_id(body.get("team_id")),
        team_handle=_match(TEAM_HANDLE, body.get("team_handle"), "team_handle"),
        players=_players(body.get("players")),
        public_key=_public_key(
            _reward(rewards, "player_ssh_keypair", type="ssh_keypair", direction="consumes")
        ),
        flag=_match(
            FLAG,
            _reward(rewards, "cron_flag_token", type="token", direction="produces"),
            "rewards.cron_flag_token.value",
        ),
    )


def _players(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        raise Invalid("players: not a list")
    players: list[tuple[str, str]] = []
    for item in cast(list[object], value):
        player = _object(item, "players[]")
        user = _match(UUID, player.get("user_id"), "players[].user_id").lower()
        handle = _match(PLAYER_HANDLE, player.get("handle"), "players[].handle")
        players.append((user, handle))
    for field, values in zip(("user_id", "handle"), zip(*players, strict=True), strict=False):
        if len(set(values)) != len(values):
            raise Invalid(f"players[].{field}: not distinct")
    return tuple(players)


def _reward(rewards: dict[str, object], name: str, **expected: str) -> object:
    entry = _object(rewards[name], f"rewards.{name}")
    for field, value in expected.items():
        if entry.get(field) != value:
            raise Invalid(f"rewards.{name}.{field}: not {value}")
    return entry.get("value")


def _public_key(value: object) -> str:
    where = "rewards.player_ssh_keypair.value"
    fields = _object(value, where)
    if "private_key" in fields:
        raise Invalid(f"{where}: a consumer is never sent the private key")
    key = _match(PUBLIC_KEY, fields.get("public_key"), f"{where}.public_key")
    try:
        blob = base64.b64decode(key.split()[1], validate=True)
    except binascii.Error:
        raise Invalid(f"{where}.public_key: not base64") from None
    if not blob.startswith(KEY_HEADER) or len(blob) != KEY_BYTES:
        raise Invalid(f"{where}.public_key: not one Ed25519 key")
    return key


def _object(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise Invalid(f"{where}: not an object")
    return cast(dict[str, object], value)


def _match(pattern: re.Pattern[str], value: object, where: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise Invalid(f"{where}: missing or malformed")
    return value
