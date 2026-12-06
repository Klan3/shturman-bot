"""Выгрузка пояснительной записки в .docx по ГОСТ 7.32-2017.

Структура документа:
  Титульный лист → Содержание → Введение →
  1 Анализ предметной области и аналогов (1.1–1.3, Таблица 1) →
  2 Проектирование и реализация продукта (2.1–2.4, Таблица 2) →
  3 Ожидаемые результаты и проверка →
  Заключение → Список использованных источников →
  Приложение А (Чек-лист по проекту) → Приложение Б (Карта готовности по критериям).

Параметры оформления по ГОСТ 7.32-2017 (раздел 6):
  А4 (210×297 мм), поля: левое 30 мм, правое 15 мм, верхнее и нижнее 20 мм;
  Times New Roman 14 пт (в таблицах 12 пт), цвет чёрный, интервал 1,5,
  абзацный отступ 1,25 см, выравнивание по ширине, язык ru-RU, нумерация страниц
  снизу по центру со второй страницы.
"""
from __future__ import annotations

from datetime import date
from io import BytesIO
import math
import re

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

from . import checks, topics
from .composer import Draft
from .steps import STEPS

FONT = "Times New Roman"
BLACK = RGBColor(0, 0, 0)
TEXT_WIDTH_CM = 16.5  # 21.0 - 3.0 (левое) - 1.5 (правое)
DOC_LANG = "ru-RU"

# Удаляем управляющие XML-символы, невидимые маркеры и эмодзи: в документе по ГОСТ нужен чистый текст
_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u200c\u2060\ufeff]")
_EMOJI = re.compile(
    r"[0-9#*]\uFE0F?\u20E3"                                                # keycap-эмодзи: 0️⃣–9️⃣, #️⃣, *️⃣
    r"|(?:[\u00A9\u00AE\u2122\u24C2\u3030\u303D\u3297\u3299]\uFE0F)"        # ©️, ®️, ™️ и др. в emoji-виде
    r"|["
    r"\U0001F000-\U0001FAFF"
    r"\U000E0020-\U000E007F"
    r"\u203C\u2049"
    r"\u2139"
    r"\u2194-\u2199\u21A9-\u21AA"
    r"\u231A\u231B\u2328\u23CF"
    r"\u23E9-\u23FA"
    r"\u25AA\u25AB\u25B6\u25C0\u25FB-\u25FE"
    r"\u2600-\u27BF"
    r"\u2B05-\u2B55"
    r"\uFE00-\uFE0F"
    r"\u200D"
    r"\u20E3"
    r"]+",
    flags=re.UNICODE,
)
_HSPACE = re.compile(r"[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+")
_HAS_WORD = re.compile(r"[^\W_]", flags=re.UNICODE)
_BULLET_PREFIX = re.compile(r"^(?:\s*(?:[-–—](?=\s|$)|[•*▪▫●○◦‣⁃]|\d+[.)](?!\d)))+\s*")


def _sanitize_run(text: str) -> str:
    """Убирает недопустимые XML-символы, невидимые маркеры и эмодзи, сохраняя пробелы на стыке фрагментов."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = _XML_BAD.sub("", t)
    t = _EMOJI.sub("", t)
    return t


def _clean_doc_text(text: str) -> str:
    t = _sanitize_run(text)
    t = _HSPACE.sub(" ", t)
    t = re.sub(r" *\n *", "\n", t)
    # Убираем артефакты пробелов и пустых разделителей после удаления эмодзи внутри кавычек, скобок и списков
    t = re.sub(r"«\s+", "«", t)
    t = re.sub(r"\s+»", "»", t)
    t = re.sub(r"\(\s+", "(", t)
    t = re.sub(r"\s+\)", ")", t)
    t = re.sub(r"\s+([;,])", r"\1", t)
    t = re.sub(r";(?:\s*;)+", ";", t)
    t = re.sub(r":\s*;\s*", ": ", t)
    t = re.sub(r"\s*«»\s*", " ", t)
    t = re.sub(r"(?<!\w)\s*\(\)\s*", " ", t)
    t = re.sub(r"\s+([.,;])", r"\1", t)
    t = re.sub(r";\s*\.", ".", t)
    t = re.sub(r":\s*\.", ".", t)
    t = _HSPACE.sub(" ", t)
    return t.strip()


def _clean_field(text: str) -> str:
    """Очищает текстовое поле; значения без букв и цифр (одни знаки препинания/прочерки) считаются пустыми."""
    cleaned = _clean_doc_text(text)
    return cleaned if _HAS_WORD.search(cleaned) else ""


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else ""


def _lower_first(text: str) -> str:
    """Первая буква строчная, кроме аббревиатур («IT», «VR», «API») и языков вроде «C++», «C#»."""
    if len(text) > 1 and text[0].isupper() and not text[1].isupper() and text[1] not in "+#":
        return text[0].lower() + text[1:]
    return text


