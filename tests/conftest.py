import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class FakeWs:
    def __init__(self):
        self.update_subscriptions = self._async_noop
        self.expert_trial_left = None
        self.expert_trial_limit = None

    async def _async_noop(self, *a, **kw):
        return None

    async def upload_file(self, *a, **kw):
        return None


class FakeManager:
    def __init__(self):
        self.active_dialog_id = "dialog-initial"
        self.known_dialogs = {"dialog-initial"}
        self.ephemeral_dialogs = set()
        self.ws = FakeWs()
        self.dialog_prev_req_ids = {}

    async def create_new_dialog(self, agent_id=None, is_ephemeral=False):
        new_id = "dialog-new-" + str(len(self.known_dialogs))
        self.known_dialogs.add(new_id)
        self.active_dialog_id = new_id
        if is_ephemeral:
            self.ephemeral_dialogs.add(new_id)
        return new_id

    async def send_message(self, *a, **kw):
        if False:
            yield
        return

    async def shutdown(self):
        return None

    def __getattr__(self, name):
        # прочие атрибуты — возвращаем заглушку
        async def _noop(*a, **kw):
            return None
        return _noop


@pytest.fixture
def fake_manager():
    return FakeManager()


def pytest_collection_modifyitems(config, items):
    """Assign every non-live test to exactly one executable CI layer.

    `live` is an orthogonal opt-in qualifier: it can accompany one layer or
    stand alone, but it must never be run by the default CI selectors.
    Unmarked non-live tests become unit tests by default.
    """
    del config
    categories = {"unit", "integration", "e2e"}
    violations = []
    for item in items:
        names = {mark.name for mark in item.iter_markers()}
        selected = names.intersection(categories)
        if "live" in names:
            if "unit" in selected or len(selected) > 1:
                violations.append(f"{item.nodeid}: live test has conflicting layer marks {sorted(selected)}")
            continue
        if len(selected) > 1:
            violations.append(f"{item.nodeid}: multiple CI layers {sorted(selected)}")
        elif not selected:
            item.add_marker(pytest.mark.unit)
    if violations:
        raise pytest.UsageError("pytest layer assignment is not exclusive:\n" + "\n".join(violations))
