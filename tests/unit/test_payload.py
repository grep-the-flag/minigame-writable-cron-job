import base64
import copy
import json
from typing import Any

import pytest

from game.payload import Invalid, Provision, parse, provision, team_id
from tests.payloads import body, public_key

UUID = "3F1A0000-0000-4000-8000-00000000000a"


def changed(path: str, value: Any) -> dict[str, Any]:
    """A valid body with the field at `path` (dots, digits for array places) set to `value`, or
    removed when `value` is `...`."""
    result = copy.deepcopy(body())
    *parents, last = [int(part) if part.isdigit() else part for part in path.split(".")]
    place: Any = result
    for part in parents:
        place = place[part]
    if value is ...:
        del place[last]
    else:
        place[last] = value
    return result


def test_a_valid_body_is_read_whole() -> None:
    sent = body(2)
    sent["team_id"] = UUID
    read = provision(sent)
    assert read == Provision(
        team_id=UUID.lower(),
        team_handle=sent["team_handle"],
        players=tuple((p["user_id"], p["handle"]) for p in sent["players"]),
        public_key=sent["rewards"]["player_ssh_keypair"]["value"]["public_key"],
        flag=sent["rewards"]["cron_flag_token"]["value"],
    )


def test_an_empty_roster_is_accepted() -> None:
    assert provision(body(0)).players == ()


@pytest.mark.parametrize("handle", ["p-", "p-3f1a8c", "p-" + "a" * 26])
def test_every_player_handle_of_the_contract_is_accepted(handle: str) -> None:
    assert provision(changed("players.0.handle", handle)).players[0][1] == handle


@pytest.mark.parametrize("handle", ["team-", "team-9e0d42", "team-" + "a" * 23])
def test_every_team_handle_of_the_contract_is_accepted(handle: str) -> None:
    assert provision(changed("team_handle", handle)).team_handle == handle


@pytest.mark.parametrize(
    "path",
    [
        "extra",
        "team_name",
        "players.0.username",
        "rewards.player_ssh_keypair.extra",
        "rewards.player_ssh_keypair.value.extra",
        "rewards.cron_flag_token.extra",
    ],
)
def test_unknown_fields_are_ignored_at_every_level(path: str) -> None:
    sent = changed(path, "surplus")
    assert "surplus" not in repr(provision(sent))


def short_key(length: int) -> str:
    blob = b"\0\0\0\x0bssh-ed25519" + length.to_bytes(4, "big") + b"k" * length
    return "ssh-ed25519 " + base64.b64encode(blob).decode()


KEY = "rewards.player_ssh_keypair"
FLAG = "rewards.cron_flag_token"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("team_id", ...),
        ("team_id", None),
        ("team_id", 7),
        ("team_id", "not-a-uuid"),
        ("team_id", "../../../etc/passwd"),
        ("team_id", UUID + "\n"),
        ("team_id", UUID.replace("-", "")),
        ("team_id", "{" + UUID + "}"),
        ("team_handle", ...),
        ("team_handle", ["team-a"]),
        ("team_handle", "root"),
        ("team_handle", "Team-a"),
        ("team_handle", "team-a\n"),
        ("team_handle", "team-a/b"),
        ("team_handle", "team-" + "a" * 24),
        ("players", ...),
        ("players", None),
        ("players", {}),
        ("players.0", "p-a"),
        ("players.0.user_id", ...),
        ("players.0.user_id", "x"),
        ("players.0.handle", ...),
        ("players.0.handle", 1),
        ("players.0.handle", "root"),
        ("players.0.handle", "svc-team-a"),
        ("players.0.handle", "p-A"),
        ("players.0.handle", "p-a b"),
        ("players.0.handle", "p-" + "a" * 27),
        ("callback", {"url": "http://callback.test", "token": "t"}),
        ("callback", None),
        ("rewards", ...),
        ("rewards", []),
        ("rewards.undeclared", {"type": "token", "direction": "produces", "value": "A" * 32}),
        (KEY, ...),
        (KEY, None),
        (f"{KEY}.type", ...),
        (f"{KEY}.type", "token"),
        (f"{KEY}.direction", ...),
        (f"{KEY}.direction", "produces"),
        (f"{KEY}.value", ...),
        (f"{KEY}.value", "ssh-ed25519 AAAA"),
        (f"{KEY}.value.private_key", "-----BEGIN OPENSSH PRIVATE KEY-----"),
        (f"{KEY}.value.private_key", None),
        (f"{KEY}.value.public_key", ...),
        (f"{KEY}.value.public_key", 5),
        (f"{KEY}.value.public_key", "ssh-rsa AAAAB3NzaC1yc2E="),
        (f"{KEY}.value.public_key", public_key() + "\n"),
        (f"{KEY}.value.public_key", public_key() + " comment"),
        (f"{KEY}.value.public_key", public_key() + "\n" + public_key()),
        (f"{KEY}.value.public_key", 'command="id" ' + public_key()),
        (f"{KEY}.value.public_key", "ssh-ed25519 AAA"),
        (f"{KEY}.value.public_key", short_key(31)),
        (f"{KEY}.value.public_key", short_key(33)),
        (f"{KEY}.value.public_key", "ssh-ed25519 " + base64.b64encode(b"x" * 51).decode()),
        (FLAG, ...),
        (f"{FLAG}.type", "password"),
        (f"{FLAG}.direction", "consumes"),
        (f"{FLAG}.value", ...),
        (f"{FLAG}.value", ["A" * 32]),
        (f"{FLAG}.value", "A" * 31),
        (f"{FLAG}.value", "A" * 33),
        (f"{FLAG}.value", "a" * 32),
        (f"{FLAG}.value", "A" * 32 + "\n"),
    ],
)
def test_a_fault_in_any_field_is_refused(path: str, value: Any) -> None:
    with pytest.raises(Invalid):
        provision(changed(path, value))


@pytest.mark.parametrize("field", ["user_id", "handle"])
def test_two_players_never_share_an_id_or_a_handle(field: str) -> None:
    sent = body(2)
    first = sent["players"][0][field]
    sent["players"][1][field] = first.upper() if field == "user_id" else first
    with pytest.raises(Invalid):
        provision(sent)


def test_a_refusal_names_the_field_and_never_its_value() -> None:
    with pytest.raises(Invalid) as refused:
        provision(changed(f"{FLAG}.value", "SECRET-VALUE"))
    assert "SECRET-VALUE" not in str(refused.value)
    assert "cron_flag_token" in str(refused.value)


@pytest.mark.parametrize(
    "raw", [b"", b"{", b"[]", b"null", b'"x"', b"\xff\xfe", b"[" * 100_000, b'{"a": 1} x']
)
def test_a_body_that_is_not_one_json_object_is_refused(raw: bytes) -> None:
    with pytest.raises(Invalid):
        parse(raw)


def test_a_json_object_is_parsed() -> None:
    sent = body()
    assert parse(json.dumps(sent).encode()) == sent


def test_a_team_id_is_a_uuid_in_lower_case() -> None:
    assert team_id(UUID) == UUID.lower()
    for wrong in (None, "", "x", UUID + "\n", "é" * 36):
        with pytest.raises(Invalid):
            team_id(wrong)
