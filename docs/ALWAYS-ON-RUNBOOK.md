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

A conta de servico e impedida de fazer login local e RDP, mas recebe o direito
de logon em lote. O bootstrap executa operacoes no perfil dela por tarefas
temporarias sem trigger, com IPC privado e cleanup verificado. Para rotacionar
a senha: pare `AlwaysOn-*`, altere a senha do usuario local, atualize o PSD1 e
execute novamente `install-startup-tasks.ps1`. Nunca habilite login automatico.

Configure o `rclone crypt` fora dos repositorios. O runtime usa
`CLIPIA_RCLONE_CRYPT_REMOTE`, por exemplo `gdrive-crypt:always-on`, nunca o remote puro.
O prefixo `CLIPIA_` e obrigatorio porque `RCLONE_CRYPT_REMOTE` e uma variavel reservada
do backend crypt do proprio rclone e sobrescreveria o `remote` configurado:

```powershell
$rcloneConfig = 'C:\ProgramData\ClipiaAlwaysOn\secrets\rclone.conf'
rclone config --config $rcloneConfig
rclone lsd gdrive-crypt:always-on --config $rcloneConfig
```

Grave o mesmo caminho em `RcloneConfigPath` e `Environment.RCLONE_CONFIG` no
PSD1. O bootstrap aplica ACL para a conta `clipia-services`; assim, backup e
arquivo nao dependem do `%APPDATA%` do administrador que executou o assistente.
Use `copy`/`copyto` versionado. Nao use `rclone sync` em arquivo ou backup.

No `TaskEnvironment.StatusPage`, substitua `WEB_ORIGIN` pelo hostname publico
real. Para alertas, configure `EVOLUTION_API_URL`, `EVOLUTION_INSTANCE`,
`EVOLUTION_API_KEY` e `WHATSAPP_TO` nesse bloco privado antes do corte. Valores
vazios nao sao exportados e nao sobrescrevem o `.env` ignorado do painel.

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

O teste de fallback precisa tornar o desktop incapaz de responder ao WoL: pare o
worker, desligue o desktop e desconecte temporariamente o cabo Ethernet (ou a
energia). Apenas desligar nao basta quando WoL esta correto. Aguarde mais de 90
segundos, confirme que `http://127.0.0.1:8090/health/desktop` responde 503 e rode
uma vez com `-AllowRenderTest`. Depois do teste, reconecte cabo/energia e valide
o WoL separadamente. O arquivo
privado `render-smoke.json` contem apenas `base_url`, `email`, `password` e,
opcionalmente, `generation_payload`. O teste confirma espera do WoL, destino
persistido `notebook`, uma unica publicacao/debito e conclusao do render curto.

```powershell
& "$root\scripts\notebook\smoke-always-on.ps1" -SecretsPath $private -AllowRenderTest
```

O gate de corte exige ainda login Clipia, consulta real do Traco, alertas
interno/externo, `/kindle` publico em 404, reserva de 150 GiB, reboot sem login e
uso simultaneo do Windows por outra conta.

## Recuperacao real de desastre

`RestoreDrill` nunca altera os bancos ativos. Para recuperar producao, primeiro
execute o drill no mesmo backup e confirme `status=complete`. Em manutencao,
com o tunnel retirado do ar, use o backup local verificado abaixo. Os dumps de
seguranca pre-restore permitem voltar ao estado imediatamente anterior:

```powershell
$ErrorActionPreference = 'Stop'
function Assert-NativeSuccess([string]$Operation) {
  if ($LASTEXITCODE -ne 0) {
    throw "$Operation falhou (exit=$LASTEXITCODE)."
  }
}
function Assert-NonEmptyFile([string]$Path, [string]$Label) {
  $item = Get-Item -LiteralPath $Path -ErrorAction Stop
  if ($item.Length -le 0) { throw "$Label esta vazio: $Path" }
}

$config = Import-PowerShellDataFile $private
$remoteRoot = "$(([string]$config.Environment.CLIPIA_RCLONE_CRYPT_REMOTE).TrimEnd('/'))/service-backups/daily"
$backup = Get-ChildItem $config.BackupRoot -Directory |
  Where-Object { Test-Path (Join-Path $_.FullName '.offsite-verified.json') } |
  Sort-Object Name -Descending | Select-Object -First 1
if (-not $backup) { throw 'Nenhum backup verificado.' }

$markerPath = Join-Path $backup.FullName '.offsite-verified.json'
$marker = Get-Content -LiteralPath $markerPath -Raw | ConvertFrom-Json
$expectedRemote = "$remoteRoot/$($backup.Name)"
if ($backup.Name -notmatch '^\d{8}T\d{6}Z$' -or
    $marker.version -ne $backup.Name -or $marker.remote_path -ne $expectedRemote) {
  throw 'O marcador local nao corresponde a versao e ao destino remoto esperados.'
}
$clipiaDump = Join-Path $backup.FullName 'clipia.dump'
$tracoDump = Join-Path $backup.FullName 'traco.dump'
$statusBackup = Join-Path $backup.FullName 'status-page.sqlite'
$sampleProject = Join-Path $backup.FullName 'sample-project'
Assert-NonEmptyFile $clipiaDump 'Dump Clipia'
Assert-NonEmptyFile $tracoDump 'Dump Traco'
Assert-NonEmptyFile $statusBackup 'Backup status-page'
if (-not (Test-Path -LiteralPath $sampleProject -PathType Container) -or
    @(Get-ChildItem -LiteralPath $sampleProject -File -Recurse).Count -eq 0) {
  throw 'Projeto amostral ausente ou vazio.'
}
& pg_restore.exe --list $clipiaDump | Out-Null
Assert-NativeSuccess 'Validacao do dump Clipia'
& pg_restore.exe --list $tracoDump | Out-Null
Assert-NativeSuccess 'Validacao do dump Traco'
$sqliteCheck = @(& sqlite3.exe $statusBackup 'PRAGMA quick_check;')
Assert-NativeSuccess 'Validacao do backup SQLite'
if (($sqliteCheck -join '').Trim() -ne 'ok') { throw 'PRAGMA quick_check falhou no backup SQLite.' }

$maintenance = Join-Path $config.BackupRoot ('pre-restore-' + (Get-Date -Format yyyyMMddTHHmmss))
New-Item -ItemType Directory -Path $maintenance | Out-Null
$clipiaUrl = [string]$config.Environment.CLIPIA_DATABASE_URL
$tracoUrl = [string]$config.Environment.TRACO_DATABASE_URL
$statusPath = [string]$config.StatusDatabasePath
$clipiaBefore = Join-Path $maintenance 'clipia-before.dump'
$tracoBefore = Join-Path $maintenance 'traco-before.dump'
$statusBefore = Join-Path $maintenance 'status-before.sqlite'
Get-ScheduledTask -TaskName 'AlwaysOn-Clipia-*','AlwaysOn-Traco-Stack','AlwaysOn-StatusPage' |
  Stop-ScheduledTask

& pg_dump.exe --format=custom "--file=$clipiaBefore" $clipiaUrl
Assert-NativeSuccess 'Dump de seguranca Clipia'
Assert-NonEmptyFile $clipiaBefore 'Dump de seguranca Clipia'
& pg_dump.exe --format=custom "--file=$tracoBefore" $tracoUrl
Assert-NativeSuccess 'Dump de seguranca Traco'
Assert-NonEmptyFile $tracoBefore 'Dump de seguranca Traco'
& sqlite3.exe $statusPath ".backup '$statusBefore'"
Assert-NativeSuccess 'Backup de seguranca status-page'
Assert-NonEmptyFile $statusBefore 'Backup de seguranca status-page'

& pg_restore.exe --exit-on-error --clean --if-exists --no-owner --no-privileges `
  "--dbname=$clipiaUrl" $clipiaDump
