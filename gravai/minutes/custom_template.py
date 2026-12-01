"""
Builds the "custom" minutes template from what the client sends in the request.

The fixed templates (dell, professores, daily) live as JSON files. The custom one
has the same structure but is assembled in memory from a CustomSpec: either free
instructions (one paragraph section the model organizes as it sees fit) or an
explicit list of sections. Everything downstream (prompt_builder, docx_writer)
receives a regular MinutesTemplate and does not know the difference.
"""

import re
from typing import Literal

from pydantic import BaseModel, model_validator
from pydantic import Field as PField

from gravai.minutes.labels_en import english
from gravai.minutes.templates import Field, MinutesTemplate, Section, load_template

MAX_SECTIONS = 15
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
DEFAULT_TONE = "Formal e objetivo, em terceira pessoa, frases curtas. Registrar fatos, decisões e responsáveis; não reproduzir a conversa."
FREE_FORM_KEY = "conteudo"
FREE_FORM_TITLE = "CONTEÚDO"


class CustomField(BaseModel):
    """A column of a table section or a field of a record section."""

    key: str
    label: str
    label_en: str | None = None
    format: str | None = None
    values: list[str] | None = None
    default: str | None = None
    instructions: str | None = None

    @model_validator(mode="after")
    def check_key(self):
        _check_key(self.key, "column/field")
        return self


class CustomSection(BaseModel):
    key: str
    title: str
    # English printed in italics after the title in the Word file; when absent, the glossary's (labels_en.py) or none.
    title_en: str | None = None
    type: Literal["paragraph", "bullets", "topics", "table", "record"]
    instructions: str = PField(min_length=1)
    # Custom sections default to "always shown, may be empty": the model must not invent content.
    allow_empty: bool = True
    min_items: int | None = PField(default=None, ge=1)
    id_prefix: str | None = None
    id_label: str = "ID"
    columns: list[CustomField] | None = None
    fields: list[CustomField] | None = None

    @model_validator(mode="after")
    def check_shape(self):
        _check_key(self.key, "section")
        if self.type == "table" and not self.columns:
            raise ValueError(f"section '{self.key}' is a table and needs 'columns'")
        if self.type == "record" and not self.fields:
            raise ValueError(f"section '{self.key}' is a record and needs 'fields'")
        if self.type not in ("table", "record") and (self.columns or self.fields):
            raise ValueError(f"section '{self.key}' is a {self.type} and must not have 'columns' or 'fields'")
        for group in (self.columns, self.fields):
            keys = [f.key for f in group or []]
            duplicated = sorted({k for k in keys if keys.count(k) > 1})
            if duplicated:
                raise ValueError(f"section '{self.key}' has duplicated column/field keys: {duplicated}")
        if self.min_items and self.type not in ("bullets", "topics", "table"):
            raise ValueError(f"section '{self.key}': 'min_items' only applies to bullets, topics and table")
        return self


class CustomSpec(BaseModel):
    """
    The `custom` object of the request (contract section 3.4). Exactly one of
    `instructions` (free form) or `sections` (declared structure) must be given.
    """

    name: str | None = None
    title: str | None = None
    subtitle: str | None = None
    tone: str | None = None
    instructions: str | None = None
    sections: list[CustomSection] | None = None
    # The client's own Word file (POST /minutes/templates/docx, contract 3.8): the minutes are written
    # into it. Needs `sections`, each one a section found in that file (same key and type).
    base_docx: str | None = PField(default=None, pattern=r"^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def check_one_form(self):
        has_instructions = bool(self.instructions and self.instructions.strip())
        has_sections = self.sections is not None
        if has_instructions == has_sections:
            raise ValueError("custom template needs exactly one of 'instructions' or 'sections'")
        if has_sections:
            if not 1 <= len(self.sections) <= MAX_SECTIONS:
                raise ValueError(
                    f"custom template needs between 1 and {MAX_SECTIONS} sections, got {len(self.sections)}"
                )
            keys = [s.key for s in self.sections]
            duplicated = sorted({k for k in keys if keys.count(k) > 1})
            if duplicated:
                raise ValueError(f"duplicated section keys: {duplicated}")
        if self.base_docx is not None:
            _check_base_docx(self)
        return self


def _check_base_docx(spec: "CustomSpec") -> None:
    # Imported here: docx_base reads Settings, which the tests change per test.
    from gravai.minutes import docx_base

    if spec.sections is None:
        raise ValueError("a custom template with 'base_docx' needs 'sections' (the ones found in the Word file)")
    if not docx_base.base_exists(spec.base_docx):
        raise ValueError(
            f"base_docx '{spec.base_docx}' was not found on the server; upload the Word file again "
            "with POST /minutes/templates/docx"
        )
    found = {b.key: b.type for b in docx_base.analyze_base(spec.base_docx).sections}
    for s in spec.sections:
        if s.key not in found:
            raise ValueError(f"section '{s.key}' is not in the Word file of base_docx; found: {', '.join(found)}")
        if s.type != found[s.key]:
            raise ValueError(f"section '{s.key}' is a {found[s.key]} in the Word file, not a {s.type}")


def _check_key(key: str, what: str) -> None:
    if not KEY_PATTERN.match(key):
        raise ValueError(
            f"{what} key '{key}' must be snake_case: lowercase letters, digits and '_', starting with a letter"
        )


def build_custom_template(spec: CustomSpec) -> MinutesTemplate:
    """
    Returns a MinutesTemplate for this request. The skeleton (header fields,
    footer, language, logo) comes from templates/custom.json; name, title, tone
    and sections come from the spec.
    """
    base = load_template("custom")
    if spec.sections is not None:
        sections = [_to_section(s) for s in spec.sections]
    else:
        sections = [
            Section(
                key=FREE_FORM_KEY,
                title=FREE_FORM_TITLE,
                type="paragraph",
                required=True,
                allow_empty=False,
                instructions=(
                    "Instruções de quem pediu a ata, a seguir. Organize o texto como for mais claro, "
                    "em parágrafos ou tópicos, cobrindo tudo o que foi pedido e nada além do que está na transcrição.\n"
                    + spec.instructions.strip()
                ),
            )
        ]

    return base.model_copy(
        update={
            "name": (spec.name or base.name).strip(),
            "title": (spec.title or base.title).strip(),
            "title_en": english(spec.title) if spec.title else base.title_en,
            "subtitle": (spec.subtitle or "").strip(),
            "subtitle_en": english(spec.subtitle),
            "tone": (spec.tone or DEFAULT_TONE).strip(),
            "sections": sections,
            "base_docx": spec.base_docx,
        }
    )


def _to_section(s: CustomSection) -> Section:
    title = s.title.strip()
    return Section(
        key=s.key,
        title=title,
        title_en=(s.title_en or "").strip() or english(title),
        type=s.type,
        instructions=s.instructions.strip(),
        required=True,
        allow_empty=s.allow_empty and not s.min_items,
        min_items=s.min_items,
        id_prefix=s.id_prefix,
        id_label=s.id_label,
        columns=[_field(c) for c in s.columns] if s.columns else None,
        fields=[_field(f) for f in s.fields] if s.fields else None,
    )


def _field(c: CustomField) -> Field:
    data = c.model_dump()
    data["label_en"] = (c.label_en or "").strip() or english(c.label)
    return Field(**data)
