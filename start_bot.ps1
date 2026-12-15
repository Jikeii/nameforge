# Запуск бота UsernameDrop. Токен спрашивается здесь, на твоём компьютере, и никуда не сохраняется:
# он живёт только в этом окне, пока работает бот. Закроешь окно, и бот остановится.
#
# Как запустить: ПКМ по файлу -> "Выполнить с помощью PowerShell"
# либо в терминале:  powershell -ExecutionPolicy Bypass -File .\start_bot.ps1

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host 'Не найден Python. Поставь его с python.org и запусти скрипт снова.' -ForegroundColor Red
    Read-Host 'Enter для выхода'; exit 1
}

if (-not (Test-Path .\.venv)) {
    Write-Host 'Первый запуск: ставлю aiogram в папку .venv ...'
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -q aiogram
}

# Публичный адрес нужен, чтобы игра (она на GitHub Pages) достучалась до сервера на этом компьютере.
# Бесплатный туннель Cloudflare поднимается сам, если установлен cloudflared.
if (-not $env:PUBLIC_URL -and -not (Get-Command cloudflared -ErrorAction SilentlyContinue)) {
    Write-Host 'Не найден cloudflared: без него покупки и мировой рейтинг в игре работать не будут.' -ForegroundColor Yellow
    $ans = Read-Host 'Установить через winget (Cloudflare.cloudflared)? [y/N]'
    if ($ans -match '^[yYдД]') {
        winget install --id Cloudflare.cloudflared -e --accept-package-agreements --accept-source-agreements
        $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
    }
}

Write-Host ''
Write-Host 'Вставь токен бота из @BotFather (/mybots -> бот -> API Token). Символы не отображаются.'
$secure = Read-Host 'Токен' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $env:BOT_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }

if (-not $env:BOT_TOKEN -or $env:BOT_TOKEN -notmatch '^\d+:') {
    Write-Host 'Это не похоже на токен бота (должно быть вида 123456:ABC...).' -ForegroundColor Red
    Read-Host 'Enter для выхода'; exit 1
}

$env:WEBAPP_URL = 'https://jikeii.github.io/nameforge/'
Write-Host ''
Write-Host 'Запускаю. Когда появится строка "Сервер: https://...", открой бота в Telegram: Играть -> Магазин.' -ForegroundColor Green
Write-Host 'Адрес туннеля меняется при каждом запуске, бот сам обновляет кнопку Играть. Остановить: Ctrl+C или закрыть окно.'
.\.venv\Scripts\python.exe .\bot.py
