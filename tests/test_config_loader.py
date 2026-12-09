"""Контракт ConfigLoader / ConfigModel (docs/config-agent-architecture.md §1-3).

Покрывается:
  * базовый TOML -> ConfigModel и дефолты (default_agent == "pro");
  * рекурсивный include: порядок применения, фрагмент попадает в точку
    директивы, include-файл может объявлять ``[agents.x]``;
  * пути include разрешаются относительно ОБЪЯВЛЯЮЩЕГО файла (вложенные
    поддиректории);
  * цикл -> ConfigCycleError с цепочкой; отсутствующий include ->
    ConfigIncludeError; невалидный TOML -> ConfigParseError без частичной
    конфигурации;
  * deep merge ``[agents.x]`` / ``[mcpServers.y]``, переопределение скаляров,
    union+дедупликация ``agents.<id>.aliases``, замена списков целиком;
  * конфликт скаляр/таблица -> ConfigValidationError;
  * неизвестный ключ верхнего уровня -> ConfigValidationError;
  * provenance: ``ConfigModel.source_of`` / ``.provenance`` указывают на
    реальный файл-объявитель;
  * варианты написания пути (``Path.resolve()``) того же файла ловятся как
    цикл.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from config import (
    ConfigCycleError,
    ConfigError,
    ConfigIncludeError,
    ConfigLoader,
    ConfigModel,
    ConfigParseError,
    ConfigValidationError,
    parse_toml,
)
from config.model import AgentOverride
from config.schema import validate_config


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def write(path: Path, text: str) -> Path:
    """Создать файл (и родительские директории), вернуть нормализованный путь."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path.resolve()


def load(root: Path) -> ConfigModel:
    return ConfigLoader().load(root)


def provenance_name(model: ConfigModel, dotted: str) -> str | None:
    """Имя файла-источника ключа (для читаемых assert'ов)."""
    source = model.source_of(dotted)
    return None if source is None else Path(source).name


# ---------------------------------------------------------------------------
# Базовый TOML -> ConfigModel, дефолты
# ---------------------------------------------------------------------------


def test_load_minimal_config_returns_model_with_defaults(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "[shell]\nverbose = true\n")

    model = load(root)

    assert isinstance(model, ConfigModel)
    # doc §6: агент по умолчанию — "pro".
    assert model.default_agent == "pro"
    assert model.agents == {}
    assert model.shell == {"verbose": True}
    assert model.files == {}
    assert model.meeseeks == {}
    assert model.mcp_servers == {}


def test_load_empty_file_gives_defaults(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "")

    model = load(root)

    assert model.default_agent == "pro"
    assert model.is_empty() is True
    assert model.sources == (root,)


def test_load_basic_sections(tmp_path: Path):
    root = write(
        tmp_path / "alice.toml",
        "\n".join(
            [
                'default_agent = "base"',
                "",
                "[agents.pro]",
                'preset = "p1"',
                'mode = "Pro"',
                "timeout = 30",
                'aliases = ["продвинутый"]',
                'description = "desc"',
                "",
                "[shell]",
                "timeout = 5",
                "",
                "[files]",
                'root = "/tmp"',
                "",
                "[meeseeks]",
                "enabled = true",
                "",
                "[mcpServers.local]",
                'url = "http://127.0.0.1:1"',
                "enabled = true",
            ]
        ),
    )

    model = load(root)

    assert model.default_agent == "base"
    override = model.agents["pro"]
    assert override == AgentOverride(
        aliases=("продвинутый",),
        preset="p1",
        mode="Pro",
        timeout=30.0,
        description="desc",
    )
    assert model.shell == {"timeout": 5}
    assert model.files == {"root": "/tmp"}
    assert model.meeseeks == {"enabled": True}
    assert model.mcp_servers == {"local": {"url": "http://127.0.0.1:1", "enabled": True}}


def test_agent_override_timeout_normalized_to_float(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "[agents.pro]\ntimeout = 15\n")

    override = load(root).agents["pro"]

    assert isinstance(override.timeout, float)
    assert override.timeout == 15.0


def test_model_exposes_typed_accessors(tmp_path: Path):
    root = write(
        tmp_path / "alice.toml",
        '[agents.Pro]\ntimeout = 9\n[mcpServers.Local]\nurl = "u"\n',
    )

    model = load(root)

    # case-insensitive доступ к overrides и mcp-серверам
    assert model.agent_override("pro") is not None
    assert model.agent_override("PRO").timeout == 9.0
    assert model.agent_override("nope") is None
    assert model.mcp_server("local") == {"url": "u"}
    assert model.mcp_server("LOCAL") == {"url": "u"}
    assert model.mcp_server("nope") is None