def _ensure_period(text: str) -> str:
    t = _clean_doc_text(text)
    if not t or t == "—":
        return t or "—"
    return t if t[-1] in ".!?…" else t + "."


def _plural_works_acc(n: int) -> str:
    """Склонение слова «работа» в винительном падеже: 1 работу, 2 работы, 5 работ."""
    if 11 <= n % 100 <= 14:
        return "работ"
    last = n % 10
    if last == 1:
        return "работу"
    if 2 <= last <= 4:
        return "работы"
    return "работ"


def _set_font_family(rpr, name: str = FONT) -> None:
    rfonts = rpr.get_or_add_rFonts()
    # Удаляем theme-атрибуты шаблона Word: иначе Word показывает Calibri поверх Times New Roman
    for theme_attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        key = qn(theme_attr)
        if key in rfonts.attrib:
            del rfonts.attrib[key]
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), name)


def _set_lang(rpr, lang: str = DOC_LANG) -> None:
    lang_el = rpr.find(qn("w:lang"))
    if lang_el is None:
        lang_el = OxmlElement("w:lang")
        rpr.append(lang_el)
    lang_el.set(qn("w:val"), lang)
    lang_el.set(qn("w:eastAsia"), lang)


def _set_size_cs(rpr, size_pt: int) -> None:
    sz_cs = rpr.find(qn("w:szCs"))
    if sz_cs is None:
        sz_cs = OxmlElement("w:szCs")
        rpr.append(sz_cs)
    sz_cs.set(qn("w:val"), str(size_pt * 2))


def _style_font(style, size_pt: int, *, bold: bool = False) -> None:
    style.font.name = FONT
    style.font.size = Pt(size_pt)
    style.font.bold = bold
    style.font.color.rgb = BLACK
    rpr = style.element.get_or_add_rPr()
    _set_font_family(rpr)
    _set_size_cs(rpr, size_pt)
    _set_lang(rpr)
    color = rpr.find(qn("w:color"))
    if color is not None:
        for attr in ("w:themeColor", "w:themeShade", "w:themeTint"):
            key = qn(attr)
            if key in color.attrib:
                del color.attrib[key]


def _setup(doc: Document) -> None:
    # Настраиваем docDefaults в styles.xml: язык ru-RU и Times New Roman 14 пт по умолчанию
    doc_defaults = doc.styles.element.find(qn("w:docDefaults"))
    if doc_defaults is not None:
        rpr_def = doc_defaults.find(qn("w:rPrDefault"))
        if rpr_def is not None:
            rpr = rpr_def.find(qn("w:rPr"))
            if rpr is not None:
                _set_font_family(rpr)
                _set_lang(rpr)
                for tag in ("w:sz", "w:szCs"):
                    el = rpr.find(qn(tag))
                    if el is None:
                        el = OxmlElement(tag)
                        rpr.append(el)
                    el.set(qn("w:val"), "28")

    normal = doc.styles["Normal"]
    _style_font(normal, 14)
    pf = normal.paragraph_format
    pf.line_spacing = 1.5
    pf.space_after = Pt(0)
    pf.space_before = Pt(0)

    # Встроенные стили заголовков для области навигации и автооглавления Word
    h1 = doc.styles["Heading 1"]
    _style_font(h1, 14, bold=True)
    h1.paragraph_format.line_spacing = 1.5
    h1.paragraph_format.space_before = Pt(0)
    h1.paragraph_format.space_after = Pt(12)
    h1.paragraph_format.first_line_indent = Cm(0)
    h1.paragraph_format.keep_with_next = True

    h2 = doc.styles["Heading 2"]
    _style_font(h2, 14, bold=True)
    h2.paragraph_format.line_spacing = 1.5
    h2.paragraph_format.space_before = Pt(12)
    h2.paragraph_format.space_after = Pt(6)
    h2.paragraph_format.first_line_indent = Cm(1.25)
    h2.paragraph_format.keep_with_next = True

    for linked_name in ("Heading 1 Char", "Heading 2 Char"):
        if linked_name in doc.styles:
            _style_font(doc.styles[linked_name], 14, bold=True)

    # Предлагать Word обновить автооглавление и номера страниц при открытии документа
    settings_el = doc.settings.element
    if settings_el.find(qn("w:updateFields")) is None:
        upd = OxmlElement("w:updateFields")
        upd.set(qn("w:val"), "true")
        settings_el.append(upd)

    # Поля по ГОСТ 7.32-2017 п. 6.1.2: левое 30 мм, правое 15 мм, верхнее/нижнее 20 мм
    for section in doc.sections:
        section.page_height, section.page_width = Cm(29.7), Cm(21.0)
        section.left_margin = Cm(3.0)
        section.right_margin = Cm(1.5)
        section.top_margin = Cm(2.0)
        section.bottom_margin = Cm(2.0)
        section.different_first_page_header_footer = True
        _page_number(section.footer.paragraphs[0])


