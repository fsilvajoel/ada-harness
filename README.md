# Harness Ada

## O que é

Objetivo declarado: criar uma fábrica de software agêntica com todos os passos de um pipeline de desenvolvimento
oficial, garantindo qualidade e fluxo contínuo, com o SDD (PRD, ADR e RFC aprovados por hash) como base de
implementação. O Harness é o processo que conduz agentes de IA por esse pipeline; ele trabalha **sobre** um
repositório alvo e não pertence a ele. Tudo o que é do projeto (papéis, comandos, skills, textos proibidos) fica no
`harness.project.yaml` do próprio projeto (molde: [harness.project.example.yaml](harness.project.example.yaml)).

Princípios:
- **SDD como base**: nenhuma execução começa sem PRD, ADR e RFC aprovados por hash; editar o documento invalida a aprovação.
- **Papel não é modelo**: agente é um papel (planner, refiner, test-writer, reviewer, implementer); quem o executa vem de `roles` no yaml.
- **Gate com evidência**: gate responde PASS/FAIL contra critério objetivo e grava o SHA-256 da saída; sem evidência não há PASS.
- **Tentativa isolada**: cada tentativa roda numa worktree própria; o resultado aprovado vira commit numa branch `harness/*`.
- **Estado em event log append-only**: o estado da feature é reconstruído por replay, não editado à mão.
- **Externo ao projeto alvo**: o harness não cita o projeto nem caminhos locais ([gate portable](gate/portable.md)).

## Pipeline

Ponto de entrada da versão 2.0: `script/run_feature.py`, um comando por feature. As stages e a ordem vêm de
`script/pipeline.py`; papel e gate de cada stage vêm do bloco `feature_contract` do yaml do projeto (os papéis abaixo
são os do molde). Stages podem ser desligadas por `enabled: false` (viram `skipped`); `implement` nunca pode ser desligada.

| # | Stage | Papel (molde) | Entrega | Gate |
|---|---|---|---|---|
| 0 | SDD | humano | PRD, ADR, RFC com `*.approval.json` (SHA-256) | [sdd-approval](gate/sdd-approval.md) (`sdd.py validate`) |
| 1 | `plan` | planner | rascunhos `plan.json` e `cards.yaml` (ou `questions.json`); aprovação humana do plano por hash; contrato `contract.json` | lint do plano e dos cartões; hash do contrato |
| 2 | `refinement` | refiner | plano e cartões completos (DoR e DoD) ou pendência de PM | gate configurado |
| 3 | `tests` | test-writer | testes escritos antes do código | gate configurado (expect-red na política) |
| 4 | `testReview` | reviewer | parecer sobre os testes | gate configurado |
| 5 | `implement` | implementer | código até os testes passarem | gate configurado (cobertura, verify) |
| 6 | `mutation_e2e` | reviewer | mutação e e2e; pulada se a política de testes não exigir | gate configurado |
| 7 | `finalReview` | reviewer | revisão do diff; revisão visual quando a feature é visual | gate configurado |
| 8 | `closing` | implementer | fechamento (docs, defeitos derivados) | gate configurado |

```mermaid
flowchart TD
  A[SDD aprovado por hash] --> B[plan: planner em staging]
  B -->|questions.json| H[Parada: decisão humana]
  B -->|plan.json e cards.yaml| P[Aprovação do plano por hash]
  P --> C[Contrato publicado em branch harness/*]
  C --> S[Próxima stage: reverifica hashes]
  S --> W[Tentativa em worktree isolada]
  W --> G{Pré-gate opcional e gate}
  G -->|PASS| K[Commit encadeado; próxima stage]
  G -->|PASS, mas commit recusado| X
  K --> S
  G -->|FAIL| R{Próximo executor da cadeia?}
  R -->|cadeia esgotada ou erro sem fallback| X[Stage failed: bloqueada]
  R -->|sim: nova tentativa| W
  X -->|run_feature.py --retry-failed| W
  K -->|fim: closing| D[Branch harness/* aprovada, sem merge]
```

Ordem dentro da tentativa: worker, pré-gate (opcional), gate, commit. Reprovação no pré-gate ou no gate e erro do
worker (cota, 429, timeout, sem chave, recusa) passam a vez ao próximo executor da cadeia `worker` e `fallbacks`
([fallback.py](script/fallback.py)); o número de tentativas é o tamanho da cadeia. Commit recusado (por exemplo,
arquivo fora de `allowedPaths`), erro de configuração e resultado inválido encerram a stage sem fallback. Stage em
`failed` faz o driver sair com código 1 e pedir `--retry-failed`. Código 3 é parada para decisão humana (plano a
aprovar ou perguntas do planner).

## Como qualidade e fluxo contínuo são garantidos