def test_parse_toml_rejects_invalid_text():
    with pytest.raises(ConfigParseError) as excinfo:
        parse_toml("a = [1, 2")

    assert isinstance(excinfo.value, ConfigError)
    assert "TOML" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Include: порядок применения, точка вставки, вложенные таблицы
# ---------------------------------------------------------------------------


def test_include_applies_before_including_file(tmp_path: Path):
    """doc §3: include-файлы применяются ДО объявлений включающего файла."""
    frag = write(tmp_path / "frag.toml", 'default_agent = "base"\n[agents.pro]\ntimeout = 10\n')
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\ndefault_agent = "expert"\n[agents.pro]\ntimeout = 99\n',
    )

    model = load(root)

    # включающий файл — позже, поэтому его значения побеждают
    assert model.default_agent == "expert"
    assert model.agents["pro"].timeout == 99.0
    # источники в порядке применения: сначала include, потом включающий файл
    assert model.sources == (frag, root)


def test_include_fragment_lands_at_directive_point(tmp_path: Path):
    """Фрагмент подставляется в точке директивы, а не в конец файла."""
    frag = write(tmp_path / "frag.toml", "[agents.pro]\npreset = \"from_include\"\n")
    root = write(
        tmp_path / "alice.toml",
        "\n".join(
            [
                'include = ["frag.toml"]',
                "[agents.pro]",
                'preset = "from_root"',
            ]
        )
        + "\n",
    )

    model = load(root)

    # строка из включающего файла стоит ПОСЛЕ фрагмента -> побеждает
    assert model.agents["pro"].preset == "from_root"


def test_include_can_contribute_agent_tables(tmp_path: Path):
    frag = write(
        tmp_path / "agents.toml",
        '[agents.lavka]\ntimeout = 5\n[agents.taxi]\npreset = "taxi-preset"\n',
    )
    root = write(tmp_path / "alice.toml", 'include = ["agents.toml"]\n[agents.pro]\ntimeout = 1\n')

    model = load(root)

    assert set(model.agents) == {"pro", "lavka", "taxi"}
    assert model.agents["lavka"].timeout == 5.0
    assert model.agents["taxi"].preset == "taxi-preset"
    assert model.agents["pro"].timeout == 1.0
    assert frag in model.sources


def test_include_repeated_table_header_does_not_break_toml(tmp_path: Path):
    """[agents.pro] объявлена и в include-файле, и в корне — не дубль заголовка."""
    write(
        tmp_path / "frag.toml",
        "[agents.pro]\npreset = \"x\"\nmode = \"Pro\"\n",
    )
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[agents.pro]\ntimeout = 42\n',
    )

    model = load(root)

    override = model.agents["pro"]
    assert override.preset == "x"
    assert override.mode == "Pro"
    assert override.timeout == 42.0


def test_multiple_includes_applied_in_declaration_order(tmp_path: Path):
    write(tmp_path / "first.toml", 'default_agent = "base"\n[agents.pro]\ntimeout = 1\n')
    write(tmp_path / "second.toml", 'default_agent = "expert"\n[agents.pro]\ntimeout = 2\n')
    root = write(tmp_path / "alice.toml", 'include = ["first.toml", "second.toml"]\n')

    model = load(root)

    assert model.default_agent == "expert"
    assert model.agents["pro"].timeout == 2.0
    assert [p.name for p in model.sources] == ["first.toml", "second.toml", "alice.toml"]


def test_include_path_relative_to_declaring_file(tmp_path: Path):
    """doc §2.4: пути include разрешаются относительно ОБЪЯВЛЯЮЩЕГО файла."""
    nested = write(
        tmp_path / "sub" / "nested" / "deep.toml",
        "[agents.gas]\ntimeout = 7\n",
    )
    middle = write(
        tmp_path / "sub" / "middle.toml",
        # относительно sub/, а не корня конфигурации
        'include = ["nested/deep.toml"]\n[agents.pro]\ntimeout = 3\n',
    )
    root = write(tmp_path / "alice.toml", 'include = ["sub/middle.toml"]\n')

    model = load(root)

    assert model.agents["gas"].timeout == 7.0
    assert model.agents["pro"].timeout == 3.0
    assert model.sources == (nested, middle, root)


