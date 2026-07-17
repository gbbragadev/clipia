from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
DESKTOP = SCRIPTS / "desktop"


def read(name: str) -> str:
    return (DESKTOP / name).read_text(encoding="utf-8")


def test_ssh_tunnel_exposes_data_services_only_on_desktop_loopback() -> None:
    source = read("run-notebook-tunnel.ps1")

    for forwarding in (
        "127.0.0.1:15435:127.0.0.1:5435",
        "127.0.0.1:16382:127.0.0.1:6382",
        "127.0.0.1:18005:127.0.0.1:8005",
    ):
        assert forwarding in source
    assert "ExitOnForwardFailure=yes" in source
    assert "ServerAliveInterval=15" in source
    assert "ServerAliveCountMax=3" in source
    assert "0.0.0.0" not in source


def test_desktop_launcher_uses_stable_code_private_media_and_named_queue() -> None:
    source = read("run-render-worker.ps1")

    assert "Import-PowerShellDataFile" in source
    assert "$env:DATABASE_URL" in source
    assert "$env:REDIS_URL" in source
    assert "$env:RENDER_BACKEND_URL" in source
    assert "$env:STORAGE_DIR" in source
    assert "render.desktop" in source
    assert "-ExecutionTarget 'desktop'" in source
    assert "-PythonPath $pythonPath" in source
    assert "-RuntimePath $runtimePath" in source
    assert "$null -ne $exitCode" in source
    assert "$stderrItem.Length -eq 0" in source
    assert "Join-Path $projectRoot 'DEPLOY_REVISION'" in source
    assert "git.exe -C $projectRoot rev-parse HEAD" in source
    assert "$env:GIT_SHA = $revision" in source
    assert "Nao foi possivel provar a revisao do worker desktop" in source


def test_desktop_tasks_are_interactive_logon_and_resume_only() -> None:
    source = read("install-desktop-worker.ps1")

    assert "-LogonType Interactive" in source
    assert "New-ScheduledTaskTrigger -AtLogOn" in source
    assert "Microsoft-Windows-Power-Troubleshooter" in source
    assert "EventID=1" in source
    assert "New-CimInstance -ClientOnly -CimClass $resumeEventClass" in source
    assert "New-ScheduledTask -Action $action -Trigger @($logonTrigger, $resumeTrigger)" in source
    assert "Register-ScheduledTask -TaskName $spec.Name -InputObject $definition" in source
    assert "-MultipleInstances IgnoreNew" in source
    assert "AutoAdminLogon" not in source
    assert "Password" not in source


def test_desktop_config_example_contains_no_live_secret() -> None:
    source = read("desktop-worker.config.example.psd1")

    assert "100.102.129.33" in source
    assert r"\\100.102.129.33\ClipiaMedia" in source
    assert "CHANGE_ME" in source
    assert "BEGIN OPENSSH PRIVATE KEY" not in source


def test_generic_worker_preserves_explicit_process_environment_and_paths() -> None:
    source = (SCRIPTS / "_run-worker.ps1").read_text(encoding="utf-8")

    assert "[string]$PythonPath" in source
    assert "[string]$RuntimePath" in source
    assert "if (-not $currentValue -and $userValue)" in source