| Mecanismo | Onde |
|---|---|
| Aprovação por hash de PRD/ADR/RFC e do plano | [script/sdd.py](script/sdd.py), [gate/sdd-approval.md](gate/sdd-approval.md) |
| Contrato versionado por feature, relido e verificado antes de cada stage | [script/feature_contract.py](script/feature_contract.py), [schema/](schema/) |
| Máquina de estados, replay e pausa por decisão humana | [script/pipeline.py](script/pipeline.py), [script/events.py](script/events.py) |
| Isolamento: worktree por tentativa, escrita só em `allowedPaths` | [script/worktree.py](script/worktree.py), [script/stage_runner.py](script/stage_runner.py) |
| Pré-gate local barato (sem LLM) antes do gate; opcional, desligado por padrão | [script/pregate.py](script/pregate.py) |
| Gate com evidência e manifesto imutável por tentativa | [script/evidence.py](script/evidence.py), [script/attempt_manifest.py](script/attempt_manifest.py), [gate/](gate/README.md) |
| Retry e fallback por tipo de falha; retomada sem repetir stage concluída | [script/fallback.py](script/fallback.py), [script/run_feature.py](script/run_feature.py) |
| Política de testes condicional (feature visual, mutação, e2e) | [script/testing_policy.py](script/testing_policy.py), [capability/testing.md](capability/testing.md) |
| Métricas por feature e engine; consumo desconhecido nunca vira zero | [script/metrics.py](script/metrics.py) |

## Como usar

Pré-requisitos: Python 3 com PyYAML, `git`, o repositório alvo com árvore limpa e ao menos um worker configurado.

1. Copie [harness.project.example.yaml](harness.project.example.yaml) para a raiz do projeto alvo como
   `harness.project.yaml` e troque os `<...>` (papéis, workers, comandos, `feature_contract`). Segredos ficam fora do git.
   Todo papel citado em `feature_contract` precisa de `roles.<papel>.worker`.
2. Escreva PRD, ADR e RFC em `feature_contract.sdd_dir` (padrão `docs/sdd`) confira a forma, aprove cada documento e valide a cadeia:
   ```bash
   python3 script/sdd.py lint docs/sdd
   python3 script/sdd.py approve <prd|adr|rfc> docs/sdd/<tipo>.md docs/sdd/<tipo>.approval.json --reviewer <identidade>
   python3 script/sdd.py validate docs/sdd      # só passa com os três aprovados
   ```
3. Rode a feature (ID no formato `<ENTREGA>-F<n>`):
   ```bash
   python3 script/run_feature.py <raiz do projeto> --run <id> --feature <ID>
   ```
   O planner gera `plan.json` e `cards.yaml` em staging; o driver imprime os dois comandos `sdd.py approve plan ...`
   (`plan.approval.json` e `cards.approval.json`). Rode-os e repita o mesmo comando. Saída: 0 concluída, 1 bloqueada,
   2 uso ou configuração, 3 aguardando decisão humana; o resumo é JSON no stdout.
4. Retomar após falha: o mesmo comando com `--retry-failed` refaz uma vez a stage em `failed`; stage concluída não se repete.
5. Acompanhar:
   ```bash
   python3 script/dashboard.py <raiz do projeto> [--port N]   # somente leitura; --enable-rerun só em loopback
   python3 script/status.py <raiz do projeto> --print         # grava status.json
   python3 script/metrics.py <raiz do projeto> --config <raiz>/harness.project.yaml
   ```

A branch `harness/*` com o resultado **não é mesclada automaticamente**: o merge é decisão humana.
Execução manual de uma stage avulsa: `script/stage_runner.py` (ver [script/README.md](script/README.md)).

## Workers e adaptadores

O núcleo (workflow, papéis, policies, gates) é neutro; o [adaptador](adapter/README.md) diz como uma ferramenta executa
um papel. `script/dispatch.py` escolhe o executor por `roles.<papel>.worker`, com cadeia `fallbacks` e rota opcional
por etapa e caminho. Adaptadores: [claude-code](adapter/claude-code.md) (orquestrador),
[api-chat](adapter/api-chat.md), [api-tools](adapter/api-tools.md), [cli-agent](adapter/cli-agent.md).
Papéis: [agent/](agent/README.md). Skills compartilhadas por todos os papéis: [skill/](skill/README.md)
([decisão](capability/recursos-compartilhados.md)).

## Estrutura

| Pasta | Conteúdo |
|---|---|
| `agent/` | papéis (planner, refiner, test-writer, reviewer, implementer) |
| `adapter/` | como cada ferramenta de IA executa os papéis e as travas |
| `skill/` | skills compartilhadas por todos os papéis (próprias e de terceiros) |
| `capability/` | comportamentos que juntam skills, policies e gates |
| `policy/` | regras globais (inclui [idioma](policy/idioma.md)) |
| `workflow/` | sequência de etapas e passagens ([feature](workflow/feature.md), [defeito](workflow/defeito.md)) |
| `gate/` | critérios que aprovam ou bloqueiam (PASS/FAIL) |
| `schema/` | JSON Schemas: aprovação, cartão, engine-result, evidência, contrato, plano, estado |
| `script/` | utilitários V1 e componentes 2.0 (pipeline, contrato, SDD, runner, dashboard, métricas) |
| `tests/` | validação do próprio harness |
| `avaliacaoDeEvolucao/` | relatórios, planos e progresso da evolução 2.0 |

