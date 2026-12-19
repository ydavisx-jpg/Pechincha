"""Central de Promocoes - painel de controle web (1 arquivo, so stdlib).

Uso no PC do Davi:
    python painel-web.py
Depois abre http://localhost:8001 no navegador.

O que ele faz:
  - Liga/desliga de verdade o coletor, o servidor e o tunel Cloudflare,
    como processos do projeto (a pasta onde este arquivo esta).
  - Servidor sobe SEM ALERTS_TOKEN, para a leitura ficar aberta.
  - Mostra o estado de cada um, o link real do tunel e os alertas
    reais que o coletor capturou. Nenhum dado de exemplo.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 8001
SERVER_URL = "http://localhost:8000"
TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
MEDIA_DIR = ROOT / "data" / "media"
# So nome de arquivo simples (sem pasta, sem ..) e so imagem.
MEDIA_RE = re.compile(r"^[\w.\-]+\.(jpe?g|png|webp|gif)$", re.I)
MEDIA_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
               "webp": "image/webp", "gif": "image/gif"}

procs = {}          # nome -> subprocess.Popen
tunnel_url = ""     # capturado da saida do cloudflared
internal_log = deque(maxlen=60)
lock = threading.Lock()


def log(msg):
    line = f"{time.strftime('%H:%M:%S')}  {msg}"
    with lock:
        internal_log.append(line)
    print(line, flush=True)


def _creationflags(piped):
    # No Windows, coletor/servidor abrem sua propria janela de console.
    # O tunel precisa ficar com a saida ligada (piped) para o painel
    # conseguir ler o link real do trycloudflare.com.
    if os.name == "nt" and not piped:
        return subprocess.CREATE_NEW_CONSOLE
    return 0


def _reader(proc, name):
    """Le a saida do tunel e captura o link real."""
    global tunnel_url
    try:
        for line in proc.stdout:
            m = TUNNEL_RE.search(line)
            if m:
                tunnel_url = m.group(0)
                log(f"Tunel: {tunnel_url}")
    except Exception:
        pass


def start_one(name):
    """Liga um componente. Retorna True se ligou (ou ja estava ligado)."""
    global tunnel_url
    with lock:
        p = procs.get(name)
        if p is not None and p.poll() is None:
            return True
    if name == "coletor":
        cmd = [sys.executable, "src/collector.py"]
        env = dict(os.environ)
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env,
                                creationflags=_creationflags(False))
    elif name == "servidor":
        # Sem ALERTS_TOKEN: leitura aberta, escrita remota desligada.
        env = dict(os.environ)
        env.pop("ALERTS_TOKEN", None)
        cmd = [sys.executable, "src/server.py"]
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env,
                                creationflags=_creationflags(False))
    elif name == "tunel":
        cmd = ["cloudflared", "tunnel", "--url", "http://localhost:8000"]
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                bufsize=1, creationflags=_creationflags(True))
        threading.Thread(target=_reader, args=(proc, name), daemon=True).start()
    else:
        return False
    with lock:
        procs[name] = proc
    log(f"Ligado: {name} (pid {proc.pid})")
    return True


def stop_one(name):
    with lock:
        p = procs.pop(name, None)
    if p is None:
        return True
    try:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    except Exception as e:
        log(f"Erro ao desligar {name}: {e}")
    if name == "tunel":
        global tunnel_url
        tunnel_url = ""
    log(f"Desligado: {name}")
    return True


def start_all():
    for name in ("coletor", "servidor", "tunel"):
        try:
            start_one(name)
        except FileNotFoundError as e:
            log(f"Nao consegui ligar {name}: {e}")
        except Exception as e:
            log(f"Erro ao ligar {name}: {e}")
        time.sleep(2)


def stop_all():
    for name in ("tunel", "servidor", "coletor"):
        stop_one(name)


def server_ok():
    try:
        with urllib.request.urlopen(f"{SERVER_URL}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def is_alive(name):
    with lock:
        p = procs.get(name)
    return p is not None and p.poll() is None


def fetch_alerts(limit=60):   # 60: com vários grupos, 20 ficava tudo de um grupo só
    try:
        with urllib.request.urlopen(
                f"{SERVER_URL}/alerts?limit={limit}", timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return {"alerts": [], "count": 0, "server_off": True}


def last_log_lines():
    lines = list(internal_log)
    alerts_file = ROOT / "data" / "alerts.jsonl"
    if alerts_file.exists():
        try:
            tail = alerts_file.read_text(encoding="utf-8").splitlines()[-8:]
            for raw in tail:
                try:
                    rec = json.loads(raw)
                    lines.append(f"{rec.get('date', '')[:19]}  ALERTA  {str(rec.get('text', ''))[:100]}")
                except Exception:
                    lines.append(raw[:120])
        except Exception:
            pass
    return lines[-20:]


WEB_DIR = ROOT / "web"
ASSETS_DIR = WEB_DIR / "assets"


def page_html():
    """A pagina fica em web/pechincha.html e e lida a cada acesso:
    mudou o visual, e so dar F5. Aqui ela abre no modo painel (com controles)."""
    html = (WEB_DIR / "pechincha.html").read_text(encoding="utf-8")
    return html.replace("<!--MODO-->", '<script>window.MODO="painel"</script>', 1)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, body):
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._html(page_html())
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if self.path.startswith("/api/status"):
            with lock:
                url = tunnel_url
            return self._json({
                "coletor": is_alive("coletor"),
                "servidor": server_ok(),
                "tunel": is_alive("tunel"),
                "tunnel_url": url,
                "log": last_log_lines(),
            })
        if self.path.startswith("/api/alerts"):
            return self._json(fetch_alerts())
        if self.path.startswith(("/media/", "/assets/")):
            # /media/  = foto do alerta, baixada pelo coletor em data/media/
            # /assets/ = imagens da pagina (personagem), em web/assets/
            prefix, _, rest = self.path[1:].partition("/")
            name = urllib.parse.unquote(rest.split("?")[0])
            f = (MEDIA_DIR if prefix == "media" else ASSETS_DIR) / name
            if not MEDIA_RE.match(name) or not f.is_file():
                return self._json({"error": "foto nao encontrada"}, 404)
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", MEDIA_TYPES[name.rsplit(".", 1)[1].lower()])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return
        self._json({"error": "rota desconhecida"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        parts = self.path.strip("/").split("/")
        # /api/start, /api/stop, /api/start/<nome>, /api/stop/<nome>
        if len(parts) >= 2 and parts[0] == "api" and parts[1] in ("start", "stop"):
            action = parts[1]
            name = parts[2] if len(parts) > 2 else None
            if name and name not in ("coletor", "servidor", "tunel"):
                return self._json({"error": f"componente desconhecido: {name}"}, 400)
            if action == "start":
                if name:
                    try:
                        ok = start_one(name)
                    except Exception as e:
                        return self._json({"error": str(e)}, 500)
                    return self._json({"ok": ok, name: is_alive(name)})
                threading.Thread(target=start_all, daemon=True).start()
                return self._json({"ok": True, "starting": True})
            if name:
                return self._json({"ok": stop_one(name), name: False})
            stop_all()
            return self._json({"ok": True})
        self._json({"error": "rota desconhecida"}, 404)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log(f"Painel em http://localhost:{PORT}  (pasta: {ROOT})")
    threading.Thread(
        target=lambda: webbrowser.open(f"http://localhost:{PORT}"),
        daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop_all()


if __name__ == "__main__":
    main()
