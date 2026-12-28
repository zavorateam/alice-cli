"""Helpers for checking imports without mutating the pytest process."""

import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType


ROOT = Path(__file__).resolve().parent.parent


def assert_fresh_import(script: str) -> None:
    """Run import assertions in a clean interpreter and preserve caller modules."""
    module_snapshot = {
        name: module
        for name, module in sys.modules.items()
        if name == "alice_server" or name == "tools" or name.startswith("tools.")
    }
    package_attributes = {
        (name, attribute): getattr(module, attribute)
        for name, module in module_snapshot.items()
        if isinstance(module, ModuleType) and name in {"tools"}
        for attribute in vars(module)
        if attribute in {"constants", "parser", "transport", "manager"}
    }

    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, (
        "fresh interpreter import check failed\n"
        f"exit code: {completed.returncode}\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )
    for name, module in module_snapshot.items():
        assert sys.modules.get(name) is module, (
            f"fresh import check replaced or removed caller module {name!r}"
        )
    for (name, attribute), value in package_attributes.items():
        assert getattr(sys.modules[name], attribute) is value, (
            f"fresh import check changed {name}.{attribute} in caller"
        )
