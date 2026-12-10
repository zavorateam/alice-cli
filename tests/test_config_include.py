"""Тесты синтаксиса `[include] files = [...]` и семантики подстановки (§2.2).

Проверяют оба поддерживаемых написания директивы, рекурсию, относительные
пути, вложенные include, циклы, отсутствующие файлы, синтаксические ошибки,
порядок объявлений и совместимость со старым JSON.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from config import ConfigLoader
from config.errors import (
    ConfigCycleError,
    ConfigIncludeError,
    ConfigParseError,
    ConfigValidationError,
)


def _write(tmp_path: Path, files: dict) -> Path:
    for name, text in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return tmp_path / "alice.toml"


def _load(tmp_path: Path, files: dict):
    return ConfigLoader().load(_write(tmp_path, files))


# ---------------------------------------------------------------------------
# Оба синтаксиса директивы
# ---------------------------------------------------------------------------

def test_include_table_syntax(tmp_path: Path):
    """§2.2: `[include] files = [...]` — рекомендуемая форма."""
    model = _load(tmp_path, {
        "agents.toml": 'default_agent = "base"\n',
        "alice.toml": '[include]\nfiles = ["agents.toml"]\n',
    })
    assert model.default_agent == "base"


def test_include_root_key_syntax(tmp_path: Path):
    """Обратная совместимость: `include = [...]` в корне."""
    model = _load(tmp_path, {
        "agents.toml": 'default_agent = "base"\n',
        "alice.toml": 'include = ["agents.toml"]\n',
    })
    assert model.default_agent == "base"


def test_both_syntaxes_can_be_mixed(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "b.toml": '[shell]\ntimeout_sec = 7\n',
        "alice.toml": '[include]\nfiles = ["a.toml"]\ninclude = ["b.toml"]\n',
    })
    assert model.default_agent == "base"
    assert model.shell["timeout_sec"] == 7


def test_multiple_files_in_one_directive(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "b.toml": '[shell]\ntimeout_sec = 5\n',
        "alice.toml": '[include]\nfiles = ["a.toml", "b.toml"]\n',
    })
    assert model.default_agent == "base"
    assert model.shell["timeout_sec"] == 5


def test_multiline_include_array(tmp_path: Path):
    """§2.2: массив include в несколько строк — обычное написание."""
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "b.toml": '[shell]\ntimeout_sec = 5\n',
        "alice.toml": (
            '[include]\n'
            'files = [\n'
            '    "a.toml",\n'
            '    "b.toml",\n'
            ']\n'
        ),
    })
    assert model.default_agent == "base"
    assert model.shell["timeout_sec"] == 5


def test_multiline_root_include_key(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "alice.toml": 'include = [\n    "a.toml",\n]\n',
    })
    assert model.default_agent == "base"


def test_bundled_split_example_loads():
    """Поставляемый пример разбиения конфигурации должен быть валиден."""
    from pathlib import Path as _P

    root = _P(__file__).resolve().parent.parent / "examples" / "config-split" / "alice.toml"
    if not root.exists():  # pragma: no cover - пример необязателен в поставке
        pytest.skip("examples/config-split отсутствует")
    model = ConfigLoader().load(root)
    assert {p.name for p in model.sources} == {
        "alice.toml", "agents.toml", "tools.toml", "mcp.toml",
    }
    assert model.mcp_servers["fetch"]["command"] == "uvx"


def test_bundled_example_config_loads():
    from pathlib import Path as _P

    root = _P(__file__).resolve().parent.parent / "alice.toml.example"
    model = ConfigLoader().load(root)
    assert model.default_agent == "pro"
    assert model.files["write_root"] == "~/Downloads"


# ---------------------------------------------------------------------------
# Рекурсия и пути
# ---------------------------------------------------------------------------

def test_recursive_include(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": '[include]\nfiles = ["a.toml"]\n',
        "a.toml": '[include]\nfiles = ["b.toml"]\n',
        "b.toml": 'default_agent = "expert"\n',
    })
    assert model.default_agent == "expert"


def test_include_relative_to_including_file(tmp_path: Path):
    """§2.2 п.4: путь разрешается относительно файла, объявившего include."""
    model = _load(tmp_path, {
        "alice.toml": '[include]\nfiles = ["sub/a.toml"]\n',
        "sub/a.toml": '[include]\nfiles = ["b.toml"]\n',
        "sub/b.toml": 'default_agent = "base"\n',
    })
    assert model.default_agent == "base"


def test_nested_include_three_levels(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": '[include]\nfiles = ["l1.toml"]\n',
        "l1.toml": '[include]\nfiles = ["l2.toml"]\n',
        "l2.toml": '[include]\nfiles = ["l3.toml"]\n',
        "l3.toml": '[mcp_servers.fetch]\ncommand = "uvx"\n',
    })
    assert model.mcp_servers["fetch"]["command"] == "uvx"


# ---------------------------------------------------------------------------
# Ошибки
# ---------------------------------------------------------------------------

def test_missing_include_file_fails(tmp_path: Path):
    with pytest.raises(ConfigIncludeError, match="не найден"):
        _load(tmp_path, {"alice.toml": '[include]\nfiles = ["nope.toml"]\n'})


def test_cycle_is_detected(tmp_path: Path):
    with pytest.raises(ConfigCycleError):
        _load(tmp_path, {
            "alice.toml": '[include]\nfiles = ["a.toml"]\n',
            "a.toml": '[include]\nfiles = ["alice.toml"]\n',
        })


def test_self_include_is_detected(tmp_path: Path):
    with pytest.raises(ConfigCycleError):
        _load(tmp_path, {"alice.toml": '[include]\nfiles = ["alice.toml"]\n'})


def test_include_not_a_file(tmp_path: Path):
    (tmp_path / "dir.toml").mkdir()
    (tmp_path / "alice.toml").write_text('[include]\nfiles = ["dir.toml"]\n')
    with pytest.raises(ConfigIncludeError, match="не является файлом"):
        ConfigLoader().load(tmp_path / "alice.toml")


def test_syntax_error_reports_source_file(tmp_path: Path):
    with pytest.raises(ConfigParseError) as excinfo:
        _load(tmp_path, {
            "broken.toml": 'default_agent = "base\n',
            "alice.toml": '[include]\nfiles = ["broken.toml"]\n',
        })
    assert "broken.toml" in str(excinfo.value)


def test_error_names_last_declaration_when_text_duplicated(tmp_path: Path):
    """При одинаковом тексте в двух файлах побеждает последнее объявление.

    Семантика merge: последнее объявление определяет значение. Значит и в
    сообщении об ошибке должен фигурировать ЕГО файл, а не первый совпавший.
    """
    with pytest.raises(ConfigParseError) as excinfo:
        _load(tmp_path, {
            "a.toml": 'x = "unterminated\n',
            "b.toml": 'x = "unterminated\n',
            "alice.toml": '[include]\nfiles = ["a.toml", "b.toml"]\n',
        })
    assert excinfo.value.path is not None
    assert excinfo.value.path.name == "b.toml"


def test_multiline_array_in_agent_table(tmp_path: Path):
    """B1: многострочный массив внутри обычной таблицы — нормальный TOML."""
    model = _load(tmp_path, {
        "alice.toml": (
            '[agents.pro]\n'
            'aliases = [\n'
            '    "a",\n'
            '    "b",\n'
            ']\n'
        ),
    })
    assert model.agent_override("pro").aliases == ("a", "b")


def test_multiline_array_in_mcp_table(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": (
            '[mcp_servers.x]\n'
            'command = "npx"\n'
            'args = [\n'
            '    "-y",\n'
            '    "pkg",\n'
            ']\n'
        ),
    })
    assert model.mcp_servers["x"]["args"] == ["-y", "pkg"]


def test_multiline_array_in_shell_table(tmp_path: Path):
    model = _load(tmp_path, {
        "alice.toml": (
            '[shell]\n'
            'allowed_commands = [\n'
            '    "ls",\n'
            '    "cat",\n'
            ']\n'
        ),
    })
    assert model.shell["allowed_commands"] == ["ls", "cat"]


def test_bracket_inside_string_does_not_confuse_depth():
    """Скобка внутри кавычек не должна влиять на подсчёт глубины массива."""
    from config.loader import _bracket_depth

    assert _bracket_depth('x = ["a].toml",') == 1
    assert _bracket_depth('x = ["a", "b"]') == 0
    assert _bracket_depth('x = ["[не скобка]"]') == 0


def test_root_key_after_include_table(tmp_path: Path):
    """B2: `[include]` — директива, а не таблица данных.

    Ключ верхнего уровня после `[include]` должен остаться корневым, иначе
    `default_agent` молча терялся и побеждало значение из include-файла.
    """
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "alice.toml": (
            '[include]\n'
            'files = ["a.toml"]\n'
            'default_agent = "expert"\n'
        ),
    })
    assert model.default_agent == "expert"


def test_root_table_after_include_table(tmp_path: Path):
    """Таблица верхнего уровня после `[include]` тоже остаётся корневой."""
    model = _load(tmp_path, {
        "a.toml": '[shell]\ntimeout_sec = 5\n',
        "alice.toml": (
            '[include]\n'
            'files = ["a.toml"]\n'
            '[shell]\n'
            'working_directory = "/tmp"\n'
        ),
    })
    assert model.shell["timeout_sec"] == 5
    assert model.shell["working_directory"] == "/tmp"


def test_include_directive_does_not_leak_into_config(tmp_path: Path):
    """`files` из `[include]` не должен стать ключом конфигурации."""
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "alice.toml": '[include]\nfiles = ["a.toml"]\n',
    })
    # `files` — самостоятельная секция инструментов ([files]), поэтому она
    # присутствует всегда; важно, что в неё НЕ попало значение из директивы.
    assert model.files.get("files") is None
    assert "include" not in model.to_dict()


def test_include_inside_table_is_rejected(tmp_path: Path):
    with pytest.raises(ConfigIncludeError, match="только в корне"):
        _load(tmp_path, {
            "alice.toml": '[shell]\ninclude = ["a.toml"]\n',
            "a.toml": 'default_agent = "base"\n',
        })


# ---------------------------------------------------------------------------
# Семантика merge и порядок
# ---------------------------------------------------------------------------

def test_including_file_overrides_included(tmp_path: Path):
    """§2.2 п.10: подключаемый файл применяется раньше включающего."""
    model = _load(tmp_path, {
        "base.toml": '[shell]\ntimeout_sec = 10\nworking_directory = "/tmp"\n',
        "alice.toml": '[include]\nfiles = ["base.toml"]\n[shell]\ntimeout_sec = 99\n',
    })
    assert model.shell["timeout_sec"] == 99
    assert model.shell["working_directory"] == "/tmp"


def test_later_include_wins_over_earlier(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": '[shell]\ntimeout_sec = 1\n',
        "b.toml": '[shell]\ntimeout_sec = 2\n',
        "alice.toml": '[include]\nfiles = ["a.toml", "b.toml"]\n',
    })
    assert model.shell["timeout_sec"] == 2


def test_aliases_union_across_include(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": '[agents.pro]\naliases = ["a"]\n',
        "alice.toml": '[include]\nfiles = ["a.toml"]\n[agents.pro]\naliases = ["b"]\n',
    })
    assert set(model.agent_override("pro").aliases) == {"a", "b"}


def test_tables_merge_across_include(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": '[mcp_servers.fetch]\ncommand = "uvx"\n',
        "alice.toml": '[include]\nfiles = ["a.toml"]\n[mcp_servers.fetch]\nargs = ["x"]\n',
    })
    assert model.mcp_servers["fetch"] == {"command": "uvx", "args": ["x"]}


def test_sources_record_every_file(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "alice.toml": '[include]\nfiles = ["a.toml"]\n',
    })
    names = {p.name for p in model.sources}
    assert names == {"alice.toml", "a.toml"}


def test_provenance_points_at_including_file(tmp_path: Path):
    """Provenance должен указывать на файл, где ключ РЕАЛЬНО объявлен."""
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "alice.toml": '[include]\nfiles = ["a.toml"]\n',
    })
    source = model.source_of("default_agent")
    assert source is not None
    assert Path(source).name == "a.toml"


# ---------------------------------------------------------------------------
# Ключи TOML различаются регистром (§2.2 п.11)
# ---------------------------------------------------------------------------

def test_keys_are_case_sensitive(tmp_path: Path):
    """`weather` и `Weather` — разные ключи TOML: оба доходят до валидатора.

    Именно поэтому валидатор обязан обнаружить их как конфликт (см. тест
    ниже): если бы рендерер схлопывал ключи по регистру, второй терялся бы
    молча и конфликт не был бы виден.
    """
    from config.loader import _plan

    entries = _plan('[agents.mapping]\nweather = "a"\nWeather = "b"\n',
                    tmp_path / "alice.toml")
    dotted = [e.dotted for e in entries if e.kind == "kv"]
    assert dotted == ["agents.mapping.weather", "agents.mapping.Weather"]


def test_case_sensitive_duplicate_mapping_is_rejected(tmp_path: Path):
    with pytest.raises(ConfigValidationError, match="объявлен дважды"):
        _load(tmp_path, {
            "alice.toml": '[agents.mapping]\nweather = "a"\nWeather = "b"\n',
        })


# ---------------------------------------------------------------------------
# Совместимость со старым JSON
# ---------------------------------------------------------------------------

def test_legacy_json_tools_config_still_loads(tmp_path: Path):
    """Старый `alice_tools.json` продолжает работать рядом с TOML."""
    import asyncio

    import local_tools

    legacy = {
        "shell": {"enabled": True, "timeout_sec": 5, "strict": True},
        "files": {"root": "~/Documents"},
    }
    path = tmp_path / "alice_tools.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")

    tools = asyncio.run(local_tools.load_tools_from_config_async(str(path)))
    assert "shell" in tools.tools


def test_missing_json_config_is_not_an_error(tmp_path: Path):
    """Отсутствующий JSON — не ошибка: применяются безопасные дефолты."""
    import asyncio

    import local_tools

    tools = asyncio.run(
        local_tools.load_tools_from_config_async(str(tmp_path / "absent.json"))
    )
    # ShellTool включён по умолчанию (strict=True), остальные — нет.
    assert "shell" in tools.tools


def test_empty_config_uses_defaults(tmp_path: Path):
    model = _load(tmp_path, {"alice.toml": ""})
    assert model.default_agent == "pro"
    assert model.is_empty() is True


# ---------------------------------------------------------------------------
# TOML-секции должны ДОХОДИТЬ до инструментов (README обещает это)
# ---------------------------------------------------------------------------

def test_toml_shell_section_reaches_tool(tmp_path: Path):
    """`[shell] timeout_sec` из TOML должен влиять на ShellTool."""
    import asyncio

    import local_tools

    model = _load(tmp_path, {"alice.toml": '[shell]\ntimeout_sec = 42\n'})
    tools = asyncio.run(local_tools.load_tools_from_config_async(None, config=model))
    assert tools.tools["shell"].timeout == 42.0


def test_toml_files_section_reaches_tool(tmp_path: Path):
    model = _load(tmp_path, {"alice.toml": '[files]\nroot = "/tmp"\n'})
    import asyncio

    import local_tools

    tools = asyncio.run(local_tools.load_tools_from_config_async(None, config=model))
    assert "read_file" in tools.tools


@pytest.mark.parametrize("flag,tool_name", [
    ("read_enabled", "read_file"),
    ("list_enabled", "list_dir"),
    ("attach_enabled", "attach_file"),
    ("write_enabled", "write_file"),
])
def test_toml_files_flags_disable_tool(tmp_path: Path, flag: str, tool_name: str):
    """`[files] <flag> = false` из TOML должен РЕАЛЬНО отключать инструмент.

    Проверяем применение значения, а не факт наличия инструмента: иначе тест
    зелёный и при полностью проигнорированной секции.
    """
    import asyncio

    import local_tools

    model = _load(tmp_path, {"alice.toml": f"[files]\n{flag} = false\n"})
    tools = asyncio.run(local_tools.load_tools_from_config_async(None, config=model))
    assert tool_name not in tools.tools


def test_toml_files_flags_work_without_shell_section(tmp_path: Path):
    """Секция [files] не должна зависеть от наличия [shell]."""
    import asyncio

    import local_tools

    model = _load(tmp_path, {"alice.toml": "[files]\nread_enabled = false\n"})
    assert model.shell == {}
    tools = asyncio.run(local_tools.load_tools_from_config_async(None, config=model))
    assert "read_file" not in tools.tools


def test_toml_shell_disabled_removes_tool(tmp_path: Path):
    model = _load(tmp_path, {"alice.toml": "[shell]\nenabled = false\n"})
    import asyncio

    import local_tools

    tools = asyncio.run(local_tools.load_tools_from_config_async(None, config=model))
    assert "shell" not in tools.tools


def test_toml_wins_over_json(tmp_path: Path):
    """TOML — основной формат, поэтому он главнее legacy-JSON."""
    import asyncio

    import local_tools

    legacy = tmp_path / "alice_tools.json"
    legacy.write_text(json.dumps({"shell": {"timeout_sec": 5}}), encoding="utf-8")
    model = _load(tmp_path, {"alice.toml": '[shell]\ntimeout_sec = 42\n'})
    tools = asyncio.run(
        local_tools.load_tools_from_config_async(str(legacy), config=model)
    )
    assert tools.tools["shell"].timeout == 42.0


def test_comment_with_bracket_does_not_start_multiline(tmp_path: Path):
    """Комментарий со скобкой не должен запускать склейку массива."""
    model = _load(tmp_path, {
        "alice.toml": (
            '# [важно]\n'
            'default_agent = "base"\n'
            '[shell]\n'
            'timeout_sec = 7\n'
        ),
    })
    assert model.default_agent == "base"
    assert model.shell["timeout_sec"] == 7


def test_bracket_depth_ignores_quoted_brackets():
    """Скобки внутри кавычек не влияют на глубину массива."""
    from config.loader import _bracket_depth

    assert _bracket_depth('x = ["a]", "b"]') == 0
    assert _bracket_depth("x = ['[', ']']") == 0
    assert _bracket_depth("x = [[1,2],[3]]") == 0
    assert _bracket_depth("x = {a = [1]}") == 0
    assert _bracket_depth("x = [") == 1


def test_empty_include_list(tmp_path: Path):
    model = _load(tmp_path, {"alice.toml": '[include]\nfiles = []\n'})
    assert model.default_agent == "pro"


def test_include_table_without_files_key(tmp_path: Path):
    model = _load(tmp_path, {"alice.toml": "[include]\n"})
    assert model.default_agent == "pro"


def test_two_include_tables_in_one_file(tmp_path: Path):
    model = _load(tmp_path, {
        "a.toml": 'default_agent = "base"\n',
        "b.toml": '[shell]\ntimeout_sec = 9\n',
        "alice.toml": (
            '[include]\nfiles = ["a.toml"]\n'
            '[include]\nfiles = ["b.toml"]\n'
        ),
    })
    assert model.default_agent == "base"
    assert model.shell["timeout_sec"] == 9


# ---------------------------------------------------------------------------
# Комментарии не должны ломать многострочные массивы и подсчёт скобок
# ---------------------------------------------------------------------------

def test_multiline_array_with_inline_comment(tmp_path: Path):
    """Валидный TOML: комментарий внутри многострочного массива.

    Раньше `]`/`[` в комментарии сбивали глубину, склейка ломалась и
    загрузчик отвергал корректный файл.
    """
    model = _load(tmp_path, {
        "alice.toml": (
            '[shell]\n'
            'allowed_commands = [\n'
            '    "ls",  # разрешённые\n'
            '    "cat",\n'
            ']\n'
        ),
    })
    assert list(model.shell["allowed_commands"]) == ["ls", "cat"]


def test_comment_bracket_above_key(tmp_path: Path):
    """Комментарий со скобкой не должен съедать файл до EOF."""
    model = _load(tmp_path, {
        "alice.toml": '# [важно]\ndefault_agent = "base"\n',
    })
    assert model.default_agent == "base"


def test_hash_inside_string_is_not_comment(tmp_path: Path):
    """`#` внутри кавычек — часть значения, а не комментарий."""
    model = _load(tmp_path, {
        "alice.toml": '[agents.pro]\naliases = [\n    "#хэш",\n    "два",\n]\n',
    })
    assert model.agents["pro"].aliases == ("#хэш", "два")


def test_strip_comment_helper():
    from config.loader import _strip_comment

    assert _strip_comment('x = 1  # note') == "x = 1  "
    assert _strip_comment('x = "#не"') == 'x = "#не"'
    assert _strip_comment('x = ["#a", "#b"]') == 'x = ["#a", "#b"]'


def test_inline_table_error_names_include_file(tmp_path: Path):
    """Ошибка внутри `{}` в include-файле указывает на этот файл.

    `_parse_inline_table` разбирает фрагмент без пути, поэтому ошибка
    теряла атрибуцию и сообщала про корневой файл.
    """
    (tmp_path / "a.toml").write_text('shell = { bad = }\n', encoding="utf-8")
    (tmp_path / "alice.toml").write_text('include = ["a.toml"]\n', encoding="utf-8")
    with pytest.raises(ConfigParseError) as exc_info:
        ConfigLoader().load(tmp_path / "alice.toml")
    assert exc_info.value.path is not None
    assert Path(exc_info.value.path).name == "a.toml"


def test_bracket_depth_ignores_comment_hash():
    """`#` вне кавычек обрывает строку: скобки в комментарии не считаются."""
    from config.loader import _bracket_depth

    assert _bracket_depth("# [важно]") == 0
    assert _bracket_depth("x = 1  # ]") == 0
    assert _bracket_depth("x = [  # открыт") == 1
    assert _bracket_depth('x = ["#a",  # ]') == 1


def test_comment_with_open_bracket_does_not_swallow_file(tmp_path: Path):
    """Незакрытая `[` в комментарии не превращает строку в массив."""
    model = _load(tmp_path, {
        "alice.toml": 'default_agent = "base"  # [note\n',
    })
    assert model.default_agent == "base"


@pytest.mark.parametrize("value", ["5", "true", '["a"]', "{a = 1}"])
def test_agent_name_must_be_string(tmp_path: Path, value: str):
    """`name` валидируется по типу: иначе int/list уезжали в alias-карту."""
    with pytest.raises(ConfigValidationError):
        _load(tmp_path, {"alice.toml": f"[agents.pro]\nname = {value}\n"})


def test_agent_name_string_accepted(tmp_path: Path):
    model = _load(tmp_path, {"alice.toml": '[agents.pro]\nname = "Мой Pro"\n'})
    assert model.agents["pro"].name == "Мой Pro"


def test_provenance_points_at_last_included_file(tmp_path: Path):
    """При двух include-файлах с одним ключом provenance — у победителя.

    Побеждает ПОСЛЕДНЕЕ объявление (значение «B» из b.toml), поэтому и файл
    в диагностике должен быть b.toml. С `setdefault` указывался a.toml.
    """
    model = _load(tmp_path, {
        "a.toml": '[agents.pro]\nname = "A"\n',
        "b.toml": '[agents.pro]\nname = "B"\n',
        "alice.toml": 'include = ["a.toml", "b.toml"]\n',
    })
    assert model.agents["pro"].name == "B"
    source = model.source_of("agents.pro.name")
    assert source is not None
    assert Path(source).name == "b.toml"


def test_provenance_including_file_wins_over_fragment(tmp_path: Path):
    """Включающий файл применяется последним — его ключ и побеждает."""
    model = _load(tmp_path, {
        "frag.toml": '[agents.pro]\ntimeout = 1\n',
        "alice.toml": 'include = ["frag.toml"]\n[agents.pro]\ntimeout = 2\n',
    })
    assert model.agents["pro"].timeout == 2.0
    source = model.source_of("agents.pro.timeout")
    assert source is not None
    assert Path(source).name == "alice.toml"


def test_duplicate_key_in_one_file_is_rejected(tmp_path: Path):
    """Дубликат ключа В ОДНОМ файле — ошибка TOML, а не «последний побеждает».

    Include-семантика схлопывает ключи из РАЗНЫХ файлов, но не должна
    прощать невалидный TOML: `tomllib` на таком файле падает с
    `Cannot overwrite a value`, и наш загрузчик обязан вести себя так же.
    """
    with pytest.raises(ConfigParseError, match="объявлен 2 раза"):
        _load(tmp_path, {
            "alice.toml": 'default_agent = "a"\ndefault_agent = "b"\n',
        })


def test_duplicate_value_in_one_table_is_rejected(tmp_path: Path):
    with pytest.raises(ConfigParseError, match="объявлен 2 раза"):
        _load(tmp_path, {
            "alice.toml": "[shell]\ntimeout_sec = 1\ntimeout_sec = 2\n",
        })


def test_repeated_table_header_is_still_valid(tmp_path: Path):
    """Повторный заголовок таблицы — валидный TOML, запрещать его нельзя."""
    model = _load(tmp_path, {
        "alice.toml": '[agents.pro]\nmode = "Base"\n[agents.pro]\ntimeout = 3.0\n',
    })
    assert model.agents["pro"].mode == "Base"
    assert model.agents["pro"].timeout == 3.0


def test_duplicate_across_include_files_is_allowed(tmp_path: Path):
    """Один ключ в разных include-файлах — законно: побеждает последний."""
    model = _load(tmp_path, {
        "a.toml": '[agents.pro]\nname = "A"\n',
        "b.toml": '[agents.pro]\nname = "B"\n',
        "alice.toml": 'include = ["a.toml", "b.toml"]\n',
    })
    assert model.agents["pro"].name == "B"


def test_toml_backend_is_reported_and_works():
    """Выбор бэкенда (tomllib/tomli) — одна точка, и он реально парсит.

    Ветка `tomli` исполняется только на Python 3.10, поэтому сам факт её
    существования проверяется по `TOML_BACKEND`, а работоспособность — через
    `parse_toml` на том бэкенде, который загружен сейчас.
    """
    from config.loader import TOML_BACKEND, parse_toml

    assert TOML_BACKEND in ("tomllib", "tomli")
    assert parse_toml('a = 1\n[b]\nc = "x"\n') == {"a": 1, "b": {"c": "x"}}


def test_parse_toml_error_reports_source_file(tmp_path: Path):
    """Ошибка парсинга содержит путь файла, а не только позицию."""
    bad = tmp_path / "bad.toml"
    bad.write_text("a = [\n", encoding="utf-8")
    from config.loader import parse_toml

    with pytest.raises(ConfigParseError) as exc_info:
        parse_toml("a = [\n", source=bad)
    assert str(bad) in str(exc_info.value)


def test_merge_toml_over_legacy_is_single_source_of_truth():
    """Правило «TOML побеждает JSON» — одна функция для всех секций (§0.1).

    Раньше оно было продублировано: в `local_tools._merge_toml_sections` для
    ``[shell]``/``[files]`` и в `alice_cli._build_meeseeks` для ``[meeseeks]``.
    """
    from config.model import ConfigModel, merge_toml_over_legacy

    config = ConfigModel(shell={"timeout_sec": 42}, meeseeks={"max_depth": 5})

    merged = merge_toml_over_legacy({"timeout_sec": 15, "strict": True},
                                    config, "shell")
    assert merged == {"timeout_sec": 42, "strict": True}

    merged_meeseeks = merge_toml_over_legacy({"max_depth": 3, "enabled": True},
                                             config, "meeseeks")
    assert merged_meeseeks == {"max_depth": 5, "enabled": True}


def test_merge_toml_over_legacy_ignores_empty_section():
    """Пустая TOML-секция не включает инструменты сама по себе."""
    from config.model import ConfigModel, merge_toml_over_legacy

    config = ConfigModel(files={})
    assert merge_toml_over_legacy({"read_enabled": False}, config, "files") == {
        "read_enabled": False
    }
    assert merge_toml_over_legacy({"a": 1}, None, "files") == {"a": 1}


def test_merge_toml_over_legacy_does_not_mutate_input():
    from config.model import ConfigModel, merge_toml_over_legacy

    legacy = {"a": 1}
    merge_toml_over_legacy(legacy, ConfigModel(shell={"a": 2}), "shell")
    assert legacy == {"a": 1}
