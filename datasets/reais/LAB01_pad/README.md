# LAB01_pad · mesma gravação da LAB01, recortada de novo com as janelas estendidas (26/11/2026)

Transcrição produzida no berlin com `POST /transcribe` na pasta `tmp/2322b085-a8f0-4afa-a2b9-d8d0016e4402_tracks`, depois do commit `d160d0a` (cada janela de fala começa 0,7 s antes e termina 0,5 s depois). Roteiro e gabarito em `../LAB01/gabarito.md`.

## Transcrição: antes × depois do recorte novo
| Falado | Antes | Depois |
|---|---|---|
| "Beatriz, como está…" | "Como está…" | "Atriz, como está…" |
| "base AMI" (2ª vez) | "AME" | "AMI" |
| "Vou revisar o termo…" | "ou realizar o tempo…" | "ou revisar o tempo…" |
| "Nossa próxima reunião… às 14 horas" | "A última reunião… dezembro de" | "Nossa próxima reunião… dezembro, de duas horas" |
| "Concordo, professor" | "…profissão" | "Concordo, professora" |
| "Finalizei a geração…" | "A geração…" | "A geração…" (continua cortado) |
| "O termo de consentimento…" | certo | "O tema de conceitamento…" (piorou) |

## Atas (gpt-oss-120b, prompt de 25/11), 2 execuções
- Próxima reunião 04/12 com o assunto certo nas 2.
- Execução 1: decisão "base AMI"; ações Beatriz (30/11) e **Rafael, revisar o termo, 02/12**: pela primeira vez o responsável certo.
- Execução 2: nenhuma decisão; tudo atribuído à Beatriz, inclusive "revisar… 02/12".
- Nas 2: "Tema de conceitamento ainda está pendente" copiado da transcrição como pendência; "Finalizado" vazio.
Saídas em `tmp/lab01/pad_1..2` (fora do git).
