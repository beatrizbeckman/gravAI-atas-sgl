"""
The client's own Word file as the base of the minutes ("Word próprio", contract 3.8).

Someone uploads a minutes .docx they already use. analyze() finds where each
section's content is, and fill_base() writes the generated minutes into a copy
of that same file: logo, header and footer, fonts, colours, fixed text and
signature lines stay exactly as they were; only the content under each section
and the values of fields like "Data:" change.

Two ways to say where the content goes:

- automatic: every short heading-like paragraph (Word heading style, all caps,
  or all bold) starts a section, and what is under it, up to the next heading,
  is its content. The content decides the section type: a table -> table
  (its first row gives the columns, its second row the look of every new row),
  a list -> bullets, text -> paragraph.
- markers, when the document has any: a paragraph that is only
  "{{Nome da seção}}" (or "{{Nome da seção | lista}}") is where that section
  goes; "{{Nome}}" in the first cell of a table row makes that row the model
  of a table section, with the row above as the column titles.

In both, "Data:", "Horário:", "Projeto:", "Participantes:" and "Nº:" outside the
sections get the meeting's values, and so do the placeholders {{data}},
{{horario}}, {{projeto}}, {{participantes}} and {{numero}} anywhere, headers
and footers included. A heading called "Participantes" (or "Presentes") is
filled with the participants instead of becoming a section for the LLM.

The uploaded file is kept in <SAVE_DIR>/minutes/bases/<id>.docx; requests name
it by id in custom.base_docx.
"""

import copy
import io
import os
import re
import uuid
import zipfile
from dataclasses import dataclass, field

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from gravai.config import Settings

MAX_BYTES = 5 * 1024 * 1024
ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
EMPTY_NOTE = "Nenhum item registrado."
SECTION_TYPES = ("paragraph", "bullets", "table")

# Header fields the base can show, with the words that name them.
_LABELS = {
    "data": r"data(?:\s+da\s+reuni[ãa]o)?",
    "horario": r"hor[áa]rio|hora",
    "projeto": r"projeto",
    "participantes": r"participantes|presentes",
    "numero": r"n[º°]\.?|n[úu]mero(?:\s+da\s+ata)?|ata\s+n[º°]\.?",
}
_LABEL_ALT = "|".join(f"(?P<{k}>{v})" for k, v in _LABELS.items())
# "Data: 12/11" anywhere in a paragraph (several per paragraph are fine).
LABEL_IN_TEXT = re.compile(rf"(?<!\w)(?:{_LABEL_ALT})\s*:", re.IGNORECASE)
# A table cell holding only a label ("Data" or "Data:"): its value is the next cell.
LABEL_CELL = re.compile(rf"^\s*(?:{_LABEL_ALT})\s*:?\s*$", re.IGNORECASE)
PLACEHOLDER = re.compile(r"\{\{\s*(data|hor[áa]rio|projeto|participantes|n[úu]mero)\s*\}\}", re.IGNORECASE)
MARKER = re.compile(r"^\s*\{\{\s*([^{}|]+?)\s*(?:\|\s*(lista|tabela|texto|par[áa]grafo)\s*)?\}\}\s*$", re.IGNORECASE)
PARTICIPANTS_TITLE = re.compile(r"^\s*(participantes|presentes|membros presentes)\s*:?\s*$", re.IGNORECASE)
_BULLET_PREFIX = re.compile(r"^(\s*(?:[•\-–*▪◦]|\d+[.)])\s+)")
_SIGNATURE = re.compile(r"_{4,}|^\s*assinatura", re.IGNORECASE)


class BaseDocxError(ValueError):
    """The uploaded file cannot be used as a base (not a .docx, too big, no sections found...)."""