Regras de arquitetura:
- Agente é papel, não tecnologia; quem executa cada papel vem de `roles` no yaml.
- Skill é conhecimento e boa prática.
- Capability agrupa skills, policies e gates num comportamento reutilizável.
- Policy define regra do sistema todo; regra repetida vira policy.
- Script executa ação; texto não executa nada.
- Gate responde PASS/FAIL contra critério objetivo.
- Workflow orquestra a sequência de trabalho.
- Documentação em Markdown, em pt-BR ([policy/idioma.md](policy/idioma.md)); configuração real fica no yaml do projeto.

## Estado atual e limites

- **Em código**: ondas 0 a 6 do [plano 2.0](EvolucaoAdaHarness2.0.md) concluídas. O driver de feature (`run_feature.py`)
  existe e conduz SDD aprovado até `closing`. Suíte em
  30/11: 481 passed e 3 skipped (os 3 pedem Playwright em Python, que o CI instala); `render_issue` é testado contra o
  projeto fictício `tests/fixtures/sample_project`.
- **Validado em uso real**: pouco. O fluxo completo foi exercitado com worker fake e repositório temporário. O piloto
  com Claude real no projeto piloto (feature PORTAL-F01, 21 a 23/11) não concluiu nenhuma feature e parou em `implement`.
  Uso em projeto real suspenso desde 24/11.
- **Custo**: ainda não medido. Sem taxas em `workers.<nome>.rates` ou sem `usage_jq` o custo é `null`. A entrada do Claude soma os
  tokens de cache; consumo ausente é `null`, não zero, e consumo parcial (só entrada ou só saída) também dá `null`.
  As taxas (prompt, completion, cache_read e cache_write por 1k) são preenchidas pelo dono do projeto. Nenhuma
  rodada nova foi feita. Não há recomendação de troca de engine nem afirmação de economia de tokens.
- **Limites conhecidos**: stage que fica `running` após crash bloqueia o driver até o comando explícito
  `recover_run.py <raiz> --run <id> --feature <ID> --apply`; a recuperação nunca é automática. Se o pipeline levar
  SIGKILL, o worker órfão segue segurando o `run.lock`: recover e rerun recusam, com os pids, até ele acabar ou ser
  encerrado à mão (nada é morto automaticamente). Não coberto: se a cadeia morrer inteira, CLI do agente inclusive,
  netos de CLI Node não herdam o lock; processo que faz `setsid` escapa da morte do grupo. A recuperação foi testada
  com SIGKILL em teste, não em crash de run com engine real. O lock (`flock`) só vale em disco local. O planner usa só
  o worker primário e roda fora de worktree (proteção por raiz limpa e lista fechada de arquivos); nada é mesclado
  automaticamente.
- Detalhes e evidências por onda: [progresso-ondas-20.11.md](avaliacaoDeEvolucao/progresso-ondas-20.11.md).

Dois fluxos coexistem. **V1**: o orquestrador (um agente de IA) segue o [workflow feature](workflow/feature.md) à mão e
usa `script/run_card.py` para cartões `test-author`/`implement` avulsos, sem event log, sem commits e sem contrato.
**2.0**: `run_feature.py` conduz a feature inteira pelo contrato, com worktree, evidência e commits em `harness/*`;
não usa `run_card.py`. O [workflow feature](workflow/feature.md) descreve os dois; o [workflow defeito](workflow/defeito.md) segue o fluxo manual.

## Desenvolvimento do harness

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # pytest, mypy, PyYAML, jsonschema
.venv/bin/pip install -r requirements-visual.txt                         # opcional: Playwright (usa o chromium do sistema)
.venv/bin/mypy                  # modo strict, configurado em mypy.ini (cobre script/ e tests/)
.venv/bin/python -m pytest -q
```

O CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) roda mypy e a suíte em todo PR e em cada push na `main`, com Playwright e Chromium
instalados e `ADA_REQUIRE_OPTIONAL=1`.

Em execução, o Harness só precisa de PyYAML e `git`; o resto é para os testes. Testes que usam `jsonschema`, Playwright ou Chromium são
opcionais e ficam em skip se faltar a dependência; `ADA_REQUIRE_OPTIONAL=1` transforma o skip em falha.

Documentos: [EvolucaoAdaHarness2.0.md](EvolucaoAdaHarness2.0.md), [script/README.md](script/README.md),
[workflow/README.md](workflow/README.md), [gate/README.md](gate/README.md), [policy/README.md](policy/README.md),
[capability/README.md](capability/README.md), [avaliacaoDeEvolucao/](avaliacaoDeEvolucao/relatorio-harness-20.11.md).
