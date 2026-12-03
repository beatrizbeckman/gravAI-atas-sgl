import json
import os
from typing import Literal

from pydantic import BaseModel, model_validator

from gravai.minutes.labels_en import english

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")


class Field(BaseModel):
    key: str
    label: str
    # English shown in italics after the label in the Word file (labels_en.py); None: Portuguese only.
    label_en: str | None = None
    format: str | None = None
    values: list[str] | None = None
    default: str | None = None
    instructions: str | None = None


class HeaderField(Field):
    source: Literal["request", "transcript"] = "request"
    required: bool = False


class Participants(BaseModel):
    title: str
    title_en: str | None = None
    label: str | None = None
    label_en: str | None = None
    source: Literal["request", "transcript"] = "transcript"
    inline: bool = False


class Section(BaseModel):
    key: str
    title: str
    title_en: str | None = None
    type: Literal["paragraph", "bullets", "topics", "table", "record"]
    instructions: str
    group: str | None = None
    group_en: str | None = None
    # How a grouped subsection is drawn in the docx: dark band (Dell, professores) or left bar (daily).
    style: Literal["band", "bar"] = "band"
    required: bool = True
    allow_empty: bool = False
    # A digest of the whole meeting (e.g. the bullet summary at the top): when a long
    # meeting is split, the merge rewrites it from scratch instead of joining the parts' lists.
    synthesis: bool = False
    min_items: int | None = None
    id_prefix: str | None = None
    id_label: str = "ID"
    columns: list[Field] | None = None
    fields: list[Field] | None = None

    @model_validator(mode="after")
    def check_type_fields(self):
        if self.type == "table" and not self.columns:
            raise ValueError(f"section '{self.key}' is a table without columns")
        if self.type == "record" and not self.fields:
            raise ValueError(f"section '{self.key}' is a record without fields")
        return self


class MinutesTemplate(BaseModel):
    id: str
    name: str
    description: str = ""
    title: str
    title_en: str | None = None
    subtitle: str = ""
    subtitle_en: str | None = None
    logo: str | None = None
    footer: str
    language: str = "pt-BR"
    tone: str
    header: list[HeaderField]
    participants: Participants
    sections: list[Section]
    # Custom models only: id of the client's own Word file the minutes are written into (docx_base.py).
    base_docx: str | None = None

    @model_validator(mode="after")
    def check_unique_keys(self):
        keys = [s.key for s in self.sections]
        duplicated = {k for k in keys if keys.count(k) > 1}
        if duplicated:
            raise ValueError(f"duplicated section keys in template '{self.id}': {sorted(duplicated)}")
        return self

    def summary(self) -> dict:
        """What GET /minutes/templates shows a client so it can build the form."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "header": [
                {
                    "key": f.key,
                    "label": f.label,
                    "label_en": f.label_en,
                    "required": f.required,
                    "format": f.format,
                    "values": f.values,
                    "default": f.default,
                }
                for f in self.header
            ],
            "participants": {"source": self.participants.source, "label": self.participants.label or "Participantes"},
            "sections": [
                {
                    "key": s.key,
                    "title": s.title,
                    "title_en": s.title_en,
                    "type": s.type,
                    "columns": (
                        [{"key": "id", "label": s.id_label, "label_en": english(s.id_label)}] if s.id_prefix else []
                    )
                    + [{"key": c.key, "label": c.label, "label_en": c.label_en} for c in (s.columns or s.fields or [])],
                }
                for s in self.sections
            ],
        }


def available_templates() -> list[str]:
    return sorted(f[:-5] for f in os.listdir(TEMPLATES_DIR) if f.endswith(".json"))


def load_template(template_id: str) -> MinutesTemplate:
    path = os.path.join(TEMPLATES_DIR, f"{template_id}.json")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Unknown template '{template_id}'. Available: {', '.join(available_templates())}")
    with open(path, encoding="utf-8") as f:
        return with_english(MinutesTemplate.model_validate(json.load(f)))


def with_english(template: MinutesTemplate) -> MinutesTemplate:
    """Fills every English label the template does not give from the glossary (labels_en.py)."""
    t = template.model_copy(deep=True)
    t.title_en = t.title_en or english(t.title)
    t.subtitle_en = t.subtitle_en or english(t.subtitle)
    t.participants.title_en = t.participants.title_en or english(t.participants.title)
    t.participants.label_en = t.participants.label_en or english(t.participants.label)
    for f in t.header:
        f.label_en = f.label_en or english(f.label)
    for s in t.sections:
        s.title_en = s.title_en or english(s.title)
        s.group_en = s.group_en or english(s.group)
        for c in s.columns or s.fields or []:
            c.label_en = c.label_en or english(c.label)
    return t
