# Progresso verificável da evolução 2.0

Plano para retomar e finalizar as ondas faltantes: [Plano do Claude — Ondas 3–6](./Plano-Claude-Finalizacao-Ondas-3-6.md).

## Status executivo

Ondas 3–5 concluídas e Onda 6 concluída em código (21/11). Com **worker fake e repositório Git temporário**, um único
comando (`script/run_feature.py`) leva uma feature de SDD aprovado até `closing`, parando apenas no gate humano de
aprovação do plano. **Em 21/11, nenhuma engine real foi exercitada**: o piloto da Onda 6 estava **BLOQUEADO** (exige autorização
do operador, cota e projeto não crítico), então não havia dado para recomendar engine nem afirmar economia de tokens.
(Estado posterior, em 28/11: ver "Atualização de 28/11" no fim.)

| Onda | Status | Evidência / lacuna |
|---|---|---|
| 0 — Baseline | Concluída | Baseline histórica: 210 aprovados, 4 ignorados; compatibilidade V1 registrada. |
| 1 — Pipeline determinístico | Núcleo concluído | Event log, replay, transições, retry/fallback, rollback e worktrees testados; teste real despacha worker fake, roda gate e commita numa branch isolada. A execução configurada ainda é uma etapa por chamada. |
| 2 — Schemas e linters | Núcleo concluído | Schemas, linters e preflight integrados ao runner; resultado de engine normalizado/validado e salvo como evidência; Pilla passa em `artifact_lint --strict`. Não há ainda scheduler que consuma esses artefatos de ponta a ponta. |
| 3 — Política condicional de testes | Concluída (20/11) | `script/visual_review.py` + gate `visual-review` no `finalReview` quando a política resolve `visual_review=true`. Ferramenta do projeto via `visual_review` no `harness.project.yaml` (Harness não instala navegador). Evidência `visual-review.json` com target sanitizado, comando, exit code e SHA-256 de screenshot/relatório; `validate_visual_evidence` recalcula hashes; dashboard mostra. `tests/test_visual_review.py`: 12 testes (skip TDD visual, PASS com hash, adulteração, não visual sem execução, `domain:true` falha, classificação sem critério visual, config/executável ausente, timeout, sem screenshot, sem relatório, critério não encontrado, crash, integração `finalReview` FAIL→PASS em Git temporário). Correção: `run_stage` numera tentativas globalmente pelo replay — um novo run não sobrescreve evidência de tentativa anterior. Lacuna: nenhuma ferramenta visual real foi exercitada (só fake). |
| 4 — Dashboard | Concluída (21/11) | `script/attempt_manifest.py`: manifesto imutável por tentativa (papel, executor/cadeia, modo, gate, `allowedPaths`, skills, SHA-256 de request e config, base SHA, só nomes de variáveis de segredo) + evento `attempt_manifest` com hash. `run_configured_stage` grava o manifesto antes do preflight. Dashboard mostra manifestos e elegibilidade; padrão somente leitura; `--enable-rerun` só em loopback, token por processo, Host/Origin, Content-Type, corpo limitado, campos exatos, elegibilidade recalculada do disco. `tests/test_rerun.py`: 11 testes (manifesto completo sem valor de segredo; rerun válido cria tentativa 2 e preserva a 1, sem lock; config/request/manifesto alterados bloqueiam sem chamar worker; base mudou; stage errada/aprovada; worktree ativa e lock; run inexistente/ID inválido; HTTP desabilitado por padrão=405; token/Origin/Host/Content-Type/campo extra/traversal rejeitados; 404/409; rerun 200 após "reinício" só com estado em disco; bind não-loopback recusado). Lacuna: lock órfão após crash exige remoção manual. |
| 5 — SDD completo | Concluída (21/11) | `schema/feature-contract.schema.json` + `script/feature_contract.py` (contrato versionado: hashes de PRD/ADR/RFC, plano, cartões, config e request por stage; papel, cadeia de executores, gate, `allowedPaths`, skills, modo, cartões, aplicabilidade; `lint_contract` rejeita cadeia/path/gate/cartão/ordem/ciclo/campos extras). `script/run_feature.py` (CLI; exit 0 done, 1 blocked, 2 uso, 3 needs_input): verifica aprovação SDD por hash, planner gera plano/cartões em staging, lint e publicação sem sobrescrever, `questions.json` → needs_input, aprovação humana do plano, sequência refinement→tests→testReview→implement→mutation_e2e (pulado se a política não exigir)→finalReview→closing encadeando commits em `harness/*`, nada é mesclado; re-verifica hashes do contrato/SDD/config/request antes de cada stage; retomada idempotente; `--retry-failed`. `run_card.py` segue como fluxo V1, não duplicado. Correção em `worktree.commit_attempt`: `git add` só dos paths alterados (já validados), um `allowedPath` inexistente quebrava o commit. `tests/test_run_feature.py`: 15 testes (fluxo completo com só o gate de aprovação; perguntas→regeneração; SDD não aprovado; planner fora de escopo/inválido; falha e retomada com `--retry-failed`; adulteração de SDD/config/request e do hash do contrato; fallback configurado; escrita fora de `allowedPaths` bloqueia e descarta; lint do contrato; contrato sem `closing`; determinismo). Lacuna: só worker fake. |
| 6 — Otimização | Código concluído; piloto executado parcialmente e **suspenso desde 24/11** (ver 28/11) | Auditoria: consumo vem só de `attempt_result.usage` (worker `cli-agent` só preenche com `usage_jq`); ausência = desconhecido. Correção no legado `summarize_events`: engine com tentativa sem `usage` ia a custo 0 — agora fica em `unpriced_engines` e o custo total é `null`. Novo `build_report` + CLI `script/metrics.py <raiz> [--config]`: por feature (run/feature) e por engine — tentativas, taxa de sucesso na 1ª tentativa, retries/taxa, fallbacks de/para/taxa, gates executados/falhos, tipos de falha, duração, tokens conhecidos vs `usage_unknown_attempts` (desconhecido ≠ zero), `estimated_cost` só com `workers.<nome>.rates` explícitas e consumo completo, rotulado `cost_basis: estimate`, senão `null` + `cost_unavailable`. Sem texto de prompt/reason/saída. `tests/test_metrics_report.py`: 5 testes (agregação; engine sem usage; falha com tipo; taxa ausente; CLI lendo `.harness/runs` sem vazar texto); mutação manual da regra de desconhecido derruba o teste. Default de engine inalterado. **Piloto real (situação de 21/11): BLOQUEADO** (autorização do operador); depois foi executado parcialmente, ver 28/11. |

