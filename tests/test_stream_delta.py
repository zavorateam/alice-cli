import json
from pathlib import Path

FIX = Path(__file__).resolve().parent / "fixtures"


def test_parser_compute_delta_exists():
    from tools.parser import compute_delta  # noqa: F401


def test_snapshot_stream_sum_equals_final():
    """Реальная последовательность из A5 (ref 5c9a) — накопительный снимок."""
    from tools.parser import compute_delta
    frames = json.loads((FIX / "deferred_real_snapshot.json").read_text())
    prev = ""
    deltas = []
    for f in frames:
        d, prev = compute_delta(prev, f["text"])
        deltas.append(d)
    assert prev == frames[-1]["text"]
    assert "".join(deltas) == frames[-1]["text"]
    # сумма длин дельт == длина финального текста
    assert sum(len(d) for d in deltas) == len(frames[-1]["text"])


def test_true_delta_stream():
    """Сервер шлёт настоящие дельты — не должны теряться."""
    from tools.parser import compute_delta
    frames = json.loads((FIX / "deferred_true_delta.json").read_text())
    prev = ""
    deltas = []
    for f in frames:
        d, prev = compute_delta(prev, f["text"])
        deltas.append(d)
    assert "".join(deltas) == "Hello world"
    assert prev == "Hello world"


def test_identical_frame_is_empty_delta():
    from tools.parser import compute_delta
    d, prev = compute_delta("hello", "hello")
    assert d == ""
    assert prev == "hello"


def test_divergent_app_snapshot_does_not_duplicate_text():
    """Реальный кейс «Найти АЗС»: snapshot-кадры приложения расходятся.

    Было: 239 симв. → 129 (частичный) → 992 (перерисованный полный снимок).
    Старый fallback `prev + current` склеивал две копии ответа.
    """
    from tools.parser import compute_delta, _common_prefix_len

    head = (
        "Ближайшая к вам АЗС «Лукойл» — на **проезде Добролюбова, 2**. "
        "От вашего местоположения примерно 6 км, станция работает круглосуточно."
    )
    first = head + "\n\n**Цена на АИ-95** сейчас — около **76,5 рубля** за литр"
    stale = head[:120]  # укороченный/устаревший кадр — префикс первого
    revised = (
        head
        + "\n\n**Цена на АИ-95:** около **76,5 рубля** за литр. "
        "Перед поездкой лучше открыть приложение сети или Яндекс Карты."
        + "\n\n## Ещё варианты\n* **ул. Мнёвники, вл. 5А, стр. 1** (около 8 км);"
    )

    delta1, prev = compute_delta("", first)
    assert delta1 == first and prev == first

    delta_stale, prev = compute_delta(prev, stale)
    assert delta_stale == ""
    assert prev == first  # не откатываемся к частичному снимку

    delta_revised, prev = compute_delta(prev, revised)
    assert prev == revised
    # lcp считается от prev, а не от head: дельта — точный хвост снимка.
    assert delta_revised == revised[_common_prefix_len(first, revised):]
    # Главное: в накопленном тексте нет второй копии ответа.
    assert prev.count(head) == 1
    assert "Ближайшая к вам АЗС" in prev
    assert prev.count("Цена на АИ-95") == 1


def test_normalize_sources_strips_noise_and_dedupes():
    from tools.parser import normalize_sources

    raw = [
        {
            "DocumentTitle": "Заправки Лукойл",
            "ForcedShortUrl": "yandex.ru",
            "FullUrl": "https://yandex.ru/maps/213/moscow/search/lukoil",
            "NeedToHide": True,
            "Num": 1,
            "SearchedIn": [0],
            "UrlMenu": {"Items": [{"Title": "Москва", "Url": "yandex.ru/maps/"}]},
            "ysclid_domains_data": ["a.ru", "b.ru", "c.ru"] * 100,
        },
        {
            # тот же URL пришёл повторно из следующего кадра
            "DocumentTitle": "Заправки Лукойл",
            "FullUrl": "https://yandex.ru/maps/213/moscow/search/lukoil",
            "NeedToHide": True,
            "UsedAsFootnoteCount": 3,
            "ysclid_domains_data": ["z.ru"],
        },
        {"DocumentTitle": "Без URL", "Description": "полезное описание"},
    ]

    out = normalize_sources(raw)
    assert len(out) == 2
    first = out[0]
    assert set(first) == {"DocumentTitle", "ForcedShortUrl", "FullUrl"}
    assert "ysclid_domains_data" not in first
    assert "UrlMenu" not in first
    assert out[1] == {"DocumentTitle": "Без URL", "Description": "полезное описание"}