@dataclass
class Block:
    """Where one section's content lives in the base."""

    key: str
    title: str
    type: str  # paragraph | bullets | table | participants
    model: object  # the w:p or w:tbl kept as the look of the new content
    removable: list = field(default_factory=list)  # old content taken out when filling
    columns: list[dict] | None = None
    model_row: object = None  # marker tables: the w:tr that holds the marker

    def summary(self) -> dict:
        out = {"key": self.key, "title": self.title, "type": self.type}
        if self.columns:
            out["columns"] = self.columns
        return out


@dataclass
class Analysis:
    mode: str  # "markers" | "automatic"
    blocks: list[Block]
    fields: list[str]

    @property
    def sections(self) -> list[Block]:
        return [b for b in self.blocks if b.type != "participants"]

    def summary(self) -> dict:
        return {
            "mode": self.mode,
            "sections": [b.summary() for b in self.sections],
            "fields": self.fields,
        }


# ------------------------------------------------------------------ storage


def bases_dir() -> str:
    return os.path.join(Settings().SAVE_DIR, "minutes", "bases")


def base_path(base_id: str) -> str:
    if not ID_PATTERN.match(base_id or ""):
        raise BaseDocxError(f"invalid base_docx id '{base_id}'")
    return os.path.join(bases_dir(), f"{base_id}.docx")


def base_exists(base_id: str) -> bool:
    try:
        return os.path.isfile(base_path(base_id))
    except BaseDocxError:
        return False


