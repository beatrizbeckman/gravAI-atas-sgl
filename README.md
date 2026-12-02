# GravAI · Atas de reunião geradas automaticamente

O GravAI entra numa reunião do Microsoft Teams como participante, grava o áudio de cada pessoa, transcreve com o Whisper e usa um modelo de linguagem (LLM) para escrever a **ata da reunião** em Word (`.docx`) ou PDF, seguindo o modelo de ata escolhido.

Este repositório é a **Parte 1 do Trabalho de Conclusão de Curso** (Ciência da Computação, UFCG, Laboratório LaCInA): a geração de atas sobre o GravAI e a integração com o **SGL**, o sistema de gestão de projetos do laboratório. No SGL, a aba **Reuniões** de cada projeto envia o bot para a reunião e mostra as atas quando ficam prontas.

---

## Sumário

1. [O problema](#1-o-problema)
2. [O que o sistema faz](#2-o-que-o-sistema-faz)
3. [Como funciona](#3-como-funciona)
4. [Organização do repositório](#4-organização-do-repositório)
5. [Como executar](#5-como-executar)
6. [Configuração](#6-configuração)
7. [API](#7-api)
8. [Modelos de ata](#8-modelos-de-ata)
9. [Integração com o SGL](#9-integração-com-o-sgl)
10. [Testes e qualidade de código](#10-testes-e-qualidade-de-código)
11. [Experimentos e avaliação](#11-experimentos-e-avaliação)
12. [Limitações conhecidas](#12-limitações-conhecidas)
13. [Trabalhos futuros](#13-trabalhos-futuros)
14. [Autoria e licença](#14-autoria-e-licença)

---

## 1. O problema

Escrever a ata é uma tarefa manual, demorada e, muitas vezes, adiada: alguém precisa anotar durante a reunião ou ouvir a gravação depois. No laboratório, as reuniões de projeto (com empresas parceiras, com professores e as dailies) seguem modelos de ata diferentes, e cada uma precisa registrar decisões, tarefas com responsável e prazo e a próxima reunião.

A proposta é automatizar esse caminho, do link da reunião até o documento pronto para revisar, mantendo a gravação e a transcrição no servidor do próprio laboratório.

## 2. O que o sistema faz

- **Bot de gravação para o Teams.** Entra pelo link da reunião, espera ser admitido do lobby e grava o áudio separado por participante. Sai sozinho quando a reunião termina, quando fica sozinho na chamada ou quando alguém pede para parar.
- **Transcrição** de cada participante com o Whisper (`whisper.cpp`), já com o nome de quem falou.
- **Ata com LLM**, em três modelos do laboratório (empresa, professores, daily) ou num **modelo personalizado**:
  - descrito em texto livre ("quero as decisões e as tarefas com responsável e prazo");
  - montado seção por seção;
  - ou a partir de um **Word da própria pessoa**, que é preenchido mantendo a formatação original.
- **Documento final** em `.docx` e PDF, com os títulos em português e inglês.
- **Reuniões longas.** A transcrição é dividida em partes, cada parte vira uma ata parcial e as parciais são consolidadas.
- **Várias reuniões ao mesmo tempo**: até `MAX_CONCURRENT_RECORDINGS` gravações em paralelo, com transcrição e geração uma de cada vez.
- **API HTTP assíncrona.** O cliente cria um trabalho (*job*), acompanha a etapa e baixa o resultado, com aviso de conclusão por *webhook* opcional.
- **Troca do LLM sem reiniciar.** Um administrador escolhe provedor, modelo, chave e preço por uma rota protegida. Cada ata registra os tokens usados e o custo estimado.
- **Páginas de demonstração** servidas pela própria API: `/demo` (gerar ata a partir de uma transcrição) e `/demo/sgl` (a aba Reuniões do SGL).

## 3. Como funciona

```
 link do Teams
      │
      ▼
 gravai/recording/        bot (Chromium sem interface) entra na reunião e grava
      │                   áudio da chamada + linha do tempo de quem está falando
      ▼
 gravai/slicing/          recorta um .wav por participante
      │
      ▼
 gravai/transcription/    Whisper transcreve cada participante
      │
      ▼
 gravai/minutes/          junta as falas em ordem → prompt → LLM → valida o JSON
      │                   → consolida as partes → .docx / PDF
      ▼
 ata_<modelo>_<data>_<projeto>.docx

 gravai/jobs/   executa tudo isso em segundo plano (fila em SQLite)
 gravai/api/    expõe a fila por HTTP: POST cria o job, GET acompanha e baixa
```

Pontos principais do desenho:

- **Três portas de entrada.** Quem já tem a transcrição não precisa gravar (`from-transcript`). Quem já gravou não precisa gravar de novo (`from-recording`). A aba do SGL usa o fluxo completo (`record-and-generate`).
- **O modelo de ata é um arquivo JSON, não código.** O mesmo JSON define o prompt enviado ao LLM e o layout do Word. Criar ou ajustar um modelo não exige mexer em Python.
- **O LLM só escreve o conteúdo.** Data, horário, projeto e participantes vêm da requisição e da gravação, nunca do modelo, para ele não inventar esses dados. A numeração de decisões e ações (D1, A1…) também é feita pelo código.
- **Resposta validada.** O LLM responde em JSON e o sistema confere o formato e as seções obrigatórias. Quando a resposta vem inválida, ele pede de novo explicando o erro. O código também corrige erros recorrentes, como nomes incompletos e decisões repetidas no plano de ação.
- **Provedor de LLM intercambiável.** Qualquer API no formato da OpenAI (Groq, OpenAI, Gemini, DeepInfra, OpenRouter), Ollama local ou `fake`, que gera texto de exemplo para rodar tudo sem LLM.
- **Trabalho assíncrono e persistente.** Gravar leva a reunião inteira, então nenhuma requisição fica aberta esperando. Os jobs ficam em SQLite e sobrevivem a reinícios da API.

Etapas que um job percorre: `recording` → `waiting` → `transcribing` → `normalizing` → `generating` → `rendering` → `done` (ou `failed`, com um código de erro).

## 4. Organização do repositório

| Caminho | Conteúdo |
|---|---|
| `gravai/recording/` | Bot do Teams (Playwright), captura de áudio por WebSocket e detecção de quem fala |
| `gravai/slicing/` | Recorte do áudio por participante |
| `gravai/transcription/` | Cliente do servidor Whisper |
| `gravai/minutes/` | Geração da ata: modelos, prompt, LLM, validação, Word e PDF |
| `gravai/minutes/templates/` | Modelos de ata em JSON (`dell`, `professores`, `daily`, `custom`) |
| `gravai/jobs/` | Fila de trabalhos em SQLite, *worker* e executores de cada tipo de job |
| `gravai/api/` | Aplicação FastAPI, rotas `/minutes/*`, chave de acesso e páginas de demonstração (`static/`) |
| `gravai/legacy/` | Código do GravAI original que não faz parte da ata (análise de debates) |
| `gravai/config.py` | Leitura das variáveis de ambiente |
| `datasets/` | Reuniões usadas em testes e experimentos (AMI traduzidas para pt-BR e reuniões reais do laboratório) |
| `experiments/` | Script de comparação de modelos de LLM e tabela de preços |
| `tests/` | Testes automatizados (pytest) |
| `docker/` | Imagens e arquivos do Docker Compose (API + Whisper) |

## 5. Como executar

### 5.1 Requisitos

- [Git](https://git-scm.com/downloads) e [uv](https://docs.astral.sh/uv/). O uv instala o Python 3.12 sozinho.
- Para gravar reuniões: [Docker](https://www.docker.com/) (para o Whisper) e o Chromium do Playwright.
- Para atas reais: uma chave de um provedor de LLM. A chave gratuita da [Groq](https://console.groq.com/keys) funciona com a configuração padrão.

```bash
winget install astral-sh.uv                        # Windows
curl -LsSf https://astral.sh/uv/install.sh | sh    # Linux / macOS
```

### 5.2 Instalação

```bash
git clone https://github.com/beatrizbeckman/gravAI-atas-sgl.git
cd gravAI-atas-sgl
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
uv sync                       # cria .venv a partir do uv.lock
```

No `.env`, escolha o LLM:

- `LLM_PROVIDER=fake` não usa nenhum LLM; a ata sai com texto de exemplo. Basta para ver o fluxo inteiro.
- `LLM_PROVIDER=openai_compatible` com `LLM_API_KEY` preenchida gera atas reais.

### 5.3 Ata a partir de uma transcrição (sem Teams e sem Whisper)

```bash
uv run fastapi dev gravai/api/app.py       # ou: make run-api
```

Abra <http://localhost:8000/demo>:

1. Escolha o modelo de ata.
2. Preencha o cabeçalho.
3. Clique num dos exemplos do dataset ou cole uma transcrição (`[00:12] Ana: Bom dia, vamos começar.`).
4. Clique em **Gerar ata** e acompanhe o progresso.
5. Baixe o Word ou o PDF.

A documentação interativa das rotas fica em <http://localhost:8000/docs>.

> No Windows, se aparecer `UnicodeEncodeError: 'charmap'`, rode `$env:PYTHONUTF8 = "1"` no mesmo terminal e inicie de novo.

### 5.4 Gravando uma reunião do Teams

1. Instale o Chromium do bot (uma vez):
   ```bash
   uv run playwright install chromium
   uv run playwright install-deps chromium     # só no Linux
   ```
2. Suba o Whisper em Docker. O primeiro build baixa o modelo e demora.
   ```bash
   docker compose --env-file .env -f docker/docker-compose-whisper.yaml up -d --build whisper
   ```
   Num notebook, use `WHISPER_MODEL=large-v3-turbo`, que gasta cerca de metade da memória do `large-v3`, e reserve pelo menos 5 GB de RAM para o Docker.
3. Inicie a API (seção 5.3) e abra <http://localhost:8000/demo/sgl>.
4. Clique em **Registrar reunião**, escolha o modelo, cole o link do Teams e marque os participantes.
5. Admita o **GravAI Bot** no lobby do Teams. Ele leva cerca de 40 s para pedir entrada.
6. Ao final, clique em **Encerrar**, ou encerre a reunião no Teams. A linha passa por *transcrevendo → escrevendo a ata → montando o Word* e chega em **Pronta**.

### 5.5 Servidor (tudo em Docker)

Com `WHISPER_HOST=whisper` no `.env`:

```bash
make up          # sobe API (porta 8000) e Whisper
make logs        # espere "Application startup complete"
make rebuild     # depois de atualizar o código (git pull)
make restart     # depois de mudar o .env (ele só é lido na inicialização)
```

Os contêineres usam `restart: unless-stopped` e voltam sozinhos quando o Docker reinicia. Gravações, transcrições, atas e o banco dos jobs ficam em `tmp/`, que é montado no host.

## 6. Configuração

Todas as variáveis estão comentadas em [.env.example](.env.example). As principais:

| Variável | Para que serve |
|---|---|
| `LLM_PROVIDER` | `openai_compatible`, `ollama`, `groq` ou `fake` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | Provedor e modelo do LLM (padrão: Groq, `openai/gpt-oss-120b`) |
| `LLM_MAX_CHARS` | Caracteres de transcrição por pedido ao LLM. 12000 cabe no plano gratuito da Groq |
| `API_KEY` | Chave que os clientes mandam no cabeçalho `X-API-Key`. **Obrigatória em servidor acessível pela rede** |
| `ADMIN_API_KEY` | Chave das rotas de troca do LLM (cabeçalho `X-Admin-Key`) |
| `WHISPER_HOST`, `WHISPER_PORT`, `WHISPER_MODEL`, `WHISPER_LANGUAGE` | Servidor e modelo do Whisper |
| `MAX_CONCURRENT_RECORDINGS` | Gravações simultâneas (cerca de 0,5 GB de RAM cada) |
| `LEAVE_WHEN_ALONE_SECONDS`, `LOBBY_TIMEOUT_SECONDS`, `MAX_RECORDING_SECONDS` | Quando o bot desiste ou sai da reunião |
| `TIMEZONE` | Fuso da data e do horário escritos na ata (o contêiner roda em UTC) |

Para gerar uma chave: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

## 7. API

Todas as rotas exigem `X-API-Key` quando `API_KEY` está definida. Os esquemas completos ficam em `/docs` (Swagger).

| Método e rota | Função |
|---|---|
| `GET /minutes/templates` | Modelos de ata e campos do cabeçalho |
| `POST /minutes/templates/draft` | Transforma uma descrição em texto num modelo personalizado |
| `POST /minutes/templates/translate` | Traduz os títulos de um modelo personalizado para o inglês |
| `POST /minutes/templates/docx` | Envia um Word próprio para servir de modelo |
| `GET /minutes/templates/docx/{id}/preview` | Seções reconhecidas no Word enviado |
| `POST /minutes/from-transcript` | Cria um job a partir de uma transcrição pronta |
| `POST /minutes/from-recording` | Cria um job a partir de uma gravação já transcrita |
| `POST /minutes/record-and-generate` | Envia o bot para a reunião, grava e gera a ata |
| `GET /minutes/jobs` | Lista os jobs (filtros `project_id` e `status`) |
| `GET /minutes/jobs/{id}` | Situação e etapa de um job |
| `POST /minutes/jobs/{id}/stop` | Faz o bot sair e segue para a ata |
| `POST /minutes/jobs/{id}/retry` | Tenta de novo um job que falhou |
| `PUT /minutes/jobs/{id}/participants` | Troca a lista de participantes até a ata começar a ser gerada |
| `GET /minutes/jobs/{id}/result` | Ata em JSON, uso de tokens e custo |
| `GET /minutes/jobs/{id}/download` | Ata em `.docx` (ou PDF com `?format=pdf`) |
| `GET/PUT/DELETE /minutes/settings/llm` | LLM escolhido por tela (exige `X-Admin-Key`) |

Exemplo com uma reunião do dataset:

```bash
curl -X POST http://localhost:8000/minutes/from-transcript \
     -H "Content-Type: application/json" \
     -d @datasets/reunioes/ES2004a/transcricao.json          # → 202 {"id": "...", "status": "queued"}
curl http://localhost:8000/minutes/jobs/<id>                 # repita até "status": "done"
curl -OJ http://localhost:8000/minutes/jobs/<id>/download    # baixa o .docx
```

Com `callback_url` na criação do job, a API faz um `POST` para esse endereço quando o job termina. Assim o cliente não precisa ficar consultando.

## 8. Modelos de ata

| Modelo | Uso | Seções |
|---|---|---|
| `dell` | Reuniões com empresa parceira | Resumo em tópicos, tópicos discutidos, finalizado, em andamento, ideias, dúvidas, pendências, decisões, plano de ação, próxima reunião |
| `professores` | Reuniões com professores | Mesma estrutura, com *feedback dos professores* e tom acadêmico |
| `daily` | Reunião diária curta | Feito, em andamento, ideias, dúvidas, bloqueios, combinados |
| `custom` | Personalizado | Definido na requisição: texto livre, lista de seções ou Word próprio |

Cada seção tem um tipo (`paragraph`, `bullets`, `topics`, `table` ou `record`), instruções para o LLM e regras como "obrigatória" e "pode ficar vazia". Uma seção obrigatória sem conteúdo aparece como "Nenhum item registrado.", e o LLM é instruído a não inventar conteúdo para preenchê-la.

## 9. Integração com o SGL

O SGL (Laravel + React) chama esta API **pelo servidor**, nunca pelo navegador, para a chave de acesso não ficar exposta. O fluxo da aba Reuniões é este:

1. O SGL busca os modelos (`GET /minutes/templates`) e mostra a galeria.
2. Ao registrar a reunião, chama `POST /minutes/record-and-generate` com o `project_id`, o modelo, o link do Teams, os participantes e um `callback_url`. Guarda o id do job.
3. O bot pede entrada no Teams. O SGL mostra a etapa, recebida pelo *webhook* ou por uma sincronização a cada minuto.
4. Ao encerrar, chama `POST /minutes/jobs/{id}/stop`.
5. Quando o job termina, o SGL baixa a ata (JSON e Word) e guarda no próprio armazenamento.

Do lado do SGL são necessários `GRAVAI_URL` e `GRAVAI_API_KEY` no `.env` dele, além de acesso de rede entre os dois servidores. O mesmo fluxo pode ser simulado sem o SGL em `/demo/sgl`.

## 10. Testes e qualidade de código

```bash
make check       # ruff (lint e formatação) + pytest
uv run pytest    # só os testes
```

São **244 testes automatizados** que rodam sem LLM, sem Whisper e sem Teams. O LLM `fake` e reuniões do dataset fazem o papel das dependências externas. Eles cobrem:

- normalização da transcrição;
- montagem do prompt e leitura da resposta;
- divisão e consolidação de reuniões longas;
- geração do Word, Word próprio e PDF;
- fila de jobs e recuperação depois de reinício;
- rotas da API e chave de acesso;
- detecção de admissão e de bot sozinho na chamada.

O código segue o `ruff`, com as regras em `pyproject.toml`. As dependências ficam travadas em `uv.lock`, e `requirements.txt` é exportado dele para quem não usa o uv.

## 11. Experimentos e avaliação

- **Dataset.** Cinco reuniões reais do corpus AMI (ES2004a–d e TS3003d), com transcrições e resumos de referência do QMSum traduzidos para o português, mais reuniões reais do laboratório (`datasets/reais/`).
- **Comparação de modelos.** O script [experiments/run_experiments.py](experiments/run_experiments.py) gera a ata de cada reunião com cada modelo e guarda o prompt, a resposta bruta, o Word, o tempo, os tokens e o custo estimado ([experiments/precos.json](experiments/precos.json)):
  ```bash
  uv run python experiments/run_experiments.py --max-chars 12000
  ```
- **Avaliação humana.** Feita por formulário: os respondentes leram trechos de uma reunião e compararam atas de LLMs diferentes, sem saber qual modelo gerou cada uma (ranking, fidelidade e utilidade).

Os resultados e a discussão estão no artigo do TCC.

## 12. Limitações conhecidas

- Só o Microsoft Teams é suportado. A identificação de quem fala depende do destaque visual do Teams, então falas sobrepostas ou muito curtas podem ser atribuídas à pessoa errada.
- O Whisper em CPU é lento: o custo cresce com a duração da reunião e o número de participantes.
- No plano gratuito da Groq, reuniões longas ficam sujeitas ao limite de tokens por minuto. A geração espera e tenta de novo, o que deixa a ata mais demorada.
- A ata é um rascunho para revisão humana: o LLM pode omitir pontos ou entender mal trechos com erro de transcrição.
- A transcrição e a geração processam uma reunião por vez. As gravações simultâneas ficam na fila.

## 13. Trabalhos futuros

- **Parte 2 do TCC:** diarização e identificação dos falantes por amostras de voz, para não depender da interface do Teams.
- Suporte ao Google Meet e ao Zoom.
- LLM local (Ollama) em servidor com GPU, sem enviar a transcrição para fora.
- Funções sobre o histórico de atas, como resumo entre reuniões e acompanhamento de tarefas.

## 14. Autoria e licença

**Parte 1 do TCC (geração de atas e integração com o SGL):** Ana Beatriz Beckman, Ciência da Computação, Universidade Federal de Campina Grande (UFCG), LaCInA.

O módulo de gravação, separação e transcrição vem do **GravAI original**, desenvolvido no LaCInA (ver o histórico do git para os demais contribuidores).

Distribuído sob a licença **GNU GPL v3**. Veja [LICENSE](LICENSE).
