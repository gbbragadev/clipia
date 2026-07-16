# Notebook always-on runbook

Este runbook instala Clipia, Traco Urbano e o painel de status em um notebook
Windows sem login automatico. O Windows continua utilizavel; a conta exclusiva
de servicos possui a distribuicao WSL2 e as tarefas agendadas.

## Fronteiras do runtime

- Fontes: `C:\Services\clipia`, `C:\Services\traco-urbano` e
  `C:\Services\status-page`.
- Configuracao privada: `C:\ProgramData\ClipiaAlwaysOn\secrets`.
- Midia ativa: `C:\ProgramData\ClipiaAlwaysOn\data\media`.
- Backups locais: `C:\ProgramData\ClipiaAlwaysOn\backups`.
- Logs JSONL: `C:\ProgramData\ClipiaAlwaysOn\logs`.
- Somente a midia ativa e compartilhada como `ClipiaMedia`. Bancos, Redis,
  backups, fontes, logs e segredos nunca entram no SMB.
- PostgreSQL, Redis, APIs internas e o companion operacional ficam em loopback.

O desktop mapeia `\\100.102.129.33\ClipiaMedia` pelo Tailscale com a conta SMB
dedicada. O worker do desktop aponta `STORAGE_DIR` para esse caminho; o notebook
usa o caminho local equivalente.

## Pre-requisitos do Windows

Abra PowerShell elevado, instale WSL sem distribuicao interativa e valide as
ferramentas usadas pelos scripts:

```powershell
wsl.exe --install --no-distribution
winget install --id Rclone.Rclone -e
winget install --id Gyan.FFmpeg -e
winget install --id SQLite.SQLite -e
winget search --id PostgreSQL.PostgreSQL
# Instale a versao PostgreSQL exibida pelo comando anterior; os client tools bastam.

wsl.exe --status
Get-Command pg_dump.exe, pg_restore.exe, createdb.exe, sqlite3.exe, rclone.exe, ffmpeg.exe
```

Se o WSL tiver sido habilitado agora, reinicie o Windows antes do bootstrap.
Node, Python, Go, Git, cloudflared e as dependencias dos tres projetos precisam
estar construidos nos caminhos operacionais antes de registrar as tarefas.

## Arquivos privados

Copie `scripts/notebook/always-on.config.example.psd1` para
`C:\ProgramData\ClipiaAlwaysOn\secrets\always-on.psd1`, substitua todo
`CHANGE_ME` e mantenha a ACL apenas para Administradores, SYSTEM e a conta de
servico. Copie `scripts/notebook/docker.env.example` ao lado como `docker.env`
e substitua as senhas dos bancos. Nenhum desses arquivos pertence ao Git.

A conta de servico e impedida de fazer login local e RDP. O bootstrap remove
esses direitos apenas durante operacoes que exigem `Start-Process -Credential`
e os recoloca em `finally`. Para rotacionar a senha: pare `AlwaysOn-*`, altere a
senha do usuario local, atualize o PSD1 e execute novamente
`install-startup-tasks.ps1`. Nunca habilite login automatico.

Configure o `rclone crypt` fora dos repositorios. O runtime usa
`RCLONE_CRYPT_REMOTE`, por exemplo `gdrive-crypt:always-on`, nunca o remote puro:

```powershell
rclone config
rclone lsd gdrive-crypt:always-on
```

Use `copy`/`copyto` versionado. Nao use `rclone sync` em arquivo ou backup.

## Instalacao

Execute cada entrypoint com `-WhatIf` e depois, apos revisar a saida, repita sem
`-WhatIf` na mesma ordem:

```powershell
$root = 'C:\Services\clipia'
$private = 'C:\ProgramData\ClipiaAlwaysOn\secrets\always-on.psd1'
& "$root\scripts\notebook\bootstrap-notebook.ps1" -SecretsPath $private -WhatIf
& "$root\scripts\notebook\configure-storage-share.ps1" -SecretsPath $private -WhatIf
& "$root\scripts\notebook\configure-cloudflare.ps1" -SecretsPath $private -WhatIf
& "$root\scripts\notebook\install-startup-tasks.ps1" -SecretsPath $private -WhatIf
```

O bootstrap limita WSL2 a 6 GB e 4 CPUs, instala Docker Engine com systemd e
altera somente o comportamento de energia na tomada. As tarefas usam
`TASK_LOGON_PASSWORD`, iniciam no boot e nao dependem de sessao interativa.