## Validação desta execução

- Suíte completa (21/11): **321 passed, 4 skipped** (`.venv/bin/python -m pytest -q`, 43,6 s).
- `artifact_lint.py /home/debian/code/pilla --strict`: **PASS**.
- `compileall`, parsing dos JSON schemas e `git diff --check`: **PASS**.
- Testes direcionados: `test_run_feature.py` + `test_rerun.py` **26 passed**; seleção path/commit/allowed/scope/rerun **39 passed**; métricas + dashboard **11 passed**.
- `/home/debian/code/pilla` não foi alterado (só fixture de lint).
- A integração usa um worker de teste local; em 21/11 nenhum modelo real foi chamado.

## O que já pode ser executado

`run_feature.py <raiz> --run <id> --feature <ID>` executa a feature inteira pelo contrato (ver Onda 5).
`stage_runner.py` resolve o worker pelo `harness.project.yaml`, despacha via `dispatch.py`, cria worktree isolada,
executa gate configurado, grava evidência/resultado e commita o sucesso em branch `harness/*`. A branch não é mesclada
automaticamente. `run_card.py` continua sendo um fluxo separado para cartões `test-author`/`implement`; ele não
registra o pipeline 2.0 nem cria commits.

## Bloqueios e lacunas restantes

Itens 1–5 da lista anterior (contrato, geração a partir do SDD, driver sequencial, snapshot/hash antes de rerun,
revisão visual) estão atendidos e testados com fakes. Resta:

1. **Piloto real da Onda 6 (bloqueado em 21/11; suspenso desde 24/11)**: rodar `run_feature.py` com engines reais em
   projeto não crítico, medir qualidade/custo/latência com `metrics.py` e comparar com a baseline antes de qualquer troca
   de engine padrão. Requer autorização do operador e cota. Em 28/11 foi executado parcialmente, sem conclusão (ver abaixo).
2. ~~Ferramenta de revisão visual real~~ — **fechada (opcional, testado)**: `tests/fixtures/visual_check_playwright.py` (motores `playwright`, `node-playwright` com o Playwright do projeto alvo, `chromium-cli`), `tests/test_visual_real.py` (marker `visual_real`, servidor local, PASS/FAIL, PNG real); o Harness agora rejeita screenshot sem assinatura PNG. Documentado em `gate/visual-review.md`.
3. ~~Validação por `jsonschema`~~ — **fechada (opcional, testado)**: `tests/test_schemas_jsonschema.py` (marker `schema_real`) valida os 7 schemas (Draft 2020-12) e os artefatos gerados (cartão, plano, state, evidência, engine-result, aprovação, contrato) contra o linter; nenhuma divergência schema × linter encontrada. O linter segue canônico; `jsonschema` só em `requirements-dev.txt`.

   Suíte: 349 passed/4 skipped com `ADA_REQUIRE_OPTIONAL=1` e dependências instaladas (os 4 skips são anteriores e não opcionais); sem as opcionais, `test_visual_real` (7) e `test_schemas_jsonschema` (15) ficam em skip.
