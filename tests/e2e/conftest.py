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
