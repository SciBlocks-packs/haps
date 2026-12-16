# services/pybigdft — BigDFT on a HAPS

The applications the `pybigdft` pack declares, and the runtimes that execute
their jobs. The orchestrator at the root of this repository drives it
(`haps serve`); `service.toml` says how.

| application | MIME type | command, in the `bigdft/runtime` image | XGTD |
|---|---|---|---|
| `bigdft` | `application/x-bigdft` | `bigdft -n NAME` | `pybigdft.xml` |
| `bigdft-dryrun` | `application/x-bigdft-dryrun` | `memguess NPROC NAME dd l` | `pybigdft-dryrun.xml` |

On a shared server both MIME types take the deployment's instance suffix
(`HAPS_APPLICATION_INSTANCE`). Each application binds to its own runtime: one
process each (`python -m pybigdft_haps.runtime [--dryrun]`). Agents submit with
execution-kit's `run_*` tools; nothing of theirs runs here but BigDFT on the
input files they send.

| piece | file |
|---|---|
| the settings, every one overridable by `HAPS_<SECTION>_<KEY>` | `haps.toml` |
| publish, inspect, unpublish | `pybigdft_haps/publish.py` |
| the runtimes, and the jobs they run | `pybigdft_haps/runtime.py` |
| what a run may receive | `pybigdft_haps/inputs.py` |
| the dry run's command, and how its outcome is read | `pybigdft_haps/dryrun.py` |
| a HAPS on this machine (ebservice + ebuffer, passfile accounts) | `pybigdft_haps/local_stack.py` |

Taken from the Exa-AToW demo (`bigdft_haps_service`), where it was driven by
`serve_remote.sh` — what `haps publish` and `haps serve` now do for every
service, without unpublishing when the runtimes stop.

## What a job is

The signature, from `pybigdft.xml` — positional, the server checks only counts:

| | names |
|---|---|
| arguments | `name` (`[A-Za-z0-9][A-Za-z0-9_-]{0,63}`), `timeout` |
| input buffers | `inputs.tar.gz` — `NAME.yaml`, optionally `posinp.*`, `*.xyz`, `psppar.*`, and `data-NAME/wavefunction-*` to restart from an earlier run; anything else refused |
| output buffers | `outputs.tar.gz` — `files/…` created or changed (log, forces, `data-NAME/`, `debug/`), `logs/stdout.log`, `logs/stderr.log` |
| results | `exit_code` (or `timeout`), `stdout_tail`, `stderr_tail` |

The runtime executes `["bigdft", "-n", name]` as an argv — no shell sees what
the submitter sent. A run that exits non-zero is a **COMPLETED** job with a
non-zero `exit_code`: BigDFT refused the input. **FAILED** means the HAPS did
not run it (or refused it). The agent is told which, because the fix differs.

## What a dry run is

The signature, from `pybigdft-dryrun.xml`:

| | names |
|---|---|
| arguments | `name`, `nproc` (MPI processes to estimate for, 1–4096), `timeout` |
| input buffers | `inputs.tar.gz` — the same rule as a job; a dry run reads no wavefunctions |
| output buffers | `outputs.tar.gz` — `files/log-NAME.yaml`, `files/NAME_minimal.yaml`, and `files/debug/bigdft-err-*.yaml` when BigDFT refused the input |
| results | `valid` (`true`/`false`), `memory_peak_mb`, `error`, `exit_code`, `stderr_tail` |

The runtime executes `["memguess", nproc, name, "dd", "l"]` — the binary that
`bigdft-tool -a memory-estimation` wraps, without the wrapper: `bigdft-tool`
is a Python script that builds that line as a string and hands it to
`os.system`. On the HAPS there is neither Python nor a shell between the
submitter's data and BigDFT. One OpenMP thread, about a second.

It catches what BigDFT's input parser catches — an unknown key (`hgrid`), a
bad value (`ixc: PBEX`), a missing pseudopotential — and not the physics: an
atom left unpolarised, or a wrong `mpol`, passes.

## Things that are not obvious

- **`memguess` exits 0 whether it accepted the input or not.** Its verdict is
  on disk: `debug/bigdft-err-*.yaml` and a log without `Estimated Memory
  Peak`. `pybigdft_haps/dryrun.py` reads that into `valid`; a submitter reads
  `valid`, never `exit_code`. `debug/` travels
  back: PyBigDFT reads it to show BigDFT's error.
- **Some run names are memguess options.** memguess reads its arguments as
  keywords first — `o` (optimise the box), `y`, `dd`, `l`, `dos`, `pdos`,
  `convert`, `atwf`… — and only what is none of them as the run's name. A run
  named `o` (the O atom) would read no `o.yaml` at all: "Atomic input file not
  found … posinp.xyz". `bigdft-tool` has the same trap. The dry-run runtime
  runs such a name under an alias (`o_dryrun`) and renames what memguess wrote
  back (`dryrun.stage`, `dryrun.unstage`): the submitter sees `log-o.yaml`.
  `bigdft -n o` is not affected.
- **Parallel runs must share the cores.** The executor gives every pending job
  a thread, and BigDFT left to itself takes every core with OpenMP. Measured:
  N2 and CO together, 32 threads each on 32 cores, ~10 SCF iterations in 4
  minutes — against 6.5 s each with `max_parallel = 2` and 16 threads. Hence
  `[runtime] max_parallel` (the others wait in PROCESSING for a slot) and
  `omp_threads = 0` meaning `cpu_count // max_parallel`. Dry runs have their
  own slots (`[dryrun] max_parallel`) and never wait behind a calculation.
- **A mime type binds to ONE runtime**, and every application of that type to
  it. `runtime.py` reuses the runtime it finds, and unpublishes every other
  application on its mime type — an older one taking a shell command would
  otherwise still be served. Hence two mime types: `application/x-bigdft` and
  `application/x-bigdft-dryrun`, one runtime each.
- **Buffers have a fixed size and a lifespan** (≤ 3600 s on the server). The
  output buffer is reserved before anyone knows what the run will write
  (`output_reserve_mb`); the local stack uses ebuffer's `file://` backend
  because the memory backend counts every reserved byte against 1 GiB.
## Tests

```bash
uv run python -m pytest -q services/pybigdft/tests     # from the repository root, offline
```
