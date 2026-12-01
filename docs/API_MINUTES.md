# GravAI — API de geração de atas (`/minutes/*`)

Contrato HTTP para gerar atas de reunião (`.docx`) a partir de transcrições ou gravações feitas pelo GravAI. Este documento é a referência para qualquer cliente da API: a página de demonstração do próprio GravAI, o SGL ou um script.

Versão do contrato: **1.8** (01/12/2026). Mudanças incompatíveis sobem a versão principal (2.0); acréscimos que não quebram clientes antigos sobem a secundária. Implementado em `gravai/api/minutes.py`; o Swagger em `/docs` mostra os schemas exatos.

| Versão | O que mudou |
|---|---|
| 1.0 (01/10/2026) | Primeira versão: templates, três formas de criar job, acompanhamento e download. |
| 1.1 (23/10/2026) | `project_id` opcional nos jobs e filtro `GET /minutes/jobs?project_id=` (3, 3.5, 4.1, 4.5); LLM online como padrão (Groq, `openai/gpt-oss-120b`). Nada que funcionava na 1.0 mudou. |
| 1.2 (24/10/2026) | Fluxo da aba de reunião do SGL (3.6): encerrar a gravação (`POST /minutes/jobs/{id}/stop`, 4.6), data e horário preenchidos pela gravação (3.3), aviso de conclusão por webhook (`callback_url`, 4.7) e chave de acesso opcional (`X-API-Key`, 1.1). Com `API_KEY` vazio, nada que funcionava na 1.1 mudou. |
| 1.3 (27/10/2026) | Modelo de ata a partir de uma descrição em texto (`POST /minutes/templates/draft`, 3.7). As chamadas ao LLM passam a esperar e tentar de novo quando o provedor limita o uso (429), em vez de falhar o job na hora (`llm_unreachable` só depois das novas tentativas). Nada que funcionava na 1.2 mudou. |
| 1.4 (05/11/2026) | O bot sai sozinho quando fica só na chamada (`LEAVE_WHEN_ALONE_SECONDS`, 3.3). Várias reuniões gravadas ao mesmo tempo, até `MAX_CONCURRENT_RECORDINGS` (3.3, 7); etapa nova `waiting` (gravada, esperando a vez de transcrever; 4.1); jobs já gravados sobrevivem a um reinício da API (8). O `409` de `record-and-generate` passa a significar "todos os gravadores ocupados". |
| 1.5 (09/11/2026) | `result` traz `llm_calls` e `llm_usage`: os tokens que a ata gastou no LLM (4.1). Cada ata também aparece no log da API e numa linha de `<SAVE_DIR>/llm_usage.csv`. Tamanho de cada parte da transcrição configurável (`LLM_MAX_CHARS`, padrão 12 mil caracteres, antes 24 mil fixos), para caber no plano gratuito da Groq; um pedido maior que o limite por minuto do plano falha na hora com `llm_unreachable`, em vez de esperar as novas tentativas. |
| 1.6 (19/11/2026) | Os três templates fixos abrem com a seção opcional `resumo_topicos` (lista curta de tópicos; 2, 4.4): na junção das partes ela é refeita, não concatenada, e no `.docx` não aparece quando vem vazia. O template `professores` deixou de ter os campos de cabeçalho `professores` e `tipo` (2); se vierem, são ignorados. Quando as atas parciais não cabem num pedido, a junção é feita em etapas (`llm_calls` conta cada etapa, 4.1). |
| 1.7 (30/11/2026) | "Word próprio": a ata pode sair no Word da própria pessoa (`POST /minutes/templates/docx` e a prévia, 3.8; campo `custom.base_docx`, 3.4). Download em PDF (`GET /minutes/jobs/{id}/download?format=pdf`, 4.3), convertido pelo LibreOffice (`SOFFICE_PATH`, 7). Títulos, campos e colunas do `.docx` saem em português e, em itálico, em inglês ("DECISÕES / *DECISIONS*"); o conteúdo é escrito no idioma da transcrição. Inglês opcional nos modelos personalizados (`title_en`, `label_en`, 3.4), proposto pelo rascunho (3.7) e por `POST /minutes/templates/translate` (3.7). Idioma falado na reunião em `record-and-generate` (`language`, 3.3). Os templates `dell` e `professores` deixaram de ter o campo `numero` (Ata nº); se vier, é ignorado. |
| 1.9 (01/12/2026) | "Word próprio" aceita qualquer `.docx`: tabelas com título na primeira linha viram seções, rótulos de campo bilíngues em células ("Data Date (DD/MM/YYYY)") são reconhecidos, "Histórico de revisões" fica intacto, e um arquivo sem nada reconhecido ganha a seção `conteudo_da_ata` no fim, em vez do `422` (3.8). |
| 1.8 (01/12/2026) | Cada cenário de falha tem o próprio código: `not_admitted` (o bot não foi admitido: recusado, a reunião acabou ou `LOBBY_TIMEOUT_SECONDS` na sala de espera), `join_cancelled` (cancelado na sala de espera), `join_failed` (o link não abriu a reunião), `no_audio` (o bot entrou, mas nada foi gravado ou ninguém falou); `recording_failed` fica só para a gravação que parou com erro (4.1). Etapa nova `joining` antes de `recording`: o bot está abrindo a reunião ou esperando na sala de espera. `POST /minutes/jobs/{id}/stop` em `joining` cancela a entrada (4.6). `POST /minutes/jobs/{id}/retry` refaz um job que falhou: o bot entra de novo quando nada foi gravado, ou transcreve/gera de novo a partir da gravação guardada (4.8). `participants` aceita `{"name", "institution"}` e a ata mostra "Nome (Instituição)" (3). Provedor, modelo, chave e preço do LLM escolhidos por tela (`/minutes/settings/llm`, 3.9, com `ADMIN_API_KEY`); com preço, `llm_usage` traz `cost_usd` e `cost_per_meeting_hour_usd` (4.1). |

---

## 1. Visão geral

Gerar uma ata é lento (de alguns segundos a vários minutos, conforme o LLM e os limites do provedor; horas quando inclui gravar a reunião). Por isso a API é **assíncrona**: cada `POST` cria um *job*, devolve o `job_id` imediatamente e o cliente consulta o status até ele terminar.

```
cliente ──POST /minutes/from-transcript──► API  (202 Accepted, {"id": "..."} )
cliente ──GET  /minutes/jobs/{id}────────► API  (status: queued → running → done | failed)
cliente ──GET  /minutes/jobs/{id}/download► API  (arquivo .docx)
```

Três maneiras de criar um job, da mais simples à mais completa:

| Endpoint | Entrada | Faz |
|---|---|---|
| `POST /minutes/from-transcript` | transcrição já pronta (lista de falas) | LLM → `.docx` |
| `POST /minutes/from-recording` | pasta de uma gravação já transcrita pelo GravAI | normaliza transcrição → LLM → `.docx` |
| `POST /minutes/record-and-generate` | link de reunião do Teams | grava → transcreve → normaliza → LLM → `.docx` |

Base URL de desenvolvimento: `http://localhost:8000`. Todos os corpos são JSON em UTF-8. Datas e horas em texto, no formato que vai aparecer na ata (a API não converte).

### 1.1 Chave de acesso

