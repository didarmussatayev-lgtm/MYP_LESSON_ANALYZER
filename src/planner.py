"""
Автозаполнение формы урока из unit planner (docx / pdf / текст).

Gemini получает документ и списки допустимых значений из
config/subject_frameworks.yaml и config/taxonomy.yaml и возвращает поля
формы. Всё, что выбирается из списков (key concept, related concepts,
критерии, ATL, learner profile), после ответа модели сверяется со
справочниками: значение, которого нет в списке, отбрасывается, а не
попадает в форму — модель не может «придумать» новый key concept.

Учитель всегда видит результат в форме и может поправить его до запуска
анализа.
"""

from __future__ import annotations

import io
import json
import re

from google.genai import types

import llm_analysis as la


class PlannerError(Exception):
    """Понятная пользователю ошибка (документ пустой, не похож на план и т.п.)."""


def _docx_text(data: bytes) -> str:
    from docx import Document  # python-docx, приходит вместе с docxtpl

    doc = Document(io.BytesIO(data))
    parts: list[str] = [p.text for p in doc.paragraphs if p.text.strip()]
    # Unit planner почти всегда — таблицы; читаем их построчно, без повторов
    # объединённых ячеек.
    for table in doc.tables:
        for row in table.rows:
            cells: list[str] = []
            for cell in row.cells:
                t = cell.text.strip()
                if t and (not cells or cells[-1] != t):
                    cells.append(t)
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Годовой план: несколько юнитов в одном документе
# ---------------------------------------------------------------------------

# Шапка каждого юнита в стандартном MYP unit planner: «Unit title 2 Culture and
# Lifestyle … MYP year 3». Номер после «Unit title» есть не всегда.
_UNIT_HEAD = re.compile(r"unit\s+title\s*[:№#]?\s*(\d{1,2})?\b", re.IGNORECASE)
_TITLE_END = re.compile(r"\b(MYP\s+year|Unit\s+duration|Teacher\(s\)|Subject\s+group|Grade\b)", re.IGNORECASE)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _find_heads(text: str) -> list[dict]:
    """Начала юнитов в нормализованном тексте: [{number, title, pos}]."""
    heads: list[dict] = []
    for m in _UNIT_HEAD.finditer(text):
        rest = text[m.end(): m.end() + 300].lstrip(" :|-–")
        end = _TITLE_END.search(rest)
        title = rest[: end.start() if end else 120].strip(" |:-–")
        heads.append({"number": int(m.group(1)) if m.group(1) else None, "title": title[:120], "pos": m.start()})
    for i, h in enumerate(heads, 1):  # нет номера в документе — нумеруем по порядку
        if h["number"] is None:
            h["number"] = i
    return heads