4. Lock órfão de rerun após crash exige remoção manual. **Segue aberto em 28/11**: `rerun_stage` remove o `rerun.lock`
   no `finally` (`script/attempt_manifest.py`, l.322), mas após crash o arquivo fica; `script/recover_run.py`, previsto em
   `Plano-Correcao-Lacunas-Ondas-3-6.md`, não existe no repositório. **Fechada em código em 29/11** (ver seção abaixo).
5. Engines sem `usage_jq` aparecem como consumo desconhecido; custo dessas engines fica indisponível. Segue valendo
   em 29/11, com a medição corrigida (ver seção abaixo).

## Atualização de 28/11

Fatos verificados em 28/11. Esta seção registra o que mudou depois de 21/11; o histórico acima não foi reescrito.

- `main` em `95aeabc`. PRs #1 a #21 mescladas; nenhuma PR aberta.
- Suíte em 28/11: **400 passed, 8 skipped**. Os 8 skips são: 4 de projeto real (depois trocados por `tests/fixtures/sample_project`) e 4 por falta de Playwright ou `jsonschema`.
- Depois de 21/11 entraram melhorias vindas do piloto, entre elas:
  - #18: comandos bash permitidos ao worker;
  - #19: pregate local;
  - #20: hash por stage;
  - #21: stage desligável com `enabled: false`.
  - Nenhum run arquivado exercita #18 a #21.
- **Piloto PORTAL-F01** no projeto pilla (branch `exp/portal-harness2`), de 21 a 23/11, com Claude real. Há 5 runs
  arquivados (portal-5, 6, 11, 12, 13). Nenhuma feature terminou. O último, portal-13, passou por plano, refinamento,
  testes e revisão de testes e parou em `implement`: o gate `verify` reprovou 2 vezes. Na última, restavam 2 erros de lint
  na API (classe vazia e `Math.max` proibido).
- **Métricas** (`metrics.py` sobre os runs):
  - `claude-sonnet`: 17 tentativas, 5 aprovadas, 12 falhas (6 `commit-error`, 5 `gate-fail`, 1 desconhecida);
    830.957 tokens de saída; sucesso na 1ª tentativa de 37,5%.
  - `claude-haiku`: 5 tentativas, 4 aprovadas, 130.121 tokens de saída.
  - Fallback não acionado.
- **Custo indisponível**: faltam `rates`. Os tokens de entrada registrados (830 no sonnet) não servem para estimar custo.
  Um run não medido não vale para comparar engines; por isso segue **sem recomendação de troca de engine padrão**.
- O portal foi entregue depois pelo fluxo só com Claude. O harness segue **suspenso no MVP** por decisão do dono (24/11),
  até validar staging/produção.
- **Para retomar o piloto**:
  1. resolver o lock órfão (item 4 da lista acima);
  2. criar o sandbox `ada-piloto` (ainda não existe), com `rates` e medição de entrada;
  3. comparar com `onda-0-baseline.md`.
- **Aberto**: verificação dos commits intermediários da PR das ondas 3 a 6 (item 4 do `Plano-Correcao-Lacunas-Ondas-3-6.md`),
  sem evidência registrada.

## Atualização de 29/11

Fatos verificados em 29/11 na branch `feat/recover-run-and-usage`, criada da `main` em `64ef023`. Só a PR #22 está mesclada.

- **PR #22 mesclada** na `main` (`64ef023`, 29/11): README reescrito e correções de inconsistências de documentação;
  inclui a correção do bug em `run_feature.py`.
- **Entrega da recuperação (não mesclada)**: `script/run_lock.py` (`flock` em `run.lock`, nunca apagado, liberado pelo
  kernel em crash; só FS local), `script/recover_run.py` (dry-run por padrão; `--apply` recusa com holder vivo) e
  `tests/test_run_lock.py` (15 testes, com SIGKILL real). `run_feature`, `rerun` e `stage_runner.py` seguram o lock;
  o recheck de elegibilidade sob o lock fecha a corrida TOCTOU. Não exercitada em crash de run com engine real.
- **Entrega da medição (não mesclada)**: a entrada do Claude passa a somar os tokens de cache; ausência é `null`,
  não zero; quatro taxas (prompt, completion, cache_read, cache_write por 1k); consumo parcial dá custo `null`;
  `reported_cost_usd` quando o worker informa o custo em todas as chamadas. Nenhuma medição real nova.
- **Suíte em 29/11**: 452 passed e 7 skipped (4 eram de projeto real, depois trocados por `tests/fixtures/sample_project`; 3 pedem Playwright em Python).
  `jsonschema` agora está instalado no venv.
- **Passo "resolver o lock órfão" da retomada**: feito em código (ver entrega da recuperação acima).
- **Segue aberto**:
  - piloto suspenso desde 24/11;
  - sandbox `ada-piloto` com `rates` (ainda não existe);
  - o `usage_jq` do piloto usa `// 0`; na retomada, trocar pelo de `harness.project.example.yaml`. Runs antigos do
    piloto não são recuperáveis para custo;
  - medição real;
  - commits intermediários das ondas 3 a 6.