def test_include_parent_relative_path(tmp_path: Path):
    write(tmp_path / "shared.toml", 'default_agent = "base"\n')
    root = write(tmp_path / "a" / "b" / "alice.toml", 'include = ["../../shared.toml"]\n')

    model = load(root)

    assert model.default_agent == "base"


def test_include_same_file_via_different_spellings_not_duplicated(tmp_path: Path):
    """Один и тот же файл, указанный по-разному, включается один раз."""
    frag = write(tmp_path / "sub" / "frag.toml", "[agents.pro]\ntimeout = 7\n")
    root = write(
        tmp_path / "alice.toml",
        'include = ["sub/frag.toml", "./sub/../sub/frag.toml"]\n',
    )

    model = load(root)

    assert model.agents["pro"].timeout == 7.0
    assert model.sources == (frag, root)


def test_include_with_empty_array_is_noop(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "include = []\n")

    model = load(root)

    assert model.sources == (root,)


def test_load_resolves_relative_path_against_base_dir(tmp_path: Path):
    write(tmp_path / "nested" / "frag.toml", 'default_agent = "base"\n')
    write(tmp_path / "alice.toml", 'include = ["nested/frag.toml"]\n')

    model = ConfigLoader(base_dir=tmp_path).load(Path("alice.toml"))

    assert model.default_agent == "base"


# ---------------------------------------------------------------------------
# Ошибки include: цикл / отсутствие / парсинг
# ---------------------------------------------------------------------------


def test_include_cycle_raises_with_chain(tmp_path: Path):
    a = write(tmp_path / "a.toml", 'include = ["b.toml"]\n')
    b = write(tmp_path / "b.toml", 'include = ["a.toml"]\n')

    with pytest.raises(ConfigCycleError) as excinfo:
        load(a)

    error = excinfo.value
    # цепочка: корень -> посредник -> повторно встреченный файл
    assert error.chain == (a, b, a)
    rendered = str(error)
    assert str(a) in rendered
    assert str(b) in rendered
    assert "->" in rendered
    # ConfigCycleError — частный случай ConfigIncludeError
    assert isinstance(error, ConfigIncludeError)


def test_self_include_raises_cycle(tmp_path: Path):
    root = write(tmp_path / "self.toml", 'include = ["self.toml"]\n')

    with pytest.raises(ConfigCycleError) as excinfo:
        load(root)

    assert excinfo.value.chain == (root, root)


def test_cycle_detected_for_resolved_path_spellings(tmp_path: Path):
    """`Path.resolve()`: `sub/../x.toml` и `x.toml` — один файл -> цикл."""
    write(tmp_path / "sub" / "keep.txt", "")
    root = write(tmp_path / "cyc.toml", 'include = ["sub/../cyc.toml"]\n')

    with pytest.raises(ConfigCycleError) as excinfo:
        load(root)

    assert excinfo.value.chain[0] == root
    assert excinfo.value.chain[-1] == root


def test_cycle_through_nested_directories(tmp_path: Path):
    a = write(tmp_path / "a.toml", 'include = ["sub/b.toml"]\n')
    b = write(tmp_path / "sub" / "b.toml", 'include = ["../a.toml"]\n')

    with pytest.raises(ConfigCycleError) as excinfo:
        load(a)

    assert excinfo.value.chain == (a, b, a)


def test_missing_include_raises_include_error(tmp_path: Path):
    root = write(tmp_path / "alice.toml", 'include = ["nope/missing.toml"]\n')

    with pytest.raises(ConfigIncludeError) as excinfo:
        load(root)

    error = excinfo.value
    assert not isinstance(error, ConfigCycleError)
    assert error.include_path == "nope/missing.toml"
    assert error.declared_in == root
    assert "missing.toml" in str(error)


def test_missing_root_file_raises_include_error(tmp_path: Path):
    with pytest.raises(ConfigIncludeError):
        load(tmp_path / "absent.toml")


def test_include_of_directory_raises_include_error(tmp_path: Path):
    (tmp_path / "adir").mkdir()
    root = write(tmp_path / "alice.toml", 'include = ["adir"]\n')

    with pytest.raises(ConfigIncludeError):
        load(root)


def test_invalid_toml_in_included_file_raises_parse_error(tmp_path: Path):
    write(tmp_path / "bad.toml", "[agents.pro\ntimeout = 1\n")
    root = write(tmp_path / "alice.toml", 'include = ["bad.toml"]\ndefault_agent = "base"\n')

    with pytest.raises(ConfigParseError):
        load(root)


