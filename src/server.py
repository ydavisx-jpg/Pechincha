"""
Central de Promoções — servidor de alertas v2.1 (ponte pro Muse)
Leitura + escrita controlada do que o coletor caça.

Uso, no PC onde o collector já está rodando:
  python src/server.py
  # com proteção de escrita (recomendado pra expor na internet):
  # PowerShell:
  #   $env:ALERTS_TOKEN="uma-senha-longa-que-voce-criar"
  #   python src/server.py

Endpoints:
  GET  /health  -> {"ok": true}
  GET  /alerts  -> lista de alertas, mais recentes primeiro
                   ?limit=20  (padrão 50)
                   ?since=2026-12-09T00:00:00
                   ?token=... (só se ALERTS_TOKEN estiver definido)
  GET  /config  -> {"watch": {"keywords": [...], "max_price_parcelado": 300, ...}}
  GET  /latest  -> última mensagem do grupo, SEM filtro
                   ?limit=5 (padrão 1) — lê data/messages.jsonl
                   ?token=... (só se ALERTS_TOKEN estiver definido)
  POST /config  -> muda só o que o coletor caça, sem reiniciar.
                   Corpo JSON, só estes campos são aceitos:
                     {"keywords": ["teclado", "mouse"],
                      "max_price_parcelado": 300,
                      "require_parcelado_for_dualsense": true}
                   Limpar os filtros:
                     {"clear_filters": true}
                   Isso põe keywords ["*"], teto 10000 e desliga a
                   exigência de parcelado — aí tudo vira alerta.
                   Auth: ?token=... ou header X-Alerts-Token: ...
                   Sem ALERTS_TOKEN definido, POST é recusado (403).
                   O coletor recarrega o config.yaml sozinho a cada 30s,
                   então a troca vale em até 30s, sem reiniciar nada.

Segurança:
  - POST nunca aceita outros campos: não muda grupo, api_id, api_hash,
    nem caminho de arquivo. Só keywords, teto e a regra do parcelado.
  - Antes de escrever, salva config.yaml.bak.
  - yaml.safe_dump perde os comentários do config.yaml — o conteúdo
    continua o mesmo, só os comentários somem. É normal.
  - Nunca suba promo-central.session, config.yaml com api_hash, nem
    data/messages.db pra nuvem pública. Não publique a URL do túnel.
"""
import json
import os
import re
import shutil
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = ROOT / "config.yaml"
ALERTS_FILE = ROOT / "data" / "alerts.jsonl"
MESSAGES_FILE = ROOT / "data" / "messages.jsonl"
PORT = int(os.environ.get("PORT", "8000"))
TOKEN = os.environ.get("ALERTS_TOKEN", "").strip()
WEB_DIR = ROOT / "web"
ASSETS_DIR = WEB_DIR / "assets"
MEDIA_DIR = ROOT / "data" / "media"
# Só nome de arquivo simples (sem pasta, sem ..) e só imagem.
IMAGE_RE = re.compile(r"^[\w.\-]+\.(jpe?g|png|webp|gif)$", re.I)
IMAGE_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
               "webp": "image/webp", "gif": "image/gif"}


def load_jsonl(path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return list(reversed(out))


def load_alerts():
    return load_jsonl(ALERTS_FILE)


def load_config():
    return yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))


