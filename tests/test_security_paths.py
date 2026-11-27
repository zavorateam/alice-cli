"""Security: denylist чувствительных путей + атомарная запись 0600.

Audit: C3 (файловый jail root="~" → секреты дома), H6 (write_root="~"),
M2 (неатомарная запись, права по umask).
"""
import asyncio
import json
import os
import stat

import pytest

from local_tools import (
    AttachFileTool,
    ListDirTool,
    ReadFileTool,
    WriteFileTool,
    is_sensitive_path,
    load_tools_from_config_async,
)


def test_is_sensitive_path_denies_known_secret_locations(tmp_path):
    denied = [
        "~/.ssh/id_rsa",
        "~/.ssh/authorized_keys",
        "~/.aws/credentials",
        "~/.gnupg/secring.gpg",
        "~/.netrc",
        "~/.dsh/config.yaml",
        "~/token.txt",
        "~/.alice_cookies",
        "~/.alice_token",
        "~/.alice_device_uuid",
        "~/cookies.txt",
        "~/work/server.pem",
        "~/work/client.key",
        "~/Library/Keychains/login.keychain-db",
        "~/.config/google-chrome/Default/Cookies",
        "~/.env",
        "~/project/.env.production",
    ]
    for path in denied:
        assert is_sensitive_path(path), path


def test_is_sensitive_path_allows_regular_files(tmp_path):
    ok = [str(tmp_path / "report.csv"), str(tmp_path / "notes.md"), "~/Downloads/photo.png"]
    for path in ok:
        assert not is_sensitive_path(path), path


# ---------- read_file ----------

def test_read_file_denies_ssh_key_even_inside_root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
    monkeypatch.setenv("HOME", str(home))

    tool = ReadFileTool(root="~")
    res = asyncio.run(tool.execute({"path": str(home / ".ssh" / "id_rsa")}))

    assert not res.success
    assert "чувствительн" in (res.error or "").lower()
    assert "OPENSSH" not in res.output


