# Custos vigentes dos provedores não-vídeo do Clipia

**Data-base e acesso das fontes:** 2026-09-06.  
**Ticket:** [#15 — Verificar os custos atuais de imagem, voz e roteiro](https://github.com/gbbragadev/clipia/issues/15).  
**Escopo:** somente operações não-vídeo alcançáveis no código atual: imagem, TTS, diálogo, Voice Design, Instant Voice Clone, roteiro/refino por LLM, ASR e caminhos sem tarifa de API.  
**Regra de leitura:** valores em USD são tarifas publicadas pelos provedores, sem impostos. Valores em BRL aparecem apenas em cenários rotulados de câmbio; não são fatos dos provedores.

## Resposta curta

| Operação alcançável | Provedor/modelo efetivo no código | Unidade publicada | Tarifa vigente | Pior caso permitido/relevante no Clipia |
|---|---|---:|---:|---|
| Imagem IA | OpenAI `gpt-image-2`, Image API, 1024×1536 | saída por imagem + tokens de texto do prompt | saída: **$0,005 low / $0,041 medium / $0,165 high**; texto: **$5/M tokens** | até **40 cenas** em 180 s: saída **$0,20 / $1,64 / $6,60**, mais prompt; default é medium |
| TTS premium, narrador único | ElevenLabs `eleven_multilingual_v2` | caractere | **$0,10/1.000 caracteres** | request aceito até **10.000 caracteres = $1,00**; regeneração do Clipia limita a 5.000 = $0,50 |
| TTS diálogo | ElevenLabs Text to Dialogue, default `eleven_v3` | caractere | **$0,10/1.000 caracteres** | documentação recomenda **≤2.000 caracteres/request = $0,20**; Clipia não impõe esse teto |
| Voice Design | ElevenLabs Text to Voice | caracteres do texto de preview; gera três opções | **coeficiente em USD não publicado** na página de API | texto explícito do Clipia até 1.000 caracteres; auto-texto tem comprimento desconhecido; não há valor exato defensável |
| Instant Voice Clone | ElevenLabs IVC | entitlement/slots do plano; API não publica preço por criação | **tarifa marginal por clone não publicada** | Clipia: até cinco clones por usuário, três criações/hora, 1–5 arquivos de até 10 MiB cada |
| Whoosh de transição | ElevenLabs Sound Effects | página mostra $/min, FAQ diz por geração | **$0,12/min**, mas custo exato de uma geração não é publicado | Clipia pede um efeito de 1 s e o guarda em cache global; não é correto afirmar $0,002 sem saber arredondamento/metering |
| Roteiro/refino, 1º da cascata | OpenAI `gpt-4o-mini` | tokens de entrada/saída | **$0,15/M input; $0,60/M output** | `max_tokens=16.000`: saída sozinha até $0,0096/call; entrada depende do prompt |
| Roteiro/refino, 2º da cascata | xAI `grok-2-latest` | — | **sem tarifa atual verificável** | `grok-2-latest` não consta no catálogo atual da xAI; tratar como configuração obsoleta/indeterminada, não como modelo de $2/$10 |
| Roteiro/refino, 3º da cascata | OpenRouter `deepseek/deepseek-v4-pro` | tokens de entrada/saída do endpoint escolhido | endpoints ativos observados: **$0,768732–$1,91/M input; $1,537464–$3,83/M output** | roteamento é dinâmico; sem pin de provider, custo exato só no usage da resposta/fatura |
| Roteiro, último fallback | OpenRouter `nvidia/nemotron-3-nano-30b-a3b:free` | request grátis com cota | **$0 de inferência** | a API oficial devolveu **zero endpoints ativos** nesta data: não contar como fallback operacional |
| Transcrição primária | Groq `whisper-large-v3` | hora de áudio | **$0,111/h** | 180 s = **$0,00555** na primeira tentativa; até três tentativas no código |
| Transcrição fallback | OpenAI `whisper-1` | minuto de áudio | **$0,006/min** | 180 s = **$0,018**; fallback vem desativado por default e ocorre uma vez após Groq |
| TTS default | `edge-tts` | não há cliente de cobrança/chave no Clipia | **$0 de custo de API instrumentável no código** | serviço remoto não oficial, não execução local nem SLA/tarifa garantida pela Microsoft |

**Conclusão econômica:** imagem domina o custo não-vídeo. No default atual, 40 imagens medium custam $1,64 apenas de saída; LLM e ASR ficam na ordem de milésimos, e ElevenLabs TTS normalmente em centavos. Voice Design, clone e SFX não admitem um valor unitário exato com as páginas públicas atuais.

## 1. O que o Clipia realmente chama

As referências de código abaixo apontam para a branch desta pesquisa e foram inspecionadas em 2026-09-06.

- Configuração e estimadores: [`app/config.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/config.py). Defaults: `gpt-image-2` medium; Groq `whisper-large-v3`; fallback OpenAI `whisper-1` desativado; LLM OpenAI `gpt-4o-mini`, xAI `grok-2-latest`, OpenRouter pago e free; Edge como voz default.
- Cascata LLM: [`app/services/llm.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/llm.py). A ordem executada é **OpenAI → xAI → OpenRouter pago → OpenRouter free**, embora comentários antigos em `config.py` digam outra coisa. Cada chamada pede até 16.000 tokens de saída.
- Roteiro e teto de cenas: [`app/services/scriptwriter.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/scriptwriter.py). Duração aceita é 15–180 s; o alvo de palavras é `duration × word_rate`; cenas são limitadas a `min(MAX_SCENES_PER_VIDEO, max(6, ceil(duration/4)))`, com default absoluto 40.
- Templates: [`app/templates.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/templates.py). `word_rate` varia de 1,7 a 2,1 palavras/s; os templates de imagem usam 1024×1536.
- Imagens: [`app/services/image_provider.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/image_provider.py) e [`app/worker/tasks.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/worker/tasks.py). Uma imagem por cena, `n=1`, cache SHA-256 por modelo/prompt/tamanho/qualidade/moderação e até três tentativas em erros transitórios.
- Voz ElevenLabs: [`app/services/elevenlabs_provider.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/elevenlabs_provider.py), [`app/services/dialogue.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/dialogue.py) e [`app/services/sfx.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/sfx.py). Narrador único usa `eleven_multilingual_v2`; diálogo omite `model_id` e cai no default `eleven_v3`; whoosh pede 1 s e usa cache global.
- ASR: [`app/services/transcriber.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/transcriber.py). Groq tenta até três vezes; OpenAI é uma única tentativa opcional após esgotar Groq.
- Upload customizado: [`app/services/custom_audio_provider.py`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/services/custom_audio_provider.py). Áudio aceito: 5–180 s e até 50 MiB; o pipeline o normaliza e ainda executa ASR remoto.
- A pipeline sempre passa por TTS (exceto upload customizado já anexado) e depois por ASR. Roteiro customizado já salvo evita a chamada LLM. Os custos internos em “créditos Clipia” não são a tarifa do provedor.

### Superfícies e limites de produto

- `/generate`: 10/min por usuário; duração 15–180 s; roteiro customizado até 100 KiB; default de 40 cenas no teto geral.
- `/script-preview` e `/script-preview/refine`: limite compartilhado de 10/hora. Preview/refino chamam uma cascata, sem retry Celery.
- Job de roteiro sem arquivo salvo: a task pode fazer a chamada lógica inicial + dois retries. Se o roteiro foi salvo antes de uma falha posterior, o retry reaproveita o arquivo e não chama LLM novamente.
- Job de TTS: uma chamada por tentativa e até dois retries da task. Logo, falhas após uma síntese cobrada podem expor até três chamadas.
- `/jobs/{id}/regenerate-tts`: texto até 5.000 caracteres; ElevenLabs ou Edge, seguido novamente de ASR.
- `/voices/design`: descrição 20–1.000 caracteres; texto opcional até 1.000; uma geração de previews seguida de criação da opção escolhida.
- `/voices/clone`: três/hora, no máximo cinco clones por usuário; 1–5 arquivos, até 10 MiB por arquivo e aproximadamente 50 MiB no total.

## 2. Imagem — OpenAI GPT Image 2

Fontes oficiais, todas acessadas em 2026-09-06:

- [OpenAI Image generation guide — preços por qualidade/tamanho e fórmula](https://developers.openai.com/api/docs/guides/image-generation)
- [OpenAI API pricing — `gpt-image-2`: texto $5/M, imagem input $8/M, imagem output $30/M](https://developers.openai.com/api/docs/pricing#image-generation-models)
- [Image API reference — prompt de até 32.000 caracteres e `n` 1–10](https://developers.openai.com/api/reference/resources/images/methods/generate)

O Clipia faz geração do zero, sem imagem de entrada. Portanto:

```text
custo_imagens = N × custo_saida(qualidade, 1024×1536)
              + 5 × tokens_texto_totais / 1.000.000
```

| Qualidade | 1 imagem | 6 cenas | 40 cenas |
|---|---:|---:|---:|
| low | $0,005 | $0,030 | $0,200 |
| medium (default) | $0,041 | $0,246 | $1,640 |
| high (override permitido) | $0,165 | $0,990 | $6,600 |

Os valores da tabela são apenas saída da imagem; some os tokens de todos os prompts. Cache hit no Clipia não chama a OpenAI e custa $0. `GPT_IMAGE_QUALITY` é variável de ambiente: produção pode divergir de `medium`, e seus valores não foram inspecionados.

**Retries:** são até três requests por cache miss/cena. O provedor não publica uma regra que permita afirmar que todo timeout/5xx é ou não cobrado. O teto mecânico é 120 tentativas para 40 cenas; **não** multiplique a fatura por três sem conferir `usage`/invoice, mas monitore essa exposição.

## 3. Voz — ElevenLabs

Fontes oficiais, todas acessadas em 2026-09-06:

- [ElevenAPI pricing e tiers](https://elevenlabs.io/pricing/api)
- [Text to Dialogue API](https://elevenlabs.io/docs/api-reference/text-to-dialogue/convert)
- [Voice Design API](https://elevenlabs.io/docs/api-reference/text-to-voice/design)
- [Voice Design billing help](https://help.elevenlabs.io/hc/en-us/articles/29315418701073-How-much-does-Voice-Design-cost)
- [Instant Voice Clone API](https://elevenlabs.io/docs/api-reference/voices/ivc/create)
- [Voice Cloning plans/product page](https://elevenlabs.io/voice-cloning)
- [Sound Effects API](https://elevenlabs.io/docs/api-reference/text-to-sound-effects/convert)

### Tiers aplicáveis

A tabela pública ElevenAPI apresenta, em ordem: Free/Pay as you go, Starter **$6/mês**, Creator **$22/mês** (primeiro mês $11), Pro **$99/mês**, Scale **$299/mês** e Business **$990/mês**, sem impostos. Para TTS v2/v3, os volumes incluídos listados são 10k, 60k, 220k, 990k, 2,99M e 9,9M caracteres, respectivamente. O mesmo quadro publica $0,10/1.000 caracteres.

Assim, há duas visões corretas:

1. **Consumo econômico:** sempre contar caracteres contra a franquia a $0,10/1k.
2. **Caixa marginal:** pode ser $0 enquanto houver franquia do plano; depois depende do contrato/pay-as-you-go. Não foi consultada a conta privada do Clipia.

### Narrador único v2

```text
custo_tts_v2 = caracteres_enviados × $0,10 / 1.000
```

O modelo atual aceita até 10.000 caracteres/request. O roteiro gerado pelo Clipia mira 1,7–2,1 palavras/s:

| Duração | Alvo de palavras do produto | Cenário de 6 caracteres/palavra, incluindo espaço | Custo v2 do cenário |
|---|---:|---:|---:|
| 15 s | 25–31 | 150–186 chars | $0,0150–$0,0186 |
| 45 s | 76–94 | 456–564 chars | $0,0456–$0,0564 |
| 180 s | 306–378 | 1.836–2.268 chars | $0,1836–$0,2268 |

“6 caracteres/palavra” é uma hipótese de cenário, não regra da ElevenLabs. A fatura exata usa `len(narration)`/caracteres efetivamente enviados. Roteiro customizado pode chegar a 100 KiB no Clipia, mas uma chamada v2 bem-sucedida fica limitada pelos 10.000 caracteres do provedor ($1,00). O endpoint de regeneração limita o texto a 5.000 ($0,50).

### Diálogo v3

O endpoint cobra o mesmo $0,10/1k. A documentação pede ≤2.000 caracteres totais para geração confiável; acima disso pode encerrar cedo ou rejeitar. O Clipia envia todas as falas em uma chamada e não aplica o teto de 2.000. Logo, **$0,20 é o maior custo de uma chamada dentro da faixa oficialmente confiável**, não um hard cap de produto. Um diálogo de 180 s a 2 palavras/s e 6 caracteres/palavra seria 2.160 caracteres, já fora da recomendação.

### Voice Design

A operação `design` cria três previews e é cobrada pelo número de caracteres do texto de preview; criar a voz a partir do preview selecionado é a segunda chamada do fluxo. Texto explícito do provedor deve ter 100–1.000 caracteres; o Clipia permite `None` (auto-gerado) ou até 1.000.

A documentação **não publica o coeficiente USD/caractere de Voice Design** nem o tamanho do texto auto-gerado. Não é defensável reutilizar os $0,10/1k de TTS comum. O pior caso monetário exato permanece desconhecido até observar `usage` da conta ou obter cotação do provedor.

### Instant Voice Clone

A API publica o endpoint e os campos, mas não um preço por criação. A página comercial expõe planos e slots de vozes customizadas/IVC; portanto, a criação deve ser tratada como entitlement do plano, não como uma tarifa unitária inventada. A fala posterior com a voz clonada segue a tarifa do modelo TTS usado.

### Sound Effects

A página publica $0,12/min e, ao mesmo tempo, o FAQ diz que Sound Effects é medido “por geração”. O quadro de tiers lista 8/150/605/3.000/9.000/30.000 gerações incluídas. Como não há preço por geração nem arredondamento publicado, o whoosh de 1 s do Clipia **não tem custo exato calculável**. $0,002 (= $0,12/60) serve apenas como comparação linear, não como tarifa afirmada. O arquivo é gerado uma vez quando o cache global está frio; reuso custa $0.

## 4. Roteiro e refino — cascata LLM

Fontes oficiais, todas acessadas em 2026-09-06:

- [OpenAI pricing — `gpt-4o-mini`](https://developers.openai.com/api/docs/pricing)
- [xAI current model catalog/pricing](https://docs.x.ai/developers/models)
- [OpenRouter DeepSeek V4 Pro model page](https://openrouter.ai/deepseek/deepseek-v4-pro/api)
- [OpenRouter DeepSeek V4 Pro endpoint API](https://openrouter.ai/api/v1/models/deepseek/deepseek-v4-pro/endpoints)
- [OpenRouter Nemotron free endpoint API](https://openrouter.ai/api/v1/models/nvidia/nemotron-3-nano-30b-a3b%3Afree/endpoints)
- [OpenRouter limits for free variants](https://openrouter.ai/docs/api-reference/limits)
- [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)
- [OpenRouter fees FAQ](https://openrouter.ai/docs/faq)

Defina `I` como input tokens e `O` como output tokens da chamada:

```text
OpenAI gpt-4o-mini = 0,15 × I/1M + 0,60 × O/1M
OpenRouter V4 Pro  = preço_input_endpoint × I/1M + preço_output_endpoint × O/1M
```

Para uma hipótese de 2.000 input + 1.000 output:

- OpenAI direto: **$0,0009**.
- OpenRouter V4 Pro: **$0,003075–$0,007650**, conforme endpoint ativo observado nesta data.

O Clipia envia `max_tokens=16.000`. Para OpenAI, só a saída no teto custa $0,0096, mais input. Refino aceita roteiro JSON de até 100 KiB, então a entrada pode ser muito maior que a de um roteiro novo; sem `usage` real, não há custo exato.

### Achados operacionais

1. `OPENAI_API_KEY` também é usado pelo ASR/imagem e torna OpenAI o primeiro LLM da cascata, salvo override de chaves. O default nominal `LLM_MODEL=deepseek/...` não significa que DeepSeek é o primeiro chamado.
2. `grok-2-latest` não aparece no catálogo vigente da xAI. Não há tarifa atual para citar. Uma falha apenas avança a cascata, mas pode acrescentar latência.
3. OpenRouter escolhe provider dinamicamente, priorizando preço entre endpoints estáveis; o código não fixa `provider` nem `max_price`. O range, e não o menor preço isolado, é a exposição correta.
4. O fallback Nemotron `:free` retornou `endpoints: []` na API oficial. O preço é zero, mas a capacidade disponível também era zero.
5. Free variants têm 20 RPM e 50 requests/dia para contas com menos de $10 em créditos comprados; com pelo menos $10 comprados, 1.000/dia. Inferência free custa $0.
6. OpenRouter repassa o preço de inferência sem markup, mas cobra **5,5% com mínimo $0,80** na compra de créditos por cartão (5% em cripto). Essa taxa é de funding, não de cada request, e deve ficar separada do custo do modelo.
7. Num job cujo roteiro ainda não foi salvo, três tentativas da task podem repetir a cascata. Em cada tentativa, até três provedores pagos podem ser tocados antes do free. Respostas vazias podem já ter consumido tokens; falhas HTTP não têm tarifa pública uniforme. A exposição mecânica máxima é três requests por provedor configurado, não um custo fixo multiplicável sem usage.

## 5. Transcrição — Groq e OpenAI

Fontes oficiais, todas acessadas em 2026-09-06:

- [Groq Whisper Large v3 — $0,111/h e arquivo até 100 MB](https://console.groq.com/docs/model/whisper-large-v3)
- [Groq rate limits](https://console.groq.com/docs/rate-limits)
- [Groq billing FAQ](https://console.groq.com/docs/billing-faqs)
- [OpenAI pricing — Whisper $0,006/min](https://developers.openai.com/api/docs/pricing#transcription-models)
- [OpenAI Speech-to-text — arquivos até 25 MB](https://developers.openai.com/api/docs/guides/speech-to-text)

```text
Groq Developer = $0,111 × segundos_audio / 3.600
OpenAI fallback = $0,006 × segundos_audio / 60
```

| Áudio | Groq 1 tentativa | OpenAI fallback |
|---|---:|---:|
| 15 s | $0,0004625 | $0,0015 |
| 45 s | $0,0013875 | $0,0045 |
| 180 s | $0,00555 | $0,0180 |

Groq Free interrompe cobranças por uso, mas os limites exatos da organização devem ser vistos na página privada de Limits. A tabela pública de limites base do plano Developer mostra, para `whisper-large-v3`, 20 RPM, 2.000 RPD, 7.200 segundos de áudio/hora e 28.800/dia; o provedor avisa que há exceções.

O código pode fazer até três tentativas Groq e, se `ASR_FALLBACK_ENABLED=true`, mais uma OpenAI. Num cenário conservador em que todas as tentativas de 180 s fossem faturadas, a exposição seria **3 × $0,00555 + $0,018 = $0,03465**. Isso é cenário de risco, não afirmação de que requests falhos são cobrados.

Upload de áudio não elimina ASR: Clipia aceita 5–180 s, normaliza para WAV mono 24 kHz/16-bit e transcreve. Um WAV de 180 s nesse formato tem cerca de 8,64 MB decimais, abaixo dos 25 MB do fallback OpenAI.

## 6. Cenários completos por geração

Variáveis:

- `N`: imagens cache miss;
- `P`: total de tokens de texto nos prompts de imagem;
- `C`: caracteres enviados ao ElevenLabs;
- `D`: segundos de áudio transcritos;
- `I`, `O`: tokens do LLM.

Com default OpenAI LLM + imagem medium + Eleven v2 + Groq Developer:

```text
custo = (0,15I + 0,60O)/1M
      + 0,041N + 5P/1M
      + 0,10C/1.000
      + 0,111D/3.600
      + SFX_desconhecido_se_cache_frio
```

### Mínimo pago alcançável

Roteiro customizado + Edge + mídia local/stock + SFX desligado/cache quente + 15 s:

- LLM $0; imagem $0; TTS metered $0.
- ASR Groq Developer: **$0,0004625**.
- Se a conta estiver no Groq Free e dentro da cota: **$0 marginal**.

### Típico explícito — não é tarifa do provedor

Hipóteses: 45 s, 6 imagens medium, 100 tokens por prompt de imagem (`P=600`), OpenAI com `I=2.000`, `O=1.000`, Groq Developer, cache frio de imagem e SFX fora da soma.

- Edge TTS: **$0,25129**.
- Eleven v2 com 456–564 caracteres: **$0,29689–$0,30769**.

**Cenário cambial, não fato dos provedores:** a USD 1 = BRL 5,50, isso equivale a aproximadamente **R$1,38** com Edge ou **R$1,63–R$1,69** com ElevenLabs.

### Pior caso normal permitido pelo default — não inclui retries

Hipóteses: 180 s, 40 imagens, medium, `P=4.000` (100 tokens/imagem), OpenAI `I=3.000` e `O=16.000`, Groq Developer, Eleven v2 com 1.836–2.268 caracteres (hipótese de 6 chars/palavra), sem SFX:

- **$1,8592–$1,9024**.
- **Cenário cambial USD 1 = BRL 5,50:** aproximadamente **R$10,23–R$10,46**.

Se `GPT_IMAGE_QUALITY=high`, mantendo as mesmas hipóteses, some $4,96: **$6,8192–$6,8624** (cenário cambial: **R$37,51–R$37,74**).

### Exposição de retries separada

Não incluir silenciosamente em “custo por geração”; monitorar à parte:

- LLM de job: até 3 execuções da cascata antes de o roteiro existir;
- imagem: até 3 requests por cena, ou 120 tentativas mecânicas para 40 cenas;
- Eleven TTS/dialogue: até 3 chamadas da task;
- ASR: até 3 Groq + 1 OpenAI.

Cobrança de requests que terminam em timeout/erro não está especificada de forma uniforme. Só a fatura/usage fecha esse pior caso.

## 7. Divergências nos estimadores internos

O admin não mede usage real: [`_estimate_api_cost_usd`](https://github.com/gbbragadev/clipia/blob/research/nonvideo-provider-costs/app/worker/tasks.py) soma constantes de ambiente. Defaults atuais:

| Estimador Clipia | Tarifa oficial encontrada | Consequência |
|---|---|---|
| imagem $0,06/unidade | medium 1024×1536: $0,041 de saída + prompt | superestima a saída em $0,019, mas não mede tokens do prompt nem retry |
| Eleven $0,11/1k | v2/v3 $0,10/1k | superestima em 10% no PAYG publicado |
| Groq $0,001/job | $0,111/h | equivale a ~32,4 s; subestima 45 s e 180 s no Developer |
| LLM $0,005/call | token-based e provider dinâmico | pode superestimar OpenAI curto e subestimar output longo, provider caro ou cascata/retries |

Além disso, SFX, Voice Design, clone, retries e fallback OpenAI ASR não entram no estimador. Recomenda-se persistir `usage` e provider/modelo efetivos por chamada antes de usar a telemetria para margem.

## 8. Incertezas que não devem virar preço inventado

- Overrides reais de produção, tiers, saldo/franquia e contratos privados não foram inspecionados; segredos também não.
- `grok-2-latest`: modelo configurado, mas ausente no catálogo xAI atual; tarifa vigente desconhecida.
- Voice Design: caracteres são a unidade informada, mas USD/caractere não foi publicado.
- Instant Voice Clone: preço por criação não foi publicado; há entitlement/slots por plano.
- Sound Effects: $0,12/min conflita com metering “por geração”; custo do whoosh de 1 s desconhecido.
- Falhas/timeouts: provedores não publicam regra única de cobrança; ranges de retry são exposição, não fatura.
- OpenRouter: provider e preço variam por roteamento; o endpoint free configurado estava sem capacidade nesta data.
- Conversão USD→BRL, impostos, IOF e spread não estão incluídos em tarifas oficiais; os exemplos em BRL acima usam somente o cenário rotulado de 5,50.
