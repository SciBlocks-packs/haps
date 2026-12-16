# haps — serving the SciBlocks packs' applications

A SciBlocks pack never runs a calculation itself. It declares the **HAPS
applications** it needs, in the `pack:` block of its `config.yaml`:

```yaml
pack:
  applications:
    - {name: bigdft,        mime_type: application/x-bigdft,        role: compute}
    - {name: bigdft-dryrun, mime_type: application/x-bigdft-dryrun, role: check}
```

and its agent submits jobs to them with execution-kit's `run_*` tools, on the
execution target its user chose. Something must therefore **publish** those
applications on a HAPS server (ebservice + ebuffer) and **run** a runtime that
executes their jobs. That is this repository, and it is the administrator's
gesture, done **before** starting the platform.

```
 this repository (administrator)          HAPS server                 platform (exanum)
 ───────────────────────────────          ───────────                 ─────────────────
 haps publish --env FILE                   (once)
   1. scan the packs ──── github:SciBlocks-packs/*/config.yaml
   2. publish ──────────────────────────► ebservice: bigdft-<instance>
 haps serve --env FILE                     (as often as needed)
   3. run the runtimes ◄── jobs ───────── ebservice ◄── run_submit ── agent of the pack
        (apptainer, on this machine)      ebuffer   ◄── inputs/outputs ──►  user's workspace
   Ctrl-C: stop the runtimes; the applications stay published
 haps unpublish --env FILE                 (to retire them)
```

## Quick start

```bash
git clone https://github.com/SciBlocks-packs/haps.git && cd haps
uv sync
uv run haps scan                     # what the packs declare, which service serves it
uv run haps pull                     # the software images (apptainer pull), once

cp haps.env.example ~/.config/haps/my-haps.env      # OUTSIDE any repository
chmod 600 ~/.config/haps/my-haps.env                # then fill it in

uv run haps status    --env ~/.config/haps/my-haps.env  # read-only
uv run haps publish   --env ~/.config/haps/my-haps.env  # once
uv run haps serve     --env ~/.config/haps/my-haps.env  # run the runtimes; Ctrl-C stops them
uv run haps unpublish --env ~/.config/haps/my-haps.env  # only to retire the applications
```

Publishing and serving are separate so that the UUIDs of the applications and
of their runtimes stay the same from one `serve` to the next. `publish`
declares every application a pack needs, with its runtime, and stops. `serve`
reuses what is published — publishing whatever is missing, identically — then
starts the runtimes on this machine (logs in `state/logs/`) and keeps them
running. On the way out — Ctrl-C, a crash, a runtime that stops — it stops the
runtimes and leaves everything published: jobs posted meanwhile wait (PENDING)
for the next `serve`, within the lifespan of their input buffers. `unpublish`
deletes the applications, then their runtimes; the next `publish` gets new
UUIDs.

Requirements: [uv](https://docs.astral.sh/uv/), Python 3.12–3.13, and
Apptainer (or Singularity) where the runtimes run.

## The credentials file

`KEY=VALUE` lines, read without a shell and never printed
(`haps.env.example`):

| variable | what |
|---|---|
| `HAPS_SERVERS_EBSERVICE_URL`, `HAPS_SERVERS_EBUFFER_URL` | the HAPS server |
| `HAPS_APPLICATION_INSTANCE` | makes the MIME types yours on a shared server: `application/x-bigdft-<instance>` |
| `HAPS_MAINTAINER_USERNAME`, `_PASSWORD`, `_EMAIL` | the account that publishes and runs; its email is the owner filter |

Every name is a `HAPS_<SECTION>_<KEY>` override of each service's `haps.toml`,
so any other setting of a service can go there too.

**What the platform's users declare.** On the platform's Execution page, a
target for this server takes the same two URLs, `publisher` = the
`HAPS_MAINTAINER_EMAIL` above (only applications that account published are
used) and `instance` = the `HAPS_APPLICATION_INSTANCE` above (the MIME types
the runtimes accept). Each user submits with their own account.

## Packs and services

```
sciblocks_haps/        the orchestrator: scan, pull, status, publish, unpublish, serve
services/<name>/       one service: the code that runs some applications' jobs
  service.toml         how the orchestrator drives it (publish command, one
                       serve command per application, the image to pull)
  haps.toml            the service's own settings (HAPS_* overrides them)
  *.xml                the applications, as published (XGTD)
```

A service serves the applications its XGTDs describe. `haps` reads the packs
— every public repository of `--org` but this one, at its latest release
(what a platform installs) or its default branch — and matches each declared
application to a service **by MIME type**, before any instance suffix. Only
the applications some pack needs are published and run. A declared
application no service serves is reported, never improvised:

```
  pybigdft             bigdft           application/x-bigdft     -> pybigdft.compute
  pybigdft             bigdft-dryrun    application/x-bigdft-dryrun -> pybigdft.dryrun
  newpack              cp2k             application/x-cp2k       -> NO SERVICE here
```

The code that runs on the administrator's machine, with the administrator's
credentials, lives here and is reviewed here: a pack names applications, it
does not ship the runtime that serves them.

`--pack DIR` (repeatable) reads pack directories on this machine instead of
GitHub; `--only NAME` restricts to some services; `GITHUB_TOKEN`, when set,
lifts GitHub's anonymous rate limit.

### Adding a service

Copy `services/pybigdft/` as a model. What makes a service safe to run for
anybody is what that one does: **one fixed command** per application, on input
**data** checked against an allow-list (`pybigdft_haps/inputs.py`), run as an
argv in a container with only the run directory mounted — no shell ever sees
what a submitter sent.

## Without a server

`services/pybigdft` carries a local HAPS (`uv sync --extra local`):

```bash
cd services/pybigdft && uv run python -m pybigdft_haps.local_stack --clean --no-runtime
# in another terminal, with the local accounts of services/pybigdft/haps.toml:
uv run haps publish --env local.env   # HAPS_SERVERS_*=http://127.0.0.1:8100|8101/api/v1 …
uv run haps serve   --env local.env
```

## Tests

```bash
uv run python -m pytest -q          # offline: orchestrator, and each service's own
```

## Licence

MIT — see [LICENSE](LICENSE).