def _add_field_run(paragraph, kind: str, instr: str | None = None, *, size: int = 12) -> None:
    """Отдельный run для элемента сложного поля OOXML (begin / instr / separate / end)."""
    run = paragraph.add_run()
    run.font.name = FONT
    run.font.size = Pt(size)
    run.font.color.rgb = BLACK
    rpr = run._r.get_or_add_rPr()
    _set_font_family(rpr)
    _set_size_cs(rpr, size)
    _set_lang(rpr)
    if kind == "instr":
        el = OxmlElement("w:instrText")
        el.set(qn("xml:space"), "preserve")
        el.text = instr or ""
    else:
        el = OxmlElement("w:fldChar")
        el.set(qn("w:fldCharType"), kind)
    run._r.append(el)


def _page_number(paragraph) -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.first_line_indent = Cm(0)
    paragraph.paragraph_format.space_before = Pt(0)
    paragraph.paragraph_format.space_after = Pt(0)
    paragraph.paragraph_format.line_spacing = 1.0
    _add_field_run(paragraph, "begin", size=12)
    _add_field_run(paragraph, "instr", " PAGE ", size=12)
    _add_field_run(paragraph, "separate", size=12)
    _add_field_run(paragraph, "end", size=12)


def _add_run(par, text: str, *, bold: bool = False, italic: bool = False, size: int | None = None):
    run = par.add_run(_sanitize_run(text))
    run.bold, run.italic = bold, italic
    run.font.name = FONT
    run.font.color.rgb = BLACK
    rpr = run._r.get_or_add_rPr()
    if size:
        run.font.size = Pt(size)
        _set_size_cs(rpr, size)
    _set_font_family(rpr)
    _set_lang(rpr)
    return run


def _p(doc, text: str = "", *, bold: bool = False, italic: bool = False, align=WD_ALIGN_PARAGRAPH.JUSTIFY,
       indent: bool = True, size: int | None = None, before: int = 0, after: int = 0,
       keep_with_next: bool = False, spacing: float = 1.5, page_break: bool = False):
    par = doc.add_paragraph()
    par.alignment = align
    pf = par.paragraph_format
    pf.first_line_indent = Cm(1.25) if indent else Cm(0)
    pf.space_before = Pt(before)
    pf.space_after = Pt(after)
    pf.line_spacing = spacing
    pf.keep_with_next = keep_with_next
    if page_break:
        pf.page_break_before = True
    if text:
        _add_run(par, text, bold=bold, italic=italic, size=size)
    return par


def _p_source(doc, text: str, *, suggested: bool = False, spacing: float = 1.5) -> None:
    par = _p(doc, text or "—", spacing=spacing)
    if suggested and text and text != "—":
        _add_run(par, "  [вариант бота]", italic=True, size=11)


def _labeled(doc, label: str, text: str, *, suggested: bool = False,
             before: int = 0, after: int = 0, spacing: float = 1.5) -> None:
    par = _p(doc, before=before, after=after, spacing=spacing)
    _add_run(par, label, bold=True)
    _add_run(par, text)
    if suggested and text and text != "—":
        _add_run(par, "  [вариант бота]", italic=True, size=11)


def _structural_heading(doc, text: str, *, in_toc: bool = True, page_break: bool = True) -> None:
    """Структурный элемент по ГОСТ 7.32-2017: заглавными буквами, по центру, полужирный, без точки."""
    par = doc.add_paragraph(style="Heading 1" if in_toc else "Normal")
    par.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pf = par.paragraph_format
    pf.first_line_indent = Cm(0)
    pf.space_before = Pt(0)
    pf.space_after = Pt(12)
    pf.keep_with_next = True
    if page_break:
        pf.page_break_before = True
    _add_run(par, text.upper().rstrip("."), bold=True, size=14)


def _section_heading(doc, number: str, text: str, *, page_break: bool = True) -> None:
    """Заголовок раздела по ГОСТ 7.32-2017 п. 6.2: без точки после номера и в конце."""
    par = doc.add_paragraph(style="Heading 1")
    par.alignment = WD_ALIGN_PARAGRAPH.LEFT
    pf = par.paragraph_format
    pf.first_line_indent = Cm(1.25)
    pf.space_before = Pt(0)
    pf.space_after = Pt(12)
    pf.keep_with_next = True
    if page_break:
        pf.page_break_before = True
    _add_run(par, f"{number} {text.upper().rstrip('.')}", bold=True, size=14)


def _subsection_heading(doc, number: str, text: str) -> None:
    """Заголовок подраздела по ГОСТ 7.32-2017 п. 6.2: с абзацного отступа, без точки."""
    par = doc.add_paragraph(style="Heading 2")
    par.alignment = WD_ALIGN_PARAGRAPH.LEFT
    pf = par.paragraph_format
    pf.first_line_indent = Cm(1.25)
    pf.space_before = Pt(12)
    pf.space_after = Pt(6)
    pf.keep_with_next = True
    _add_run(par, f"{number} {text.rstrip('.')}", bold=True, size=14)


