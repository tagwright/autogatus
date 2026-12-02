# autogatus tests

What each test proves, labeled `proven`, `compile-only` or `untested` per level, is in [`docs/TESTING.md`](../docs/TESTING.md). That page also lists the fault knobs, the guards and their negative fixtures, the mutation check, and the live harness. A test checks that everything the page cites exists.

Run the suite (matches the container pattern used in development):

    docker run --rm --memory 4g --memory-swap 4g -v "$PWD":/app -w /app python:3.12-slim sh -c \
      "pip install -q -r requirements.txt -r requirements-dev.txt && python -m pytest -q"

Coverage:

    python -m pytest --cov=autogatus --cov-report=term-missing

Coverage config is in `.coveragerc`. Only `__init__.py` is omitted from the percentage.

Layout:

- `tests/fakes.py`: the shared fake Docker client, containers, writer and pusher, with a fault knob on each operation, and the `Rig` that drives the real `_tick`.
- `tests/b5_negative.py`, `tests/hasrun_negative.py`, `tests/offline_negative.py`: the committed known-bad variants each guard must go red on.
- `tests/vectors/`: Gatus v5.36.0 answers recorded once, read by the tests.
- `tests/golden/no_label_fleet.json`: the output for a fleet with none of the newer cases, which must not change.
- `test/integration/`: the operator-run live harness (see `test/integration/README.md`).