def save_base(data: bytes) -> tuple[str, Analysis]:
    """Checks the upload, keeps it and returns its id and what was found in it."""
    if len(data) > MAX_BYTES:
        raise BaseDocxError(f"the file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    doc = open_docx(data)
    analysis = analyze(doc)
    if not analysis.sections:
        raise BaseDocxError(
            "no section was found in this Word file. Mark where each section goes by writing "
            "{{Nome da seção}} on its own line (or in the first cell of a table row) and upload it again"
        )
    base_id = uuid.uuid4().hex
    os.makedirs(bases_dir(), exist_ok=True)
    with open(base_path(base_id), "wb") as f:
        f.write(data)
    return base_id, analysis


def open_docx(data: bytes):
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise BaseDocxError("the file is not a .docx (Word 2007 or newer); old .doc and PDF files are not accepted")
    try:
        return Document(io.BytesIO(data))
    except Exception as exc:
        raise BaseDocxError(f"the file could not be opened as a Word document: {exc}") from exc


def analyze_base(base_id: str) -> Analysis:
    return analyze(Document(base_path(base_id)))


# ----------------------------------------------------------------- analysis


def analyze(doc) -> Analysis:
    items = _body_items(doc)
    markers = _marker_blocks(doc, items)
    if markers:
        blocks, mode = markers, "markers"
    else:
        blocks, mode = _automatic_blocks(doc, items), "automatic"
    _unique_keys(blocks)
    fields = _fields_found(doc, _content_tables(blocks))
    if any(b.type == "participants" for b in blocks) and "participantes" not in fields:
        fields.append("participantes")
    return Analysis(mode=mode, blocks=blocks, fields=fields)


def _body_items(doc) -> list:
    """Top-level paragraphs and tables of the body, in order, as python-docx objects."""
    out = []
    for el in doc.element.body.iterchildren():
        if el.tag == qn("w:p"):
            out.append(Paragraph(el, doc._body))
        elif el.tag == qn("w:tbl"):
            out.append(Table(el, doc._body))
    return out


def _content_tables(blocks: list[Block]) -> set:
    """Tables that hold a section's content: their "Data" column is not the meeting date."""
    return {b.model for b in blocks if b.model is not None and b.model.tag == qn("w:tbl")}


def _inside(el, tables: set) -> bool:
    while el is not None:
        if el in tables:
            return True
        el = el.getparent()
    return False


def _fields_found(doc, skip: set) -> list[str]:
    found = []
    for par in _all_paragraphs(doc):
        text = _run_text(par)
        for m in PLACEHOLDER.finditer(text):
            found.append(_placeholder_key(m.group(1)))
        if _inside(par._p, skip):
            continue
        for m in LABEL_IN_TEXT.finditer(text):
            found.append(_label_key(m))
    for table in _all_tables(doc):
        if _inside(table._tbl, skip):
            continue
        for row in table.rows:
            for cell in _unique_cells(row._tr, table):
                m = LABEL_CELL.match(cell.text)
                if m:
                    found.append(_label_key(m))
    return list(dict.fromkeys(found))


def _marker_blocks(doc, items) -> list[Block]:
    blocks = []
    for item in items:
        if isinstance(item, Paragraph):
            m = MARKER.match(_run_text(item))
            if m and not _is_field_name(m.group(1)):
                kind = (m.group(2) or "").lower()
                blocks.append(
                    Block(
                        key=_key(m.group(1)),
                        title=m.group(1).strip(),
                        type="bullets" if kind == "lista" else "paragraph",
                        model=item._p,
                    )
                )
        else:
            for i, tr in enumerate(item._tbl.tr_lst):
                cells = _unique_cells(tr, item)
                m = MARKER.match(cells[0].text) if cells else None
                if not m or _is_field_name(m.group(1)):
                    continue
                labels = [c.text.strip() for c in _unique_cells(item._tbl.tr_lst[i - 1], item)] if i > 0 else []
                blocks.append(
                    Block(
                        key=_key(m.group(1)),
                        title=m.group(1).strip(),
                        type="table",
                        model=item._tbl,
                        model_row=tr,
                        columns=_columns(labels or [m.group(1).strip()]),
                    )
                )
    return blocks


def _automatic_blocks(doc, items) -> list[Block]:
    heads = [i for i, it in enumerate(items) if isinstance(it, Paragraph) and _is_heading(it)]
    blocks = []
    for n, h in enumerate(heads):
        end = heads[n + 1] if n + 1 < len(heads) else len(items)
        body = []
        for it in items[h + 1 : end]:
            if isinstance(it, Paragraph) and _SIGNATURE.search(it.text):
                break  # signature lines close the last section and stay as they are
            body.append(it)
        has_fields = False
        content = []
        for it in body:
            if (isinstance(it, Paragraph) and LABEL_IN_TEXT.match(_run_text(it).lstrip())) or (
                isinstance(it, Table) and _is_fields_table(it)
            ):
                has_fields = True
            else:
                content.append(it)
        tables = [it for it in content if isinstance(it, Table)]
        texts = [it for it in content if isinstance(it, Paragraph) and it.text.strip()]
        title = _clean_title(items[h].text)

        if PARTICIPANTS_TITLE.match(items[h].text):
            model = tables[0]._tbl if tables else (texts[0]._p if texts else None)
            if model is not None:
                blocks.append(
                    Block(
                        key="participantes",
                        title=title,
                        type="participants",
                        model=model,
                        removable=[t._p for t in texts if t._p is not model],
                    )
                )
            continue

        if tables:
            model = tables[0]
            labels = [c.text.strip() for c in _unique_cells(model._tbl.tr_lst[0], model)]
            blocks.append(
                Block(
                    key=_key(title),
                    title=title,
                    type="table",
                    model=model._tbl,
                    removable=[t._p for t in texts] + [t._tbl for t in tables[1:]],
                    columns=_columns(labels),
                )
            )
        elif texts:
            lists = [p for p in texts if _is_list(p)]
            if len(lists) * 2 >= len(texts):
                model = lists[0]
                blocks.append(
                    Block(
                        key=_key(title),
                        title=title,
                        type="bullets",
                        model=model._p,
                        removable=[p._p for p in texts if p is not model],
                    )
                )
            else:
                model = texts[0]
                blocks.append(
                    Block(
                        key=_key(title),
                        title=title,
                        type="paragraph",
                        model=model._p,
                        removable=[p._p for p in texts if p is not model],
                    )
                )
        else:
            # A blank form: the empty lines under a heading are the place to write. Not for the first
            # heading (the document title) nor for a heading followed by the header fields.
            blanks = [it for it in content if isinstance(it, Paragraph)]
            if blanks and not has_fields and n > 0:
                blocks.append(Block(key=_key(title), title=title, type="paragraph", model=blanks[0]._p))
    return blocks


def _is_heading(par) -> bool:
    text = par.text.strip()
    if not text or len(text) > 80 or len(text.split()) > 10:
        return False
    if LABEL_IN_TEXT.match(text) or "{{" in text or _SIGNATURE.search(text):
        return False
    if text.endswith((".", ";", ",")):
        return False
    style = _style_name(par)
    if style.startswith(("heading", "título", "titulo", "title")):
        return True
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 3 and not any(c.islower() for c in letters):
        return True
    runs = [r for r in par.runs if r.text.strip()]
    return bool(runs) and all(_is_bold(r, par) for r in runs)


def _is_fields_table(table) -> bool:
    """
    "Projeto | X", "Data | Y": a label with its value to the right. A label in the column titles of a
    table with data rows ("Tarefa | Prazo | Data") is a content table, not the header fields.
    """
    trs = table._tbl.tr_lst
    for i, tr in enumerate(trs):
        if i == 0 and len(trs) > 1:
            continue
        cells = _unique_cells(tr, table)
        for j, cell in enumerate(cells[:-1]):
            if LABEL_CELL.match(cell.text) and not LABEL_CELL.match(cells[j + 1].text):
                return True
    return False


def _is_list(par) -> bool:
    ppr = par._p.pPr
    if ppr is not None and ppr.numPr is not None:
        return True
    return "list" in _style_name(par) or "lista" in _style_name(par) or bool(_BULLET_PREFIX.match(par.text))


def _style_name(par) -> str:
    try:
        return (par.style.name or "").lower() if par.style is not None else ""
    except Exception:
        return ""


def _is_bold(run, par) -> bool:
    if run.bold is not None:
        return bool(run.bold)
    style = par.style
    while style is not None:
        try:
            if style.font.bold is not None:
                return bool(style.font.bold)
            style = style.base_style
        except Exception:
            return False
    return False


# ------------------------------------------------------------------ filling


def fill_base(base_file: str, output_path: str, template, header: dict, participants: list[str], minutes: dict) -> str:
    """Writes the minutes into a copy of the base file. Sections of the base that are not in the template stay untouched."""
    doc = Document(base_file)
    analysis = analyze(doc)
    wanted = {s.key: s for s in template.sections}
    values = _field_values(header, participants)
    _fill_fields(doc, values, _content_tables(analysis.blocks))
    for block in analysis.blocks:
        if block.type == "participants":
            _fill_participants(doc, block, participants)
        elif block.key in wanted:
            _fill_block(doc, block, wanted[block.key], minutes.get(block.key))
    doc.save(output_path)
    return output_path


def preview_bytes(base_id: str, keys: list[str] | None = None) -> bytes:
    """The base filled with « » placeholders: what will be kept and what will change, for the client to show."""
    doc = Document(base_path(base_id))
    analysis = analyze(doc)
    values = {k: f"«{k}»" for k in _LABELS}
    values.update(data="«data»", horario="«horário»", projeto="«projeto»", numero="«nº»")
    _fill_fields(doc, values, _content_tables(analysis.blocks))
    for block in analysis.blocks:
        if block.type == "participants":
            _fill_participants(doc, block, ["«participante 1»", "«participante 2»"])
            continue
        if keys is not None and block.key not in keys:
            continue
        name = block.title
        if block.type == "table":
            cols = block.columns or []
            sample = [{c["key"]: f"«{c['label'] or name}»" for c in cols}] * 2
        elif block.type == "bullets":
            sample = [f"«{name}: item gerado pela IA»", f"«{name}: outro item»"]
        else:
            sample = f"«{name}: texto gerado pela IA a partir da reunião»"
        section = _PreviewSection(block.key, block.type, [_Col(c["key"]) for c in (block.columns or [])])
        _fill_block(doc, block, section, sample)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


@dataclass
class _Col:
    key: str


@dataclass
class _PreviewSection:
    key: str
    type: str
    columns: list


def _field_values(header: dict, participants: list[str]) -> dict:
    return {
        "data": str(header.get("data") or ""),
        "horario": str(header.get("horario") or ""),
        "projeto": str(header.get("projeto") or ""),
        "numero": str(header.get("numero") or ""),
        "participantes": ", ".join(participants),
    }


def _fill_fields(doc, values: dict, skip: set) -> None:
    """Labels ("Data: ...") and label cells outside the sections' tables, and placeholders everywhere."""
    for par in _all_paragraphs(doc):
        text = _run_text(par)
        # Placeholders first, right to left so earlier offsets stay valid.
        for m in reversed(list(PLACEHOLDER.finditer(text))):
            _splice(par, m.start(), m.end(), values.get(_placeholder_key(m.group(1)), ""), fmt="old")
        text = _run_text(par)
        matches = list(LABEL_IN_TEXT.finditer(text))
        if not matches or MARKER.match(text) or _inside(par._p, skip):
            continue
        for k in range(len(matches) - 1, -1, -1):
            m = matches[k]
            key = _label_key(m)
            if key == "numero" and not values.get("numero"):
                continue  # minutes without a number keep what the base says
            end = matches[k + 1].start() if k + 1 < len(matches) else len(text)
            old = text[m.end() : end]
            gap = old[: len(old) - len(old.lstrip())] or " "
            tail = old[len(old.rstrip()) :] if k + 1 < len(matches) else ""
            if k + 1 < len(matches) and not tail:
                tail = "  "
            _splice(par, m.end(), end, f"{gap}{values.get(key, '')}{tail}", fmt="old" if old.strip() else "label")
    for table in _all_tables(doc):
        if _inside(table._tbl, skip):
            continue
        for row in table.rows:
            cells = _unique_cells(row._tr, table)
            for j, cell in enumerate(cells[:-1]):
                m = LABEL_CELL.match(cell.text)
                if not m or LABEL_CELL.match(cells[j + 1].text):
                    continue
                key = _label_key(m)
                if key == "numero" and not values.get("numero"):
                    continue
                _set_cell(cells[j + 1], values.get(key, ""))


def _fill_block(doc, block: Block, section, value) -> None:
    for el in block.removable:
        _remove(el)
    if block.type == "table":
        _fill_table(doc, block, section, value or [])
        return
    if block.type == "bullets" or section.type in ("bullets", "topics", "record"):
        texts = _as_lines(section.type, value)
    else:
        texts = [t.strip() for t in str(value or "").split("\n") if t.strip()]
    _fill_paragraphs(block.model, texts or [EMPTY_NOTE], numbered_prefix=block.type == "bullets")


def _fill_paragraphs(model, texts: list[str], numbered_prefix: bool) -> None:
    proto = copy.deepcopy(model)
    prefix = _BULLET_PREFIX.match(Paragraph(proto, None).text) if numbered_prefix else None
    anchor = model
    for i, text in enumerate(texts):
        el = model if i == 0 else copy.deepcopy(proto)
        if i > 0:
            anchor.addnext(el)
        if prefix:
            p = prefix.group(1)
            text = (re.sub(r"\d+", str(i + 1), p, count=1) if re.search(r"\d", p) else p) + text
        _set_text(Paragraph(el, None), text, italic=text == EMPTY_NOTE)
        anchor = el


def _fill_table(doc, block: Block, section, rows: list) -> None:
    tbl = block.model
    table = Table(tbl, doc._body)
    trs = list(tbl.tr_lst)
    if block.model_row is not None:  # marker: the marked row is the model; rows after it are old content
        start = trs.index(block.model_row)
        proto, header_proto = copy.deepcopy(block.model_row), False
        anchor = trs[start - 1] if start > 0 else None
        old = trs[start:]
    else:
        proto, header_proto = (copy.deepcopy(trs[1]), False) if len(trs) > 1 else (copy.deepcopy(trs[0]), True)
        anchor = trs[0]
        old = trs[1:]
    for tr in old:
        tbl.remove(tr)
    keys = [c.key for c in section.columns or []]
    items = rows or [None]
    for item in items:
        tr = copy.deepcopy(proto)
        if anchor is None:
            first = tbl.tr_lst[0] if tbl.tr_lst else None
            if first is not None:
                first.addprevious(tr)
            else:
                tbl.append(tr)
        else:
            anchor.addnext(tr)
        anchor = tr
        for j, cell in enumerate(_unique_cells(tr, table)):
            if item is None:
                text = EMPTY_NOTE if j == 0 else ""
            else:
                text = str(item.get(keys[j], "")) if j < len(keys) and isinstance(item, dict) else ""
            _set_cell(cell, text, plain=header_proto, italic=item is None and j == 0)


def _fill_participants(doc, block: Block, participants: list[str]) -> None:
    for el in block.removable:
        _remove(el)
    if block.model.tag == qn("w:tbl"):
        table = Table(block.model, doc._body)
        cells = [c for tr in block.model.tr_lst for c in _unique_cells(tr, table)]
        if not cells:
            return
        proto = copy.deepcopy(block.model.tr_lst[-1])
        while len(cells) < len(participants):
            tr = copy.deepcopy(proto)
            block.model.append(tr)
            cells += _unique_cells(tr, table)
        for i, cell in enumerate(cells):
            _set_cell(cell, participants[i] if i < len(participants) else "")
        return
    par = Paragraph(block.model, None)
    if _is_list(par):
        _fill_paragraphs(block.model, participants or [""], numbered_prefix=True)
    else:
        _set_text(par, ", ".join(participants))


def _as_lines(section_type: str, value) -> list[str]:
    if not value:
        return []
    if section_type == "topics":
        return [f"{t.get('titulo', '')}: {t.get('resumo', '')}".strip(": ") for t in value if isinstance(t, dict)]
    if section_type == "record" and isinstance(value, dict):
        return [f"{k}: {v}" for k, v in value.items() if v]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [t.strip() for t in str(value).split("\n") if t.strip()]


# ------------------------------------------------------------------ helpers


def _all_paragraphs(doc):
    """Every paragraph of the body (tables included, nested too), headers and footers."""
    yield from _paragraphs_in(doc.element.body, doc._body)
    for section in doc.sections:
        for part in (
            section.header,
            section.footer,
            section.first_page_header,
            section.first_page_footer,
            section.even_page_header,
            section.even_page_footer,
        ):
            try:
                if part.is_linked_to_previous:
                    continue
                yield from _paragraphs_in(part._element, part)
            except Exception:
                continue


def _paragraphs_in(element, parent):
    for p in element.iter(qn("w:p")):
        yield Paragraph(p, parent)


def _all_tables(doc):
    for tbl in doc.element.body.iter(qn("w:tbl")):
        yield Table(tbl, doc._body)
    for section in doc.sections:
        for part in (section.header, section.footer):
            try:
                if part.is_linked_to_previous:
                    continue
                for tbl in part._element.iter(qn("w:tbl")):
                    yield Table(tbl, part)
            except Exception:
                continue


def _unique_cells(tr, table) -> list:
    return [_Cell(tc, table) for tc in tr.tc_lst]


def _run_text(par) -> str:
    return "".join(r.text for r in par.runs)


def _set_text(par, text: str, italic: bool = False) -> None:
    runs = par.runs
    if not runs:
        run = par.add_run(text)
    else:
        run = runs[0]
        run.text = text
        for r in runs[1:]:
            r._r.getparent().remove(r._r)
    if italic:
        run.italic = True


def _set_cell(cell, text: str, plain: bool = False, italic: bool = False) -> None:
    pars = cell.paragraphs
    _set_text(pars[0], text, italic=italic)
    for p in pars[1:]:
        p._p.getparent().remove(p._p)
    if plain:  # a row copied from the column titles: drop the title look
        for r in pars[0].runs:
            r.bold = False
        tcpr = cell._tc.tcPr
        if tcpr is not None:
            for shd in tcpr.findall(qn("w:shd")):
                tcpr.remove(shd)


def _splice(par, start: int, end: int, new_text: str, fmt: str) -> None:
    """
    Replaces characters start..end of the paragraph's run text by new_text, keeping
    every other run (and its formatting) as it was. fmt="old": the new text takes the
    look of the text it replaces; "label": the look of the label before it, not bold.
    """
    if not par.runs:
        par.add_run(new_text)
        return
    # Split the run that crosses `start`, so no run holds text on both sides of the change.
    pos = 0
    for r in par.runs:
        t = r.text
        s, e = pos, pos + len(t)
        pos = e
        if s < start < e:
            tail = copy.deepcopy(r._r)
            r._r.addnext(tail)
            r.text = t[: start - s]
            Run(tail, par).text = t[start - s :]
            break
    spans, pos = [], 0
    for r in par.runs:
        spans.append((r, pos, pos + len(r.text)))
        pos += len(r.text)
    old_run = next((r for r, s, e in spans if s == start and e > s), None)
    before = next((r for r, s, e in reversed(spans) if e == start and e > s), None)
    look = old_run if fmt == "old" and old_run is not None else (before or old_run or spans[-1][0])
    new_r = copy.deepcopy(look._r)
    after = next((r for r, s, e in spans if s >= start), None)
    for r, s, _e in spans:
        if start <= s < end:
            r.text = r.text[max(0, min(len(r.text), end - s)) :]
    new_run = Run(new_r, par)
    new_run.text = new_text
    if look is not old_run:
        new_run.bold = False  # took the look of the label: the value is not bold
    if before is not None:
        before._r.addnext(new_r)
    elif after is not None:
        after._r.addprevious(new_r)
    else:
        spans[-1][0]._r.addnext(new_r)


def _remove(el) -> None:
    parent = el.getparent()
    if parent is not None:
        parent.remove(el)


def _columns(labels: list[str]) -> list[dict]:
    cols, used = [], []
    for i, label in enumerate(labels):
        label = label.strip() or f"Coluna {i + 1}"
        k = _key(label, used)
        used.append(k)
        cols.append({"key": k, "label": label})
    return cols


def _clean_title(text: str) -> str:
    return text.strip().rstrip(":").strip()


def _key(text: str, used: list[str] | None = None) -> str:
    import unicodedata

    base = unicodedata.normalize("NFD", text).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
    if not re.match(r"^[a-z]", base):
        base = f"secao_{base}" if base else "secao"
    key, n = base, 2
    while used and key in used:
        key, n = f"{base}_{n}", n + 1
    return key


def _unique_keys(blocks: list[Block]) -> None:
    used: list[str] = []
    for b in blocks:
        b.key = _key(b.key, used) if b.key in used else b.key
        used.append(b.key)


def _label_key(match) -> str:
    return next(k for k in _LABELS if match.group(k))


def _placeholder_key(word: str) -> str:
    w = word.lower()
    return {"horário": "horario", "número": "numero"}.get(w, w)


def _is_field_name(name: str) -> bool:
    return bool(re.fullmatch(r"\s*(data|hor[áa]rio|projeto|participantes|n[úu]mero)\s*", name, re.IGNORECASE))
