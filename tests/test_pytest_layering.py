"""The pytest collection hook assigns exactly one executable CI test layer."""
from types import SimpleNamespace

import pytest

from tests.conftest import pytest_collection_modifyitems


class _Item:
    def __init__(self, nodeid, *marks):
        self.nodeid = nodeid
        self.marks = [SimpleNamespace(name=name) for name in marks]

    def iter_markers(self):
        return iter(self.marks)

    def add_marker(self, marker):
        self.marks.append(SimpleNamespace(name=marker.name))


def test_unmarked_test_is_assigned_to_unit():
    item = _Item("test_unit.py::test_default")

    pytest_collection_modifyitems(None, [item])

    assert [mark.name for mark in item.marks] == ["unit"]


def test_explicit_integration_layer_is_preserved():
    item = _Item("test_api.py::test_contract", "integration")

    pytest_collection_modifyitems(None, [item])

    assert [mark.name for mark in item.marks] == ["integration"]


def test_live_test_can_have_one_execution_layer():
    item = _Item("test_live.py::test_real_service", "e2e", "live")

    pytest_collection_modifyitems(None, [item])

    assert [mark.name for mark in item.marks] == ["e2e", "live"]


def test_conflicting_execution_layers_fail_collection():
    item = _Item("test_bad.py::test_overlap", "integration", "e2e")

    with pytest.raises(pytest.UsageError, match="multiple CI layers"):
        pytest_collection_modifyitems(None, [item])