def test_read_file_denies_symlink_into_ssh(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    secret_dir = tmp_path / "secrets"
    (secret_dir / ".ssh").mkdir(parents=True)
    (secret_dir / ".ssh" / "id_ed25519").write_text("PRIVATE")
    link = root / "innocent.txt"
    link.symlink_to(secret_dir / ".ssh" / "id_ed25519")

    tool = ReadFileTool(root=str(root))
    res = asyncio.run(tool.execute({"path": str(link)}))

    assert not res.success
    assert "PRIVATE" not in res.output


def test_read_file_allows_normal_file(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("hello")

    tool = ReadFileTool(root=str(tmp_path))
    res = asyncio.run(tool.execute({"path": str(target)}))

    assert res.success
    assert res.output == "hello"


def test_read_file_allow_sensitive_override(tmp_path):
    target = tmp_path / "token.txt"
    target.write_text("y0_x")

    tool = ReadFileTool(root=str(tmp_path), allow_sensitive=True)
    res = asyncio.run(tool.execute({"path": str(target)}))

    assert res.success
    assert res.output == "y0_x"


# ---------- list_dir ----------

def test_list_dir_hides_sensitive_entries(tmp_path):
    (tmp_path / "token.txt").write_text("y0_x")
    (tmp_path / ".alice_cookies").write_text("Session_id=x")
    (tmp_path / "normal.txt").write_text("ok")

    tool = ListDirTool(root=str(tmp_path))
    res = asyncio.run(tool.execute({"path": str(tmp_path)}))

    assert res.success
    assert "normal.txt" in res.output
    assert "token.txt" not in res.output
    assert ".alice_cookies" not in res.output


# ---------- attach_file ----------

def test_attach_file_denies_secret(tmp_path):
    (tmp_path / ".env").write_text("SECRET=1")
    tool = AttachFileTool(root=str(tmp_path))
    res = asyncio.run(tool.execute({"path": str(tmp_path / ".env")}))

    assert not res.success
    assert res.attachments == []


# ---------- write_file ----------

def test_write_file_denies_ssh_authorized_keys(tmp_path):
    tool = WriteFileTool(root=str(tmp_path))
    res = asyncio.run(tool.execute({
        "path": str(tmp_path / ".ssh" / "authorized_keys"),
        "content": "ssh-rsa AAAA attacker",
    }))

    assert not res.success
    assert not (tmp_path / ".ssh" / "authorized_keys").exists()


def test_write_file_is_atomic_and_0600(tmp_path):
    target = tmp_path / "out.txt"
    tool = WriteFileTool(root=str(tmp_path))
    res = asyncio.run(tool.execute({"path": str(target), "content": "data"}))

    assert res.success, res.error
    assert target.read_text() == "data"
    mode = stat.S_IMODE(os.stat(target).st_mode)
    assert mode == 0o600
    # Временных файлов не остаётся.
    assert [p.name for p in tmp_path.iterdir()] == ["out.txt"]


def test_write_file_failure_leaves_original_intact(tmp_path, monkeypatch):
    target = tmp_path / "keep.txt"
    target.write_text("original")
    tool = WriteFileTool(root=str(tmp_path))

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    res = asyncio.run(tool.execute({"path": str(target), "content": "new"}))

    assert not res.success
    assert target.read_text() == "original"
    # temp-файл вычищен, никаких частично записанных данных.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt"]


def test_write_file_append_mode(tmp_path):
    target = tmp_path / "log.txt"
    tool = WriteFileTool(root=str(tmp_path))
    asyncio.run(tool.execute({"path": str(target), "content": "a"}))
    res = asyncio.run(tool.execute({"path": str(target), "content": "b", "mode": "a"}))

    assert res.success, res.error
    assert target.read_text() == "ab"


# ---------- config wiring ----------

def _write_config(tmp_path, files_cfg):
    cfg = {"files": files_cfg, "shell": {"enabled": False}}
    path = tmp_path / "alice_tools.json"
    path.write_text(json.dumps(cfg))
    return str(path)


def test_config_default_denies_sensitive_paths(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "token.txt").write_text("y0_x")
    config = _write_config(tmp_path, {"root": str(root), "write_root": str(root)})

    registry = asyncio.run(load_tools_from_config_async(config))
    assert registry.tools["read_file"].allow_sensitive is False
    assert registry.tools["write_file"].allow_sensitive is False

    res = asyncio.run(registry.execute("read_file", {"path": str(root / "token.txt")}))
    assert not res.success


def test_config_allow_sensitive_paths_override(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "token.txt").write_text("y0_x")
    config = _write_config(tmp_path, {
        "root": str(root),
        "write_root": str(root),
        "allow_sensitive_paths": True,
    })

    registry = asyncio.run(load_tools_from_config_async(config))
    res = asyncio.run(registry.execute("read_file", {"path": str(root / "token.txt")}))
    assert res.success


def test_example_config_is_hardened():
    """alice_tools.example.json: strict, узкие roots, denylist включён."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "alice_tools.example.json"), encoding="utf-8") as f:
        cfg = json.load(f)

    assert cfg["shell"]["strict"] is True
    assert cfg["files"]["allow_sensitive_paths"] is False
    assert cfg["files"]["root"] != "~"
    assert cfg["files"]["write_root"] != "~"
    assert cfg["files"]["root"].startswith("~/")
    assert cfg["files"]["write_root"].startswith("~/")


@pytest.mark.parametrize("key", ["download_attachment", "attach_file", "write_file"])
def test_dangerous_tool_names_covered_by_bridge_denylist(key):
    from tool_bridge import DANGEROUS_TOOLS

    assert key in DANGEROUS_TOOLS


def test_dangerous_tool_names_cover_meeseeks():
    from tool_bridge import DANGEROUS_TOOLS

    assert {"meeseeks", "meeseeks_batch", "shell"} <= set(DANGEROUS_TOOLS)