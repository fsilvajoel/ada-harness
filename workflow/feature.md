# Workflow: feature

## Objetivo
Entregar uma feature numa sequência controlada em que **os testes revisados decidem o pronto** e a implementação
só começa depois deles.

## Dois fluxos
| Fluxo | Quem conduz | Quando usar |
|---|---|---|
| **2.0** (principal) | `script/run_feature.py`: um comando por feature, 8 stages, contrato, worktree por tentativa, evento e evidência | Há SDD aprovado e `feature_contract` no `harness.project.yaml`. |
| **Manual (V1)** | o orquestrador (um agente de IA) segue a lista [abaixo](#fluxo-manual-v1), chama o adaptador de cada papel e, nos cartões `test-author`/`implement`, o `script/run_card.py` | Projeto sem `feature_contract`, ou trabalho avulso por cartão. O V1 não gera evento, commit nem contrato. |

Os dois usam os mesmos [papéis](../agent/README.md), as mesmas skills e a mesma ordem de etapas
(`plan → refinamento → tests → revisão dos testes → implement → mutação e e2e → revisão final → fechamento`).
O `run_feature.py` não usa o `run_card.py`.

## Regras comuns
- Os papéis não chamam uns aos outros. Quem conduz (o driver no 2.0, o orquestrador no V1) escolhe o papel de cada etapa.
- Todo papel lê todas as skills ([skill/](../skill/README.md)), gates e policies e roda os comandos de verificação,
  qualquer que seja o papel da etapa anterior; a coluna abaixo é o escopo de escrita e a responsabilidade da etapa
  ([decisão](../capability/recursos-compartilhados.md)). As skills obrigatórias de cada papel e as do campo `skills`
  do cartão ([cartao.md](feature-artefatos/cartao.md)) o harness resolve sozinho: o executor as injeta no pedido de quem
  não tem ferramentas ([api-chat](../adapter/api-chat.md#skills-e-regras-no-pedido)) e o molde do papel manda o agente
  com ferramentas lê-las antes de começar. Quem conduz não escolhe skills.
- Regras de qualidade valem em todas as etapas: [policy/quality.md](../policy/quality.md).
- Achado da revisão final que não foi corrigido na hora vira defeito ([workflow defeito](defeito.md)).
- Pronto é o que está em [Pronto quando](#pronto-quando).

| Papel | Etapas |
|---|---|
| `planner` | plan |
| `refiner` | refinamento funcional (escreve só no plano, nos cartões da feature e na fila de PM) |
| `test-writer` | tests |
| `reviewer` | revisão dos testes, revisão final (somente leitura) |
| `implementer` | implement |

O papel `test-writer` é o da etapa `tests`. Não confunda com o `kind` de cartão `test-author`, que marca os cartões
executados nessa etapa.

## Fluxo 2.0 (`run_feature.py`)

### Pré-requisitos
- Repositório git com a raiz limpa (arquivos em `.harness/` não contam como sujeira).
- `harness.project.yaml` com `feature_contract` (`sdd_dir`, `planner.role`, as 7 stages pós-plano), `roles.<papel>.worker`
  para o planner e para todo papel de stage ligada, `workers`, `commands.<gate>` de cada gate citado.
  Molde: [harness.project.example.yaml](../harness.project.example.yaml).
- SDD aprovado em `<sdd_dir>/<feature>/`: `prd.md`, `adr.md`, `rfc.md`, cada um com `<tipo>.approval.json`
  (`script/sdd.py approve prd|adr|rfc <documento> <aprovação> --reviewer <nome>`). Sem questão aberta na aprovação.
- ID da feature no formato `<entrega>-F<n>` (por exemplo `E4-F04`) e um ID de run (letras, números, `.`, `_`, `-`).

### Comando
```bash
python3 script/run_feature.py <raiz do projeto> --run <run-id> --feature <feature-id> [--retry-failed]
```
`--retry-failed` refaz uma vez a stage atual que está em `failed`. Saída: JSON no stdout, com código
0 feature concluída, 1 stage falhou ou bloqueada, 2 uso ou configuração inválida, 3 aguardando decisão humana.
Nada é mesclado: o resultado é a última branch `harness/<feature>/<run>/<stage>/<tentativa>` aprovada.

### Stages
Papel, gate, caminhos permitidos, skills e modo de cada stage vêm de `feature_contract.stages.<stage>` e ficam
congelados no contrato (`<docs_dir>/plano/<feature>/contract.json`). Os papéis da tabela são os do exemplo.
O request de cada stage é `.harness/runs/<run>/<feature>/requests/<stage>.md`, gerado pelo contrato com hash
SHA-256 conferido antes do worker. O da stage `plan` é `.harness/runs/<run>/<feature>/staging/<n>/request.md`.

| Stage | Papel (exemplo) | Entrada | Roda quando | Saída e condição de passar |
|---|---|---|---|---|
| `plan` | `planner` (worker primário, sem fallback, fora de worktree) | `staging/<n>/request.md` com os 3 documentos do SDD e seus SHA-256 | sempre | Worker devolve `plan.json` e `cards.yaml` válidos (`plan_lint`, `card_lint --strict`), ou só `questions.json`. Depois da aprovação humana dos rascunhos, publica plano, cartões e `contract.json` numa worktree e commita em `harness/*`. |
| `refinement` | `refiner` | `requests/refinement.md` | sempre, se ligada | Gate da stage passa e o commit só toca os `allowedPaths`. |
| `tests` | `test-writer` | `requests/tests.md`, com os cartões `kind: test-author` em ordem topológica | só se o plano tem arquivo `tdd` (gate de política `expect_red`) | Gate passa. `stubsFrom` pode liberar stubs tipados, só arquivos novos. |
| `testReview` | `reviewer` | `requests/testReview.md` | só se o plano tem arquivo `tdd` (`tests_reviewed`) | Gate passa. |
| `implement` | `implementer` | `requests/implement.md`, com os cartões `kind: implement` | sempre; é o núcleo e não pode ser desligada | Gate passa. |
| `mutation_e2e` | `reviewer` | `requests/mutation_e2e.md` | só com `mutation` (fonte de domínio e critério com camada `mut`) ou `e2e` (critério com camada `e2e`) | Gate passa. |
| `finalReview` | `reviewer` | `requests/finalReview.md` | sempre, se ligada | Gate passa. Se o plano tem fonte `dispensa-estilo` ou `dispensa-biblioteca`, roda também a revisão visual (`visual_review` do yaml); sem a seção, a stage FALHA. |
| `closing` | `implementer` | `requests/closing.md` | sempre, se ligada | Gate passa. |

- Stage com `enabled: false` ou que a política de testes dispensa vira `stage_skipped` (motivo `disabled-by-config`
  ou `contrato: stage não aplicável`), sem worker.
- O gate de cada stage é `commands.<gate>` do yaml, rodado na worktree da tentativa (`{feature}` e `{worktree}` são
  substituídos; timeout em `gates.<gate>.command_timeout_s`, padrão 600 s). Exit 0 é PASS. O driver **não** chama
  `pnpm gate expect-red`, `tests-reviewed` e afins pelo nome: o que decide cada stage é o comando que o yaml
  associa a ela. No exemplo é `commands.verify` em todas.
- Antes de cada tentativa de stage diferente de `refinement`, o `artifact_lint` estrito roda na worktree.

### Ordem de uma tentativa
1. Cria a worktree em `<pai da raiz>/.harness-worktrees/<projeto>/<run>/<feature>/<stage>/<n>` e a branch
   `harness/<feature>/<run>/<stage>/<n>`, a partir do commit da stage anterior. Roda `commands.install`, se houver.
2. Grava o manifesto da tentativa (`evidence/<stage>/<n>/attempt-manifest.json`).
3. **Worker**: `dispatch.py` com o papel, o executor, o modo, as skills e os `allowedPaths`. Se a tentativa anterior
   falhou por commit, gate ou pré-gate, o request leva o motivo e a cauda do log do gate (`request-retry.md`).
4. **Pré-gate** (opcional): `pregate.<stage>` do yaml, sem LLM, na worktree, depois do worker e antes do commit e do
   gate. Falha gera o evento `pregate-fail`, log em `evidence/<stage>/<n>/pregate.log` e conta como tentativa.
5. **Gate**: `commands.<gate>`; a saída vira evidência (`<gate>.log` e manifesto) e o evento `gate_evidence`.
6. **Commit** na branch da tentativa, só com arquivos dentro dos `allowedPaths` (antes, `commands.lint-fix` e
   `commands.format-write`, se houver). Hooks de commit continuam ligados. Mensagem
   `chore(harness): <feature> <stage> attempt <n>`.

Falha de worker (`worker-error`, `quota`, `429`, `no-key`, `timeout`, `rejected`), de gate ou de pré-gate passa para o próximo executor da cadeia (`roles.<papel>.worker`, depois
`fallbacks`), com o evento `fallback`. O número de tentativas é o tamanho da cadeia; esgotada, a stage fica `failed`. Outras falhas (`commit-error`, `invalid-result`, `configuration`, `gate-timeout`, `visual-review-fail`) encerram a stage na hora.
`retry.repair_from_previous: true` faz a tentativa seguinte partir do diff da anterior.

### O que fica registrado
Em `.harness/runs/<run>/<feature>/`: `events.jsonl` (event log append-only; o estado é reconstruído dele),
`requests/`, `staging/`, `stage-hashes.json` (só em run legado) e `evidence/<stage>/<n>/` (`engine-meta.json`,
`engine-result.json`, `attempt-manifest.json`, logs e manifestos dos gates, `repair.patch` quando houver).
No repositório, em branch `harness/*`: plano, cartões, `contract.json` e o commit de cada stage.
O formato do `estado.json` do V1 não é usado aqui.

### Parada, retomada e decisão humana
Rode o mesmo comando de novo para retomar; stage concluída não é refeita.

| Situação | Saída | O humano decide |
|---|---|---|
| Planner devolveu `questions.json` | 3 | Responder no SDD e reaprovar `prd`, `adr` e `rfc`; rodar de novo gera nova geração. |
| Rascunhos válidos de plano e cartões | 3 | Revisar e aprovar os dois por hash com o comando que o JSON de saída mostra (`script/sdd.py approve plan <staging>/plan.json ... --reviewer <nome>` e o mesmo para `cards.yaml`); rodar de novo publica. |
| Stage `failed` | 1 | Ler evidência e log, corrigir a causa e rodar com `--retry-failed`. Sem a flag, o driver não refaz. |
| Stage `running` após crash | 1 | Rodar `script/recover_run.py <raiz> --run <id> --feature <ID>` (dry-run, não altera nada) e conferir a lista; se não houver worker filho vivo, rodar o mesmo com `--apply`; depois `run_feature.py ... --retry-failed` ou rerun. Recusa se houver holder vivo. Nunca automático. |
| Outro processo segura o `run.lock` da feature | 1 | Esperar o outro terminar e rodar de novo. O arquivo não deve ser apagado: o kernel libera o lock quando o processo morre. |
| SDD, `harness.project.yaml`, plano, cartões ou request mudaram desde o contrato | 1 | A verificação antes de cada stage bloqueia sem chamar worker. No `harness.project.yaml`, só conta mudança no recorte de alguma stage; em stage concluída (`done`) ou `skipped`, que fica congelada, ela gera aviso, não bloqueio. |
| Feature concluída | 0 | Revisar a última branch `harness/*` (vem no JSON `done`) e mesclar. O harness não mescla. |

## Fluxo manual (V1)

Este fluxo vale para trabalho avulso e para projetos sem `feature_contract`.
O `estado.json` ([formato](feature-artefatos/estado.md)) e os `pnpm gate` abaixo são do V1.

### Quem conduz
O **orquestrador** é qualquer agente de IA. Ele segue esta lista, chama um [papel](../agent/README.md) por etapa
(como, depende do [adaptador](../adapter/README.md)), roda os gates e grava o estado. Os papéis não chamam uns
aos outros.

Papéis, skills e recursos compartilhados: [Regras comuns](#regras-comuns).

### Pasta da feature
Tudo da feature fica em `docs/plano/<feature>/` (moldes em [feature-artefatos/](feature-artefatos/README.md)):
`plano.md`, `testes.md`, `revisao.md` (refinamento funcional, revisão dos testes e final) e `estado.json` ([formato](feature-artefatos/estado.md)).

### Lista do orquestrador
Marque cada item na ordem. Os nomes dos arquivos de pedido e resposta deste fluxo não são fixos: o orquestrador monta o pedido como o adaptador do papel pede. O `run_card.py` grava `attempt-<n>/request.md` e `attempt-<n>/response.md` no `--log-dir`. Gate FAIL ou SKIP bloqueia o item seguinte; a mensagem do gate diz o que falta.

#### 1. plan
- [ ] Chamar **planner** com o ID da feature.
- [ ] Conferir `plano.md` pelas [regras do plano](../capability/planning.md#regras-do-plano): escopo, contrato
      (arquivo + assinatura), arquivos de produção com a marca de domínio e a classificação TDD (dispensa só com
      motivo, [regras](../capability/testing.md#classificação-tdd)), tabela de domínio de toda entrada
      externa (formato, mínimo, máximo, exemplos rejeitados, erro esperado, fonte), todo `A<n>` no molde fixo com
      `camada`, todo `C<n>` com valor esperado de fonte citada e ao menos uma rejeição por entrada, arquivos de
      teste previstos. Critério vago ou pendência (inclusive no domínio) = parar e perguntar.
- [ ] Criar o **esboço** do contrato (assinaturas que lançam `Error("esboço: não implementado")`) e excluí-lo
      da cobertura enquanto não for implementado.
- [ ] Criar `estado.json` com `feature`, `sources`, `domainSources`, `exemptSources`
      (dispensas com motivo, `[]` se nenhuma), `criteria` (`A<n>` → camadas), `tests`, `e2e`
      (caminhos dos testes previstos; `[]` se não há critério e2e) e `stages.plan = done`.

#### 1b. refinamento funcional
- [ ] Chamar **refiner** com `plano.md`, `estado.json`, os cartões que o plano cita e a fila de pendências de PM
      (`pm_queue` do `harness.project.yaml`). Com `roles.refiner.worker`, a etapa vai para esse trabalhador em
      modo escrita restrita, despachado por `script/dispatch.py --role refiner --skills <cartão>`
      ([cli-agent](../adapter/cli-agent.md#despacho-automático)).
- [ ] O refiner confere: (a) requisitos completos para escrever os testes e implementar: todo `A<n>` observável,
      regras com fonte, entradas e saídas exatas, erros, dependências e contrato; (b) todo cartão com DoR (o que
      precisa existir antes: dependências, arquivos a ler, caminhos permitidos) e DoD (como se prova pronto: itens
      e checks) claros, verificáveis e coerentes com o plano.
- [ ] **Skills do cartão:** todo cartão cujo `allowedPaths` toca um caminho de `skills_required_paths` (ex.: o app
      web) sai com `skills:` preenchido (`nome` ou `nome#regra` pertinente à tarefa, ex.: `react-best-practices#<regra>`),
      conforme o [formato do cartão](feature-artefatos/cartao.md). Gate [card-skills](../gate/card-skills.md)
      (`script/check_card_skills.py`) confere presença e existência; o gate
      [role-skills](../gate/role-skills.md) confere que `role_skills` e os moldes dos papéis não divergem.
      **Cartão de tela** (página, layout ou composição visual do frontend, e só ele) leva também `shadcn` e
      `tailwind-css` ([tabela](feature-artefatos/cartao.md#tabela-padrão-tipo-de-cartão--extras)); o planner já
      classifica o cartão como tela ao planejar.
- [ ] O que não depende de decisão de produto ele **completa sozinho**, no plano e nos cartões da feature:
      critério faltante, caso de erro que os docs aprovados já definem, DoR/DoD incompletos, `refs`, arquivos a
      ler, checks. Sempre com fonte num doc aprovado; regra de negócio nova nunca é inventada.
- [ ] O que depende do PM vira entrada na fila `pm_queue` (cartão, feature, pergunta, opções, sugestão padrão,
      data, `status: aberta`).
- [ ] Veredito: `pronto` (nada mudou), `ajustado` (editou; lista as mudanças) ou `pendencia-pm` (abriu entrada na
      fila; pode ter ajustado o resto).
- [ ] Conferir o diff: só podem mudar o `plano.md` da feature, os cartões dela (os demais cartões do arquivo ficam
      idênticos) e a fila, nesta só entradas dos cartões da feature. Qualquer outra mudança = tentativa rejeitada
      e nada é aplicado.
- [ ] Gravar o parecer no início de `revisao.md` ([molde](feature-artefatos/refinamento.md)) e `stages.refinement`
      no estado, com `verdict` e `round`. Com `ajustado`, atualizar `sources`, `domainSources`, `criteria`,
      `tests` e `e2e` do estado se o plano mudou essas listas, e o esboço se o contrato mudou.
- [ ] `pendencia-pm`: `stages.refinement.status = needs_input` até o PM responder na própria entrada da fila.
      Com a resposta, chamar o refiner de novo (`round` 2): ele aplica a resposta e marca a entrada `resolvida`.
- [ ] No máximo **2 chamadas por feature** (`round` 1 e 2). Se a rodada 2 ainda deixar pendência, a etapa fica
      `needs_input` e o orquestrador conclui com o PM, sem nova chamada.
- [ ] Bloqueio: a etapa 2 só começa com `stages.refinement.verdict` igual a `pronto` ou `ajustado`.

#### 2. tests
- [ ] Chamar **test-writer** (skill `escrever-teste`).
      Com `roles.test-writer.worker` api-chat: `python3 <harness>/script/run_card.py <raiz> --card <ID> --max-attempts 20`
      (opções `--dry-run`, `--keep-on-fail`, `--log-dir`). O script monta o pedido, grava, roda os `checks` e realimenta o
      erro ao worker; saída 0 PASS, 1 FAIL, 2 uso, 3 cota, 4 worker. O orquestrador lê só o resultado curto e depois roda o
      gate e grava o `estado.json`; o script não assina gates, não commita e não escreve no estado ([adaptador](../adapter/README.md)).
- [ ] Gravar em `estado.json` os `scenarios` (`C<n>` → critério, camada, arquivo, teste) e ajustar `tests` e `e2e`
      se a lista mudou. Todo critério tem cenário em cada camada declarada ([testing](../capability/testing.md)).
- [ ] `pnpm gate expect-red <feature>` → PASS (gate [expect-red](../gate/expect-red.md)).

#### 3. revisão dos testes
- [ ] Chamar **reviewer** (skill `revisar-teste`); gravar a saída em
      `revisao.md`. Com `roles.reviewer.second_opinion`, rodar também a
      [segunda opinião](../adapter/cli-agent.md#segunda-opinião) (vale igual na etapa 6).
- [ ] Reprovado: voltar à etapa 2 com a lista do reviewer.
- [ ] Aprovado: `pnpm gate tests-reviewed <feature> --sign` (grava `testShas`).

#### 4. implement
- [ ] Bloqueio: só começa com `gates.expect-red` e `testShas` gravados no estado.
- [ ] Tirar o esboço da exclusão de cobertura.
- [ ] Chamar **implementer** (skill `editar-arquivo`).
      Com worker api-chat ou api-tools, usar `script/run_card.py <raiz> --card <ID>` (mesmo laço e mesmos códigos de saída da etapa 2;
      respeita `worker_stages`/`worker_paths`: cartão fora da rota sai com 2 e segue com o agent);
      os gates abaixo e o `estado.json` continuam com o orquestrador.
      Com `roles.implementer.worker` no `harness.project.yaml`, a etapa pode ir para esse trabalhador pelo
      adaptador dele ([api-chat](../adapter/api-chat.md) ou [cli-agent](../adapter/cli-agent.md)), via
      `script/dispatch.py --role implementer --skills <cartão>`.
- [ ] `pnpm gate tests-reviewed <feature>` → PASS (gate [testes-revisados](../gate/testes-revisados.md)).
      Teste alterado depois da revisão volta para a etapa 3.
- [ ] `pnpm gate coverage <feature>` → PASS (gate [cobertura](../gate/cobertura.md)).

#### 5. mutação e e2e
- [ ] `pnpm gate mutation <feature>` → PASS (gate [mutacao](../gate/mutacao.md)): score dos `domainSources` maior ou
      igual a `gates.mutation.min_score` do `harness.project.yaml`.
- [ ] `pnpm gate e2e <feature>` → PASS (gate [e2e](../gate/e2e.md)).
- [ ] FAIL: voltar à etapa 2 (faltou teste; mutante sobrevivente pede caso novo) ou 4 (código errado). Teste novo
      passa de novo pelas etapas 3 e 4.

#### 6. revisão final
- [ ] Chamar **reviewer** para o diff; acrescentar a saída a `revisao.md` (gate [auditoria](../gate/auditoria.md),
      manual).
- [ ] Reprovado: voltar à etapa 4 (ou 2, se faltar teste).

#### 7. fechamento
- [ ] Achado da revisão final que não foi corrigido na hora (inclusive "baixa" e "risco aceito") vira defeito:
      `docs/defeitos/D<n>.md`, com origem `revisão` e esta feature como feature de origem
      ([workflow defeito](defeito.md)). O `revisao.md` cita o `D<n>`.
- [ ] `pnpm verify` verde (gate [done-checks](../gate/done-checks.md)).
- [ ] Atualizar as issues do GitHub quando o plano, os cartões, o PRD ou o estado mudarem
      ([receita](#atualizar-as-issues)).
- [ ] `stages.review = done` no estado; commit com hooks, citando o ID da feature.

#### Atualizar as issues
A issue de feature e a de defeito são vitrines geradas dos docs, em pt-BR; nunca se edita à mão. Receita (a tradução
pode ficar com um modelo local, o orquestrador confere):
1. `script/render_issue.py <raiz> --all --out <pasta>`: renderiza (falha em link ou imagem quebrada).
2. `script/translate_blocks.py <pasta>/<ID>.md --ollama-url ... --model ...`: traduz só os blocos novos ou
   alterados (cache por hash); salve o resultado como `<pasta dos cartões>/<feature>/issue.pt-br.md`.
3. `script/check_issue_render.py <pasta> --root <raiz> --translated`: gate (limite de caracteres, links, inglês residual).
4. `script/sync_github_project.py <raiz> --repo dono/repo`: dry-run. `--apply` só com o ok do humano e o `gh` com o
   escopo `project`.

## Pronto quando
Todos os gates abaixo estão **PASS**; qualquer FAIL ou SKIP bloqueia o aceite.

- [ ] [expect-red](../gate/expect-red.md): PASS antes da implementação.
- [ ] [testes-revisados](../gate/testes-revisados.md): sha atual de cada teste bate com o sha assinado.
- [ ] [testes-revisados](../gate/testes-revisados.md): todo critério tem teste da camada declarada.
- [ ] [cobertura](../gate/cobertura.md): 100% nos arquivos de `sources` da feature (limites do gate, não do
      `vitest.config`), sem teste pulado e sem 0/0.
- [ ] [mutacao](../gate/mutacao.md): score dos arquivos de domínio maior ou igual ao mínimo do projeto.
- [ ] [e2e](../gate/e2e.md): fluxos e2e da feature passam; lista vazia só sem critério e2e.
- [ ] [auditoria](../gate/auditoria.md): veredito `aprovado` em `revisao.md`; achado não corrigido registrado como
      defeito.
- [ ] [done-checks](../gate/done-checks.md): `pnpm verify` verde.

## Falhas
Status de etapa e o que fazer em cada falha: [feature-artefatos/estado.md](feature-artefatos/estado.md#status-das-etapas).
