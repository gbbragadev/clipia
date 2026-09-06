# Verdade financeira vigente do Clipia — 2026-09-06

Ticket: [Inventariar a verdade financeira vigente no Clipia](https://github.com/gbbragadev/clipia/issues/13)

## Veredito

A produção está no commit `171c1f2b823030fa788a33949ed4dbd39c6564b3`. O catálogo público confirma 2 créditos de boas-vindas, bônus de compra de 20%, pacotes de 10/30/100 créditos-base por R$ 19,90/R$ 49,90/R$ 129,90 e tarifas de geração de 1/2/5/30 créditos. O código implantado congela o snapshot de cada compra e das operações assíncronas de geração/re-render; as migrações preveem um ledger append-only para toda mutação de `User.credits`.

A verdade, porém, está distribuída entre `app/credits.py`, `app/config.py`, `app/payments/schemas.py`, tabelas/snapshots, endpoints públicos e hardcodes do frontend. A tabela abaixo registra 13 divergências: nove causas raiz novas, separadas em tickets deste mapa; uma já encaminhada ao ticket de custo realizado; e três correções secundárias absorvidas por esses encaminhamentos. Nenhuma correção foi misturada nesta coleta de evidência.

## Escopo e força da evidência

| Camada | Evidência alcançada | O que fica provado |
|---|---|---|
| Release | `GET https://clipia.com.br/health/deep`, 2026-09-06 | API, PostgreSQL, Redis, storage, três workers obrigatórios e beat estavam `up`; SHA implantado `171c1f2…`; worker desktop opcional estava `down`. |
| API pública | `/api/v1/config`, `/api/v1/credits/packages`, `/api/v1/templates` | Valores efetivamente publicados sem depender da documentação ou da build local. |
| UI pública | Browser real em `https://clipia.com.br/#preco` | Copy e números renderizados ao visitante na mesma release. |
| Código implantado | Worktree limpo no SHA `171c1f2…` | Regras, mutações, estados, constraints e compensações que a release executa. |
| Migrações | Cadeia Alembic da release; head `20260717_0001` | Schema e triggers esperados pelo código implantado. |
| Banco vivo | Apenas health do PostgreSQL | O banco responde, mas não foram lidos valores agregados, linhas do ledger, head aplicado nem overrides secretos. |

A inspeção direta do notebook/banco não foi possível: SSH para `guileh` e para `100.102.129.33`, porta 22 e SMB não responderam nesta estação; não há endpoint público de ledger/reconciliação e as rotas administrativas exigem autenticação. Portanto, `CREDIT_LEDGER_MODE`, overrides não congelados, oferta `creator20_v1` ativa no banco e resultados reais das reconciliações continuam como **não observados**, nunca como inferência de produção.

## Catálogo publicado

### Cadastro e recompensas

| Evento | Regra implantada | Persistência / idempotência | Exposição |
|---|---|---|---|
| Verificação de e-mail | `+2` créditos uma vez | CAS da verificação + ledger `welcome_credit`; repetir verificação não concede novamente | `/config` e UI pública confirmam 2. |
| Oferta `creator20_v1` | `+18` ao confirmar e-mail; total esperado de 20 com boas-vindas | Oferta persistida, ativa, não expirada e exatamente 18; `AcquisitionReward` único | Migração semeia ativa/sem expiração, mas o estado vivo da linha não foi lido. |
| Indicação | `+18` somente para quem indicou, quando o convidado verificado conclui um job que também é o primeiro job criado da conta | Uma recompensa de aquisição por destinatário; não acumula com campanha | Termos e card prometem o primeiro vídeo concluído, sem dizer que tentativas anteriores falhas/canceladas eliminam a recompensa. |
| Compartilhamento público | `+2` ao dono após a primeira visita qualificada a qualquer share | ≥5 s visível, browser, não proprietário, sessão anônima única; recompensa social uma vez por conta | Termos mencionam recompensa vigente, mas não publicam o valor 2. |

Campanha e indicação são mutuamente exclusivas para o **destinatário da recompensa**. A recompensa social é separada e pode acumular.

### Pacotes

| Pacote público | Chave interna | Preço | Base | Bônus 20% | Total concedido | Valor efetivo por vídeo padrão |
|---|---|---:|---:|---:|---:|---:|
| Starter | `starter` | R$ 19,90 | 10 | 2 | 12 | R$ 1,66 |
| Popular | `popular` | R$ 49,90 | 30 | 6 | 36 | R$ 1,39 |
| Profissional | `pro` | R$ 129,90 | 100 | 20 | 120 | R$ 1,08 |

O checkout normaliza `professional` para `pro`. O bônus é `floor(créditos-base × 20 / 100)`; nos três pacotes atuais o resultado é exato. Cada compra persiste `package_name`, créditos-base, bônus, preço, moeda e snapshot financeiro v1 com hash; o evento do provedor precisa coincidir com todos os campos congelados. A promoção acabar depois não altera uma compra já criada. O saldo do usuário não tem expiração programada e a UI/Termos afirmam que os créditos não expiram.

Equivalências publicadas, sempre por divisão inteira sobre o total:

| Pacote | Voz padrão (1) | Diálogo/premium (2) | Refino de roteiro (0,5) | Imagem IA (5) | Vídeo IA (30) |
|---|---:|---:|---:|---:|---:|
| Starter, 12 | 12 | 6 | 24 | 2 | 0 |
| Popular, 36 | 36 | 18 | 72 | 7 | 1 |
| Profissional, 120 | 120 | 60 | 240 | 24 | 4 |

### Débitos por operação

| Operação | Débito vigente | Momento e regra |
|---|---:|---|
| Geração stock/local + Edge | 1 | Reserva atômica antes da fila. |
| Geração stock/local + ElevenLabs ou diálogo | 2 | `dialogue_duo` é forçado para ElevenLabs no servidor mesmo se o payload disser Edge/single. |
| Geração publicada com áudio `custom` | 1 | `/templates` e o cálculo de preço anunciam 1, mas `GenerateRequest` rejeita esse provedor; nenhum fluxo de geração atual alcança o débito. |
| Geração com imagem IA | 5 | `max(voz, 5)`: voz premium não soma. |
| Geração com vídeo IA | 30 | `max(voz, 30)`: voz premium não soma. |
| Primeiro rascunho | 0 | Exige saldo suficiente para o template; compartilha teto de 10 rascunhos/refinos por hora. |
| Refino de rascunho | 0,5 diferido | Só acumula após entrega; parte inteira é cobrada na próxima geração e a fração permanece. |
| Sugestão IA no editor | 0,5 diferido | Só acumula após resposta do LLM; cobrado no próximo re-render. |
| Re-render/export | `ceil(pending_credits)` | Debita o inteiro, zera o pendente durante a operação e guarda o snapshot fracionário para compensação. Sem pendência custa 0. |
| Reset do editor | 1 | Débito e reset na mesma transação; zera `pending_credits`. |
| Regenerar narração Edge | 0 | Sem débito. |
| Regenerar narração ElevenLabs/clone | 2 | Débito antes do TTS. |
| Voice Design | 5 por padrão | Valor é configurável por ambiente e não está no `/config`; override vivo não observado. |
| Clonagem de voz | 5 por padrão | Valor configurável; máximo de 5 clones por usuário; override vivo não observado. |
| Upload de áudio próprio | 0 | Pode transcrever, mas não debita crédito. |
| Ajuste administrativo | −100.000 a +100.000, exceto 0 | Requer motivo de 3–255 caracteres e não permite resultado negativo. |
| Exclusão da conta | todo o saldo restante | `account_closure` define saldo 0 na transação de anonimização. |

A geração aceita 15–180 s. O teto é 8 cenas em vídeo IA e 40 nas demais fontes; a quota padrão é 3 vídeos IA por usuário/dia. Batch no frontend limita 5 solicitações sequenciais, não uma transação única.

## Compensações e estornos

### Geração

O débito, consumo da parte inteira de refinos, `Job` e `JobDispatch` são persistidos na mesma transação. Falha antes desse commit não cobra. Falha de Redis/broker depois do commit tenta compensação duas vezes; o CAS decide entre `refunded`, `already_refunded`, `accepted_or_completed` e `refund_pending`. Falha terminal, soft timeout, watchdog e cancelamento de geração ainda não entregue devolvem exatamente `JobDispatch.debited_credits` uma vez e restauram a parte inteira de refino no saldo fracionário do usuário. Operação entregue não é reembolsada por esses caminhos.

### Re-render

O re-render guarda `pending_credits_snapshot`, debita `ceil(snapshot)` e muda o estado numa transação. Falha de enqueue, pipeline, timeout ou watchdog devolve o inteiro debitado e restaura exatamente o snapshot fracionário; conclusão consome ambos. Estados e `operation_id` impedem dupla compensação.

### Operações síncronas

Voice Design, clonagem e TTS premium debitam antes do provedor. Exceção do provedor aciona rollback/retry de compensação e, na segunda falha, alerta administrativo para estorno manual. O mecanismo protege falha explícita; não há uma máquina durável uniforme que prove a entrega após crash/resposta perdida.

### Pagamentos

Eventos do Mercado Pago e Stripe são reivindicados por `(provider, event_key)`, validados contra identidade, valor, moeda, checkout/pagamento e snapshot, e aplicados uma vez. Pagamento aprovado adiciona base+bônus. Refund/chargeback integral muda a compra para `refunded`; se ela estava paga, subtrai até o saldo chegar a zero. Logo, uma compra de 12 com saldo atual 3 remove 3, não 12: não há dívida nem lote de origem. Stripe parcial é rejeitado para reconciliação. Não há caminho específico para estorno parcial do Mercado Pago; o estado terminal refundado percorre a reversão integral da compra.

## Saldo, ledger e observabilidade

- `User.credits` é a projeção autoritativa usada nas decisões de saldo; débitos normais usam `UPDATE ... WHERE credits >= cost`.
- Triggers PostgreSQL registram toda inserção não zero e toda alteração de saldo em `credit_ledger_entries`; a tabela rejeita `UPDATE` e `DELETE`.
- Cada entrada exige delta não zero, `balance_after >= 0` e chave idempotente única; contexto classifica origem, motivo e referências a compra/job/operação.
- Em `shadow`, conflito de chave não bloqueia a projeção; em `enforce`, bloqueia. O default versionado é `shadow`; o modo vivo não foi observado.
- Beat agenda reconciliação diária às 05:00, comparando `sum(delta)` com `User.credits` e persistindo até 100 divergências. `enforce` só inicia após uma reconciliação limpa em cada um dos últimos sete dias UTC.
- Não existe endpoint público para o ledger ou seus runs. A saúde do banco não prova reconciliação limpa.
- `/admin/economy` usa estimativas de configuração (`api_cost_usd_est`), não fatura/usage reconciliado, e exclui jobs sem telemetria. O próprio endpoint declara essa limitação.
- O dashboard soma créditos consumidos apenas dos `JobDispatch` concluídos. Portanto não é soma geral do ledger e não inclui reset, TTS, Voice Design, clone, fechamento de conta ou ajustes.
- O histórico do cliente retorna e exibe apenas créditos-base, embora o bônus esteja congelado na compra e seja concedido/estornado junto.

## Divergências confirmadas

| Severidade | Divergência | Evidência | Encaminhamento |
|---|---|---|---|
| P0 | `dialogue_duo` aparece com 1 crédito quando Edge está selecionado; geração e preview do servidor cobram/exigem 2 | `/templates` publica `edge: 1`; `GenerateForm` lê esse valor; `/generate` força o template nativo para ElevenLabs | [Corrigir o custo exibido do diálogo nativo](https://github.com/gbbragadev/clipia/issues/25) |
| P0 | Re-render mostra `pending_credits` fracionário, mas o backend debita `ceil` | Banner/CTA usam o decimal; `begin_rerender` arredonda para cima | [Exibir o débito inteiro real antes do re-render](https://github.com/gbbragadev/clipia/issues/26) |
| P1 | A landing anuncia +20%, mas calcula R$ 1,99/R$ 1,66/R$ 1,30 e “30 vídeos” sobre os créditos-base; o dashboard usa 12/36/120 | Browser real e `Pricing.tsx` dividem por `pkg.credits`; `CreditPackageCard` divide pelo total | [Mostrar bônus e rendimento efetivo dos pacotes](https://github.com/gbbragadev/clipia/issues/27) |
| P1 | Indicação prometida após o primeiro vídeo concluído falha se existiu qualquer job anterior falho/cancelado | O serviço conta todos os jobs criados até a conclusão e exige ordinal 1; Termos e `ReferralCard` descrevem o primeiro vídeo concluído | [Corrigir indicação após a primeira tentativa falhar](https://github.com/gbbragadev/clipia/issues/33) |
| P1 | O catálogo publica áudio `custom` por 1 crédito, mas geração aceita somente Edge/ElevenLabs; upload posterior de áudio próprio custa 0 | `get_generation_credit_cost` e `/templates` aceitam `custom`; `GenerateRequest.voice_provider` não aceita | [Definir a tarifa de áudio próprio na geração](https://github.com/gbbragadev/clipia/issues/32) |
| P1 | Termos prometem reverter “pelo mesmo valor creditado originalmente”; código limita ao saldo disponível | `payments/service.py` usa `max(saldo − total, 0)` e informa só o delta aplicado | [Definir estorno quando o saldo já foi gasto](https://github.com/gbbragadev/clipia/issues/28) |
| P1 | Retry/queda de operações pagas pode duplicar cobrança ou deixar estado incerto fora das máquinas duráveis de geração/re-render/checkout | Reset, sugestão, TTS, Voice Design e clone não recebem chave de intenção do cliente; clone persiste a voz após a chamada externa | [Tornar comandos pagos de créditos idempotentes](https://github.com/gbbragadev/clipia/issues/29) |
| P1 | Excluir conta zera todo saldo, mas a tela só confirma senha e fala em anonimização | `delete_account` registra `account_closure`; settings não informa perda de créditos | [Definir o destino dos créditos ao excluir a conta](https://github.com/gbbragadev/clipia/issues/30) |
| P1 | Não existe uma fonte única para todas as tarifas efetivas | `credits.py`, Literals e ints em `config.py`, pacote separado, `/config` parcial, `/templates` parcial, fallbacks e hardcodes | [Consolidar o catálogo autoritativo de tarifas de crédito](https://github.com/gbbragadev/clipia/issues/31) |
| P1 | Custo operacional estimado diverge das tarifas oficiais pesquisadas e pode receber overrides não observados | Seedance está estimado em US$ 0,12/s; [a pesquisa oficial de vídeo](https://github.com/gbbragadev/clipia/issues/14) encontrou US$ 0,45360 por clipe de 5 s no baseline; [imagem, voz e roteiro](https://github.com/gbbragadev/clipia/issues/15) também têm unidades não comparáveis | [Escolher a fonte autoritativa do custo realizado por job](https://github.com/gbbragadev/clipia/issues/24) |
| P2 | Checklist operacional ainda manda configurar 20 boas-vindas | `docs/GO-LIVE-CHECKLIST.md`; produção e tipo `Literal[2]` confirmam 2 | Corrigir junto da consolidação do catálogo. |
| P2 | O valor da recompensa social (+2) existe no código, mas não está explicitado nas regras públicas | `acquisition_rewards.py` vs Termos “regras vigentes” | Corrigir junto da consolidação do catálogo/copy. |
| P2 | Histórico do cliente oculta o bônus e mostra só base | API `PurchaseHistoryItem` nem expõe `bonus_credits` | Incluído em [Mostrar bônus e rendimento efetivo dos pacotes](https://github.com/gbbragadev/clipia/issues/27). |

O acesso público a `/health/deep` revela metadados operacionais, mas segurança ofensiva e hardening foram explicitamente excluídos deste mapa; não foi transformado em correção financeira.

## Pendências que exigem banco/configuração viva

[Comprovar a integridade contábil do ledger de créditos](https://github.com/gbbragadev/clipia/issues/19) deve consultar no notebook, sem dados pessoais no artefato:

1. `alembic_version` e existência dos triggers PostgreSQL;
2. `CREDIT_LEDGER_MODE` efetivo;
3. total de usuários, soma de `User.credits`, soma do ledger e divergências por origem;
4. últimos sete `credit_ledger_reconciliation_runs` e alertas de `refund_pending`;
5. compras pagas/reembolsadas, crédito base/bônus concedido e delta realmente removido;
6. operações ativas/canceladas/concluídas e compensações sem par;
7. estado vivo de `creator20_v1` e overrides de Voice Design/clone e estimativas de custo.

A validação deve usar agregados e IDs sintéticos/de teste, sem mutar clientes reais.

## Verificação executável

A suíte financeira focada foi executada antes e depois do relatório:

```text
uv run --extra dev python -m pytest tests/test_credit_ledger.py tests/test_credits_integrity.py tests/test_purchase_bonus.py tests/test_payment_snapshots.py tests/test_telemetry_economy.py tests/test_job_operation_integrity.py tests/test_credit_refund_on_enqueue_failure.py tests/test_rerender_refund.py tests/test_refine_balance_migration.py tests/test_payment_transactions.py -q
```

- baseline: `125 passed, 19 warnings` em `106.20s`;
- verificação final: `125 passed, 19 warnings` em `98.86s`.

A suíte completa foi executada uma vez:

```text
uv run --extra dev python -m pytest -q
```

Resultado: `931 passed, 32 skipped, 2 failed, 24 warnings` em `507.24s`. As duas falhas não atravessam o relatório, único arquivo do diff:

1. `test_marketing_summary_rejects_reversed_oversized_and_future_ranges` chama 2026-07-17/18 de futuro; em 2026-09-06 as datas já passaram e a reprodução isolada retorna 200.
2. `test_production_adds_hsts_and_restrictive_api_csp` cria uma app de produção em `http://testserver`, mas o `TRUSTED_HOSTS` herdado desta estação exclui `testserver`; a reprodução controlada, adicionando somente esse host, passa.

Nenhum pagamento, geração ou provedor pago real foi acionado nesta investigação.
