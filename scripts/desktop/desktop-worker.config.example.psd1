@{
    ProjectRoot = 'C:\Dev\clipia\.worktrees\always-on-infra'
    PythonPath = 'C:\Dev\clipia\.venv312\Scripts\python.exe'
    RuntimePath = 'C:\Users\guibr\AppData\Local\ClipiaDesktopWorker\runtime'
    SshHost = '100.102.129.33'
    SshUser = 'guibr'
    SshKeyPath = 'C:\Users\guibr\.ssh\guileh_ed25519'
    MediaRoot = '\\100.102.129.33\ClipiaMedia'
    MediaUser = 'GUILEH\clipia-media'
    MediaSecret = 'CHANGE_ME'
    Environment = @{
        DATABASE_URL = 'postgresql+asyncpg://clipia:CHANGE_ME@127.0.0.1:15435/clipia'
        REDIS_URL = 'redis://127.0.0.1:16382/0'
        RENDER_BACKEND_URL = 'http://127.0.0.1:18005'
        STORAGE_DIR = '\\100.102.129.33\ClipiaMedia'
        DEVICE = 'cuda'
    }
}