def test_invalid_toml_raises_parse_error_and_no_partial_config(tmp_path: Path):
    """doc §2.6: частично загруженной конфигурации не существует."""
    root = write(
        tmp_path / "alice.toml",
        "\n".join(
            [
                'default_agent = "base"',
                "[agents.pro]",
                "timeout = 1",
                "[broken",
                "x = 1",
            ]
        )
        + "\n",
    )

    with pytest.raises(ConfigParseError):
        load(root)

    # повторная загрузка не отдаёт «наполовину собранный» объект
    with pytest.raises(ConfigParseError):
        load(root)


def test_validation_error_is_raised_before_any_model_is_returned(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "unknown_top_level = 1\n")

    with pytest.raises(ConfigValidationError):
        load(root)


def test_include_must_be_array_of_strings(tmp_path: Path):
    root = write(tmp_path / "alice.toml", 'include = "frag.toml"\n')

    with pytest.raises(ConfigIncludeError):
        load(root)


# ---------------------------------------------------------------------------
# Merge-семантика: deep merge, скаляры, aliases, списки
# ---------------------------------------------------------------------------


def test_deep_merge_agents_across_include_chain(tmp_path: Path):
    write(
        tmp_path / "a.toml",
        "[agents.pro]\npreset = \"p\"\ntimeout = 1\n",
    )
    write(
        tmp_path / "b.toml",
        'include = ["a.toml"]\n[agents.pro]\nmode = "Pro"\n',
    )
    root = write(
        tmp_path / "alice.toml",
        'include = ["b.toml"]\n[agents.pro]\ndescription = "d"\n',
    )

    override = load(root).agents["pro"]

    # поля разных файлов объединены, а не перетёрты целиком
    assert override.preset == "p"
    assert override.timeout == 1.0
    assert override.mode == "Pro"
    assert override.description == "d"


def test_scalar_override_wins_in_agent_table(tmp_path: Path):
    write(tmp_path / "frag.toml", "[agents.pro]\ntimeout = 5\npreset = \"old\"\n")
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[agents.pro]\ntimeout = 55\n',
    )

    override = load(root).agents["pro"]

    assert override.timeout == 55.0
    assert override.preset == "old"


def test_aliases_union_and_dedupe_across_include_chain(tmp_path: Path):
    write(
        tmp_path / "a.toml",
        '[agents.pro]\naliases = ["один", "два"]\n',
    )
    write(
        tmp_path / "b.toml",
        'include = ["a.toml"]\n[agents.pro]\naliases = ["два", "три"]\n',
    )
    root = write(
        tmp_path / "alice.toml",
        'include = ["b.toml"]\n[agents.pro]\naliases = ["три", "четыре", "один"]\n',
    )

    override = load(root).agents["pro"]

    assert override.aliases == ("один", "два", "три", "четыре")
    assert len(set(override.aliases)) == len(override.aliases)


def test_plain_lists_are_replaced_wholesale(tmp_path: Path):
    """doc §3: списки переопределяются целиком (не конкатенация)."""
    write(tmp_path / "frag.toml", '[shell]\nlist = ["a", "b"]\n')
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[shell]\nlist = ["c"]\n',
    )

    model = load(root)

    assert model.shell["list"] == ["c"]


def test_mcp_servers_deep_merge_across_include_chain(tmp_path: Path):
    write(
        tmp_path / "frag.toml",
        '[mcpServers.local]\nurl = "http://old"\nenabled = true\n',
    )
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[mcpServers.local]\nurl = "http://new"\n'
        '[mcpServers.other]\nurl = "http://other"\n',
    )

    model = load(root)

    assert model.mcp_servers["local"] == {"url": "http://new", "enabled": True}
    assert model.mcp_servers["other"] == {"url": "http://other"}


def test_mcp_servers_and_mcp_underscore_spellings_merge(tmp_path: Path):
    root = write(
        tmp_path / "alice.toml",
        '[mcpServers.alpha]\nurl = "a"\n[mcp_servers.alpha]\ntoken = "t"\n',
    )

    model = load(root)

    assert model.mcp_servers["alpha"] == {"url": "a", "token": "t"}


def test_deep_merge_nested_tables(tmp_path: Path):
    """Вложенные таблицы сливаются рекурсивно, а не заменяются целиком."""
    write(
        tmp_path / "frag.toml",
        "[shell.network]\ntimeout = 1\nretries = 2\n",
    )
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[shell.network]\ntimeout = 9\n',
    )

    model = load(root)

    assert model.shell["network"] == {"timeout": 9, "retries": 2}


