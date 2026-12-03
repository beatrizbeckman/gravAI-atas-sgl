import io

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from gravai.minutes import docx_base
from gravai.minutes.custom_template import CustomSpec, build_custom_template


@pytest.fixture(autouse=True)
def save_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SAVE_DIR", str(tmp_path))


def shade(cell, fill):
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), fill)
    cell._tc.get_or_add_tcPr().append(shd)


def lab_minutes() -> bytes:
    """A filled minutes like the ones people keep in Word: logo text in the header, labels, a task table, signature."""
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "LABORATÓRIO X · UFCG"
    doc.sections[0].footer.paragraphs[0].text = "Documento interno"
    doc.add_paragraph("ATA DE REUNIÃO", style="Title")
    p = doc.add_paragraph()
    p.add_run("Data:").bold = True
    p.add_run(" 12/11/2026   ")
    p.add_run("Horário:").bold = True
    p.add_run(" 14h – 15h")
    t = doc.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "Projeto", "Projeto antigo"
    doc.add_paragraph("PARTICIPANTES")
    doc.add_paragraph("Fulano, Beltrano")
    doc.add_paragraph("PAUTA")
    doc.add_paragraph("Item antigo 1", style="List Bullet")
    doc.add_paragraph("Item antigo 2", style="List Bullet")
    h = doc.add_paragraph()
    h.add_run("Discussão").bold = True
    doc.add_paragraph("Texto antigo da discussão.")
    doc.add_paragraph("Mais texto antigo.")
    doc.add_paragraph("TAREFAS")
    tasks = doc.add_table(rows=3, cols=4)
    for j, label in enumerate(["Tarefa", "Responsável", "Prazo", "Data"]):
        tasks.rows[0].cells[j].text = label
        shade(tasks.rows[0].cells[j], "1F3864")
    for i in (1, 2):
        for j in range(4):
            tasks.rows[i].cells[j].text = f"velho {i}{j}"
            shade(tasks.rows[i].cells[j], "EEEEEE")
    doc.add_paragraph("PRÓXIMA REUNIÃO")
    doc.add_paragraph("Data antiga da próxima.")
    doc.add_paragraph("")
    doc.add_paragraph("______________________ Coordenador")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def all_text(doc) -> str:
    parts = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        for row in t.rows:
            parts += [c.text for c in row.cells]
    return "\n".join(parts)


def template_for(base_id, analysis, **kw):
    sections = [
        {
            "key": b.key,
            "title": b.title,
            "type": b.type,
            "instructions": "x",
            **({"columns": b.columns} if b.columns else {}),
        }
        for b in analysis.sections
    ]
    return build_custom_template(CustomSpec(base_docx=base_id, sections=sections, **kw))


def test_automatic_detection_finds_sections_types_columns_and_fields():
    base_id, analysis = docx_base.save_base(lab_minutes())
    assert analysis.mode == "automatic"
    assert [(b.key, b.type) for b in analysis.sections] == [
        ("pauta", "bullets"),
        ("discussao", "paragraph"),
        ("tarefas", "table"),
        ("proxima_reuniao", "paragraph"),
    ]
    assert [c["label"] for c in analysis.sections[2].columns] == ["Tarefa", "Responsável", "Prazo", "Data"]
    assert set(analysis.fields) == {"data", "horario", "projeto", "participantes"}
    assert docx_base.base_exists(base_id)


