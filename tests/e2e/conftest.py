"""Pytest wiring for the container rig.

Outside the rig (plain `pytest` on a dev machine) the container-only
tests are skipped: importing this module must never start a display.
Inside the rig (TANDEM_E2E_RIG=1, set by inner.sh) it provides one
session-scoped desktop plus the `launch` factory the tests build on.
"""

import os

if not os.environ.get("TANDEM_E2E_RIG"):
    collect_ignore_glob = ["test_*.py"]
else:
    import pytest

    from session import Session

    def pytest_addoption(parser):
        parser.addoption(
            "--e2e-shard",
            action="store",
            default="",
            help="Run only shard I/N (1-indexed, e.g. 1/4) for parallel CI.",
        )

    def pytest_collection_modifyitems(config, items):
        spec = (config.getoption("--e2e-shard") or "").strip()
        if not spec:
            return
        idx_s, sep, total_s = spec.partition("/")
        if not sep:
            raise pytest.UsageError(f"--e2e-shard expects I/N (e.g. 1/4), got {spec!r}")
        idx, total = int(idx_s), int(total_s)
        if not (1 <= idx <= total):
            raise pytest.UsageError(f"--e2e-shard index must be 1..{total}, got {spec!r}")
        selected = items[idx - 1::total]
        deselected = [it for it in items if it not in selected]
        if deselected:
            config.hook.pytest_deselected(items=deselected)
        items[:] = selected

    @pytest.fixture(scope="session")
    def e2e_session():
        sess = Session(mode=os.environ.get("TANDEM_E2E_SESSION", "x11"))
        sess.start()
        yield sess
        try:
            from tandem.act.x11_keys import close_all

            close_all()
        except Exception:
            pass
        sess.stop()

    @pytest.fixture
    def launch(e2e_session):
        """Factory: launch(kind) -> App. Apps close at test end."""
        apps = []

        def _launch(kind):
            app = e2e_session.launch(kind)
            apps.append(app)
            return app

        yield _launch
        for app in reversed(apps):
            app.close()
