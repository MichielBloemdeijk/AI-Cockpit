"""Worker questions: one to four at a time, each optionally with choices.

A question group is stored with its task question. Its plain-text form is what
the voice reads and what older readers of `TaskQuestion.question` see; an answer
is kept both as text for the agent and as the chosen options per question.
"""
from __future__ import annotations

from typing import Any

MAX_QUESTIONS = 4
MAX_OPTIONS = 4


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not " ".join(value.split()):
        raise ValueError(f"Question {field} must be non-empty text")
    normalized = " ".join(value.split())
    if len(normalized) > limit:
        raise ValueError(f"Question {field} is longer than {limit} characters")
    return normalized


def normalize_questions(raw: Any) -> list[dict[str, Any]]:
    """Checked questions: `question`, optional `header`, `options` [{label, description}] and `multi_select`."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_QUESTIONS:
        raise ValueError(f"Ask between 1 and {MAX_QUESTIONS} questions")
    questions = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"question", "header", "options", "multi_select"}:
            raise ValueError("Each question has question, and optionally header, options and multi_select")
        question: dict[str, Any] = {"question": _text(item.get("question"), "text", 1000)}
        if item.get("header") is not None:
            question["header"] = _text(item["header"], "header", 40)
        options = item.get("options") or []
        if not isinstance(options, list) or len(options) == 1 or len(options) > MAX_OPTIONS:
            raise ValueError(f"Options are absent or between 2 and {MAX_OPTIONS}")
        normalized_options = []
        for option in options:
            if not isinstance(option, dict) or set(option) - {"label", "description"}:
                raise ValueError("Each option has a label and optionally a description")
            entry = {"label": _text(option.get("label"), "option label", 60)}
            if option.get("description") is not None:
                entry["description"] = _text(option["description"], "option description", 200)
            normalized_options.append(entry)
        labels = [option["label"].casefold() for option in normalized_options]
        if len(set(labels)) != len(labels):
            raise ValueError("Option labels must differ")
        if normalized_options:
            question["options"] = normalized_options
        if item.get("multi_select"):
            if not normalized_options:
                raise ValueError("Multiple selection needs options")
            question["multi_select"] = True
        questions.append(question)
    return questions


def render_questions(questions: list[dict[str, Any]]) -> str:
    """The group as one plain paragraph: what voice reads and notifications show."""
    parts = []
    for question in questions:
        text = question["question"]
        labels = [option["label"] for option in question.get("options", [])]
        if labels:
            joined = ", ".join(labels[:-1]) + f" or {labels[-1]}"
            text += f" ({'any of' if question.get('multi_select') else 'options'}: {joined})"
        parts.append(text)
    return " ".join(parts)


def _choice(question: dict[str, Any], answer: Any) -> dict[str, Any]:
    if not isinstance(answer, dict) or set(answer) - {"selected", "other"}:
        raise ValueError("Each answer has selected labels and optionally other text")
    labels = {option["label"].casefold(): option["label"] for option in question.get("options", [])}
    selected = answer.get("selected") or []
    if not isinstance(selected, list) or any(not isinstance(label, str) for label in selected):
        raise ValueError("Selected options must be labels")
    chosen = [labels.get(label.casefold()) for label in selected]
    if None in chosen:
        raise ValueError("An answer names an option that was not offered")
    other = " ".join(str(answer.get("other") or "").split())
    if len(chosen) > 1 and not question.get("multi_select"):
        raise ValueError("This question takes one option")
    if not chosen and not other:
        raise ValueError("Every question needs an answer")
    return {"selected": chosen, **({"other": other} if other else {})}


def resolve_answers(questions: list[dict[str, Any]], answers: Any) -> tuple[str, list[dict[str, Any]]]:
    """Answers per question as (text for the agent, structured choices)."""
    if not isinstance(answers, list) or len(answers) != len(questions):
        raise ValueError("Answer every question once, in order")
    choices = [_choice(question, answer) for question, answer in zip(questions, answers)]
    lines = []
    for question, choice in zip(questions, choices):
        said = ", ".join([*choice["selected"], *([choice["other"]] if "other" in choice else [])])
        lines.append(f"{question.get('header') or question['question']}: {said}" if len(questions) > 1 else said)
    return "\n".join(lines), choices


def match_text_answer(questions: list[dict[str, Any]], text: str) -> list[dict[str, Any]] | None:
    """Structured choices for a spoken or typed answer, when it is exactly one offered option."""
    if len(questions) != 1:
        return None
    for option in questions[0].get("options", []):
        if option["label"].casefold() == " ".join(text.split()).casefold().rstrip("."):
            return [{"selected": [option["label"]]}]
    return [{"selected": [], "other": text}]