Quando o servidor tem `API_KEY` configurada (seção 7), toda chamada a `/minutes/*` e às rotas de gravação (`/record_meeting`, `/transcribe`, `/record_meeting_and_transcribe`, `/analyze_transcript`) precisa do cabeçalho:

```
X-API-Key: <a chave combinada>
```

Sem ele, ou com a chave errada → `401`. A chave fica **no servidor do SGL** (nunca no JavaScript de uma página, onde qualquer um a leria). A página `/demo`, o Swagger (`/docs`) e o contrato (`/openapi.json`) continuam abertos; a `/demo` pede a chave na primeira resposta `401` e a guarda só na aba aberta. Com `API_KEY` vazia (padrão), nenhuma chave é pedida.

---

## 2. Templates

### `GET /minutes/templates`

Lista os modelos de ata disponíveis e os campos de cabeçalho que cada um espera. Serve para o cliente montar o formulário sem conhecer os templates de antemão.

**Resposta `200`**

```json
{
  "templates": [
    {
      "id": "dell",
      "name": "Ata Dell",
      "description": "Reunião com Dell Technologies. Tópicos, resumo, decisões, plano de ação e próxima reunião.",
      "header": [
        {"key": "projeto", "label": "Projeto", "required": true,  "format": null,          "values": null, "default": null},
        {"key": "data",    "label": "Data",    "required": true,  "format": "DD/MM/AAAA",  "values": null, "default": null},
        {"key": "horario", "label": "Horário", "required": false, "format": "HH:MM – HH:MM", "values": null, "default": null}
      ],
      "participants": {"source": "transcript", "label": "Participantes"},
      "sections": [
        {"key": "resumo_topicos", "title": "RESUMO EM TÓPICOS", "type": "bullets", "columns": []},
        {"key": "topicos",   "title": "TÓPICOS DISCUTIDOS", "type": "topics",    "columns": []},
        {"key": "resumo",    "title": "RESUMO DA REUNIÃO",  "type": "paragraph", "columns": []},
        {"key": "decisoes",  "title": "DECISÕES",           "type": "table", "columns": [{"key": "id", "label": "Nº"}, {"key": "decisao", "label": "Decisão"}, {"key": "aprovada_por", "label": "Aprovada por"}]},
        {"key": "plano_acao","title": "PLANO DE AÇÃO",      "type": "table", "columns": [{"key": "id", "label": "ID"}, {"key": "acao", "label": "Ação / Entregável"}, {"key": "responsavel", "label": "Responsável"}, {"key": "prazo", "label": "Prazo"}, {"key": "status", "label": "Status"}]}
      ]
    },
    {"id": "professores", "...": "..."},
    {"id": "daily", "...": "..."},
    {"id": "custom", "name": "Ata personalizada", "description": "Seções e tom definidos na requisição (campo custom).", "header": ["..."], "sections": []}
  ]
}
```

Campos de cabeçalho por template (fonte: `gravai/minutes/templates/*.json`):

| Template | Campos (`*` = obrigatório) |
|---|---|
| `dell` | `projeto*`, `data*`, `horario` |
| `professores` | `projeto*`, `data*`, `horario` |
| `daily` | `projeto*`, `data*` (formato `DD/MM/AAAA · HH:MM – HH:MM`) |
| `custom` | `projeto*`, `data*`, `horario` |

O cabeçalho é **sempre** preenchido pelo cliente, nunca pelo LLM. `format` é só uma dica de exibição; a API grava o texto como veio.

---

## 3. Criar jobs

Os três `POST` compartilham o bloco de **especificação da ata**:

```json
{
  "template": "dell",
  "header": {"projeto": "Portal de Suporte", "data": "29/09/2026", "horario": "14:00 – 14:45"},
  "project_id": "sgl-42",
  "participants": ["Ana", "Bruno", "Carla", "Diego"],
  "custom": null,
  "callback_url": "https://sgl.lab/api/atas/webhook"
}
```

| Campo | Tipo | Obrigatório | Descrição |
|---|---|---|---|
| `template` | string | sim | `dell`, `professores`, `daily` ou `custom`. |
| `header` | objeto | sim | Chaves conforme `GET /minutes/templates`. Faltando campo obrigatório → `422`. Chaves desconhecidas são ignoradas. |
| `project_id` | string (1 a 100 caracteres) | não | Identificador do projeto no sistema cliente (no SGL, o id do projeto). A API não interpreta: só guarda no job e permite listar por ele (4.5). Omitido → `null`. Ver 3.5. |
| `participants` | lista de strings ou de `{"name", "institution"}` | não | Nomes a listar na ata. Quando omitido, a API usa os falantes da transcrição. Quando informado, substitui a lista da transcrição **só na seção de participantes**; os nomes dentro do texto continuam sendo os da transcrição. Com `institution` (opcional, até 120 caracteres), a ata mostra "Nome (Instituição)"; dá para misturar strings e objetos na mesma lista. `result.participants` traz só os nomes. |
| `custom` | objeto | só quando `template = "custom"` | Ver 3.4. |
| `callback_url` | URL `http`/`https` | não | Para onde a API faz um `POST` com o job quando ele terminar (`done` ou `failed`). Ver 4.7. |

### 3.1 `POST /minutes/from-transcript`

Caminho principal. O cliente já tem a transcrição (de uma gravação anterior do GravAI, de outro sistema ou digitada) e quer só a ata.

**Corpo**

```json
{
  "template": "dell",
  "header": {"projeto": "Portal de Suporte", "data": "29/09/2026", "horario": "14:00 – 14:45"},
  "participants": null,
  "utterances": [
    {"speaker": "Carla", "start": 0.0,  "end": 9.5,  "text": "Boa tarde pessoal, vamos começar..."},
    {"speaker": "Ana",   "start": 10.0, "end": 14.0, "text": "Boa tarde Carla. Antes disso..."}
  ]
}
```

| Campo | Tipo | Regras |
|---|---|---|
| `utterances` | lista | Mínimo 1 item. Ordem cronológica (a API reordena por `start` se vier fora de ordem). |
| `utterances[].speaker` | string | Nome exatamente como deve aparecer na ata. |
| `utterances[].start`, `end` | número (segundos) | `end > start`. Contados do início da reunião. Só servem de orientação ao modelo; não entram na ata. |
| `utterances[].text` | string | Texto da fala. Vazio é descartado. |

**Resposta `202 Accepted`**: o objeto de job (seção 4) com `status: "queued"`.

### 3.2 `POST /minutes/from-recording`

Para uma reunião que o GravAI já gravou e transcreveu (`POST /transcribe` do GravAI gerou `session_transcription.json` na pasta).

**Corpo**

```json
{
  "template": "professores",
  "header": {"projeto": "TCC GravAI", "data": "29/09/2026", "professores": "Prof. Fulano"},
  "tracks_dir": "./tmp/5d3136ef-0d7f-4664-a8d8-28ecc6b4929e_tracks"
}
```

| Campo | Regras |
|---|---|
| `tracks_dir` | Pasta `*_tracks` de uma gravação, relativa à raiz do GravAI ou absoluta. Deve conter `session_transcription.json` ou os arquivos `track_*_transcription_segments.json` + `vad_timeline.json`. Pasta inexistente → `404`. Pasta sem transcrição → `422`. |