def _appendix_heading(doc, letter: str, title: str, kind: str = "справочное", *, page_break: bool = True) -> None:
    """Приложение по ГОСТ 7.32-2017 п. 6.13."""
    par = doc.add_paragraph(style="Heading 1")
    par.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pf = par.paragraph_format
    pf.first_line_indent = Cm(0)
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)
    pf.keep_with_next = True
    if page_break:
        pf.page_break_before = True
    _add_run(par, f"ПРИЛОЖЕНИЕ {letter}", bold=True, size=14)
    _p(doc, f"({kind})", align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, after=6, keep_with_next=True)
    _p(doc, title.rstrip("."), bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, indent=False, after=12,
       keep_with_next=True)


def _add_toc_field(doc, entries: list[tuple[str, int]]) -> None:
    """Поле автооглавления Word (TOC 1–2 уровня) с готовым списком разделов для предпросмотра."""
    left = WD_ALIGN_PARAGRAPH.LEFT
    for idx, (title_line, level) in enumerate(entries):
        par = _p(doc, align=left, indent=False, spacing=1.3)
        if level:
            par.paragraph_format.left_indent = Cm(0.75)
        if idx == 0:
            _add_field_run(par, "begin", size=14)
            _add_field_run(par, "instr", ' TOC \\o "1-2" \\h \\z \\u ', size=14)
            _add_field_run(par, "separate", size=14)
        _add_run(par, title_line, size=14)
        if idx == len(entries) - 1:
            _add_field_run(par, "end", size=14)


def _set_table_borders_and_width(table, total_cm: float) -> None:
    tbl_pr = table._tbl.tblPr
    total_dxa = int(round(total_cm * 566.929))
    tbl_w = tbl_pr.find(qn("w:tblW"))
    if tbl_w is None:
        tbl_w = OxmlElement("w:tblW")
        tbl_pr.insert(0, tbl_w)
    tbl_w.set(qn("w:w"), str(total_dxa))
    tbl_w.set(qn("w:type"), "dxa")

    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '</w:tblBorders>'
    )
    tbl_pr.append(borders)
    margins = parse_xml(
        f'<w:tblCellMar {nsdecls("w")}>'
        '<w:top w:w="60" w:type="dxa"/>'
        '<w:left w:w="100" w:type="dxa"/>'
        '<w:bottom w:w="60" w:type="dxa"/>'
        '<w:right w:w="100" w:type="dxa"/>'
        '</w:tblCellMar>'
    )
    tbl_pr.append(margins)


def _gost_table(doc, caption: str, headers: list[str], rows_data: list[list[str]],
                widths_cm: list[float]) -> None:
    """Таблица по ГОСТ 7.32-2017 п. 6.7: подпись над таблицей слева без точки, 12 пт, чёрные границы."""
    _p(doc, caption.rstrip("."), align=WD_ALIGN_PARAGRAPH.LEFT, indent=False, before=8, after=4,
       keep_with_next=True)
    table = doc.add_table(rows=1 + len(rows_data), cols=len(headers))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    _set_table_borders_and_width(table, sum(widths_cm))
    for col, width in zip(table.columns, widths_cm):
        col.width = Cm(width)

    def fill_row(row_obj, values: list[str], *, is_header: bool = False) -> None:
        tr_pr = row_obj._tr.get_or_add_trPr()
        tr_pr.append(OxmlElement("w:cantSplit"))
        if is_header:
            tr_pr.append(OxmlElement("w:tblHeader"))
        for idx, (cell, val, width) in enumerate(zip(row_obj.cells, values, widths_cm)):
            cell.width = Cm(width)
            par = cell.paragraphs[0]
            par.alignment = WD_ALIGN_PARAGRAPH.CENTER if (is_header or idx == 0 and width <= 1.5) else WD_ALIGN_PARAGRAPH.LEFT
            pf = par.paragraph_format
            pf.first_line_indent = Cm(0)
            pf.space_before = Pt(0)
            pf.space_after = Pt(0)
            pf.line_spacing = 1.15
            _add_run(par, val, bold=is_header, size=12)

    fill_row(table.rows[0], headers, is_header=True)
    for r_idx, r_vals in enumerate(rows_data, start=1):
        fill_row(table.rows[r_idx], r_vals)
    _p(doc, "", indent=False, after=6, spacing=1.0)


def _split_list_items(text: str) -> list[str]:
    if not text:
        return []
    items: list[str] = []
    for raw in re.split(r";|\n", text):
        cleaned = _clean_doc_text(raw)
        cleaned = _BULLET_PREFIX.sub("", cleaned).strip(" .,;:!?\t")
        if len(cleaned) >= 2 and _HAS_WORD.search(cleaned):
            items.append(cleaned)
    return items


