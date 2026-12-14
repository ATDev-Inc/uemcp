# Fuzzing

UEMCP reads four kinds of input it did not write: packets from the network, replies from the editor, replies from the asset vendors, and arguments chosen by a model. The fuzz harness in `fuzz/` throws malformed and hostile versions of each at the code that reads them and checks what comes back.

## What is covered

| Target | Input | The oracle: what must hold for every input |
|---|---|---|
| `message` | A discovery packet | Parsed with the protocol envelope, or dropped. Never an exception |
| `channel` | The editor's reply on the command channel, arriving in pieces | A well-formed result, or a `RemoteExecutionError`. The result is then safe to hand to the result parser |
| `result` | Text the editor printed | A value or an `UnrealToolError`. Text that does not carry the call's own marker is never accepted as a result |
| `provider` | A Sketchfab or Meshy API reply | The documented shape, or an `AssetProviderError`. Downloads stay inside the download folder |
| `archive` | A downloaded model archive | A model file inside the unpack folder, or an `AssetProviderError`. Nothing is written outside the folder |
| `urls` | URLs and ids from vendor replies, and error text that quotes them | Only https is accepted, ids are plain tokens, and no URL in error text keeps its query string |
| `redirect` | A `Location` header | The request that follows is https and carries the API token only to the host that was asked |
| `paths` | Paths the editor reports or the caller chooses | Refused with the documented error, or local, absolute and inside the folder the check is for |
| `snippet` | Tool arguments on their way into editor code | The snippet compiles, and an argument changes the contents of a string literal and nothing else |

A target is only as good as its oracle. "It did not crash" is the weakest one available, so each target also checks the result: the exception class is the documented one, a returned path is where it should be, the code built from a hostile argument has the same syntax tree as the code built from a harmless one.

The parts of these modules that the harness does not reach are the sockets themselves: discovery, connecting, and the HTTP exchange. Those are covered by the unit tests, which run a fake editor and real TLS connections.

## Three ways the targets run

1. **Seed replay, on every pull request.** `fuzz/seeds.py` holds the seeds, written out in code so the corpus is reproducible and holds no file of unknown origin. `tests/test_fuzz.py` replays every seed through its target. A target that stops loading, or a regression on a known input, fails the pull request that caused it.
2. **Property tests, on every pull request and nightly.** The same file drives each target with random and mutated bytes, and drives the oracles with structured values (JSON trees, zip files with hostile member names, URLs built from parts) using Hypothesis. Pull requests run a fixed set of examples, so a red build is the change's fault. The nightly run draws 30 times as many, at random, on Ubuntu and Windows.
3. **Coverage-guided fuzzing, nightly.** The `Fuzz` workflow runs each target under Atheris for ten minutes. The corpus each run evolves is saved and restored, so every night starts from the last one's coverage. Atheris has no Windows build, which is why the property tests also run on Windows: the path checks are where the two systems differ most.

A finding opens an issue named for the target. The issue links the run and holds nothing else: the repository is public, and a finding can be a security bug that is not fixed yet. The input and the log are in the run's artifact.

## Running it

```sh
uv run pytest tests/test_fuzz.py                 # seeds and property tests
uv run python -m fuzz list                       # the targets
uv run python -m fuzz replay                     # every seed through every target
uv run python -m fuzz replay archive crash-1a2b  # one saved input through one target

# Linux, Python 3.12 or newer
uv sync --group fuzz
FUZZ_SECONDS=300 uv run --group fuzz python -m fuzz archive
uv run --group fuzz python -m fuzz coverage      # line coverage of the seeds
```

To draw more examples locally, set `HYPOTHESIS_PROFILE=nightly`. The profiles are in `tests/conftest.py`.

## When a target fails

A finding becomes three things:

1. The fix.
2. A unit test that carries the input, in the test file for the module that was wrong.
3. The input as a seed in `fuzz/seeds.py`, so it is replayed on every pull request from then on.

If the oracle was wrong and the code was right, fix the oracle and say why in the commit.

## Adding a target

1. Write the function in `fuzz/targets.py`. It takes bytes, returns None when the input was handled as documented, and raises otherwise. Put the oracle in a `check_*` helper so the property tests can call it with structured values.
2. Add it to `TARGETS`, give it seeds in `fuzz/seeds.py`, and name its dictionary in `fuzz/__main__.py`.
3. Add it to the matrix in `.github/workflows/fuzz.yml` and to the module it exercises in `fuzz/coverage.json`.
4. Add a structured property test to `tests/test_fuzz.py` if random bytes are unlikely to reach the interesting inputs.

## Seed coverage

`fuzz/coverage.json` sets a minimum line coverage per module for a replay of the seeds alone. It is a floor under the corpus, not a goal: it catches a target that was unhooked or seeds that were deleted. The nightly run measures it and opens an issue when a module falls below its minimum.

| Module | Seed coverage, 2026-12-13 | Minimum |
|---|---|---|
| `snippets.py` | 93% | 88% |
| `assets.py` | 69% | 64% |
| `render.py` | 69% | 62% |
| `bridge.py` | 61% | 55% |
| `remote_exec.py` | 43% | 38% |

## What the first run found

The harness was written on 2026-12-13 and found five defects before its first commit, all fixed in the same change:

- A Sketchfab search reply whose `results` was not a list of objects raised `AttributeError` or `TypeError`, and fields of the wrong type were passed through as they came.
- A URL with an unclosed IPv6 bracket raised a bare `ValueError` from three places: the https check, the redirect handler, and the function that strips query strings from error text.
- An archive using a compression method or version that Python's `zipfile` lacks, or with members marked encrypted, raised `NotImplementedError` or `RuntimeError`.
- A render folder on a network share was resolved before it was refused. On Windows that connects to the named server, sign-in included, and can stall for 20 seconds.
- A render folder whose name Windows cannot resolve raised a bare `OSError`.

## What a later run found

- The first `Fuzz` run on a pull request after 0.3.0 (the `paths` target, on Linux) found that an editor-reported project file with a name longer than the file system allows raised a bare `OSError` from `Path.is_file`. Windows answers False for the same name, which is why local runs on Windows never saw it. The editor path check, the render file listing and the wait for the render marker had the same gap. The input is in the seed corpus, and the unit tests simulate the failure so they hold on every platform.