A API roda a normalização da transcrição (junta as tracks de cada participante, remove alucinações e duplicatas) e segue como em 3.1.

### 3.3 `POST /minutes/record-and-generate`

Fluxo completo: o bot entra na reunião, grava até ela acabar, transcreve, normaliza e gera a ata. O job fica em `running` por toda a reunião.

**Corpo**

```json
{
  "template": "daily",
  "header": {"projeto": "GravAI", "data": "01/10/2026 · 09:00 – 09:15"},
  "meeting_url": "https://teams.live.com/meet/...",
  "max_recording_seconds": 7200
}
```

| Campo | Regras |
|---|---|
| `meeting_url` | Link do Teams (`teams.live.com` ou `teams.microsoft.com`). Outro domínio → `400`. |
| `max_recording_seconds` | Opcional, mínimo 60. Teto de segurança caso o fim da reunião não seja detectado. Padrão: `MAX_RECORDING_SECONDS` do servidor (7200). |
| `language` | Opcional, `pt` ou `en`: o idioma falado na reunião, passado ao Whisper. A ata é escrita nesse idioma. Padrão: `WHISPER_LANGUAGE` do servidor (`pt`). |

**Fim da gravação.** O bot sai da reunião quando:

- o Teams mostra que ela acabou (organizador encerrou para todos) ou que ele foi removido;
- ele fica **sozinho na chamada** por `LEAVE_WHEN_ALONE_SECONDS` (padrão 120 s), depois de alguém ter estado lá: todos saíram sem encerrar. Numa reunião ainda vazia, ele espera pelo menos 15 min pelas pessoas;
- o cliente pede (`POST /minutes/jobs/{id}/stop`, 4.6);
- `max_recording_seconds` estoura.

O que foi gravado segue para transcrição e ata em todos os casos. Ficar sozinho é detectado pelo aviso que o Teams mostra ("Waiting for others to join"); se o Teams mudar esse texto, valem os outros três critérios.

**Data e horário pela gravação.** Só nesta rota, os campos de cabeçalho cujo `format` é `DD/MM/AAAA`, `HH:MM – HH:MM` ou `DD/MM/AAAA · HH:MM – HH:MM` podem ser omitidos ou enviados vazios: a API preenche com o momento em que o bot entrou e saiu da reunião, no fuso `TIMEZONE` do servidor. Ex.: no `dell`, `{"projeto": "X"}` vira `{"projeto": "X", "data": "24/10/2026", "horario": "10:05 – 11:10"}`. Campo enviado pelo cliente nunca é sobrescrito. O cabeçalho final aparece no job (`header`) e na ata.

**Várias reuniões ao mesmo tempo.** O servidor grava até `MAX_CONCURRENT_RECORDINGS` reuniões simultâneas (padrão 3), por exemplo de projetos diferentes no mesmo horário: cada uma tem o próprio bot e a própria pasta. Quando todos os gravadores estão em uso (contando as gravações em andamento e os jobs `record_and_generate` ainda na fila), a resposta é `409` com `detail` explicando. Depois de gravadas, transcrição e geração da ata seguem **uma reunião por vez** (etapa `waiting` enquanto esperam), porque o Whisper e o LLM atendem um pedido por vez.

### 3.4 Ata personalizada (`template = "custom"`)

O cliente descreve a ata em vez de escolher um modelo fixo. Duas formas, excludentes:

**(a) Instruções livres** — o LLM organiza o conteúdo como achar melhor, em uma única seção de texto:

```json
{
  "template": "custom",
  "header": {"projeto": "Sprint 12", "data": "01/10/2026"},
  "custom": {
    "name": "Ata de retrospectiva",
    "tone": "Informal, direto, sem jargão.",
    "instructions": "Quero um resumo do que foi bom, do que foi ruim e uma lista de ações para a próxima sprint."
  },
  "utterances": ["..."]
}
```

**(b) Seções declaradas** — o cliente define a estrutura e o LLM preenche cada seção:

```json
{
  "template": "custom",
  "header": {"projeto": "Sprint 12", "data": "01/10/2026"},
  "custom": {
    "name": "Ata de retrospectiva",
    "tone": "Informal, direto.",
    "sections": [
      {"key": "bom",   "title": "O que foi bom",  "type": "bullets",   "instructions": "Pontos positivos citados pelo time."},
      {"key": "ruim",  "title": "O que foi ruim", "type": "bullets",   "instructions": "Problemas citados.", "allow_empty": true},
      {"key": "acoes", "title": "Ações",          "type": "table",     "instructions": "Tarefas com dono.",
       "columns": [{"key": "acao", "label": "Ação"}, {"key": "quem", "label": "Quem"}, {"key": "prazo", "label": "Prazo", "format": "DD/MM"}]}
    ]
  },
  "utterances": ["..."]
}
```

| Campo de `custom` | Regras |
|---|---|
| `name` | Opcional. Nome do modelo mostrado no prompt. Padrão: "Ata personalizada". |
| `title`, `subtitle` | Opcionais. Título e subtítulo impressos no `.docx`. Padrão: "ATA DE REUNIÃO". |
| `tone` | Opcional. Padrão: formal, terceira pessoa. |
| `instructions` | Forma (a). String não vazia. |
| `sections` | Forma (b). Lista com 1 a 15 seções. |
| `sections[].key` | Obrigatório, único, `snake_case` (`^[a-z][a-z0-9_]*$`). |
| `sections[].title` | Obrigatório. |
| `sections[].title_en`, `columns[].label_en` | Opcionais. O título em inglês, impresso em itálico depois do português no `.docx`. Sem ele, a API usa o seu glossário para os títulos comuns ("Decisões" → "Decisions"); um título fora do glossário sai só em português. |
| `sections[].type` | `paragraph`, `bullets`, `topics`, `table` ou `record`. |
| `sections[].instructions` | Obrigatório. O que o LLM deve colocar ali. |
| `sections[].allow_empty` | Opcional, padrão `true` (seção aparece mesmo vazia; o modelo não inventa). |
| `sections[].columns` / `fields` | Obrigatório para `table` / `record`. Cada item: `key`, `label`, e opcionalmente `format`, `values`, `default`, `instructions`. |
| `base_docx` | Opcional. Id de um Word enviado em 3.8: a ata é escrita dentro dele. Exige `sections`, cada uma encontrada naquele arquivo, com o mesmo tipo. |

Mandar `instructions` e `sections` juntos, ou nenhum dos dois → `422`.

### 3.5 Uso por projeto (SGL)

No SGL cada projeto tem as suas atas e pode ter o seu modelo de ata. A divisão de responsabilidades:

| Quem | Guarda / faz |
|---|---|
| **SGL** | Cadastro dos projetos, quem pode ver o quê, e o modelo de ata escolhido por projeto: o id de um template fixo (`dell`, `professores`, `daily`) ou o objeto `custom` completo (3.4), salvo no banco do SGL. |
| **API** | Gera a ata, guarda o job com o `project_id` recebido e lista os jobs por projeto. Não guarda projetos nem modelos personalizados. |

Fluxo:

