# Install Hermes Agent on Windows (native, no WSL) for the setup wizard.
# PS 5.1 compatible. Installs to %LOCALAPPDATA%\hermes and skips the browser
# component; the gateway service is configured separately by the deployment
# steps (hermes gateway install) after config.yaml / .env are written.
$ErrorActionPreference = 'Stop'

$hermesHome = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'hermes' } else { Join-Path $env:USERPROFILE '.hermes' }
$exe = Join-Path $hermesHome 'bin\hermes.exe'

if (Test-Path $exe) {
    Write-Host "Hermes 已安装：$exe"
    & $exe --version
    exit 0
}

Write-Host "正在下载 Hermes 官方安装脚本…"
$installer = Join-Path $env:TEMP ('hermes-install-' + [guid]::NewGuid().ToString('N') + '.ps1')
Invoke-WebRequest -UseBasicParsing 'https://hermes-agent.nousresearch.com/install.ps1' -OutFile $installer

Write-Host "正在安装 Hermes 到 $hermesHome（可能需要几分钟）…"
powershell -NoProfile -ExecutionPolicy Bypass -File $installer -NonInteractive -SkipBrowser -NoGatewayService
$code = $LASTEXITCODE
Remove-Item -Force $installer -ErrorAction SilentlyContinue
if ($code -ne 0) {
    Write-Error "Hermes 安装脚本退出码 $code"
    exit $code
}
if (-not (Test-Path $exe)) {
    Write-Error "安装结束但未找到 $exe"
    exit 1
}
& $exe --version
Write-Host "安装完成。请按部署文档写入 config.yaml / .env 后执行 hermes gateway install。"
exit 0