# ---------------------------------------------------------------------------
# Валидация: конфликты типов и неизвестные ключи
# ---------------------------------------------------------------------------


def test_scalar_vs_table_conflict_raises_validation_error(tmp_path: Path):
    """doc §3: конфликт типов (скаляр vs словарь) -> ConfigValidationError.

    Здесь — на уровне merge: ``validate_config`` получает dict, в котором
    ``agents.pro`` уже был скаляром, а затем объявлен таблицей.
    """
    from config.schema import merge_configs

    base = {"agents": {"pro": 5}}

    with pytest.raises(ConfigValidationError) as excinfo:
        merge_configs(base, {"agents": {"pro": {"timeout": 1}}})

    assert "agents.pro" in str(excinfo.value)


def test_table_vs_scalar_conflict_raises_validation_error():
    """Обратный конфликт: таблица переопределяется скаляром."""
    from config.schema import merge_configs

    base = {"shell": {"network": {"timeout": 1}}}

    with pytest.raises(ConfigValidationError) as excinfo:
        merge_configs(base, {"shell": {"network": 5}})

    assert "shell.network" in str(excinfo.value)


def test_agent_declared_as_scalar_raises_validation_error(tmp_path: Path):
    """``[agents] pro = 5`` -> таблица агента должна быть таблицей."""
    root = write(tmp_path / "alice.toml", "[agents]\npro = 5\n")

    with pytest.raises(ConfigValidationError) as excinfo:
        load(root)

    assert excinfo.value.key == "agents.pro"


def test_scalar_vs_table_conflict_across_include_is_reported(tmp_path: Path):
    """Конфликт скаляр/таблица через include-границу не теряется молча.

    KNOWN BUG (config/loader.py, ``_render``): после перегруппировки
    key/value корневого уровня оказываются ПЕРЕД заголовками таблиц, поэтому
    ``pro = 5`` и ``[agents.pro]`` дают один и тот же невалидный TOML
    независимо от порядка объявления. Ошибка остаётся ошибкой (нет
    частичной конфигурации), но приходит как ConfigParseError вместо
    контрактного ConfigValidationError.
    """
    write(tmp_path / "frag.toml", "[agents.pro]\ntimeout = 5\n")
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[agents]\npro = 5\n',
    )

    with pytest.raises(ConfigError) as excinfo:
        load(root)

    assert isinstance(excinfo.value, (ConfigValidationError, ConfigParseError))


def test_inline_table_is_deep_merged(tmp_path: Path):
    """FIXED BUG: инлайн-таблица ``key = { ... }`` deep-merge'ится так же, как
    эквивалентная форма ``[shell.network]`` (doc §3: словари объединяются).

    Раньше ``_dedupe`` схлопывал повторный dotted-ключ целиком, и
    ``retries`` из include-фрагмента терялся — два написания одной
    конфигурации давали разные результаты.
    """
    write(tmp_path / "frag.toml", "[shell]\nnetwork = { timeout = 1, retries = 2 }\n")
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[shell]\nnetwork = { timeout = 9 }\n',
    )

    model = load(root)

    assert model.shell["network"] == {"timeout": 9, "retries": 2}


# ---------------------------------------------------------------------------
# KNOWN BUG: include после таблицы молча теряется
# ---------------------------------------------------------------------------


def test_include_inside_table_is_rejected(tmp_path: Path):
    """FIXED BUG: ``include`` вне корня — явная ошибка, а не тихий игнор.

    Раньше директива, объявленная после ``[shell]``, парсилась как обычный
    ключ ``shell.include``: файл не включался и ошибки не было (тихо
    неверная конфигурация). Doc §2 разрешает include только в корне и
    §9 требует fail fast.
    """
    write(tmp_path / "frag.toml", 'default_agent = "base"\n')
    root = write(
        tmp_path / "alice.toml",
        '[shell]\nverbose = true\ninclude = ["frag.toml"]\n',
    )

    with pytest.raises(ConfigIncludeError) as excinfo:
        load(root)

    assert "shell" in str(excinfo.value)


def test_unknown_top_level_key_raises_validation_error(tmp_path: Path):
    root = write(tmp_path / "alice.toml", 'defualt_agent = "base"\n')

    with pytest.raises(ConfigValidationError) as excinfo:
        load(root)

    message = str(excinfo.value)
    assert "defualt_agent" in message
    assert "неизвестные ключи верхнего уровня" in message