def check_token(handler, query):
    if not TOKEN:
        return False
    supplied = query.get("token", [""])[0] or handler.headers.get("X-Alerts-Token", "")
    return supplied == TOKEN


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        print(f"{self.client_address[0]} {self.command} {self.path.split('?')[0]}")

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _require_token(self, query):
        if not TOKEN:
            self._send_json(403, {"error": "escrita remota desligada: defina ALERTS_TOKEN antes de ligar o servidor"})
            return False
        if not check_token(self, query):
            self._send_json(401, {"error": "token inválido"})
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        is_public = parsed.path in ("/", "/index.html", "/health", "/favicon.ico") or parsed.path.startswith("/assets/")
        if TOKEN:
            supplied = query.get("token", [""])[0] or self.headers.get("X-Alerts-Token", "")
            if supplied != TOKEN:
                # A página e /health ficam abertos; dados (/alerts, /media, /config...) exigem token.
                # A página repassa o ?token= do link para os dados.
                if not is_public:
                    return self._send_json(401, {"error": "token inválido"})

        if parsed.path == "/health":
            return self._send_json(200, {"ok": True})

        if parsed.path in ("/", "/index.html"):
            # Página da Pechincha, versão só de ver (sem os controles do painel)
            try:
                html = (WEB_DIR / "pechincha.html").read_text(encoding="utf-8")
            except OSError:
                return self._send_json(404, {"error": "web/pechincha.html não encontrado"})
            body = html.replace("<!--MODO-->", '<script>window.MODO="publico"</script>', 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if parsed.path.startswith(("/media/", "/assets/")):
            # /media/ = foto do alerta (data/media), /assets/ = imagens da página (web/assets)
            prefix, _, rest = parsed.path[1:].partition("/")
            name = unquote(rest)
            f = (MEDIA_DIR if prefix == "media" else ASSETS_DIR) / name
            if not IMAGE_RE.match(name) or not f.is_file():
                return self._send_json(404, {"error": "imagem não encontrada"})
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", IMAGE_TYPES[name.rsplit(".", 1)[1].lower()])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        if parsed.path == "/alerts":
            try:
                limit = int(query.get("limit", ["50"])[0])
            except ValueError:
                limit = 50
            limit = max(1, min(limit, 200))
            since = query.get("since", [""])[0]
            alerts = load_alerts()
            if since:
                alerts = [a for a in alerts if str(a.get("date", "")) >= since]
            return self._send_json(200, {"alerts": alerts[:limit], "count": len(alerts[:limit])})

        if parsed.path == "/config":
            try:
                cfg = load_config()
            except Exception as e:
                return self._send_json(500, {"error": f"não consegui ler config.yaml: {e}"})
            return self._send_json(200, {"watch": cfg.get("watch", {})})

        if parsed.path == "/latest":
            try:
                limit = int(query.get("limit", ["1"])[0])
            except ValueError:
                limit = 1
            limit = max(1, min(limit, 20))
            msgs = load_jsonl(MESSAGES_FILE)
            return self._send_json(200, {"messages": msgs[:limit], "count": len(msgs[:limit])})

        return self._send_json(404, {"error": "rota desconhecida, use /health, /alerts, /config ou /latest"})

    def do_POST(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path != "/config":
            return self._send_json(404, {"error": "rota desconhecida, use POST /config"})

        if not self._require_token(query):
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 10240:
            return self._send_json(400, {"error": "corpo JSON inválido ou grande demais"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "corpo precisa ser JSON válido"})

        if not isinstance(body, dict):
            return self._send_json(400, {"error": "corpo precisa ser um objeto JSON"})

        allowed = {"keywords", "max_price_parcelado", "require_parcelado_for_dualsense", "clear_filters"}
        unknown = set(body) - allowed
        if unknown:
            return self._send_json(400, {"error": f"campo não permitido: {sorted(unknown)}"})

        # Limpar os filtros: tudo vira alerta
        if body.get("clear_filters") is True:
            new_watch = {"keywords": ["*"], "max_price_parcelado": 10000, "require_parcelado_for_dualsense": False}
            try:
                cfg = load_config()
                cfg.setdefault("watch", {}).update(new_watch)
                shutil.copyfile(CONFIG_FILE, CONFIG_FILE.with_suffix(".yaml.bak"))
                CONFIG_FILE.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
            except Exception as e:
                return self._send_json(500, {"error": f"não consegui salvar config.yaml: {e}"})
            print("Filtros limpos via POST /config: keywords=['*']")
            return self._send_json(200, {"ok": True, "watch": cfg["watch"], "filters_cleared": True})

        # Validação — só o que o coletor caça, nada de credencial ou caminho
        new_watch = {}
        if "keywords" in body:
            kws = body["keywords"]
            if not isinstance(kws, list) or not 1 <= len(kws) <= 20:
                return self._send_json(400, {"error": "keywords precisa ser uma lista com 1 a 20 itens"})
            cleaned = []
            for k in kws:
                if not isinstance(k, str) or not 1 <= len(k.strip()) <= 50:
                    return self._send_json(400, {"error": "cada keyword precisa ter 1 a 50 caracteres"})
                cleaned.append(k.strip().lower())
            new_watch["keywords"] = cleaned
        if "max_price_parcelado" in body:
            price = body["max_price_parcelado"]
            if not isinstance(price, int) or isinstance(price, bool) or not 50 <= price <= 10000:
                return self._send_json(400, {"error": "max_price_parcelado precisa ser um número inteiro entre 50 e 10000"})
            new_watch["max_price_parcelado"] = price
        if "require_parcelado_for_dualsense" in body:
            if not isinstance(body["require_parcelado_for_dualsense"], bool):
                return self._send_json(400, {"error": "require_parcelado_for_dualsense precisa ser true ou false"})
            new_watch["require_parcelado_for_dualsense"] = body["require_parcelado_for_dualsense"]

        if not new_watch:
            return self._send_json(400, {"error": "nada para mudar: envie keywords e/ou max_price_parcelado"})

        try:
            cfg = load_config()
            cfg.setdefault("watch", {}).update(new_watch)
            shutil.copyfile(CONFIG_FILE, CONFIG_FILE.with_suffix(".yaml.bak"))
            CONFIG_FILE.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        except Exception as e:
            return self._send_json(500, {"error": f"não consegui salvar config.yaml: {e}"})

        print(f"Config atualizada via POST /config: {new_watch}")
        return self._send_json(200, {"ok": True, "watch": cfg["watch"]})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Servidor de alertas v2.1 rodando em http://localhost:{PORT}")
    print("Endpoints: GET /health  GET /alerts  GET /config  GET /latest  POST /config")
    if TOKEN:
        print("Protegido por ALERTS_TOKEN. Leitura e escrita exigem ?token=... (exceto /health).")
    else:
        print("Sem token: leitura aberta, escrita remota DESLIGADA. Defina ALERTS_TOKEN pra ligar a escrita.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nParando servidor.")