1. Usuário abre o projeto `sgl-42` no SGL. O SGL lista as atas dele com `GET /minutes/jobs?project_id=sgl-42&status=done`.
2. Usuário pede uma ata nova. O SGL monta o corpo com o template do projeto (ou o `custom` salvo), o cabeçalho e `"project_id": "sgl-42"`, e chama um dos `POST` de 3.1 a 3.3.
3. O SGL acompanha o job (4.2) e oferece o download (4.3) quando terminar.

O modelo personalizado vai **inteiro em cada requisição**: assim a API não tem uma segunda cópia que possa ficar diferente da que está no SGL, e mudar o modelo de um projeto não exige nenhuma chamada extra.

### 3.6 Fluxo da aba de reunião do SGL

O caso principal da integração: na aba de reunião de um projeto, o usuário escolhe o modelo de ata, inicia a reunião, o bot grava e transcreve, e no fim a ata aparece no SGL.

```
Usuário (SGL)            Servidor do SGL                          API GravAI
─────────────            ───────────────                          ──────────
abre a aba de reunião ─► GET  /minutes/templates ───────────────► lista de modelos (cache: muda pouco)
escolhe modelo, cola
o link do Teams,
"Iniciar reunião" ─────► POST /minutes/record-and-generate ─────► 202 job (queued)
                         { template | custom, header: {projeto},
                           meeting_url, project_id, callback_url }
                         guarda job.id na reunião do SGL
                                                                   bot entra (admitir na sala de espera)
mostra a etapa ◄──────── GET  /minutes/jobs/{id} a cada 30 s ────► running · recording
"Encerrar reunião" ────► POST /minutes/jobs/{id}/stop ───────────► 202; o bot sai
                                                                   running · (waiting →) transcribing → generating → rendering
                         POST callback_url ◄────────────────────── job done (ou failed)
mostra a ata ◄────────── GET  /minutes/jobs/{id}/result ─────────► seções em JSON
"Baixar Word" ─────────► GET  /minutes/jobs/{id}/download ───────► .docx
```

Pontos de atenção:

1. **Chamadas pelo servidor do SGL.** Quem chama a API é o PHP do SGL, que guarda a chave. A API não aceita chamadas feitas pelo JavaScript de páginas de outro endereço (não há CORS), e a chave nunca deve ir para o navegador.
2. **O SGL guarda o `job.id`** na reunião dele. É por esse id que acompanha, encerra e baixa; o `project_id` serve para listar as atas do projeto.
3. **Cabeçalho mínimo:** `projeto` (e os obrigatórios do modelo que não são data/hora, como `professores` no template `professores`). Data e horário vêm da gravação (3.3).
4. **Admissão do bot.** O bot entra como convidado e pode ficar na sala de espera do Teams; alguém precisa admiti-lo. O job fica em `running · recording` desde que o bot começa a entrar.
5. **Acompanhar ou ser avisado.** Com `callback_url`, o SGL não precisa consultar até o fim: recebe o job pronto (4.7). Mesmo assim, consultar a cada 30 s enquanto a aba estiver aberta mostra a etapa ao usuário e serve de reserva se o aviso falhar.
6. **Várias reuniões ao mesmo tempo**, até o limite do servidor (3.3). Acima dele, a API responde `409`; o SGL deve mostrar "todos os gravadores estão ocupados, tente quando uma reunião terminar". Depois de encerrada, a reunião pode ficar em `waiting` alguns minutos se outra estiver sendo transcrita.
7. **Revisão.** A ata é um rascunho gerado por IA: o SGL deve deixar claro que precisa de revisão antes de ser distribuída (seção 8).

### 3.7 `POST /minutes/templates/draft` — modelo de ata a partir de uma descrição

Para a tela "personalizar ata": a pessoa descreve em texto como quer a ata, a IA propõe as **seções** (título, tipo, o que deve conter e, nas tabelas, as colunas), a pessoa revisa e salva como modelo do projeto. O que volta é um objeto `custom` pronto (3.4), aceito como está por qualquer `POST` de geração.

Descrever em texto e mandar como `custom.instructions` também funciona, mas a ata sai como **um bloco de texto só**. Passando pelo rascunho, ela sai **estruturada** (listas e tabelas separadas), como os modelos do laboratório.

**Corpo**

```json
{
  "description": "Quero o objetivo do projeto, os números combinados (preço, custo, metas), as escolhas de design com o motivo, as ideias descartadas e as próximas tarefas com quem faz e até quando.",
  "name": "Ata de kickoff",
  "tone": "Direto e informal."
}
```

| Campo | Regras |
|---|---|
| `description` | Obrigatório, 10 a 3000 caracteres. Como a pessoa quer a ata, em linguagem comum. |
| `name`, `tone` | Opcionais. Vão para o modelo como estão (`tone` até 300 caracteres). Sem `name`, a IA sugere um. |

**Resposta `200`** (síncrona: uma chamada ao LLM, em geral poucos segundos)

```json
{
  "custom": {
    "name": "Ata de kickoff",
    "tone": "Direto e informal.",
    "sections": [
      {"key": "objetivo_do_projeto", "title": "Objetivo do Projeto", "type": "paragraph", "instructions": "..."},
      {"key": "numeros_combinados", "title": "Números Combinados", "type": "table", "instructions": "...",
       "columns": [{"key": "item", "label": "Item"}, {"key": "valor", "label": "Valor"}]},
      {"key": "proximas_tarefas", "title": "Próximas Tarefas", "type": "table", "instructions": "...",
       "columns": [{"key": "tarefa", "label": "Tarefa"}, {"key": "responsavel", "label": "Responsável"}, {"key": "prazo", "label": "Prazo"}]}
    ]
  },
  "llm_model": "openai/gpt-oss-120b"
}
```

- As `key` são geradas pela API a partir dos títulos (`snake_case`, sem acento, únicas); a IA só propõe título, tipo, instruções e nomes de coluna. Tipos propostos: `paragraph`, `bullets`, `topics` e `table`.
- O rascunho é uma **proposta**: o cliente mostra para a pessoa editar (renomear, mudar tipo, tirar ou acrescentar seção) antes de salvar.
- Erros: `422` (descrição curta demais ou longa demais), `503` (`llm_unreachable`: LLM fora do ar, chave errada ou limite de uso que não passou após duas tentativas curtas), `502` (`llm_invalid_response`: a IA não devolveu seções aproveitáveis, mesmo tentando duas vezes). O `detail` traz o código e o motivo.
- Como a pessoa está esperando na tela, as novas tentativas por limite de uso são curtas (5 s e 15 s); o cliente deve usar um tempo limite de pelo menos 60 s nesta chamada.
- Cada seção vem com `title_en` (e cada coluna com `label_en`), o título em inglês que a ata mostra em itálico.

**Inglês dos títulos digitados à mão:** `POST /minutes/templates/translate` com `{"texts": ["Riscos do cliente", "Decisões"]}` (1 a 60 textos, até 200 caracteres cada) devolve `{"translations": ["Customer risks", "Decisions"]}`, na mesma ordem. Os títulos comuns vêm do glossário da API, sem LLM; os outros, de uma chamada ao LLM. Erros como no rascunho (`503`, `502`). Com `LLM_PROVIDER=fake`, os que não estão no glossário voltam iguais.

### 3.8 `POST /minutes/templates/docx` — a ata no Word da própria pessoa ("Word próprio")

