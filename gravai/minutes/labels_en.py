"""
English for the fixed words of the minutes: titles of sections, header labels,
column names. The Word file shows each one in Portuguese followed by the
English in italics ("DECISÕES / DECISIONS"); the content itself is written in
the language the meeting was held in.

The lab templates get their English from GLOSSARY when the JSON does not give
one (title_en, label_en, group_en). Custom models send their own English (the
draft proposes it and the person can edit it); a title missing from both shows
in Portuguese only.
"""

GLOSSARY = {
    # document and header
    "ata de reunião": "Meeting minutes",
    "ata de reunião com professores": "Minutes of meeting with professors",
    "reunião com dell technologies": "Meeting with Dell Technologies",
    "reunião interna de orientação": "Internal advising meeting",
    "alinhamento diário do time": "Daily team sync",
    "projeto": "Project",
    "data": "Date",
    "horário": "Time",
    "ata nº": "Minutes no.",
    "nº": "No.",
    "id": "ID",
    "participantes": "Participants",
    "quem estava": "Attendees",
    "time": "Team",
    # sections
    "conteúdo": "Content",
    "resumo": "Summary",
    "resumo em tópicos": "Key points",
    "tópicos discutidos": "Topics discussed",
    "resumo da reunião": "Meeting summary",
    "finalizado": "Completed",
    "em andamento": "In progress",
    "ideias e propostas": "Ideas and proposals",
    "dúvidas em aberto": "Open questions",
    "pendências": "Pending items",
    "decisões": "Decisions",
    "plano de ação": "Action plan",
    "próxima reunião": "Next meeting",
    "feito desde a última daily": "Done since the last daily",
    "como foi": "How it went",
    "em andamento hoje": "In progress today",
    "ideias": "Ideas",
    "dúvidas": "Questions",
    "travado / bloqueios": "Blocked / blockers",
    "combinados": "Agreements",
    "feedback dos professores": "Professors' feedback",
    "riscos": "Risks",
    "tarefas": "Tasks",
    "pauta": "Agenda",
    "objetivo": "Objective",
    # columns and fields
    "decisão": "Decision",
    "aprovada por": "Approved by",
    "ação / entregável": "Action / Deliverable",
    "ação": "Action",
    "responsável": "Owner",
    "prazo": "Due date",
    "status": "Status",
    "pauta prevista": "Planned agenda",
    "o que": "What",
    "quem": "Who",
    "até quando": "By when",
    "tarefa": "Task",
    "item": "Item",
    "detalhe": "Detail",
}

EMPTY_NOTE_EN = "No items recorded."
PAGE_EN = "Page"


def english(text: str | None) -> str | None:
    """The glossary's English for a Portuguese label, in the same case style (CAPS stays CAPS)."""
    if not text:
        return None
    found = GLOSSARY.get(text.strip().lower())
    if not found:
        return None
    return found.upper() if text.isupper() else found


def differs(pt: str | None, en: str | None) -> bool:
    """Only worth printing when there is an English text and it is not the same word ("Status", "Daily")."""
    return bool(en and en.strip() and en.strip().lower() != (pt or "").strip().lower())