def _pdf_pages(data: bytes) -> list[str]:
    from pypdf import PdfReader

    try:
        return [_norm(p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages]
    except Exception:  # noqa: BLE001 - битый/зашифрованный PDF: пусть Gemini читает целиком
        return []


def _pdf_subset(data: bytes, first: int, last: int) -> bytes:
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter()
    for i in range(first, last + 1):
        writer.add_page(reader.pages[i])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _split(source: dict) -> list[dict]:
    """Разрезает документ на юниты. Каждый элемент: number, title и либо
    text (кусок текста юнита), либо pdf (байты PDF только со страницами юнита)."""
    if "text" in source or source.get("ext") != ".pdf":
        if "text" in source:
            raw = source["text"]
        elif source.get("ext") == ".docx":
            raw = _docx_text(source["bytes"])
        else:
            raw = source["bytes"].decode("utf-8", errors="ignore")
        text = _norm(raw)
        heads = _find_heads(text)
        if len(heads) < 2:
            return []
        out = []
        for i, h in enumerate(heads):
            # Всё до первой шапки (имя учителя, предмет) относится к первому юниту.
            start = 0 if i == 0 else h["pos"]
            end = heads[i + 1]["pos"] if i + 1 < len(heads) else len(text)
            out.append({"number": h["number"], "title": h["title"], "text": text[start:end]})
        return out

    pages = _pdf_pages(source["bytes"])
    starts: list[dict] = []
    for idx, page in enumerate(pages):
        for h in _find_heads(page):
            starts.append({**h, "page": idx})
    if len(starts) < 2:
        return []
    for i, h in enumerate(starts, 1):
        h["number"] = h["number"] or i
    out = []
    for i, h in enumerate(starts):
        first = 0 if i == 0 else h["page"]
        # Следующий юнит начинается с новой страницы почти всегда; если на той же
        # странице, что и конец текущего, страница уйдёт в оба куска — не страшно.
        last = (starts[i + 1]["page"] - (0 if starts[i + 1]["pos"] > 200 else 1)) if i + 1 < len(starts) else len(pages) - 1
        last = max(last, first)
        out.append({"number": h["number"], "title": h["title"], "pdf": _pdf_subset(source["bytes"], first, last),
                    "pages": (first + 1, last + 1)})
    return out


def _pick_unit(units: list[dict], unit: str) -> dict | None:
    u = (unit or "").strip()
    if not u:
        return None
    m = re.fullmatch(r"(?:unit\s*)?(\d{1,2})", u, flags=re.IGNORECASE)
    if m:
        n = int(m.group(1))
        return next((x for x in units if x["number"] == n), None)
    low = u.lower()
    return next((x for x in units if low in x["title"].lower()), None)


def _match(value: str, allowed: list[str]) -> str | None:
    v = (value or "").strip().lower()
    if not v:
        return None
    for a in allowed:
        if a.lower() == v:
            return a
    for a in allowed:  # «Systems (key concept)» → «Systems»
        if a.lower() in v or v in a.lower():
            return a
    return None


def _match_many(values, allowed: list[str]) -> list[str]:
    if isinstance(values, str):
        values = [x for x in values.replace(";", ",").split(",")]
    out: list[str] = []
    for v in values or []:
        m = _match(str(v), allowed)
        if m and m not in out:
            out.append(m)
    return out


def _criteria_codes(values, codes: list[str]) -> list[str]:
    if isinstance(values, str):
        values = values.replace(";", ",").split(",")
    out: list[str] = []
    for v in values or []:
        m = re.search(r"(?:criterion\s*)?\b([A-Da-d])\b", str(v).strip(), flags=re.IGNORECASE)
        code = m.group(1).upper() if m else ""
        if code in codes and code not in out:
            out.append(code)
    return sorted(out)


def extract_planner(
    source: dict, frameworks: dict, taxonomy: dict, subject_key: str | None, unit: str | None = None
) -> dict:
    """Возвращает {"fields": {...}, "unit": {...} | None, "units": [...]}.

    Если в документе несколько юнитов и учитель не выбрал юнит, Gemini не
    вызывается: возвращается {"needs_unit": True, "units": [...]}, чтобы
    интерфейс показал выбор."""
    units = _split(source)
    unit = (unit or "").strip()
    chosen = None
    unit_note = ""
    if units:
        listing = [{"number": u["number"], "title": u["title"]} for u in units]
        if not unit:
            return {"needs_unit": True, "units": listing}
        chosen = _pick_unit(units, unit)
        if chosen is None:
            names = "; ".join(f"Unit {u['number']}: {u['title']}" for u in units)
            raise PlannerError(f"В документе нет юнита «{unit}». Найдены: {names}.")
        source = {"text": chosen["text"]} if "text" in chosen else {"bytes": chosen["pdf"], "ext": ".pdf"}
        unit_note = (
            f"\nВАЖНО: это кусок годового плана с юнитом Unit {chosen['number']} «{chosen['title']}». "
            "На первой и последней странице могут оказаться хвосты соседних юнитов — бери данные только из этого юнита."
        )
    elif unit:
        # Шапки юнитов не нашлись (скан, нестандартный шаблон) — просим модель
        # саму найти нужный юнит и игнорировать остальные.
        unit_note = (
            f"\nВАЖНО: в документе может быть несколько юнитов (годовой план). Учитель выбрал юнит «{unit}» "
            "(номер или название). Бери данные ТОЛЬКО из этого юнита, остальные юниты игнорируй. "
            "Если такого юнита в документе нет, верни is_planner = false."
        )
    fields = _extract_fields(source, frameworks, taxonomy, subject_key, unit_note)
    return {
        "fields": fields,
        "unit": {"number": chosen["number"], "title": chosen["title"]} if chosen else None,
        "units": [{"number": u["number"], "title": u["title"]} for u in units],
    }


def _extract_fields(source: dict, frameworks: dict, taxonomy: dict, subject_key: str | None, unit_note: str) -> dict:
    subjects = frameworks["subjects"]
    atl_labels = [c["label"] for c in taxonomy["atl_skill_clusters"].values()]

    subjects_text = "\n".join(
        f"- {key}: {s['label']}; criteria: "
        + ", ".join(f"{c['code']} {c['label']}" for c in s["assessment_criteria"])
        + (f"; related concepts: {', '.join(s['related_concepts'])}" if s["related_concepts"] else "")
        for key, s in subjects.items()
    )

    system_prompt = f"""Ты помогаешь учителю IB MYP перенести unit planner в форму анализа урока.
Тебе дан документ (unit planner или план урока). Извлеки поля ниже. Бери
формулировки из документа как есть (на языке документа), не сочиняй.
Если поля в документе нет — верни пустую строку или пустой список.

Допустимые значения:
- subject_key — один из ключей:
{subjects_text}
- key_concept — один из: {', '.join(frameworks['key_concepts'])}
- global_context — один из: {', '.join(frameworks['global_contexts'])}
- related_concepts — из списка related concepts выбранного предмета
- assessment_criteria — буквы критериев выбранного предмета, например ["A", "C"]
- atl_clusters — из: {', '.join(atl_labels)}
- learner_profile — из: {', '.join(frameworks['learner_profile_attributes'])}
{f'Учитель уже выбрал предмет: {subject_key}. Используй его, если документ явно не говорит о другом.' if subject_key else ''}

Верни ТОЛЬКО валидный JSON без markdown:
{{"is_planner": true, "lesson_title": "", "subject": "название курса, например Biology", "grade": "класс или MYP year", "subject_key": "", "key_concept": "", "global_context": "", "related_concepts": [], "statement_of_inquiry": "", "inquiry_questions": "Factual: ...\\nConceptual: ...\\nDebatable: ...", "learning_objectives": "", "assessment_criteria": [], "atl_clusters": [], "atl_detail": "конкретные ATL-навыки из документа одной строкой", "learner_profile": [], "learning_experiences": "кратко, что делают ученики"}}

is_planner = false, если документ явно не является планом юнита или урока.{unit_note}"""

    if "text" in source:
        contents: list = ["Документ:\n\n" + source["text"]]
    elif source["ext"] == ".docx":
        text = _docx_text(source["bytes"])
        if not text.strip():
            raise PlannerError("В документе не найден текст.")
        contents = ["Документ:\n\n" + text[:60000]]
    elif source["ext"] == ".pdf":
        contents = [types.Part.from_bytes(data=source["bytes"], mime_type="application/pdf"), "Это unit planner." + unit_note]
    else:
        contents = ["Документ:\n\n" + source["bytes"].decode("utf-8", errors="ignore")[:60000]]

    client = la._get_client()
    response = client.models.generate_content(
        model=la.MODEL,
        contents=contents,
        config=types.GenerateContentConfig(system_instruction=system_prompt, response_mime_type="application/json"),
    )
    try:
        raw = json.loads((response.text or "").strip().strip("`").removeprefix("json").strip())
    except json.JSONDecodeError as e:
        raise PlannerError("Не удалось разобрать документ. Попробуйте ещё раз или вставьте текст плана вручную.") from e
    if not isinstance(raw, dict):
        raise PlannerError("Не удалось разобрать документ.")
    if raw.get("is_planner") is False:
        if unit_note:
            raise PlannerError("Не удалось найти выбранный юнит в документе. Проверьте номер или название юнита.")
        raise PlannerError("Документ не похож на unit planner. Проверьте, что прикреплён нужный файл.")

    key = raw.get("subject_key") if raw.get("subject_key") in subjects else (subject_key if subject_key in subjects else None)
    subj = subjects.get(key, {}) if key else {}
    codes = [c["code"] for c in subj.get("assessment_criteria", [])]

    def text_field(name: str) -> str:
        v = raw.get(name, "")
        return "\n".join(map(str, v)) if isinstance(v, list) else str(v or "").strip()

    return {
        "lesson_title": text_field("lesson_title"),
        "subject": text_field("subject"),
        "grade": text_field("grade"),
        "subject_key": key or "",
        "key_concept": _match(text_field("key_concept"), frameworks["key_concepts"]) or "",
        "global_context": _match(text_field("global_context"), frameworks["global_contexts"]) or "",
        "related_concepts": _match_many(raw.get("related_concepts"), subj.get("related_concepts", [])),
        "statement_of_inquiry": text_field("statement_of_inquiry"),
        "inquiry_questions": text_field("inquiry_questions"),
        "learning_objectives": text_field("learning_objectives"),
        "assessment_criteria": _criteria_codes(raw.get("assessment_criteria"), codes),
        "atl_clusters": _match_many(raw.get("atl_clusters"), atl_labels),
        "atl_detail": text_field("atl_detail"),
        "learner_profile": _match_many(raw.get("learner_profile"), frameworks["learner_profile_attributes"]),
        "learning_experiences": text_field("learning_experiences"),
    }
