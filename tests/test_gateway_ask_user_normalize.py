"""Нормализация ask_user_question: строки и пропущенный id не ломают ход."""

from tools.gateway import _normalize_ask_user_question_args, _normalize_tool_args

TOOLS = [{
    "type": "function",
    "function": {
        "name": "ask_user_question",
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "question": {"type": "string"},
                            "options": {"type": "array", "items": {
                                "type": "object",
                                "required": ["label"],
                                "properties": {"label": {"type": "string"}},
                            }},
                        },
                        "required": ["id", "question"],
                    },
                },
            },
            "required": ["questions"],
        },
    },
}]


def test_question_string_becomes_object_with_id():
    args = _normalize_tool_args(
        "ask_user_question", {"questions": ["Что именно пусто?"]}, TOOLS
    )
    assert args == {"questions": [{"id": "q1", "question": "Что именно пусто?"}]}


def test_missing_id_is_filled_and_options_strings_wrapped():
    args = _normalize_ask_user_question_args({
        "questions": [{
            "question": "Выбрать вариант?",
            "options": ["Первый (Recommended)", "Второй"],
        }]
    })
    assert args["questions"][0]["id"] == "q1"
    assert args["questions"][0]["question"] == "Выбрать вариант?"
    assert args["questions"][0]["options"] == [
        {"label": "Первый (Recommended)"},
        {"label": "Второй"},
    ]


def test_text_is_accepted_as_question_synonym():
    args = _normalize_ask_user_question_args(
        {"questions": [{"id": "q7", "text": "Какой путь?"}]}
    )
    assert args["questions"][0]["question"] == "Какой путь?"
