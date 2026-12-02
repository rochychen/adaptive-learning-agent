import re
import unicodedata

OPTION_TYPES = frozenset({"single_choice", "true_false"})
TEXT_TYPES = frozenset({"fill_blank", "short_answer"})
MIXED_TYPES = ("single_choice", "true_false", "fill_blank", "short_answer")
MAX_QUESTIONS_PER_ROUND = 10


def grade_text(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(value.split()).strip(" .。！!？?；;")


def uses_options(question):
    return question["type"] in OPTION_TYPES


def make_text_question(question_id, kind, stem, expected, explanation, source, document_id):
    field = "accepted_answers" if kind == "fill_blank" else "key_points"
    return {
        "id": question_id, "version": 1, "type": kind, "stem": stem,
        field: expected, "explanation": explanation,
        "source": {**source, "document_id": document_id},
    }


def reference_answer(question):
    if uses_options(question):
        return next(option["text"] for option in question["options"] if option["id"] == question["correct_option_id"])
    if question["type"] == "fill_blank":
        return question["accepted_answers"][0]
    return "、".join(question["key_points"])


def valid_response(question, answer):
    if uses_options(question):
        return answer.get("text") is None and any(option["id"] == answer.get("option_id") for option in question["options"])
    return answer.get("option_id") is None and bool(grade_text(answer.get("text") or ""))


def _contains_point(text, point):
    point = grade_text(point)
    if not point:
        return False
    # 给英文字母、数字和下划线加边界，避免把 list 算作 checklist 中命中的要点。
    prefix = r"(?<![a-z0-9_])" if re.match(r"[a-z0-9_]", point) else ""
    suffix = r"(?![a-z0-9_])" if re.search(r"[a-z0-9_]$", point) else ""
    return re.search(prefix + re.escape(point) + suffix, text) is not None


def grade_question(question, answer):
    result = {
        "question_id": question["id"],
        "type": question["type"],
        "explanation": question["explanation"],
        "source": question["source"],
    }
    if uses_options(question):
        selected = answer["option_id"]
        correct_id = question["correct_option_id"]
        correct = selected == correct_id
        return {
            **result, "correct": correct, "credit": int(correct),
            "selected_option_id": selected, "correct_option_id": correct_id,
        }

    submitted = answer["text"].strip()
    if question["type"] == "fill_blank":
        matches = grade_text(submitted) in {grade_text(value) for value in question["accepted_answers"]}
        return {
            **result, "correct": matches, "credit": int(matches), "answer_text": submitted,
            "reference_answer": reference_answer(question),
        }
    points = question["key_points"]
    normalized = grade_text(submitted)
    matched = [point for point in points if _contains_point(normalized, point)]
    # 简答题按命中要点给部分分，命中全部要点才标记为答对。
    return {
        **result, "correct": len(matched) == len(points), "credit": len(matched) / len(points),
        "answer_text": submitted, "reference_answer": reference_answer(question),
        "points_awarded": len(matched), "points_total": len(points),
    }
