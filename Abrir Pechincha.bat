@echo off
rem Abre o painel da Pechincha com dois cliques.
rem Se o painel ja estiver aberto, so abre a pagina no navegador.
cd /d "%~dp0"
netstat -ano | findstr /r /c:":8001 .*LISTENING" >nul
if %errorlevel%==0 (
  start "" http://localhost:8001
  exit /b
)
rem Abre o painel numa janela minimizada (ele abre o navegador sozinho).
rem Para encerrar: feche a janela "Pechincha - painel" na barra de tarefas.
start "Pechincha - painel" /min python painel-web.py