A pessoa envia uma ata em Word que já usa, e as próximas atas saem **nesse mesmo arquivo**: logo, cabeçalho e rodapé, fontes, cores, margens, textos fixos e linhas de assinatura ficam iguais. A cada reunião mudam só o conteúdo das seções e os campos de cabeçalho.

**Corpo:** `multipart/form-data` com o arquivo no campo `file` (`.docx`, até 5 MB; `.doc` antigo e PDF não servem).

**Onde fica cada seção.** A API procura sozinha:

- **Automático:** cada parágrafo curto com cara de título (estilo de título do Word, tudo em maiúsculas ou tudo em negrito) abre uma seção, e o que vem embaixo, até o próximo título, é o conteúdo dela. O conteúdo define o tipo: uma tabela vira `table` (a primeira linha dá as colunas e a segunda dá a aparência de cada linha nova), uma lista vira `bullets`, texto vira `paragraph`. Linhas de assinatura (`_____`) encerram a última seção e ficam como estão. Uma **tabela com título na primeira linha** (uma célula só, como "Pauta" em cima do conteúdo) também é uma seção: conteúdo numa célula vira `bullets` ou `paragraph`; várias colunas viram `table`, com a segunda linha como títulos das colunas. Tabelas sobre o próprio documento ("Histórico de revisões", "Controle de versão") ficam como estão.
- **Sem nada reconhecido**, o arquivo é aceito mesmo assim (`mode: "fallback"`): uma seção `conteudo_da_ata` ("Conteúdo da ata", `paragraph`) entra no fim do documento, antes das linhas de assinatura, e o resto fica como está.
- **Marcações**, quando o arquivo tem alguma: um parágrafo só com `{{Nome da seção}}` (ou `{{Nome da seção | lista}}`) é onde a seção entra; `{{Nome}}` na primeira célula de uma linha de tabela faz dessa linha o modelo de uma seção `table`, com a linha de cima como títulos das colunas. Quando há marcações, a detecção automática não é usada.
- **Campos**, nos dois modos: "Data:", "Horário:", "Projeto:", "Participantes:" e "Nº:" fora das seções recebem os valores da reunião (num parágrafo ou numa célula de tabela com o valor na célula ao lado; na célula, o rótulo pode vir com o nome em inglês e uma dica: "Data Date (DD/MM/YYYY)", "Hora Time", "Participantes / Attendees"), e `{{data}}`, `{{horario}}`, `{{projeto}}`, `{{participantes}}` e `{{numero}}` são trocados em qualquer lugar, cabeçalho e rodapé do Word inclusive. Um título "Participantes" (ou "Presentes") recebe a lista de participantes em vez de virar seção para a IA.

**Resposta `201`**

```json
{
  "base_docx": "3f2a9c0e1b7d4e5f8a6b2c1d0e9f8a7b",
  "mode": "automatic",
  "sections": [
    {"key": "pauta", "title": "PAUTA", "type": "bullets"},
    {"key": "tarefas", "title": "TAREFAS", "type": "table",
     "columns": [{"key": "tarefa", "label": "Tarefa"}, {"key": "responsavel", "label": "Responsável"}, {"key": "prazo", "label": "Prazo"}]}
  ],
  "fields": ["data", "horario", "projeto", "participantes"],
  "custom": {
    "name": "Ata Semanal Lab",
    "base_docx": "3f2a9c0e1b7d4e5f8a6b2c1d0e9f8a7b",
    "sections": [{"key": "pauta", "title": "PAUTA", "type": "bullets", "instructions": "O que foi dito na reunião sobre pauta."}, "..."]
  }
}
```

- O `custom` volta pronto para ser revisado e mandado em qualquer `POST` de geração (3.4). O cliente pode mudar `name`, `tone` e as `instructions`, e **tirar** seções: uma seção que não vai no `custom` fica no Word exatamente como estava. Título, tipo e colunas são os do arquivo; mandar uma seção que não está nele, ou com outro tipo, dá `422`.
- A API guarda o arquivo em `<SAVE_DIR>/minutes/bases/<base_docx>.docx`. O SGL guarda só o `base_docx` junto do modelo do projeto. Se o arquivo sumir do servidor, os pedidos com aquele `base_docx` dão `422` e a pessoa precisa enviar o Word de novo.
- Erros: `422` (não é `.docx` ou não abre), `413` (mais de 5 MB). Um Word sem seções reconhecíveis não é mais recusado (ver "Sem nada reconhecido").

**Prévia:** `GET /minutes/templates/docx/{base_docx}/preview?sections=pauta,tarefas` devolve o `.docx` com «marcadores» onde a ata vai entrar (só nas seções listadas; sem `sections`, em todas), para o cliente mostrar o que vai mudar e o que fica. `404` se o arquivo não está no servidor.

---

### 3.9 `/minutes/settings/llm` — o LLM escolhido por tela (administradores)

Troca o provedor e o modelo que escrevem as atas sem mexer no `.env` nem reiniciar a API: vale a partir da próxima chamada ao LLM. O que é salvo aqui fica em `<SAVE_DIR>/llm_settings.json`, no servidor, e passa por cima de `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL` e `LLM_API_KEY`; sem nada salvo, vale o `.env`.

Acesso: além da `X-API-Key` (1.1), quando `ADMIN_API_KEY` está definida, estes endpoints exigem o cabeçalho `X-Admin-Key` com ela (`403` sem ele). No SGL, só administradores veem a tela, e quem chama o GravAI é o servidor do SGL.

| Método e caminho | O que faz |
|---|---|
| `GET /minutes/settings/llm` | O que está valendo: `source` (`screen` ou `env`), `provider`, `provider_label`, `base_url`, `model`, `api_key_set`, `api_key_hint` (só os 4 últimos caracteres, ex.: `"…9876"`), `price_input_per_mtok`, `price_output_per_mtok`, `updated_at` e a lista `providers` (`id`, `label`, `base_url`). **A chave nunca volta.** |
| `PUT /minutes/settings/llm` | Salva `{provider, model, base_url?, api_key?, price_input_per_mtok?, price_output_per_mtok?}`. `provider`: `groq`, `openai`, `gemini`, `deepinfra`, `openrouter`, `ollama` ou `custom` (este exige `base_url`; no `ollama`, `base_url` é o endereço do servidor). Sem `api_key`, mantém a chave já salva para o mesmo provedor; a chave de um provedor nunca é mandada para outro. Responde como o `GET`. `422` para provedor desconhecido. |
| `DELETE /minutes/settings/llm` | Volta ao `.env`. |
| `POST /minutes/settings/llm/test` | Mesmo corpo do `PUT`, **sem salvar**: manda um pedido curto ao modelo. `200` `{ok, model, seconds, reply}`; `502` com o erro do provedor (chave errada, modelo inexistente, sem saldo). |
| `GET /minutes/settings/llm/models?provider=&base_url=` | O catálogo do provedor (`GET {base_url}/models`, ou `/api/tags` no Ollama), para escolher o modelo numa lista. `502` se o provedor não responder. |

Preço (US$ por milhão de tokens de entrada e de saída): opcional. Com ele, cada ata informa `cost_usd` e `cost_per_meeting_hour_usd` em `result.llm_usage` (4.1) e nas colunas de mesmo nome de `llm_usage.csv`.