Assert-NativeSuccess 'Restauracao Clipia'
& pg_restore.exe --exit-on-error --clean --if-exists --no-owner --no-privileges `
  "--dbname=$tracoUrl" $tracoDump
Assert-NativeSuccess 'Restauracao Traco'
& sqlite3.exe $statusPath ".restore '$statusBackup'"
Assert-NativeSuccess 'Restauracao status-page'
$activeSqliteCheck = @(& sqlite3.exe $statusPath 'PRAGMA quick_check;')
Assert-NativeSuccess 'Validacao do SQLite restaurado'
if (($activeSqliteCheck -join '').Trim() -ne 'ok') { throw 'SQLite restaurado falhou no quick_check.' }

Set-Location $config.ClipiaRoot
& '.\.venv312\Scripts\python.exe' -m alembic upgrade head
Assert-NativeSuccess 'Migracoes Clipia'
Get-ScheduledTask -TaskName 'AlwaysOn-Data','AlwaysOn-Clipia-*','AlwaysOn-Traco-Stack','AlwaysOn-StatusPage' |
  Start-ScheduledTask
& "$root\scripts\notebook\smoke-always-on.ps1" -SecretsPath $private
Assert-NativeSuccess 'Smoke pos-restauracao'
```

Se o backup existir apenas no Drive, informe a versao exata no formato UTC e
baixe-a para um diretorio novo. O `cryptcheck`, o marcador e os artefatos sao
validados antes de usar `$download` como `$backup` no procedimento acima:

```powershell
$ErrorActionPreference = 'Stop'
$config = Import-PowerShellDataFile $private
$version = '20260716T120000Z' # substitua pela versao escolhida
if ($version -notmatch '^\d{8}T\d{6}Z$') { throw 'Versao de backup invalida.' }
$remote = "$(([string]$config.Environment.CLIPIA_RCLONE_CRYPT_REMOTE).TrimEnd('/'))/service-backups/daily/$version"
$download = Join-Path $config.BackupRoot $version
if (Test-Path -LiteralPath $download) { throw "Destino ja existe: $download" }

& rclone.exe copy $remote $download --immutable --checksum --config $config.RcloneConfigPath
if ($LASTEXITCODE -ne 0) { throw "Download do Drive falhou (exit=$LASTEXITCODE)." }
& rclone.exe cryptcheck $download $remote --config $config.RcloneConfigPath
if ($LASTEXITCODE -ne 0) { throw "cryptcheck falhou (exit=$LASTEXITCODE)." }

$marker = Get-Content -LiteralPath (Join-Path $download '.offsite-verified.json') -Raw | ConvertFrom-Json
if ($marker.version -ne $version -or $marker.remote_path -ne $remote) {
  throw 'Marcador baixado nao corresponde a versao e ao destino remoto.'
}
foreach ($name in 'clipia.dump','traco.dump','status-page.sqlite') {
  $item = Get-Item -LiteralPath (Join-Path $download $name) -ErrorAction Stop
  if ($item.Length -le 0) { throw "Artefato vazio: $name" }
}
if (@(Get-ChildItem -LiteralPath (Join-Path $download 'sample-project') -File -Recurse).Count -eq 0) {
  throw 'Projeto amostral baixado esta vazio.'
}
$backup = Get-Item -LiteralPath $download
```

Nunca use `sync`. Nao apague o backup nem `pre-restore-*` durante a recuperacao.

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
