# Runbook: install and upgrade without cloning

A hub can be installed, and upgraded, from the artifacts attached to a tagged GitHub Release: the
wheel, the sdist, `install.sh` and a `SHA256SUMS` file. Nothing needs the repository checked out.

Placeholders: `client-a` (a hub name), `v1.2.3` (a release tag). Use your own values.

## Install

```sh
curl -fsSL https://github.com/agentic-co/agentic-co-hub/releases/latest/download/install.sh | sh
```

Options go after `sh -s --`:

```sh
curl -fsSL https://github.com/agentic-co/agentic-co-hub/releases/latest/download/install.sh \
  | sh -s -- --version v1.2.3 --with-postgres
```

| Option | Effect |
|---|---|
| `--version vX.Y.Z` | Install that release. Default: the latest. |
| `--with-postgres` | Also install the Postgres storage backend (`psycopg`, `psycopg-pool`). |
| `--bin-dir DIR` | Where to link `agentco` and `hubctl`. Default `~/.local/bin`. |
| `AGENTCO_HOME` (env) | Install root. Default `~/.agentco`; the virtualenv is `$AGENTCO_HOME/venv`. |

What it does, in order: resolves the release, downloads the wheel and `SHA256SUMS`, **refuses to
continue unless the wheel's SHA-256 matches** the release's `SHA256SUMS`, creates `$AGENTCO_HOME/venv`
(with `uv` if present, otherwise `python3 -m venv`; Python 3.12 or newer is required, and `uv` fetches
one if the machine has none), installs the wheel with the `server` and `mcp` extras (plus `postgres`
when asked), and links `agentco` and `hubctl` into the bin directory.

What it never does: read, move or rewrite an existing hub instance, its `hub.env`, its keys, its data
or its service definition. Instances live under the hubs root (`~/.agentco/hubs` by default), which the
installer does not open. Running it again is safe: it reuses the virtualenv and installs over it. A
non-link file already at `~/.local/bin/agentco` is left alone, with a warning.

Verify, then create a hub as in [run-several-hubs.md](run-several-hubs.md):

```sh
hubctl version
hubctl init client-a --port 7701
hubctl add-actor client-a operator
hubctl service client-a --install        # launchd on macOS, systemd --user on Linux
```

Windows: use WSL2 and follow the Linux path.

Checking a download by hand, if you would rather not pipe to a shell: fetch `install.sh` and
`SHA256SUMS` from the release page, run `sha256sum -c --ignore-missing SHA256SUMS`, read the script, run it.

## Upgrade

Back up every hub first. Migrations apply when a hub opens its database, each in its own transaction,
and none can be reversed ([upgrading.md](../upgrading.md) lists them):

```sh
hubctl backup client-a /path/to/backups/client-a-before-upgrade
```

Preview, then upgrade:

```sh
hubctl upgrade --dry-run                 # what would be installed and restarted; changes nothing
hubctl upgrade                           # latest release
hubctl upgrade --version v1.2.3          # a specific one (also how you roll back to an older wheel)
```

`hubctl upgrade`:

1. Downloads the release wheel, verifies it against `SHA256SUMS`, and installs it into the same virtualenv
   `hubctl` runs from, keeping the extras that are installed there (`postgres` stays if it was there).
   A checksum mismatch or an install failure stops here and **no hub is restarted**.
2. Restarts every hub that has a service definition installed by `hubctl service --install`:
   `launchctl kickstart -k gui/<uid>/com.agentco.hub.<name>` on macOS,
   `systemctl --user restart agentco-hub-<name>.service` on Linux. A hub run by hand, or by some other
   supervisor, is listed as skipped: restart it yourself.
3. Waits up to 30 seconds per hub for its port to answer. An unsigned `GET /hub` returning `401` counts as
   up (the hub is answering and enforcing signatures); hubctl never reads a secret to do this.
4. Prints one line per hub and **exits non-zero if any hub failed to restart or to come back**.

If it is already at the target version it says so and does nothing; `--force` reinstalls and restarts anyway.
`hubctl version` prints the installed version.

### Upgrading the node runtime in the same step

If this machine also has the node runtime (`agentic-co`, a separate package), `--with-runtime` upgrades
it after the hub, including when the hub is already at the target:

```sh
hubctl upgrade --runtime-config /srv/example-node/config.yaml --dry-run   # both plans; changes nothing
hubctl upgrade --runtime-config /srv/example-node/config.yaml
```

hubctl does not download the runtime itself. It runs `agentic-co upgrade`, which verifies and installs its
own release. `--runtime-version v1.2.3` picks a release (and implies `--with-runtime`), and
`--runtime-bin PATH` picks which `agentic-co` to run. The exit code is non-zero if a hub did not come back
or the runtime upgrade failed; if no runtime is found, the hub is still upgraded and the exit code is
non-zero.

`agentic-co upgrade` ends by running `doctor` and returns its exit code, so a finding about the node makes
the command fail even when the new version was installed: read the output above the summary.
`--runtime-config PATH` names the node to check (it implies `--with-runtime`). The runtime then runs in that
file's directory with `AGENTIC_CO_CONFIG` set to it. An `AGENTIC_CO_CONFIG` already in your environment is
passed on. With neither, the runtime runs in an empty temporary directory, `doctor` has no node to check and
can fail for that reason alone, and hubctl says so. A long-running
`agentic-co daemon` is not restarted: restart it yourself.

### If a hub does not come back

Read its log (`<root>/<name>/logs/hub.log`), and the migration notes in [upgrading.md](../upgrading.md).
To roll back, restore the database copy taken above, then `hubctl upgrade --version <previous tag>`.

### Units written by an older checkout

Service definitions written before `hubctl` shipped in the package call `tools/deploy/hubctl` by path.
They keep working while that checkout exists (the file is now a shim). To move a hub off the checkout,
re-render its definition from the installed `hubctl`: `hubctl service client-a --install`. The new
definition runs `<venv python> -m agentco.hubctl run client-a`, so `hubctl upgrade` is the only thing
that ever changes what it runs.

## Cutting a release (maintainers)

Set `version` in `pyproject.toml`, merge, then push the tag `vX.Y.Z` that matches it. The
[`release.yml`](../../.github/workflows/release.yml) workflow runs the test suite, builds the wheel and sdist,
refuses a tag that disagrees with `pyproject.toml`, writes `SHA256SUMS`, and creates the Release with the wheel,
sdist, `install.sh` and `SHA256SUMS` attached. See also [releasing.md](../releasing.md) (the container image,
published by `release-image.yml` on the same tag).