## 4. Acompanhar jobs

### 4.1 Objeto de job

Todas as respostas que envolvem job têm este formato:

```json
{
  "id": "6f1c2a0e-3b7d-4a7e-9f2a-0c1d2e3f4a5b",
  "kind": "from_transcript",
  "status": "done",
  "stage": null,
  "template": "dell",
  "header": {"projeto": "Portal de Suporte", "data": "29/09/2026", "horario": "14:00 – 14:45"},
  "project_id": "sgl-42",
  "created_at": "2026-10-01T14:03:12Z",
  "updated_at": "2026-10-01T14:04:40Z",
  "finished_at": "2026-10-01T14:04:40Z",
  "result": {
    "download_url": "/minutes/jobs/6f1c2a0e-3b7d-4a7e-9f2a-0c1d2e3f4a5b/download",
    "filename": "ata_dell_2026-10-01_portal-de-suporte.docx",
    "participants": ["Ana", "Bruno", "Carla", "Diego"],
    "utterances": 27,
    "parts": 1,
    "llm_model": "openai/gpt-oss-120b",
    "generation_seconds": 84.3,
    "llm_calls": 1,
    "llm_usage": {
      "prompt_tokens": 7770,
      "completion_tokens": 1519,
      "reasoning_tokens": 864,
      "total_tokens": 9289,
      "largest_call_tokens": 9289,
      "largest_prompt_tokens": 7770,
      "estimated": false,
      "meeting_minutes": 18.7
    }
  },
  "error": null
}
```

| Campo | Descrição |
|---|---|
| `id` | UUID do job. |
| `kind` | `from_transcript`, `from_recording` ou `record_and_generate`. |
| `status` | `queued` (na fila), `running` (executando), `done` (ata pronta), `failed` (erro; ver `error`). |
| `stage` | Só quando `running`: `joining` (o bot está abrindo a reunião ou esperando ser admitido na sala de espera), `recording` (o bot está dentro da reunião, gravando), `waiting` (gravada, esperando a vez de transcrever), `transcribing`, `normalizing`, `generating` (LLM), `rendering` (docx). `null` nos outros status. |
| `template`, `header`, `project_id` | Ecos da requisição (`project_id` é `null` quando não foi enviado). |
| `created_at`, `updated_at`, `finished_at` | ISO 8601 em UTC. `finished_at` é `null` até `done`/`failed`. |
| `result` | `null` até `done`. `parts` é em quantas partes a transcrição foi dividida para o LLM (1 = coube de uma vez; partes de até `LLM_MAX_CHARS` caracteres, 12 mil por padrão). `llm_calls` conta os pedidos ao LLM (uma por parte, mais a junção quando há mais de uma, que pode ter várias etapas em reuniões longas, mais as novas tentativas). `llm_usage` soma os tokens desses pedidos, como o provedor informou: `prompt_tokens` (entrada), `completion_tokens` (saída, incluindo `reasoning_tokens`, o raciocínio dos modelos gpt-oss), `total_tokens`, `largest_call_tokens` (o maior pedido, entrada mais saída), `largest_prompt_tokens` (a maior entrada de um pedido, que precisa caber no limite de tokens por minuto do plano: 8.000 no gratuito da Groq) e `meeting_minutes` (duração da transcrição). `estimated: true` quando o provedor não informou o uso (provedor `fake`) e os números foram estimados por caracteres (cerca de 4 por token). Com o preço do modelo salvo na tela de IA (3.9), também `cost_usd` (custo da ata em dólares) e `cost_per_meeting_hour_usd` (o mesmo custo levado a uma hora de reunião). Jobs anteriores à 1.5 não têm esses dois campos. |
| `error` | `null` exceto em `failed`. Objeto `{"code": "...", "message": "..."}`. |

Códigos de `error.code`:

| `code` | Significado | O que o cliente faz |
|---|---|---|
| `llm_unreachable` | O LLM não respondeu ou recusou a chamada: provedor online fora do ar, chave ausente ou inválida, sem saldo (402), limite de uso (429) mesmo depois de esperar e tentar de novo (pausas de 20, 40, 60, 90 e 120 s), tempo esgotado; um pedido maior que o limite de tokens por minuto do plano (413 com `Requested` acima do `Limit`), que falha na hora, sem novas tentativas, e pede para baixar `LLM_MAX_CHARS`; ou servidor Ollama fora do ar / modelo não baixado. `message` traz o motivo. | Avisar o operador; tentar de novo mais tarde. |
| `llm_invalid_response` | O modelo não devolveu JSON válido ou deixou seção obrigatória vazia, mesmo após as tentativas. | Tentar de novo; se persistir, revisar a transcrição (muito curta ou sem conteúdo). |
| `empty_transcript` | Após a normalização não sobrou nenhuma fala. | Checar a gravação/transcrição. |
| `transcription_failed` | Whisper falhou ou não respondeu. A gravação continua guardada. | "Reprocessar transcrição" (`retry`, 4.8). |
| `not_admitted` | O bot ficou na sala de espera e não entrou: alguém recusou, a reunião acabou ou passou `LOBBY_TIMEOUT_SECONDS` (padrão 10 min). Nada foi gravado. `message` começa com o motivo (`rejected` ou `lobby_timeout`). | "Entrar novamente na reunião" (`retry`, 4.8). |
| `join_cancelled` | A entrada foi cancelada (`stop`) enquanto o bot esperava na sala de espera. Nada foi gravado. | "Entrar novamente na reunião" (`retry`). |
| `join_failed` | O link não abriu a reunião (Teams fora do ar, link errado, tela de entrada não apareceu). | Conferir o link; "Entrar novamente" (`retry`). |
| `recording_failed` | O bot entrou, mas a gravação parou com erro; ou não havia gravador livre. | Mostrar o detalhe; enviar o bot de novo se a reunião continua (`retry`). |
| `no_audio` | O bot esteve na reunião, mas nenhum áudio foi capturado ou ninguém falou. | Mostrar "Nenhum áudio registrado". `retry` responde `409`. |
| `internal` | Qualquer outro erro. `message` tem o detalhe. | Reportar. |

### 4.2 `GET /minutes/jobs/{id}`

Devolve o objeto de job. `404` se o id não existe.

**Polling recomendado:** a cada **5 s** para `from_transcript` e `from_recording`; a cada **30 s** para `record_and_generate` (que dura a reunião inteira). Parar quando `status` for `done` ou `failed`.

Duração típica com o padrão (Groq gratuito, `openai/gpt-oss-120b`): de 2 a 11 min para as reuniões do dataset, quase tudo esperando o limite de uso por minuto do provedor (a geração em si leva de 8 a 52 s). Com LLM local 7B em GPU, 30 s a 3 min para 1 h de reunião; em CPU, multiplique por 10.

### 4.3 `GET /minutes/jobs/{id}/download`

Devolve o `.docx` (`Content-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document`, `Content-Disposition: attachment; filename="..."`).

Com `?format=pdf`, devolve a mesma ata em PDF (`application/pdf`, mesmo nome com `.pdf`). O PDF é o próprio `.docx` convertido pelo LibreOffice no servidor, então tem a mesma aparência do Word, inclusive no Word próprio (3.8). A primeira vez leva alguns segundos; as seguintes reaproveitam o arquivo.

