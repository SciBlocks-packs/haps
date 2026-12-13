# services/asymille — Asymille on a HAPS

The application the `asymille` pack declares, and the runtime that executes
its jobs. The orchestrator at the root of this repository drives it
(`haps serve`); `service.toml` says how.

| application | MIME type | command, in the `asymille-job` image | XGTD |
|---|---|---|---|
| `asymille` | `application/x-asymille` | `asymille-job . NAME` | `asymille.xml` |

On a shared server the MIME type takes the deployment's instance suffix
(`HAPS_APPLICATION_INSTANCE`). One runtime process serves it
(`python -m asymille_haps.runtime`). Agents submit with execution-kit's `run_*`
tools; nothing of theirs runs here but Asymille on the description and the
table of numbers they send.

| piece | file |
|---|---|
| the settings, every one overridable by `HAPS_<SECTION>_<KEY>` | `haps.toml` |
| publish, inspect, unpublish | `asymille_haps/publish.py` |
| the runtime, and the jobs it runs | `asymille_haps/runtime.py` |
| what a job may receive | `asymille_haps/inputs.py` |
| the image: Asymille, Node, and the one command | `image/` |

One application, where pybigdft has two: a fit takes well under a second and
Asymille's refusals are sentences written for a person, so the fit is its own
dry run.

## What a job is

The signature, from `asymille.xml` — positional, the server checks only counts:

| | names |
|---|---|
| arguments | `name` (`[A-Za-z0-9][A-Za-z0-9_-]{0,63}`), `timeout` |
| input buffers | `inputs.tar.gz` — `NAME.json` and files of numbers (`.txt .csv .tsv .dat .asc .xy`), flat, 8 files at most; anything else refused |
| output buffers | `outputs.tar.gz` — `out/…` (what Asymille wrote), `logs/stdout.log`, `logs/stderr.log` |
| results | `exit_code` (or `timeout`), `ok` (`true`/`false`), `summary` (one line) |

`NAME.json` says which columns to read, the model to fit and the figure to
draw; `image/asymille_job.py` documents every key. Nothing in it is executed:
a model names functions of Asymille's registry, a formula of one's own is
walked by Asymille's parser, a figure is a list of choices.

```json
{"data": "spectrum.txt", "x": "Frequence", "y": "Puissance",
 "fit":    {"model": "p1:lorentzian + bg:constant"},
 "figure": {"journal": "aps-1", "format": "pdf"}}
```

What comes back under `out/`: `result.json` (everything said of the job),
`report.txt`, `curve.csv`, `figure.<format>`, and `figure.json` — what is on
the figure, since whoever asked for it may be an agent that cannot see it.

The runtime executes `["asymille-job", ".", name]` as an argv, in the run
directory — no shell sees what the submitter sent.

## Three outcomes, and the submitter is told which

| | means | what to do |
|---|---|---|
| **COMPLETED**, `ok=true` | Asymille did what was asked | read `out/result.json`: a fit that converged is not a fit that is right — its warnings say |
| **COMPLETED**, `ok=false` | Asymille **refused** the job: an unknown column, a model it cannot read, a preset that does not exist | `summary` is its sentence and names what to change |
| **FAILED** | the HAPS did not run the job, or refused its inputs | not a verdict on the job |

`ok` is read from `out/result.json`, never from the exit code: the job program
exits 0 whether Asymille did the job or refused it.

## The image

`image/Dockerfile` builds `asymille-job`: Asymille's engine and the scripts of
its page **at one commit** of its public repository (`ASYMILLE_COMMIT`), Node
to run those scripts, the engine's libraries at exact versions
(`requirements.txt`), and the job program. Nothing of the HAPS is in it.

Reading a file and laying out a figure are JavaScript in Asymille, written
without a browser: the job program loads those scripts as they are (`page.js`)
rather than porting them. A figure made by a job is the figure Asymille's page
would show for the same graph.

`.github/workflows/asymille-image.yml` builds the image, tests it, pushes it to
`ghcr.io/sciblocks-packs/asymille-job` and commits its digest into
`service.toml` and `asymille.xml` (`image/pin.py`). The two files name the same
image, by digest: what a job's record says ran is what `haps pull` fetched.
A change under `image/` runs the workflow again, and its last step moves both
to the new digest.

**The package is private until someone makes it public** (organisation >
Packages > asymille-job > Package settings > Change visibility): a package
pushed by a workflow starts private, and `haps pull` — an `apptainer pull`
without a login — is refused until then.

If the workflow's push ends with `denied` once every layer is pushed, the
registry let the workflow in and did not let it create or write the package.
Two places decide that, and neither is in this repository: the organisation's
settings (Packages: who may create a package), and, once the package exists,
its own (Package settings > Manage Actions access: this repository, with
write). The image carries the label that attaches it to this repository
(`org.opencontainers.image.source`), which is what a first push takes its
permissions from.

To serve another commit of Asymille: change `ASYMILLE_COMMIT` in the
Dockerfile and push. To try an image built here without a registry:

```bash
docker build -t asymille-job services/asymille/image
apptainer build services/asymille/.images/asymille.sif docker-daemon://asymille-job:latest
```

## Things that are not obvious

- **Its own section, `[asymille]`.** `haps serve` hands every service the same
  variables. `HAPS_RUNTIME_IMAGE` names BigDFT's image: read here, it would
  have run Asymille's jobs in it. What is this service's own —
  `HAPS_ASYMILLE_IMAGE`, `_WORKDIR`, `_MAX_PARALLEL` — is in a section no other
  service reads; `service.toml` tells the orchestrator which variable names
  this service's image.
- **Two seconds a job, saved in the image.** matplotlib lists the fonts it
  finds and keeps the list; a container keeps nothing, so every job made it
  again: 3.0 s inside the program where 0.5 s is the work. The image holds the
  list, made when it is built, and a job starts from a copy.
- **The fitted curve is drawn on more points than Asymille's default.** Its
  800 points drew a peak 2 kHz wide, in a spectrum of 4000 kHz, a fifth lower
  than the fit found. A job asks for four per point of data fitted.
- **`archive.py` and `xgtd.py` are copies** of the pybigdft service's: a
  service runs with its own directory on `PYTHONPATH` and imports nothing of
  another's. A test fails when the two drift. At a third service they want a
  place of their own.

## Tests

```bash
uv run python -m pytest -q services/asymille/tests          # offline: 40 checks, no image, no server
docker build -t asymille-job services/asymille/image
ASYMILLE_JOB_IMAGE=asymille-job uv run python -m pytest -q services/asymille/tests/test_job.py
```

The second runs a job in the image the way the runtime starts it, then through
`haps serve` on a HAPS on this machine: Asymille doing a job, Asymille refusing
one, the HAPS refusing a file that is not a job's. **Docker stands in for
Apptainer there** (`tests/stand-in/apptainer`: no network, a read-only root, no
home, the run directory alone mounted). That the image runs under Apptainer
itself has not been tried: the machine the service was written on had none.