def _parse_alternatives(text: str) -> list[list[str]]:
    """Разбирает ответ о существующих способах на строки для сравнительной таблицы."""
    items = _split_list_items(text)
    if len(items) == 1 and len(re.findall(r"\s+[—–-]\s+", items[0])) >= 2:
        # поддержка записи через запятую: «Дневник — неудобно, чат — теряется»
        comma_parts = [p.strip(" .,;:\t") for p in re.split(r",\s+(?=[^,]+?\s+[—–-]\s+)", items[0]) if p.strip()]
        if len(comma_parts) >= 2:
            items = comma_parts

    rows: list[list[str]] = []
    for item in items:
        name = flaw = ""
        if re.search(r"\s+[—–-]\s+|:\s+", item):
            parts = re.split(r"\s+[—–-]\s+|:\s+", item, maxsplit=1)
            name = parts[0]
            flaw = parts[1] if len(parts) > 1 else ""
        else:
            paren = re.match(r"^(.+?)\s*\(([^()]{3,})\)\s*$", item)
            if paren:
                name, flaw = paren.group(1), paren.group(2)
            else:
                contrast = re.split(r",\s+(?:но|однако|при\s+этом)\s+", item, maxsplit=1, flags=re.I)
                name = contrast[0]
                flaw = contrast[1] if len(contrast) > 1 else ""
        name = _clean_doc_text(name).strip(" .,:;—–-")
        flaw = _clean_doc_text(flaw).strip(" .,:;—–-")
        if not _HAS_WORD.search(flaw):
            flaw = "Уточнить ограничения"
        if _HAS_WORD.search(name):
            rows.append([_cap(name), _cap(flaw), "Уточнить преимущество проекта"])
    if not rows:
        rows = [
            ["Существующий способ 1", "Указать ограничения", "Показать отличие проекта"],
            ["Существующий способ 2", "Указать ограничения", "Показать отличие проекта"],
        ]
    return rows


def _status_ru(status: str) -> str:
    return {"ok": "Раскрыто", "improve": "Уточнить", "missing": "Не заполнено"}.get(status, status)


def _format_grade(grade: str | None) -> str:
    clean = _clean_field(grade or "")
    return re.sub(r"\s+класс(?:а|е|ы|у|ом)?$", "", clean, flags=re.I).strip()