- `404`: job não existe.
- `409`: job ainda não terminou (`status` ≠ `done`) ou falhou.
- `422`: `format` diferente de `docx` ou `pdf`.
- `503` (só PDF): o servidor não tem o LibreOffice (`SOFFICE_PATH`, seção 7). O `.docx` continua disponível.
- `502` (só PDF): o LibreOffice não conseguiu converter.

### 4.4 `GET /minutes/jobs/{id}/result`

Devolve o **conteúdo da ata em JSON**, no formato das seções do template, antes de virar `.docx`. Útil para pré-visualizar na tela ou para avaliação da qualidade.

```json
{
  "template": "dell",
  "header": {"..."},
  "participants": ["Ana", "Bruno", "Carla", "Diego"],
  "minutes": {
    "resumo_topicos": ["Integração com a API de chamados aprovada", "..."],
    "topicos": [{"titulo": "Integração com a API de chamados", "resumo": "..."}],
    "resumo": "Reunião de acompanhamento do projeto...",
    "finalizado": ["..."],
    "em_andamento": ["..."],
    "ideias_propostas": [],
    "duvidas": ["..."],
    "pendencias": ["..."],
    "decisoes":   [{"id": "D1", "decisao": "...", "aprovada_por": "Carla"}],
    "plano_acao": [{"id": "A1", "acao": "...", "responsavel": "Carla", "prazo": "02/10", "status": "Pendente"}],
    "proxima_reuniao": {"data": "06/10/2026", "horario": "14:00", "pauta": "..."}
  }
}
```

`resumo_topicos` (desde a 1.6) é opcional: pode vir `[]`, e então não aparece no `.docx`. Formato de cada valor conforme o `type` da seção: `paragraph` → string; `bullets` → lista de strings; `topics` → lista de `{titulo, resumo}`; `table` → lista de objetos com as colunas (+ `id` quando o template numera); `record` → objeto com os campos. Mesmos códigos de erro de 4.3.

### 4.5 `GET /minutes/jobs`

Lista os jobs mais recentes, do mais novo para o mais antigo. Query, todos opcionais e combináveis:

| Parâmetro | Descrição |
|---|---|
| `limit` | Padrão 20, máximo 100. |
| `status` | `queued`, `running`, `done` ou `failed`. |
| `project_id` | Só os jobs criados com esse `project_id` (3.5). Jobs sem projeto só aparecem na listagem sem esse filtro. |

Exemplo: `GET /minutes/jobs?project_id=sgl-42&status=done&limit=50`.

### 4.6 `POST /minutes/jobs/{id}/stop`

O botão "Encerrar reunião": o bot sai do Teams e o job continua normalmente (transcrição, ata). Sem corpo. Responde `202` com o objeto de job (ainda em `running · recording`; a etapa muda nos segundos seguintes).

Em `running · joining` (bot na sala de espera) é o botão "Cancelar": o bot desiste de entrar e o job termina `failed` com `join_cancelled`.

- `404`: job não existe.
- `409`: o job não está gravando (outro tipo, ainda na fila, ou já em outra etapa), ou o bot ainda está abrindo o Teams; neste caso, tentar de novo em alguns segundos.

O bot confere o pedido a cada segundo, na sala de espera e dentro da reunião.

### 4.8 `POST /minutes/jobs/{id}/retry`

Refaz um job `failed`, com o mesmo `id`, template, cabeçalho e participantes. Sem corpo. Responde `202` com o objeto de job.

| O job falhou… | O que o retry faz | Estado depois |
|---|---|---|
| sem gravação (`not_admitted`, `join_cancelled`, `join_failed`, `recording_failed`) | O bot entra de novo na reunião ("Entrar novamente na reunião"). | `queued` |
| com a gravação guardada (`transcription_failed`, `empty_transcript`, `llm_*`, `internal`) | Transcreve de novo e gera a ata; se o Whisper já tinha terminado, reaproveita a transcrição e só gera ("Gerar ata novamente"). A reunião não é gravada de novo. | `running · waiting` |
| `from-transcript` ou `from-recording` | Gera de novo a partir da mesma entrada. | `queued` |

- `404`: job não existe.
- `409`: o job não está `failed`; `no_audio` (não há o que processar); a gravação não está mais no servidor; ou todos os gravadores estão ocupados.

### 4.7 Aviso de conclusão (`callback_url`)

Quando um job criado com `callback_url` termina (`done` ou `failed`), a API faz:

```
POST <callback_url>
Content-Type: application/json
X-API-Key: <API_KEY do servidor, quando configurada>

{ ...objeto de job (4.1)... }
```

- O receptor deve responder `2xx` em até 10 s e processar depois, se for demorado. Sem `2xx`, a API tenta mais duas vezes (após 2 s e 10 s) e desiste.
- O `X-API-Key` permite ao SGL confirmar que o aviso veio da API: comparar com a chave combinada e recusar se for diferente.
- Tratar o aviso pelo `id` do job, sem supor que chega exatamente uma vez: se a resposta do SGL se perder, o mesmo job pode chegar de novo.
- Jobs interrompidos por reinício da API (`internal`, "interrupted by restart") não geram aviso. Para não perder nenhum, o SGL pode conferir de tempos em tempos os jobs que ainda não recebeu (`GET /minutes/jobs?project_id=...`).
- O aviso não é enviado para jobs sem `callback_url`.

```json
{"jobs": [{"...objeto de job..."}, {"..."}]}
```

---

## 5. Erros síncronos (nas respostas HTTP)

Formato padrão do FastAPI:

```json
{"detail": "mensagem"}
```

Em `422` o `detail` é a lista de erros de validação do FastAPI (campo, mensagem).

| Status | Quando |
|---|---|
| `400` | `meeting_url` não é do Teams. |
| `401` | `API_KEY` configurada no servidor e cabeçalho `X-API-Key` ausente ou errado (1.1). |
| `404` | Job inexistente; `tracks_dir` inexistente. |
| `409` | Todos os gravadores ocupados (`MAX_CONCURRENT_RECORDINGS`); download/result de job não concluído; `stop` em job que não está gravando. |
| `422` | Corpo ou query inválidos: template desconhecido, campo obrigatório do cabeçalho ausente, `utterances` vazia, `custom` mal formado, `project_id` vazio ou com mais de 100 caracteres, `callback_url` que não é `http`/`https`, pasta sem transcrição. |
| `500` | Erro inesperado ao **criar** o job (erros durante a execução vão para `status: failed`, nunca para `500`). |

---

## 6. Exemplos com `curl`