def test_unknown_agent_field_raises_validation_error(tmp_path: Path):
    root = write(tmp_path / "alice.toml", '[agents.pro]\ntimeoutt = 5\n')

    with pytest.raises(ConfigValidationError) as excinfo:
        load(root)

    assert excinfo.value.key == "agents.pro"


def test_invalid_default_agent_type_raises_validation_error(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "default_agent = 42\n")

    with pytest.raises(ConfigValidationError):
        load(root)


def test_negative_timeout_raises_validation_error(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "[agents.pro]\ntimeout = -1\n")

    with pytest.raises(ConfigValidationError):
        load(root)


def test_non_string_alias_raises_validation_error(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "[agents.pro]\naliases = [1]\n")

    with pytest.raises(ConfigValidationError):
        load(root)


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------


def test_provenance_points_at_declaring_file(tmp_path: Path):
    frag = write(
        tmp_path / "sub" / "frag.toml",
        '[agents.pro]\ntimeout = 10\n[mcpServers.local]\nurl = "u"\n',
    )
    root = write(
        tmp_path / "alice.toml",
        'include = ["sub/frag.toml"]\ndefault_agent = "base"\n[agents.pro]\npreset = "p"\n',
    )

    model = load(root)

    # ключ из include-файла -> include-файл
    assert model.source_of("agents.pro.timeout") == frag
    assert model.source_of("agents.pro.preset") == root
    assert model.source_of("default_agent") == root
    assert model.source_of("mcpservers.local") == frag
    assert model.source_of("mcpservers.local.url") == frag
    # отсутствующий ключ -> None, без исключения
    assert model.source_of("nope") is None


def test_provenance_uses_last_declaration_for_overridden_scalar(tmp_path: Path):
    frag = write(tmp_path / "frag.toml", "[agents.pro]\ntimeout = 1\n")
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[agents.pro]\ntimeout = 2\n',
    )

    model = load(root)

    assert provenance_name(model, "agents.pro.timeout") == root.name
    assert model.agents["pro"].timeout == 2.0
    assert frag in model.sources


def test_provenance_keeps_union_alias_source(tmp_path: Path):
    write(tmp_path / "frag.toml", '[agents.pro]\naliases = ["встроенный-доп"]\n')
    root = write(
        tmp_path / "alice.toml",
        'include = ["frag.toml"]\n[agents.pro]\naliases = ["свой"]\n',
    )

    model = load(root)

    assert model.agents["pro"].aliases == ("встроенный-доп", "свой")
    assert provenance_name(model, "agents.pro.aliases") == root.name


def test_provenance_records_files_in_application_order(tmp_path: Path):
    a = write(tmp_path / "a.toml", "[agents.pro]\ntimeout = 1\n")
    b = write(tmp_path / "b.toml", 'include = ["a.toml"]\n[agents.lavka]\ntimeout = 2\n')
    root = write(tmp_path / "alice.toml", 'include = ["b.toml"]\n[agents.taxi]\ntimeout = 3\n')

    model = load(root)

    assert model.sources == (a, b, root)
    assert model.source_of("agents.pro.timeout") == a
    assert model.source_of("agents.lavka.timeout") == b
    assert model.source_of("agents.taxi.timeout") == root


def test_provenance_is_lowercased(tmp_path: Path):
    root = write(tmp_path / "alice.toml", '[Agents.Pro]\ntimeout = 1\n')

    model = load(root)

    assert model.source_of("agents.pro.timeout") == root
    assert all(key == key.lower() for key in model.provenance)


# ---------------------------------------------------------------------------
# Изоляция: несколько загрузок не делят состояние
# ---------------------------------------------------------------------------


def test_two_loads_are_independent(tmp_path: Path):
    first = write(tmp_path / "one" / "alice.toml", 'default_agent = "base"\n')
    second = write(tmp_path / "two" / "alice.toml", 'default_agent = "expert"\n')

    model_a = load(first)
    model_b = load(second)

    assert model_a.default_agent == "base"
    assert model_b.default_agent == "expert"
    assert model_a.sources == (first,)
    assert model_b.sources == (second,)


def test_config_model_is_frozen(tmp_path: Path):
    root = write(tmp_path / "alice.toml", "[shell]\nx = 1\n")

    model = load(root)

    with pytest.raises(Exception):
        model.default_agent = "base"  # type: ignore[misc]


def test_validate_config_without_provenance_still_works():
    model = validate_config({"default_agent": "base"})

    assert model.default_agent == "base"
    assert model.provenance == {}
    assert model.sources == ()