## Smoke local e restauracao

Inicie as tarefas e rode primeiro o smoke sem consumo de credito:

```powershell
Get-ScheduledTask -TaskName 'AlwaysOn-*' | Start-ScheduledTask
& "$root\scripts\notebook\smoke-always-on.ps1" -SecretsPath $private

# Backup imediato e restauracao mensal isolada em 127.0.0.1:5436.
& "$root\scripts\notebook\run-service-task.ps1" -TaskName Backup -SecretsPath $private
& "$root\scripts\notebook\run-service-task.ps1" -TaskName RestoreDrill -SecretsPath $private
Get-Content 'C:\ProgramData\ClipiaAlwaysOn\restore-tests\latest.json'
```

Depois desligue o desktop e rode uma vez com `-AllowRenderTest`. O arquivo
privado `render-smoke.json` contem apenas `base_url`, `email`, `password` e,
opcionalmente, `generation_payload`. O teste confirma espera do WoL, destino
persistido `notebook`, uma unica publicacao/debito e conclusao do render curto.

```powershell
& "$root\scripts\notebook\smoke-always-on.ps1" -SecretsPath $private -AllowRenderTest
```

O gate de corte exige ainda login Clipia, consulta real do Traco, alertas
interno/externo, `/kindle` publico em 404, reserva de 150 GiB, reboot sem login e
uso simultaneo do Windows por outra conta.

## Ethernet, Tailscale e Wake-on-LAN

Na troca do Wi-Fi para Ethernet, conecte o cabo sem remover o Wi-Fi primeiro,
confirme que Tailscale continua conectado e so entao priorize/desative o Wi-Fi.
Se a rede/sub-rede mudar, atualize `DESKTOP_WOL_BROADCAST` no PSD1 e registre de
novo as tarefas. O IP Tailscale e estavel e deve ser usado no SMB e no SSH.

No desktop, habilite Wake-on-LAN no firmware e no adaptador Ethernet (`Wake on
Magic Packet` e permissao para acordar o computador), desabilite Inicializacao
Rapida se ela impedir o WoL e valide com o desktop realmente desligado. A MAC
configurada deve ser a da Ethernet, nao a do Wi-Fi.

Recuperacao Tailscale:

```powershell
Get-Service Tailscale
Get-ScheduledTask -TaskName 'AlwaysOn-Tailscale'
tailscale.exe status
tailscale.exe ping guileh
# Somente se o servico estiver parado:
Start-Service Tailscale
```

Nao remova a regra SSH temporaria da LAN ate SSH e SMB via Tailscale passarem
apos um reboot. Acesso local esperado: `http://guileh:8000/kindle`; acesso SMB:
`\\100.102.129.33\ClipiaMedia`.

## Monitoramento externo e corte

No UptimeRobot, crie monitores HTTPS de 60 segundos para:

- `https://clipia.com.br/`
- `https://tracourbano.ia.br/`
- `https://status.gbbragadev.com/api/health`

Esse monitor externo detecta queda de energia/internet que o painel local nao
consegue observar. Antes de trocar DNS/tunnel, valide os origins locais e a
configuracao gerada do cloudflared. O rollback e tunnel/DNS primeiro: restaure
o ingress anterior, pare `AlwaysOn-*` e preserve todos os dados locais.

## Operacao recorrente

- Arquivo roda diariamente e so remove local apos upload, hash/tamanho e
  manifesto verificados.
- Backup roda diariamente; restore drill roda a cada quatro semanas em banco
  isolado e descartavel.
- Retencao: tres versoes verificadas locais; 14 diarias, 8 semanais e 12 mensais
  remotas.
- `/kindle` atualiza a cada 60 segundos e e bloqueado pelo tunnel publico.
- Logs de bootstrap, tarefas, SMB e cloudflared ficam em JSONL sem segredos.

Teste Iris Xe Quick Sync depois dos servicos basicos:

```powershell
& "$root\scripts\notebook\benchmark-qsv.ps1"
```

Habilite `h264_qsv` somente quando `result.json` marcar `qsv_enabled=true`: pelo
menos 30% de ganho, SSIM dentro da tolerancia e audio/legendas decodificados
identicos. Caso contrario, mantenha `libx264`.
