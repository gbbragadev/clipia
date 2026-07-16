@{
    # Copie este arquivo para C:\ProgramData\ClipiaAlwaysOn\secrets\always-on.psd1.
    # O arquivo real nunca deve ficar dentro de nenhum repositorio.
    ServiceAccount = 'clipia-services'
    ServiceAccountPassword = 'CHANGE_ME_LONG_RANDOM_PASSWORD'

    ClipiaRoot = 'C:\Services\clipia'
    TracoRoot = 'C:\Services\traco-urbano'
    StatusPageRoot = 'C:\Services\status-page'
    DistroName = 'ClipiaServices'
    UbuntuRootFsPath = 'C:\ProgramData\ClipiaAlwaysOn\install\ubuntu-noble-wsl-amd64.rootfs.tar.gz'
    WslInstallRoot = 'C:\ProgramData\ClipiaAlwaysOn\wsl'

    RuntimeDataRoot = 'C:\ProgramData\ClipiaAlwaysOn\data'
    MediaRoot = 'C:\ProgramData\ClipiaAlwaysOn\data\media'
    BackupRoot = 'C:\ProgramData\ClipiaAlwaysOn\backups'
    StatusDatabasePath = 'C:\ProgramData\ClipiaAlwaysOn\data\status-page\status.db'
    RestoreResultPath = 'C:\ProgramData\ClipiaAlwaysOn\restore-tests\latest.json'
    SampleProjectPath = 'C:\Services\clipia\scripts\fixtures\restore-sample-project'
    DockerEnvPath = 'C:\ProgramData\ClipiaAlwaysOn\secrets\docker.env'
    RcloneConfigPath = 'C:\ProgramData\ClipiaAlwaysOn\secrets\rclone.conf'

    MediaShareAccount = 'clipia-media'
    MediaSharePassword = 'CHANGE_ME_DIFFERENT_LONG_RANDOM_PASSWORD'

    CloudflaredExe = 'C:\Program Files\cloudflared\cloudflared.exe'
    CloudflareTunnelId = 'CHANGE_ME_TUNNEL_ID'
    CloudflareCredentialsPath = 'C:\ProgramData\ClipiaAlwaysOn\secrets\tunnel.json'
    CloudflareConfigPath = 'C:\ProgramData\ClipiaAlwaysOn\cloudflared\config.yml'
    CloudflareHosts = @{
        Clipia = 'clipia.example.com'
        ClipiaWww = 'www.clipia.example.com'
        ClipiaApi = 'api.clipia.example.com'
        Traco = 'traco.example.com'
        TracoWww = 'www.traco.example.com'
        Status = 'status.example.com'
    }

    Environment = @{
        STORAGE_DIR = 'C:\ProgramData\ClipiaAlwaysOn\data\media'
        SERVICE_RUNTIME_DIR = 'C:\ProgramData\ClipiaAlwaysOn\runtime'
        PYTHONDONTWRITEBYTECODE = '1'
        DATABASE_URL = 'postgresql+asyncpg://clipia:CHANGE_ME@127.0.0.1:5435/clipia'
        CLIPIA_DATABASE_URL = 'postgresql://clipia:CHANGE_ME@127.0.0.1:5435/clipia'
        REDIS_URL = 'redis://127.0.0.1:6382/0'
        TU_DATABASE_URL = 'postgresql+psycopg://traco:CHANGE_ME@127.0.0.1:5432/traco'
        TRACO_DATABASE_URL = 'postgresql://traco:CHANGE_ME@127.0.0.1:5432/traco'
        TRACO_WEB_DATABASE_URL = 'postgresql://traco:CHANGE_ME@127.0.0.1:5432/traco'
        NEXT_PUBLIC_BASE_PATH = '/app'
        NEXT_PUBLIC_ENGINE_URL = '/app/engine'
        NEXT_PUBLIC_MOCK = '0'
        NODE_ENV = 'production'
        EXECUTION_TARGET = 'notebook'
        RENDER_BACKEND_URL = 'http://127.0.0.1:8005'
        DESKTOP_HEARTBEAT_KEY = 'clipia:workers:desktop'
        DESKTOP_HEARTBEAT_TTL_SECONDS = '90'
        DESKTOP_HEARTBEAT_POLL_SECONDS = '30'
        DESKTOP_WAKE_TIMEOUT_SECONDS = '180'
        DESKTOP_WOL_MAC = 'CHANGE_ME_DESKTOP_MAC'
        DESKTOP_WOL_BROADCAST = '192.168.3.255'
        BACKUP_ROOT = 'C:\ProgramData\ClipiaAlwaysOn\backups'
        RESTORE_RESULT_PATH = 'C:\ProgramData\ClipiaAlwaysOn\restore-tests\latest.json'
        CLIPIA_RCLONE_CRYPT_REMOTE = 'gdrive-crypt:always-on'
        RCLONE_CONFIG = 'C:\ProgramData\ClipiaAlwaysOn\secrets\rclone.conf'
        RCLONE_EXE = 'C:\ProgramData\ClipiaAlwaysOn\tools\rclone.exe'
        RESTORE_POSTGRES_ADMIN_URL = 'postgresql://restore:CHANGE_ME@127.0.0.1:5436/postgres'
        JWT_SECRET = 'CHANGE_ME_AT_LEAST_32_RANDOM_CHARACTERS'
        CORS_ORIGINS = 'https://clipia.example.com'
        METRICS_TOKEN = 'CHANGE_ME_RANDOM_METRICS_TOKEN'
        FRONTEND_URL = 'https://clipia.example.com'
        BACKEND_URL = 'https://api.clipia.example.com'
        TRUSTED_HOSTS = 'clipia.example.com,api.clipia.example.com,127.0.0.1'
    }

    TaskEnvironment = @{
        StatusPage = @{
            APP_PASSWORD = 'CHANGE_ME_STATUS_PASSWORD'
            JWT_SECRET = 'CHANGE_ME_DIFFERENT_STATUS_JWT_AT_LEAST_32_CHARS'
            PORT = '8000'
            DB_PATH = 'C:\ProgramData\ClipiaAlwaysOn\data\status-page\status.db'
            CONFIG_PATH = 'C:\Services\status-page\apps\api\config.yaml'
            WEB_ORIGIN = 'CHANGE_ME_STATUS_PUBLIC_ORIGIN'
            CLIPIA_ORIGIN = 'http://127.0.0.1:8005'
            TRACO_LANDING_ORIGIN = 'http://127.0.0.1:3011'
            TRACO_APP_ORIGIN = 'http://127.0.0.1:3010'
            OPS_COMPANION_ORIGIN = 'http://127.0.0.1:8090'
            KINDLE_ALLOWED_CIDRS = '127.0.0.0/8,::1/128,192.168.3.0/24,100.64.0.0/10'
        }
    }

    Smoke = @{
        ClipiaDeepUrl = 'http://127.0.0.1:8005/health/deep'
        TracoLandingUrl = 'http://127.0.0.1:3011/'
        TracoAppUrl = 'http://127.0.0.1:3010/app'
        TracoDeepUrl = 'http://127.0.0.1:3010/app/api/health/deep'
        StatusHealthUrl = 'http://127.0.0.1:8000/api/health'
        DesktopFallbackUrl = 'http://127.0.0.1:8090/health/desktop'
        BackupHealthUrl = 'http://127.0.0.1:8090/health/backup'
        DiskHealthUrl = 'http://127.0.0.1:8090/health/disk'
        LocalKindleUrl = 'http://127.0.0.1:8000/kindle'
        PublicStatusUrl = 'https://status.example.com'
        LoginUrl = 'https://api.clipia.example.com/auth/login'
        SmokeUserEmail = 'CHANGE_ME'
        SmokeUserPassword = 'CHANGE_ME'
        ExternalUrls = @(
            @{ Name = 'clipia'; Url = 'https://clipia.example.com/' },
            @{ Name = 'traco'; Url = 'https://traco.example.com/' },
            @{ Name = 'status'; Url = 'https://status.example.com/api/health' }
        )
        FallbackSmokeScript = 'C:\Services\clipia\scripts\notebook\render-fallback-smoke.ps1'
        RenderCredentialPath = 'C:\ProgramData\ClipiaAlwaysOn\secrets\render-smoke.json'
    }
}