def test_fill_keeps_the_look_and_replaces_only_the_content(tmp_path):
    base_id, analysis = docx_base.save_base(lab_minutes())
    template = template_for(base_id, analysis)
    out = tmp_path / "ata.docx"
    minutes = {
        "pauta": ["Revisão do protótipo", "Testes"],
        "discussao": "Discutiram o protótipo.\nDecidiram testar.",
        "tarefas": [
            {"tarefa": "Escrever testes", "responsavel": "Ana", "prazo": "30/11", "data": "28/11"},
            {"tarefa": "Revisar", "responsavel": "Bia", "prazo": "02/12", "data": "28/11"},
            {"tarefa": "Publicar", "responsavel": "Caio", "prazo": "05/12", "data": "28/11"},
        ],
        "proxima_reuniao": "05/12 às 14h",
    }
    header = {"projeto": "Controle Remoto", "data": "28/11/2026", "horario": "10:00 – 11:00"}
    docx_base.fill_base(docx_base.base_path(base_id), str(out), template, header, ["Ana Lima", "Bia Souza"], minutes)

    doc = Document(str(out))
    text = all_text(doc)
    for old in ("Item antigo", "velho", "Texto antigo", "Projeto antigo", "12/11/2026", "Fulano", "Data antiga"):
        assert old not in text
    for new in (
        "Revisão do protótipo",
        "Discutiram o protótipo.",
        "Escrever testes",
        "Publicar",
        "05/12 às 14h",
        "Controle Remoto",
        "Ana Lima, Bia Souza",
    ):
        assert new in text
    # Labels keep their bold run; values come right after them, in order.
    line = next(p for p in doc.paragraphs if p.text.startswith("Data:"))
    assert line.text.split() == ["Data:", "28/11/2026", "Horário:", "10:00", "–", "11:00"]
    assert line.runs[0].bold is True
    # What is not content stays: title, header, footer, signature line.
    assert doc.paragraphs[0].text == "ATA DE REUNIÃO"
    assert doc.sections[0].header.paragraphs[0].text == "LABORATÓRIO X · UFCG"
    assert doc.sections[0].footer.paragraphs[0].text == "Documento interno"
    assert doc.paragraphs[-1].text.startswith("____")
    # The task table: column titles kept (its "Data" column is not the meeting date), one row per task with the old row's look.
    tasks = doc.tables[1]
    assert [c.text for c in tasks.rows[0].cells] == ["Tarefa", "Responsável", "Prazo", "Data"]
    assert len(tasks.rows) == 4
    assert tasks.rows[3].cells[1].text == "Caio"
    fill = tasks.rows[3].cells[0]._tc.tcPr.find(qn("w:shd")).get(qn("w:fill"))
    assert fill == "EEEEEE"
    # Bullets keep the list style, one paragraph per item.
    bullets = [p for p in doc.paragraphs if p.style.name == "List Bullet"]
    assert [p.text for p in bullets] == ["Revisão do protótipo", "Testes"]


def test_sections_left_out_of_the_template_stay_as_they_were(tmp_path):
    base_id, analysis = docx_base.save_base(lab_minutes())
    keep = [b for b in analysis.sections if b.key == "pauta"]
    spec = CustomSpec(
        base_docx=base_id, sections=[{"key": "pauta", "title": keep[0].title, "type": "bullets", "instructions": "x"}]
    )
    out = tmp_path / "ata.docx"
    docx_base.fill_base(
        docx_base.base_path(base_id),
        str(out),
        build_custom_template(spec),
        {"projeto": "P", "data": "1"},
        [],
        {"pauta": []},
    )
    text = all_text(Document(str(out)))
    assert "Texto antigo da discussão." in text
    assert "Nenhum item registrado." in text