```bash
# 1. Descobrir templates e campos
curl http://localhost:8000/minutes/templates

# 2. Criar um job a partir de uma transcrição (fixture do repositório)
curl -X POST http://localhost:8000/minutes/from-transcript \
  -H "Content-Type: application/json" \
  -d @datasets/reunioes/ES2004a/transcricao.json
# → 202 {"id": "6f1c...", "status": "queued", ...}

# 3. Consultar
curl http://localhost:8000/minutes/jobs/6f1c2a0e-3b7d-4a7e-9f2a-0c1d2e3f4a5b

# 4. Baixar quando status = done
curl -OJ http://localhost:8000/minutes/jobs/6f1c2a0e-3b7d-4a7e-9f2a-0c1d2e3f4a5b/download

# 5. Atas de um projeto (SGL): criar com project_id e listar só as dele
curl -X POST http://localhost:8000/minutes/from-transcript \
  -H "Content-Type: application/json" \
  -d '{"project_id":"sgl-42","template":"daily","header":{"projeto":"GravAI","data":"23/10/2026 · 09:00 – 09:15"},"utterances":[{"speaker":"Ana","start":0,"end":5,"text":"Ontem terminei o filtro por projeto."}]}'
curl "http://localhost:8000/minutes/jobs?project_id=sgl-42"

# 6. Gravação já transcrita
curl -X POST http://localhost:8000/minutes/from-recording \
  -H "Content-Type: application/json" \
  -d '{"template":"daily","header":{"projeto":"GravAI","data":"01/10/2026 · 09:00 – 09:15"},"tracks_dir":"./tmp/5d3136ef-0d7f-4664-a8d8-28ecc6b4929e_tracks"}'

# 7. Modelo de ata a partir de uma descrição (3.7)
curl -X POST http://localhost:8000/minutes/templates/draft -H "Content-Type: application/json" \
  -d '{"description":"Quero o objetivo, as decisões e as tarefas com responsável e prazo."}'
# → 200 {"custom": {"name": "...", "sections": [...]}, "llm_model": "..."}; mandar esse custom num POST com "template":"custom"

# 8. Aba de reunião do SGL (3.6), com chave de acesso
KEY="a chave do .env do servidor"
curl -X POST http://localhost:8000/minutes/record-and-generate \
  -H "Content-Type: application/json" -H "X-API-Key: $KEY" \
  -d '{"project_id":"sgl-42","template":"dell","header":{"projeto":"Portal de Suporte"},"meeting_url":"https://teams.live.com/meet/...","callback_url":"https://sgl.lab/api/atas/webhook"}'
# → 202 {"id": "6f1c...", "status": "queued", ...}; admitir o bot no Teams
curl -X POST -H "X-API-Key: $KEY" http://localhost:8000/minutes/jobs/6f1c2a0e-3b7d-4a7e-9f2a-0c1d2e3f4a5b/stop
```

> Os arquivos `datasets/reunioes/<id>/transcricao.json` têm exatamente o formato do corpo de `from-transcript` (mais um campo `meta`, ignorado pela API) e servem de exemplo de requisição.

Exemplo de polling em JavaScript (página de demonstração):

```js
async function waitForJob(id) {
  while (true) {
    const job = await (await fetch(`/minutes/jobs/${id}`)).json();
    if (job.status === "done" || job.status === "failed") return job;
    await new Promise(r => setTimeout(r, 5000));
  }
}
```

---

## 7. Configuração do servidor que afeta o cliente

| Variável (`.env`) | Efeito visível |
|---|---|
| `LLM_PROVIDER` | Quem gera a ata: `openai_compatible` (padrão, API online no formato da OpenAI), `ollama` (local) ou `fake` (texto marcador, sem LLM; só para demonstrar a estrutura). |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | Provedor e modelo online. Padrão: Groq (`https://api.groq.com/openai/v1`) com `openai/gpt-oss-120b`. O modelo aparece em `result.llm_model`. |
| `LLM_MAX_CHARS` | Caracteres da transcrição por pedido ao LLM (padrão 12000); reuniões maiores são divididas em partes e juntadas. Cada pedido precisa caber no limite de tokens por minuto do plano: 12000 cabe no gratuito da Groq (8000 tokens/min); 24000 manda reuniões de até ~30 min de uma vez, mas exige um plano pago. |
| `LLM_MAX_TOKENS` | Teto da resposta do provedor online (padrão 8000; modelos que raciocinam gastam parte dele antes de responder). |
| `OLLAMA_HOST`, `OLLAMA_MODEL`, `OLLAMA_NUM_CTX` | Servidor, modelo e contexto quando `LLM_PROVIDER=ollama`. |
| `LLM_TIMEOUT_SECONDS` | Tempo máximo de uma chamada ao LLM; estourar vira `failed` com `llm_unreachable`. |
| `MAX_RECORDING_SECONDS` | Teto padrão de `record-and-generate`. |
| `LEAVE_WHEN_ALONE_SECONDS` | Segundos sozinho na chamada antes de o bot sair (padrão 120; `0` desliga). |
| `LOBBY_TIMEOUT_SECONDS` | Segundos na sala de espera do Teams antes de o bot desistir (`not_admitted`; padrão 600; `0` = sem limite). |
| `MAX_CONCURRENT_RECORDINGS` | Quantas reuniões o servidor grava ao mesmo tempo (padrão 3). Cada uma abre um Chromium (~0,5 GB de RAM); ajustar à memória do servidor. |
| `SAVE_DIR` | Onde as gravações e os `.docx` são salvos, e os Word próprios enviados (`minutes/bases/`, 3.8). |
| `SOFFICE_PATH` | O `soffice` do LibreOffice, usado no PDF (4.3). Vazio (padrão): procura no PATH e nas pastas de instalação comuns. A imagem Docker já tem o LibreOffice; sem ele o PDF responde `503`. |
| `ADMIN_API_KEY` | Chave extra das configurações de IA (`X-Admin-Key`, 3.9). Vazia (padrão): só a `API_KEY` protege. |
| `API_KEY` | Chave exigida no cabeçalho `X-API-Key` (1.1) e enviada nos avisos de `callback_url` (4.7). Vazia (padrão): API aberta. Gerar com `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `TIMEZONE` | Fuso usado para escrever data e horário da gravação no cabeçalho (3.3). Padrão `America/Fortaleza` (Campina Grande, UTC−3). |

---

## 8. Garantias e limitações

- Jobs e seus arquivos persistem em SQLite e em disco; sobrevivem a reinício da API. Jobs que estavam `running` quando a API caiu voltam como `failed` (`internal`, "interrupted by restart").
- Gravações rodam em paralelo (até `MAX_CONCURRENT_RECORDINGS`); todo o resto (transcrição, LLM, `.docx`) roda **um job por vez**, na ordem em que ficou pronto para isso. Uma reunião sendo gravada não atrasa os jobs `from_transcript` e `from_recording`.
- Um job que já terminou de gravar (`waiting`) continua depois de um reinício da API; os que estavam gravando ou processando viram `failed` (`internal`, "interrupted by restart").
- A autenticação é uma chave única compartilhada (`API_KEY`), sem usuários nem permissões por projeto. Quem tem a chave pode listar qualquer projeto e mandar o bot a qualquer reunião: ela deve ficar só no servidor do SGL. O `project_id` organiza as atas, mas não protege; o controle de quem vê o quê fica no SGL. Mesmo com chave, a API deve ficar em rede interna.
- Os nomes dos participantes vêm do nome de exibição no Teams. Fala de duas pessoas no mesmo instante pode ser atribuída à pessoa errada; identificação por voz é a Parte 2 do projeto.
- O LLM é instruído a não inventar conteúdo, mas pode errar. A ata deve ser revisada por uma pessoa antes de ser distribuída; o campo "Ata gerada automaticamente pelo GravAI" no rodapé existe para isso.