def _title_page_gaps(school_text: str, title_text: str, has_format: bool,
                     names: list[str], has_grade: bool, consultant_text: str) -> tuple[int, int, int]:
    """Распределяет пустые строки на титульном листе так, чтобы он всегда помещался на стр. 1."""
    school_lines = max(1, math.ceil(len(school_text) / 50))
    title_lines = max(1, math.ceil(len(title_text) / 32))
    format_lines = 1 if has_format else 0
    authors_lines = 1 + (1 if has_grade else 0) + sum(max(1, math.ceil(len(n) / 40)) for n in names)
    consultant_lines = 1 + max(1, math.ceil(len(consultant_text) / 40))
    fixed_lines = 2  # «ПОЯСНИТЕЛЬНАЯ ЗАПИСКА К ПРОЕКТУ» + «Город, Год»
    used = school_lines + title_lines + format_lines + authors_lines + consultant_lines + fixed_lines
    slack = max(3, 24 - used)  # лист А4 (14 пт, 1,5 интервала) вмещает ~29 строк → запас ≥ 5 строк
    gap1 = max(1, min(5, slack // 3))
    gap2 = max(1, min(5, (slack - gap1) // 2))
    gap3 = max(1, slack - gap1 - gap2)
    return gap1, gap2, gap3


def build_docx(*, draft: Draft, answers: dict[str, str], sources: dict[str, str], team: list[str],
               consultant: str | None = None, school: str | None = None, grade: str | None = None,
               city: str = "Москва", year: int | None = None) -> bytes:
    """Пояснительная записка по ГОСТ 7.32-2017. Личные данные необязательны: пустое остаётся линией."""
    doc = Document()
    _setup(doc)
    center, right, left = WD_ALIGN_PARAGRAPH.CENTER, WD_ALIGN_PARAGRAPH.RIGHT, WD_ALIGN_PARAGRAPH.LEFT
    year = year or date.today().year
    blank = "_" * 28
    ans = {k: _clean_field(v) for k, v in (answers or {}).items()}
    src = sources or {}
    clean_format = _clean_field(draft.format_label)
    clean_title = _clean_field(draft.title)
    clean_relevance = [p for p in (_clean_field(x) for x in draft.relevance) if p]
    clean_goal = _clean_field(draft.goal)
    clean_tasks = [t for t in (_clean_field(x) for x in draft.tasks) if t]
    clean_result = _clean_field(draft.result)
    clean_timeline = _clean_field(draft.timeline)
    clean_keywords = [k for k in (_clean_field(x) for x in draft.keywords) if k]
    clean_school = _clean_field(school or "") or "Образовательная организация"
    clean_consultant = _clean_field(consultant or "") or blank
    clean_grade = _format_grade(grade)
    clean_city = _clean_field(city) or "Москва"
    names = [c for c in (_clean_field(n) for n in (team or [])) if c] or [blank]
    title_display = f"«{clean_title.upper()}»" if clean_title else "«" + "_" * 20 + "»"
    app_a_title = "Чек-лист по проекту"
    app_b_title = "Карта готовности по критериям «Инженеров будущего»"

    # ==========================================================
    # 1. ТИТУЛЬНЫЙ ЛИСТ (стр. 1, номер страницы не ставится)
    # ==========================================================
    gap1, gap2, gap3 = _title_page_gaps(
        clean_school, title_display, bool(clean_format), names, bool(clean_grade), clean_consultant
    )
    _p(doc, clean_school, align=center, indent=False)
    for _ in range(gap1):
        _p(doc, indent=False)
    _p(doc, "ПОЯСНИТЕЛЬНАЯ ЗАПИСКА К ПРОЕКТУ", align=center, indent=False, after=6)
    _p(doc, title_display, bold=True, align=center, indent=False, size=16, after=6)
    if clean_format:
        _p(doc, f"Формат продукта: {clean_format}", align=center, indent=False)
    for _ in range(gap2):
        _p(doc, indent=False)
    _p(doc, "Авторы:" if len(names) > 1 else "Автор:", bold=True, align=right, indent=False)
    if clean_grade:
        _p(doc, f"ученики {clean_grade} класса" if len(names) > 1 else f"ученик(ца) {clean_grade} класса",
           align=right, indent=False)
    for name in names:
        _p(doc, name, align=right, indent=False)
    _p(doc, "Консультант:", bold=True, align=right, indent=False, before=6)
    _p(doc, clean_consultant, align=right, indent=False)
    for _ in range(gap3):
        _p(doc, indent=False)
    _p(doc, f"{clean_city}, {year}", align=center, indent=False)

    # ==========================================================
    # 2. СОДЕРЖАНИЕ (структурный элемент по ГОСТ 7.32-2017)
    # ==========================================================
    _structural_heading(doc, "Содержание", in_toc=False, page_break=True)
    toc_entries = [
        ("ВВЕДЕНИЕ", 0),
        ("1 АНАЛИЗ ПРЕДМЕТНОЙ ОБЛАСТИ И АНАЛОГОВ", 0),
        ("1.1 Описание проблемы и целевой аудитории", 1),
        ("1.2 Анализ существующих решений", 1),
        ("1.3 Исследовательская часть", 1),
        ("2 ПРОЕКТИРОВАНИЕ И РЕАЛИЗАЦИЯ ПРОДУКТА", 0),
        ("2.1 Функциональные требования", 1),
        ("2.2 Выбор и обоснование технологий", 1),
        ("2.3 Работа с данными и безопасность", 1),
        ("2.4 План и сроки реализации", 1),
        ("3 ОЖИДАЕМЫЕ РЕЗУЛЬТАТЫ И ПРОВЕРКА", 0),
        ("ЗАКЛЮЧЕНИЕ", 0),
        ("СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ", 0),
        (f"ПРИЛОЖЕНИЕ А. {app_a_title}", 0),
        (f"ПРИЛОЖЕНИЕ Б. {app_b_title}", 0),
    ]
    _add_toc_field(doc, toc_entries)
    _p(doc,
       "Примечание: оглавление оформлено автополем Word по стилям «Заголовок 1» и «Заголовок 2». "
       "После правок текста нажмите правой кнопкой по содержанию → «Обновить поле», чтобы проставить номера страниц.",
       italic=True, size=11, align=left, indent=False, before=12, spacing=1.15)

    # ==========================================================
    # 3. ВВЕДЕНИЕ (структурный элемент по ГОСТ 7.32-2017)
    # ==========================================================
    _structural_heading(doc, "Введение", page_break=True)
    for para in clean_relevance:
        _p(doc, para)
    goal_text = _ensure_period(_lower_first(clean_goal)) if clean_goal else "—"
    _labeled(doc, "Цель проекта: ", goal_text)
    _p(doc, "Задачи проекта:", bold=True, before=6, keep_with_next=True)
    for i, task in enumerate(clean_tasks, 1):
        _p(doc, f"{i}. {task}")
    _labeled(doc, "Ожидаемый результат: ", _ensure_period(clean_result) if clean_result else "—")
    if clean_timeline:
        _labeled(doc, "Срок реализации: ", _ensure_period(clean_timeline))
    if clean_keywords:
        _labeled(doc, "Ключевые слова: ", ", ".join(clean_keywords) + ".")

    # ==========================================================
    # 4. РАЗДЕЛ 1. АНАЛИЗ ПРЕДМЕТНОЙ ОБЛАСТИ И АНАЛОГОВ
    # ==========================================================
    _section_heading(doc, "1", "Анализ предметной области и аналогов", page_break=True)

    _subsection_heading(doc, "1.1", "Описание проблемы и целевой аудитории")
    _labeled(doc, "Идея проекта: ", ans.get("idea") or "—", suggested=src.get("idea") == "suggested")
    _labeled(doc, "Проблема: ", ans.get("problem") or "—", suggested=src.get("problem") == "suggested")
    _labeled(doc, "Целевая аудитория: ", ans.get("audience") or "—", suggested=src.get("audience") == "suggested")

    _subsection_heading(doc, "1.2", "Анализ существующих решений")
    _p_source(doc, ans.get("alternatives") or "—", suggested=src.get("alternatives") == "suggested")
    _p(doc, "Сравнение существующих решений приведено в таблице 1.", keep_with_next=True)
    _gost_table(
        doc,
        "Таблица 1 — Сравнение существующих решений",
        ["Существующее решение", "Особенности и недостатки", "Отличие предлагаемого проекта"],
        _parse_alternatives(ans.get("alternatives", "")),
        [4.5, 6.5, 5.5],
    )
    query_for_archive = topics.project_search_query(clean_title, ans)
    if query_for_archive:
        nov = topics.novelty_report(query_for_archive, limit=3)
        if nov["theme"] or nov["similar"]:
            parts = []
            if nov["theme"]:
                theme_name = _clean_doc_text(nov["theme"].title)
                if nov["density"] == "uncertain":
                    total_th = nov["count_2025"] + nov["count_older"]
                    parts.append(
                        f"Архив конференции «Инженеры будущего» содержит {total_th} {_plural_works_acc(total_th)} "
                        f"по направлению «{theme_name}» (часть работ 2025 года могла находиться в других секциях сборника)."
                    )
                else:
                    cnt25 = nov["count_2025"]
                    parts.append(
                        f"По архиву конференции «Инженеры будущего» направление «{theme_name}» "
                        f"включало {cnt25} {_plural_works_acc(cnt25)} в 2025 году ({nov['share_2025']}% от {nov['total_2025']} "
                        f"IT-работ сборника)."
                    )
            if nov["similar"]:
                sim_list = "; ".join(f"«{t}» ({yr})" for t, _, yr in nov["similar"])
                parts.append(f"Близкие по тематике прошлые работы для анализа отличий: {sim_list}.")
            _p(doc, " ".join(parts))

    _subsection_heading(doc, "1.3", "Исследовательская часть")
    _p_source(doc, ans.get("research") or "—", suggested=src.get("research") == "suggested")
    if clean_keywords:
        _labeled(doc, "Ключевые слова для поиска источников: ", ", ".join(clean_keywords) + ".")

    # ==========================================================
    # 5. РАЗДЕЛ 2. ПРОЕКТИРОВАНИЕ И РЕАЛИЗАЦИЯ ПРОДУКТА
    # ==========================================================
    _section_heading(doc, "2", "Проектирование и реализация продукта", page_break=True)

    _subsection_heading(doc, "2.1", "Функциональные требования")
    functions = _split_list_items(ans.get("solution", ""))
    if functions:
        par_head = _p(doc, "Основные функции первой версии продукта:", keep_with_next=True)
        if src.get("solution") == "suggested":
            _add_run(par_head, "  [вариант бота]", italic=True, size=11)
        for i, func in enumerate(functions):
            ending = "." if i == len(functions) - 1 else ";"
            _p(doc, f"— {_lower_first(func)}{ending}")
    else:
        _p(doc, "—")

    _subsection_heading(doc, "2.2", "Выбор и обоснование технологий")
    _p_source(doc, ans.get("stack") or "—", suggested=src.get("stack") == "suggested")

    _subsection_heading(doc, "2.3", "Работа с данными и безопасность")
    _p_source(doc, ans.get("data") or "—", suggested=src.get("data") == "suggested")

    _subsection_heading(doc, "2.4", "План и сроки реализации")
    _p_source(doc, ans.get("timeline") or "—", suggested=src.get("timeline") == "suggested")
    _p(doc, "План-график выполнения задач проекта представлен в таблице 2.", keep_with_next=True)
    plan_rows = [[str(i), task, "Указать срок", "В работе"] for i, task in enumerate(clean_tasks, 1)]
    if not plan_rows:
        plan_rows = [["1", "Заполнить перечень задач проекта", "—", "—"]]
    _gost_table(
        doc,
        "Таблица 2 — План-график выполнения задач проекта",
        ["№", "Этап / задача проекта", "Планируемый срок", "Статус"],
        plan_rows,
        [1.2, 9.3, 3.3, 2.7],
    )

    # ==========================================================
    # 6. РАЗДЕЛ 3. ОЖИДАЕМЫЕ РЕЗУЛЬТАТЫ И ПРОВЕРКА
    # ==========================================================
    _section_heading(doc, "3", "Ожидаемые результаты и проверка", page_break=True)
    res_text = clean_result or ans.get("result") or ""
    _labeled(doc, "Ожидаемый продукт и критерии проверки: ",
             _ensure_period(res_text) if res_text else "—",
             suggested=src.get("result") == "suggested")
    if ans.get("audience"):
        _labeled(doc, "Участники апробации (целевая аудитория): ", _ensure_period(ans["audience"]))
    _p(doc,
       "[Дополнить после апробации: описать, сколько представителей целевой аудитории протестировали продукт, "
       "какие метрики получены и какие замечания учтены.]",
       italic=True)

    # ==========================================================
    # 7. ЗАКЛЮЧЕНИЕ (структурный элемент по ГОСТ 7.32-2017)
    # ==========================================================
    _structural_heading(doc, "Заключение", page_break=True)
    _p(doc, f"В рамках проекта поставлена цель: {goal_text}")
    _p(doc, f"Ожидаемый практический результат работы: {_ensure_period(clean_result) if clean_result else '—'}")
    _p(doc,
       "[Заполнить по итогам реализации проекта: подтвердить выполнение поставленных задач и достижение цели, "
       "привести итоги проверки с целевой аудиторией и направления дальнейшего развития продукта.]",
       italic=True)

    # ==========================================================
    # 8. СПИСОК ИСПОЛЬЗОВАННЫХ ИСТОЧНИКОВ (ГОСТ Р 7.0.100-2018)
    # ==========================================================
    _structural_heading(doc, "Список использованных источников", page_break=True)
    _p(doc,
       "Источники оформляются по ГОСТ Р 7.0.100-2018 в порядке упоминания в тексте или по алфавиту. "
       "Ниже приведены шаблоны записи — замените их на реально использованные материалы:",
       italic=True, after=6)
    _p(doc, "1. Фамилия И. О. Название книги или статьи / И. О. Фамилия. — Город : Издательство, Год. — С. 1–10.")
    _p(doc, "2. Название электронного ресурса [Электронный ресурс]. — URL: https://... (дата обращения: ДД.ММ.ГГГГ).")
    if clean_keywords:
        _labeled(doc, "Ключевые слова для поиска литературы: ", ", ".join(clean_keywords) + ".")

    # ==========================================================
    # 9. ПРИЛОЖЕНИЕ А. ЧЕК-ЛИСТ ПО ПРОЕКТУ (ГОСТ 7.32-2017 п. 6.13)
    # ==========================================================
    _appendix_heading(doc, "А", app_a_title, page_break=True)
    _labeled(doc, "Команда: ", ", ".join(n for n in names if n != blank) or "—", spacing=1.15)
    _labeled(doc, "Название проекта: ", clean_title or "—", spacing=1.15)
    for step in STEPS:
        _p(doc, step.checklist, bold=True, indent=False, before=2, keep_with_next=True, spacing=1.15)
        _p_source(doc, ans.get(step.key) or "—", suggested=src.get(step.key) == "suggested", spacing=1.15)
    _labeled(doc, "Ключевые слова для поиска литературы: ", ", ".join(clean_keywords) or "—",
             before=4, spacing=1.15)

    # ==========================================================
    # 10. ПРИЛОЖЕНИЕ Б. КАРТА ГОТОВНОСТИ ПО КРИТЕРИЯМ «ИНЖЕНЕРОВ БУДУЩЕГО»
    # ==========================================================
    _appendix_heading(doc, "Б", app_b_title, page_break=True)
    student_n, suggested_n, total_n = checks.independence_summary(src, ans)
    if suggested_n == 0 and student_n > 0:
        indep_text = f"Самостоятельность заполнения: все {student_n} из {total_n} ответов подготовлены командой самостоятельно. "
    elif student_n == 0 and suggested_n == 0:
        indep_text = f"Самостоятельность заполнения: шаги пока не заполнены (0 из {total_n}). "
    else:
        indep_text = (
            f"Самостоятельность заполнения: ответы команды — {student_n} из {total_n}, "
            f"из готовых заготовок бота — {suggested_n} из {total_n}. "
        )
    _p(doc,
       indep_text + "Результаты самопроверки по критериям конференции приведены в таблице Б.1.",
       keep_with_next=True)
    report = checks.criteria_report(ans, clean_tasks)
    crit_rows = [
        [c.title, _status_ru(c.status), c.question if c.question else c.summary]
        for c in report
    ]
    _gost_table(
        doc,
        "Таблица Б.1 — Самопроверка проекта по критериям конференции",
        ["Критерий", "Статус", "Комментарий и что уточнить"],
        crit_rows,
        [4.2, 2.8, 9.5],
    )

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()