def marked_minutes() -> bytes:
    doc = Document()
    p = doc.add_paragraph("Reunião do projeto {{projeto}} em {{data}}.")
    p.runs[0].italic = True
    doc.add_paragraph("Decisões")
    doc.add_paragraph("{{Decisões | lista}}")
    t = doc.add_table(rows=3, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "O quê", "Quem"
    t.rows[1].cells[0].text = "{{Tarefas}}"
    t.rows[2].cells[0].text = "linha velha"
    doc.add_paragraph("{{Resumo}}")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_markers_say_where_each_section_goes(tmp_path):
    base_id, analysis = docx_base.save_base(marked_minutes())
    assert analysis.mode == "markers"
    assert [(b.key, b.type) for b in analysis.sections] == [
        ("decisoes", "bullets"),
        ("tarefas", "table"),
        ("resumo", "paragraph"),
    ]
    assert [c["label"] for c in analysis.sections[1].columns] == ["O quê", "Quem"]
    out = tmp_path / "ata.docx"
    minutes = {"decisoes": ["Usar SQLite"], "tarefas": [{"o_que": "Migrar", "quem": "Ana"}], "resumo": "Tudo certo."}
    docx_base.fill_base(
        docx_base.base_path(base_id),
        str(out),
        template_for(base_id, analysis),
        {"projeto": "Dell", "data": "28/11/2026"},
        [],
        minutes,
    )
    doc = Document(str(out))
    assert doc.paragraphs[0].text == "Reunião do projeto Dell em 28/11/2026."
    assert all(r.italic for r in doc.paragraphs[0].runs if r.text.strip())
    text = all_text(doc)
    assert "{{" not in text and "linha velha" not in text
    assert [c.text for c in doc.tables[0].rows[1].cells] == ["Migrar", "Ana"]
    assert len(doc.tables[0].rows) == 2


def test_a_file_with_nothing_recognised_is_accepted_and_the_minutes_go_at_the_end(tmp_path):
    doc = Document()
    doc.add_paragraph("só um texto qualquer, sem títulos.")
    doc.add_paragraph("______________________ Coordenação")
    out = io.BytesIO()
    doc.save(out)
    base_id, analysis = docx_base.save_base(out.getvalue())
    assert analysis.mode == "fallback"
    assert [b.summary() for b in analysis.sections] == [
        {"key": "conteudo_da_ata", "title": "Conteúdo da ata", "type": "paragraph"}
    ]

    template = template_for(base_id, analysis)
    filled = tmp_path / "ata.docx"
    minutes = {"conteudo_da_ata": "Resumo da reunião.\nDecidiram seguir."}
    docx_base.fill_base(docx_base.base_path(base_id), str(filled), template, {}, [], minutes)
    texts = [p.text for p in Document(str(filled)).paragraphs]
    # The document stays; the minutes come before the signature line.
    assert texts == [
        "só um texto qualquer, sem títulos.",
        "Resumo da reunião.",
        "Decidiram seguir.",
        "______________________ Coordenação",
    ]


def test_not_a_docx_is_refused():
    with pytest.raises(docx_base.BaseDocxError, match=r"not a .docx"):
        docx_base.save_base(b"%PDF-1.4 not a word file")


def form_in_tables() -> bytes:
    """A partner form where everything is a table: bilingual header fields, revision history, one table per section."""
    doc = Document()

    def titled(title, rows, cols=1):
        t = doc.add_table(rows=1 + rows, cols=cols)
        title_cell = t.rows[0].cells[0]
        if cols > 1:
            title_cell = title_cell.merge(t.rows[0].cells[cols - 1])
        title_cell.paragraphs[0].add_run(title).bold = True
        doc.add_paragraph()
        return t

    info = titled("Informação Geral General Info", 4, cols=2)
    for row, (label, value) in zip(
        info.rows[1:],
        [
            ("Projeto Project", "[NOME PROJETO]"),
            ("Data Date (DD/MM/YYYY)", "12/05/2026 (005ª reunião)"),
            ("Hora Time (UTC/GMT -3)", "11:00-12:00"),
            ("Participantes / Attendees", "Ana (UFCG), Eva (UFCG)"),
        ],
        strict=True,
    ):
        row.cells[0].paragraphs[0].add_run(label).bold = True
        row.cells[1].text = value
    hist = titled("Histórico de Revisões Revision History", 2, cols=3)
    for cell, text in zip(
        hist.rows[1].cells, ["Data Date (DD/MM/YYYY)", "Autor Author", "Mudanças Changes"], strict=True
    ):
        cell.text = text
    for cell, text in zip(hist.rows[2].cells, ["12/05/2026", "[AUTOR]", "Versão Inicial"], strict=True):
        cell.text = text
    pauta = titled("Pauta Key Points", 1)
    cell = pauta.rows[1].cells[0]
    cell.paragraphs[0].text = "Avanços no frontend"
    cell.paragraphs[0].style = "List Number"
    cell.add_paragraph("Avanços no backend", style="List Number")
    decisoes = titled("Decisões Decisions", 1)
    decisoes.rows[1].cells[0].paragraphs[0].text = "N/A"
    decisoes.rows[1].cells[0].paragraphs[0].style = "List Number"
    acoes = titled("Pontos de Ação Action Points", 2, cols=3)
    for cell, text in zip(acoes.rows[1].cells, ["Ação", "Responsável", "Prazo"], strict=True):
        cell.text = text
    for cell, text in zip(acoes.rows[2].cells, ["ação velha", "Fulano", "01/01"], strict=True):
        cell.text = text
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_a_form_made_of_tables_has_its_sections_and_bilingual_fields_found(tmp_path):
    base_id, analysis = docx_base.save_base(form_in_tables())
    assert analysis.mode == "automatic"
    assert [b.summary() for b in analysis.sections] == [
        {"key": "pauta_key_points", "title": "Pauta Key Points", "type": "bullets"},
        {"key": "decisoes_decisions", "title": "Decisões Decisions", "type": "bullets"},
        {
            "key": "pontos_de_acao_action_points",
            "title": "Pontos de Ação Action Points",
            "type": "table",
            "columns": [
                {"key": "acao", "label": "Ação"},
                {"key": "responsavel", "label": "Responsável"},
                {"key": "prazo", "label": "Prazo"},
            ],
        },
    ]
    assert set(analysis.fields) == {"projeto", "data", "horario", "participantes"}

    template = template_for(base_id, analysis)
    filled = tmp_path / "ata.docx"
    minutes = {
        "pauta_key_points": ["Revisão do protótipo", "Testes"],
        "decisoes_decisions": ["Publicar na sexta"],
        "pontos_de_acao_action_points": [{"acao": "Escrever testes", "responsavel": "Ana", "prazo": "30/11"}],
    }
    header = {"projeto": "Controle Remoto", "data": "28/11/2026", "horario": "10:00 – 11:00"}
    docx_base.fill_base(
        docx_base.base_path(base_id), str(filled), template, header, ["Ana (UFCG)", "Bia (Dell)"], minutes
    )

    doc = Document(str(filled))
    info, hist, pauta, decisoes, acoes = doc.tables
    assert [r.cells[1].text for r in info.rows[1:]] == [
        "Controle Remoto",
        "28/11/2026",
        "10:00 – 11:00",
        "Ana (UFCG), Bia (Dell)",
    ]
    # The revision history is about the document, not the meeting: it stays as it was.
    assert [c.text for c in hist.rows[1].cells] == ["Data Date (DD/MM/YYYY)", "Autor Author", "Mudanças Changes"]
    assert hist.rows[2].cells[0].text == "12/05/2026"
    # Title rows stay; the content cell gets the items with the list style; the old content goes.
    assert pauta.rows[0].cells[0].text == "Pauta Key Points"
    assert [p.text for p in pauta.rows[1].cells[0].paragraphs] == ["Revisão do protótipo", "Testes"]
    assert pauta.rows[1].cells[0].paragraphs[1].style.name == "List Number"
    assert [p.text for p in decisoes.rows[1].cells[0].paragraphs] == ["Publicar na sexta"]
    assert [c.text for c in acoes.rows[1].cells] == ["Ação", "Responsável", "Prazo"]
    assert [c.text for c in acoes.rows[2].cells] == ["Escrever testes", "Ana", "30/11"]
    assert len(acoes.rows) == 3


def test_custom_spec_checks_the_base_file_and_its_sections():
    base_id, _ = docx_base.save_base(lab_minutes())
    with pytest.raises(ValueError, match="not in the Word file"):
        CustomSpec(
            base_docx=base_id, sections=[{"key": "riscos", "title": "Riscos", "type": "bullets", "instructions": "x"}]
        )
    with pytest.raises(ValueError, match="is a bullets in the Word file"):
        CustomSpec(
            base_docx=base_id, sections=[{"key": "pauta", "title": "Pauta", "type": "paragraph", "instructions": "x"}]
        )
    with pytest.raises(ValueError, match="was not found"):
        CustomSpec(
            base_docx="0" * 32, sections=[{"key": "pauta", "title": "Pauta", "type": "bullets", "instructions": "x"}]
        )


def test_preview_marks_where_the_minutes_go():
    base_id, _ = docx_base.save_base(lab_minutes())
    doc = Document(io.BytesIO(docx_base.preview_bytes(base_id)))
    text = all_text(doc)
    assert "«data»" in text and "«PAUTA: item gerado pela IA»" in text and "Item antigo" not in text
    only = Document(io.BytesIO(docx_base.preview_bytes(base_id, ["pauta"])))
    assert "Texto antigo da discussão." in all_text(only)
