# Writable Cron Job

A minigame for the [Gameframework](https://github.com/grep-the-flag/gameframework): a Linux box
reached over SSH, and a maintenance script that cron runs as somebody else and the team may write.

> This file gives the solution away. It is for the people who run an event.

## How it is played

Every player has an account of their own and logs in with the team's SSH key. Below
`/opt/maintenance/` the team has a directory of its own with a script that everybody in the team may
write, and a log that everybody in the team may read. Cron runs the script once a minute as the
team's service account `svc-<team handle>`. That account owns the flag, and nobody else can read it:
`~/flag` in its home, `/home/<team handle>/svc-<team handle>/flag`.

So the team finds the script, makes it print the flag, waits for the next minute and reads the log.
The flag goes into the framework; the game itself never learns that it was solved.

The team's directory is closed to everybody else, and its name cannot be listed: it is the team's
handle, which is also the name of the players' group (`id`).

## Using it in an event

The game consumes one reward and produces one, and **both must be wired**: without the key nobody
can log in, and the flag is what the team submits.

```yaml
  - id: escalate
    order: 2
    title: {en: Own the Box, de: Übernimm die Kiste}
    text:
      en: "Use what you found: ssh -i <key file> {{player.handle}}@{{minigame.host}} -p {{minigame.port}}"
      de: "Nutze, was du gefunden hast: ssh -i <Schlüsseldatei> {{player.handle}}@{{minigame.host}} -p {{minigame.port}}"
    minigame: {id: writable-cron-job, version: ">=1.0,<2.0"}
    points: 200
    rewards:
      consumes: [{name: player_ssh_keypair}]
      produces: [{name: cron_flag_token, type: token}]
```

- `player_ssh_keypair` comes from another challenge of the event, whose game hands the private key
  to the team. This one is given the public half alone, and the challenge opens once that other one
  is solved.
- `{{minigame.port}}` has to be in the text **in every language the text is written in**: the port is
  chosen for each run, and no player can guess it. `{{minigame.host}}` and `{{player.handle}}` are
  the rest of the command.
- There is no web page, so the challenge sets no `host_label`.
- `ssh` refuses a key file that others can read: players need `chmod 600 <key file>`.

## How large a team can be

Everybody plays in one container, so what a team can use up is bounded. `sshd` starts processes for a
connection outside the limits of the account that logs in, which is why both are counted.

With `P` the container's process limit (`resources.pids`, 1024 as shipped) and one account for each
player and one for the service account. The limit is read once, when the container starts, and a
container that cannot read it does not start.

- an account may have `B = max(20, P / 4 / accounts)` processes, connections included;
- that is at most 4 connections at a time, with 2 sessions each, and at most 32 processes of its own
  in them; fewer of both when `B` is small.

A team is therefore at most `accounts × B` processes. With 1024, one team stays within a quarter of
the instance up to 11 players and within half of it up to 24. A larger team needs a larger `pids`; the
game refuses no team for its size. Beside the teams, connections that have not logged in take at most
120 processes, and the game itself about 30.

This bounds **one** team. It does not promise that every team can be at its maximum at once.

A file can be at most 10 MiB, and nothing of that can be raised from inside.

## Known limits

- **Nothing bounds what a team writes in total.** Each file is limited, their number is not: a team
  can fill the host's disk.
- **Nothing bounds the memory and the CPU one team uses** inside what the whole instance has.
- **Every player can read every team's command lines.** The container cannot hide them (`hidepid`).
  The game never puts a key or a flag into one; what a player types as an argument can be read.
- **A team that publishes its public key lets others hold its connections.** A connection counts as
  soon as it offers the right public key, before it proves to have the private one, and goes on
  counting for up to 20 seconds. The game shows the key to nobody.
- **Process limits are counted for each user id across all containers of the host**, unless the host
  gives containers user namespaces of their own. Every container draws a random range of ids, so two
  games are unlikely to share one; it is not impossible.
- **The limits of a session rest on a kernel default**, `fs.suid_dumpable` being `0` or `2`. With `1`,
  a debugging setting, a player could stop a new session before it has its limits.
- **A recreated container has a new host key and no accounts** until the framework provisions the
  teams again, which it does by itself. Players then have to remove the old host key from their
  `known_hosts`.

## When the container stops

After a restart of the same container every team is as it was, and what was interrupted is finished
before the framework asks: a half-made team is completed, a team that was being removed stays locked
out and is removed. Sessions end with the container.

The container ends when its HTTP server, `sshd` or cron ends. Nothing inside restarts them.

## Development

`uv run pytest` runs the unit tests. The image tests start the real container with the rights and the
limits the framework gives it, and log in with the machine's own `ssh`; they need Docker:

```sh
uv run pytest tests/image
```

A released image is one reference for `linux/amd64` and `linux/arm64`, and CI runs the image tests
on both.

`image/` holds what runs inside the container apart from the server in `game/`. The contract with the
framework is in the [SDK](https://github.com/grep-the-flag/gameframework-sdk).

## Licence

Apache-2.0
