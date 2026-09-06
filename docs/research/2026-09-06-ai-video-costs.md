# Custos atuais de vídeo por IA no Clipia

**Data da verificação:** 2026-09-06  
**Ticket:** [#14 — Verificar os custos atuais de vídeo por IA](https://github.com/gbbragadev/clipia/issues/14)

## Resposta curta

Com os defaults versionados, cada cena do template `ai_video` envia ao OpenRouter um clipe text-to-video de **5 s, 720p, 9:16 (720×1280), sem áudio**, usando `bytedance/seedance-2.0-fast`. O preço oficial vigente é **US$ 4,20 por 1 milhão de video tokens**, equivalente a **US$ 0,09072/s** nessa dimensão e, portanto, **US$ 0,45360 por cena**. Fontes: [catálogo oficial de modelos de vídeo do OpenRouter](https://openrouter.ai/api/v1/videos/models) e [página do modelo](https://openrouter.ai/bytedance/seedance-2.0-fast), consultadas em 2026-09-06.

| Caso do Clipia com os defaults | Cenas pagas | Segundos cobrados pelo provedor | Inferência (USD) | Cenário em BRL a **R$ 5,50/US$** |
|---|---:|---:|---:|---:|
| Mínimo permitido por `custom_script` | 1 | 5 | **US$ 0,45360** | **R$ 2,49480** |
| Típico instruído ao gerador de roteiro | 4–6 | 20–30 | **US$ 1,81440–2,72160** | **R$ 9,97920–14,96880** |
| Pior caso permitido por vídeo (duração-alvo ≥ 29 s) | 8 | 40 | **US$ 3,62880** | **R$ 19,95840** |

A conversão a R$ 5,50 é apenas um **cenário de planejamento**, não uma cotação nem um fato do provedor. Os valores da tabela são de inferência e não incluem compra de créditos, impostos ou outros componentes do job (LLM, TTS e ASR).

## 1. O que o código realmente envia

Caminho relevante no repositório:

1. [`app/config.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/config.py#L131-L145) define o modelo default e os parâmetros do clipe: `bytedance/seedance-2.0-fast`, `720p`, `9:16`, `5` segundos e teto de `8` cenas.
2. [`app/templates.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/templates.py#L249-L273) é o único template cuja mídia tem `source="ai_video"`; ele exige um `visual_hint` por cena.
3. [`app/worker/tasks.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/worker/tasks.py#L765-L802) converte cada cena em exatamente um prompt e chama `generate_scenes`; paralelismo reduz espera, não quantidade faturada.
4. [`app/services/video_gen_provider.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/services/video_gen_provider.py#L72-L143) envia `model`, `prompt`, `resolution`, `aspect_ratio`, `duration` e `generate_audio: false` para `POST /api/v1/videos`. O caller não passa uma duração diferente, então vale `VIDEO_GEN_CLIP_SECONDS`.
5. [`app/models.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/models.py#L18-L24) permite duração-alvo final de 15–180 s; isso **não** é a duração faturada de cada clipe. A validação de roteiro customizado exige apenas uma lista de cenas não vazia e aplica o teto em [`app/models.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/models.py#L76-L110).
6. O roteiro automático pede 4–6 cenas em [`app/services/scriptwriter.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/services/scriptwriter.py#L15-L59), depois aplica o mesmo teto de cenas em [`app/services/scriptwriter.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/services/scriptwriter.py#L179-L200).

Para uma duração-alvo final `D` aceita pela API do Clipia, o teto é:

```text
N_max(D) = min(MAX_SCENES_AI_VIDEO, max(6, ceil(D / 4)))
```

Com o default `MAX_SCENES_AI_VIDEO = 8`:

- `D = 15…24`: no máximo 6 cenas;
- `D = 25…28`: no máximo 7 cenas;
- `D = 29…180`: no máximo 8 cenas.

Não existe mínimo de 4 cenas na validação: “4–6” é uma instrução ao LLM. Um `custom_script` válido pode conter uma única cena; por isso o mínimo permitido e cobrável é um clipe de 5 s.

Há também um teto de três gerações `ai_video` por usuário/dia em [`app/config.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/config.py#L180-L186). No pior caso default, isso representa 24 cenas, 120 segundos de vídeo gerado e **US$ 10,88640 de inferência por usuário/dia**.

## 2. Modelos e configurações alcançáveis

O repositório nomeia explicitamente três slugs: o default `bytedance/seedance-2.0-fast` e os alternativos comentados `bytedance/seedance-2.0` e `bytedance/seedance-1-5-pro`. Porém, `OPENROUTER_VIDEO_MODEL`, resolução, proporção e duração do clipe são strings/inteiros vindos do ambiente sem `Literal`, allowlist ou validação contra o catálogo. Logo:

- os três abaixo são os únicos candidatos **declarados pelo repositório**;
- um override de produção pode apontar para outro modelo/configuração do OpenRouter;
- os overrides implantados são desconhecidos e não foram inspecionados;
- não é possível afirmar um único custo de produção a partir do Git sem observar a configuração implantada.

A API oficial informa estas capacidades em 2026-09-06 ([fonte](https://openrouter.ai/api/v1/videos/models), acesso em 2026-09-06):

| Modelo declarado | Resoluções aceitas | Proporções aceitas | Durações aceitas | Configuração default do Clipia válida? |
|---|---|---|---|---|
| `bytedance/seedance-2.0-fast` | 480p, 720p | 1:1, 3:4, 9:16, 4:3, 16:9, 21:9, 9:21 | cada inteiro de 4 a 15 s | Sim: 720p, 9:16, 5 s |
| `bytedance/seedance-2.0` | 480p, 720p, 1080p, 4K | 1:1, 3:4, 9:16, 4:3, 16:9, 21:9, 9:21 | cada inteiro de 4 a 15 s | Sim: 720p, 9:16, 5 s |
| `bytedance/seedance-1-5-pro` | 480p, 720p, 1080p | 1:1, 3:4, 9:16, 9:21, 4:3, 16:9, 21:9 | cada inteiro de 4 a 12 s | Sim: 720p, 9:16, 5 s |

Para 9:16, as dimensões oficiais são 480×854 em 480p, 720×1280 em 720p, 1080×1920 em 1080p e 2160×3840 em 4K; cada modelo só aceita as resoluções listadas em sua linha ([catálogo oficial](https://openrouter.ai/api/v1/videos/models), acesso em 2026-09-06). O OpenRouter recomenda validar duração, resolução e proporção contra esse endpoint e informa que valores não suportados retornam HTTP 400 ([documentação de geração de vídeo](https://openrouter.ai/docs/guides/overview/multimodal/video-generation), acesso em 2026-09-06). O Clipia ainda não faz essa validação local.

## 3. Tarifa oficial e fórmula reproduzível

As páginas oficiais dos três modelos informam a fórmula de video tokens:

```text
video_tokens = largura × altura × duração_em_segundos × 24 / 1024
```

Fontes (acesso em 2026-09-06): [Seedance 2.0 Fast](https://openrouter.ai/bytedance/seedance-2.0-fast), [Seedance 2.0](https://openrouter.ai/bytedance/seedance-2.0) e [Seedance 1.5 Pro](https://openrouter.ai/bytedance/seedance-1-5-pro).

O custo de uma cena e de um vídeo do Clipia é:

```text
C_cena = video_tokens × preço_USD_por_video_token
C_vídeo = número_de_cenas × C_cena
```

Os `pricing_skus` oficiais vigentes são ([catálogo oficial](https://openrouter.ai/api/v1/videos/models), acesso em 2026-09-06):

- Seedance 2.0 Fast: US$ 0,0000042/token = **US$ 4,20/M**, com ou sem áudio; Clipia pede sem áudio.
- Seedance 2.0: US$ 0,000007/token = **US$ 7,00/M** em 480p/720p, US$ 0,0000077/token = **US$ 7,70/M** em 1080p e US$ 0,000004/token = **US$ 4,00/M** em 4K; Clipia pede sem áudio, cuja SKU base também é US$ 7,00/M.
- Seedance 1.5 Pro: US$ 0,0000024/token = **US$ 2,40/M** com áudio e US$ 0,0000012/token = **US$ 1,20/M sem áudio**; a última é a SKU aplicável ao Clipia.

Exemplo exato do default:

```text
video_tokens/s = 720 × 1280 × 24 / 1024 = 21.600
C_cena = 21.600 × 5 × US$ 0,0000042 = US$ 0,45360
C_pior_vídeo = 8 × US$ 0,45360 = US$ 3,62880
```

A tabela abaixo mantém duração de 5 s, proporção 9:16 e `generate_audio: false`, variando somente modelo/resolução por possíveis overrides documentados pelo catálogo:

| Modelo | Resolução (9:16) | Tarifa aplicável | USD/s | USD/cena de 5 s | USD típico (4–6 cenas) | USD pior permitido (8 cenas) |
|---|---:|---:|---:|---:|---:|---:|
| Seedance 2.0 Fast | 480×854 | US$ 4,20/M tokens | 0,0403515 | 0,2017575 | 0,807030–1,210545 | 1,614060 |
| **Seedance 2.0 Fast (default)** | **720×1280** | **US$ 4,20/M tokens** | **0,0907200** | **0,4536000** | **1,814400–2,721600** | **3,628800** |
| Seedance 2.0 | 480×854 | US$ 7,00/M tokens | 0,0672525 | 0,3362625 | 1,345050–2,017575 | 2,690100 |
| Seedance 2.0 | 720×1280 | US$ 7,00/M tokens | 0,1512000 | 0,7560000 | 3,024000–4,536000 | 6,048000 |
| Seedance 2.0 | 1080×1920 | US$ 7,70/M tokens | 0,3742200 | 1,8711000 | 7,484400–11,226600 | 14,968800 |
| Seedance 2.0 | 2160×3840 (4K) | US$ 4,00/M tokens | 0,7776000 | 3,8880000 | 15,552000–23,328000 | 31,104000 |
| Seedance 1.5 Pro, sem áudio | 480×854 | US$ 1,20/M tokens | 0,0115290 | 0,0576450 | 0,230580–0,345870 | 0,461160 |
| Seedance 1.5 Pro, sem áudio | 720×1280 | US$ 1,20/M tokens | 0,0259200 | 0,1296000 | 0,518400–0,777600 | 1,036800 |
| Seedance 1.5 Pro, sem áudio | 1080×1920 | US$ 1,20/M tokens | 0,0583200 | 0,2916000 | 1,166400–1,749600 | 2,332800 |

Os valores por segundo exibidos nas páginas oficiais em 720p confirmam a conta: **US$ 0,09072** para Fast, **US$ 0,1512** para 2.0 e, no 1.5 Pro, **US$ 0,02592 sem áudio** versus US$ 0,05184 com áudio ([Fast](https://openrouter.ai/bytedance/seedance-2.0-fast), [2.0](https://openrouter.ai/bytedance/seedance-2.0), [1.5 Pro](https://openrouter.ai/bytedance/seedance-1-5-pro), acesso em 2026-09-06).

### Override de duração do clipe

Se produção alterar `VIDEO_GEN_CLIP_SECONDS`, substitua `5` por `S` nas fórmulas. O pior caso passa a ser `8 × S × custo_por_segundo`. O máximo aceito pelos modelos Fast/2.0 é 15 s (120 s cobrados por vídeo); o 1.5 Pro aceita no máximo 12 s (96 s cobrados por vídeo), segundo o [catálogo oficial](https://openrouter.ai/api/v1/videos/models), acesso em 2026-09-06. Como o código não valida `S`, um valor fora desses conjuntos falha com 400 em vez de gerar vídeo; o custo de produção permanece desconhecido sem o override implantado.

## 4. Taxas, falhas, impostos e arredondamento

- **Inferência:** o OpenRouter declara que não adiciona markup à tarifa do modelo; o catálogo é o valor debitado dos créditos ([FAQ oficial](https://openrouter.ai/docs/faq#pricing-and-fees), acesso em 2026-09-06).
- **Compra de créditos:** cartão custa **5,5%, com mínimo de US$ 0,80**; cripto custa 5% ([FAQ oficial](https://openrouter.ai/docs/faq#pricing-and-fees), acesso em 2026-09-06). Para compra por cartão acima de US$ 14,54545, uma alocação proporcional simples multiplica a inferência por `1,055`; abaixo disso, o mínimo de US$ 0,80 domina e o custo por vídeo depende do tamanho do lote comprado. No pior vídeo default, o cenário proporcional é US$ 3,828384, ou R$ 21,056112 a R$ 5,50/US$.
- **Impostos:** preços publicados não incluem VAT/GST aplicável ([página oficial de preços](https://openrouter.ai/pricing), acesso em 2026-09-06). Alíquota/localidade da conta não foram observadas, então impostos não entram nas contas.
- **Falhas/fallback:** o OpenRouter afirma que tentativas falhas ou de fallback não são cobradas; apenas a execução bem-sucedida é faturada ([página oficial de preços](https://openrouter.ai/pricing), acesso em 2026-09-06). Isso não autoriza assumir estorno fora desse contrato, por exemplo se um job já tiver sido concluído pelo provedor antes de um cancelamento local.
- **Arredondamento:** as fontes consultadas não publicam uma regra de arredondamento por job de vídeo. As contas acima preservam os decimais da SKU; não foi presumido arredondamento a centavos. A resposta de polling traz `usage.cost`, e o histórico da conta registra o débito efetivo ([documentação de geração de vídeo](https://openrouter.ai/docs/guides/overview/multimodal/video-generation#response-format) e [FAQ oficial](https://openrouter.ai/docs/faq#credit-and-billing-systems), acesso em 2026-09-06). Esse valor observado deve prevalecer em reconciliação.

## 5. Divergências do estimador interno

[`app/worker/tasks.py`](https://github.com/gbbragadev/clipia/blob/research/ai-video-costs/app/worker/tasks.py#L2135-L2164) estima vídeo como:

```text
número_de_cenas × VIDEO_GEN_CLIP_SECONDS × API_COST_SEEDANCE_PER_SECOND_USD
```

A constante versionada é `US$ 0,12/s`. Para o default atual, a tarifa oficial é US$ 0,09072/s. Assim, o estimador registra US$ 0,60/cena e US$ 4,80 no pior vídeo, **32,2751% acima** da inferência oficial de US$ 0,45360/cena e US$ 3,62880/vídeo. A constante também não varia por modelo, resolução ou áudio; qualquer override torna a divergência diferente. Isso é uma estimativa administrativa, não o débito do OpenRouter.

## Conclusão para decisão

- **Baseline versionado:** Seedance 2.0 Fast, 720p 9:16, 5 s sem áudio, até 8 clipes: **US$ 0,45360/cena; US$ 1,81440–2,72160 típico; US$ 3,62880 pior vídeo**.
- **Risco operacional:** modelo e parâmetros não têm allowlist/validação, então um override pode elevar o pior caso até pelo menos **US$ 31,104** com o candidato declarado Seedance 2.0 em 4K, 5 s e 8 cenas, ou mais se também elevar a duração.
- **Reconciliação:** usar `usage.cost`/Activity como valor realizado; atualizar o estimador interno somente depois de confirmar a configuração implantada.
