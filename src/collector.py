"""
Central de Promoções — coletor
Pega TODAS as mensagens dos grupos configurados e centraliza em:
  - data/messages.db    (SQLite, pra consultar depois)
  - data/messages.jsonl (1 linha por mensagem, fácil pra IA ler)
  - data/alerts.jsonl   (só o que bate com o filtro: foto + descrição + preço + cupom)
  - data/media/         (fotos baixadas)

Pra adicionar uma fonte nova: 1 linha no config.yaml, igual adicionar
uma fonte de log no Wazuh / SIEM. Não precisa mexer no código.

Busca o que passou: ao ligar, o coletor busca no grupo tudo que chegou
desde a última mensagem salva (o que passou enquanto estava desligado) e
repete essa busca a cada minuto, pra não perder nada se o Telegram deixar
de entregar alguma atualização ao vivo. Mensagem repetida não é salva duas vezes.
Ajustes opcionais no config.yaml (valores padrão abaixo):
  catch_up:
    max_messages: 300   # no máximo quantas mensagens buscar de uma vez
    max_hours: 24       # e no máximo de quantas horas pra trás

Uso:
  pip install -r requirements.txt
  python src/collector.py
Na primeira vez ele pede o número do Telegram + código pra logar.
"""
import asyncio, json, os, re, sqlite3, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from telethon import TelegramClient, events, utils

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.yaml"
CFG = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))

LINK_RE = re.compile(r"https?://\S+")
PARCELADO_RE = re.compile(r"(\d{1,2})x|parcelad|sem juros|no cartão", re.I)
RESYNC_SECONDS = 60

# Preço: "De R$ 229 por R$ 89" -> 89 (o atual). Sem "De/por", o primeiro R$ que não é
# condição de cupom ("acima de R$ 99", "em R$ 299", "Limite de R$ 50") nem desconto ("R$ 30 OFF").
DE_POR_RE = re.compile(r"\bde\s+R\$\s?([\d.,]+)\s+(?:por|sai\s+por)\s+R\$\s?([\d.,]+)", re.I)
PRECO_SOLTO_RE = re.compile(r"(\b(?:acima de|a partir de|em|limite(?: de)?|m[ií]nimo(?: de)?)\s*)?R\$\s?([\d.,]*\d)(\s*OFF)?", re.I)
# Cupom: só o que vem marcado como código: entre crases, ou depois de "cupom:" / "código:",
# ou uma palavra toda em maiúsculas depois de "cupom" que não seja nome de loja ("CUPOM MERCADO LIVRE").
CUPOM_CRASE_RE = re.compile(r"cupom:?\s*`([^`\s]{3,24})`|`([A-Z0-9][A-Z0-9\-]{3,23})`", re.I)
CUPOM_DOIS_PONTOS_RE = re.compile(r"(?:cupom|c[óo]digo|code)\s*:\s*([A-Za-z0-9\-]{4,24})\b", re.I)
CUPOM_SOLTO_RE = re.compile(r"(?:cupom|c[óo]digo)\s+([A-Z0-9][A-Z0-9\-]{3,23})\b")
NAO_E_CUPOM = {"MERCADO", "LIVRE", "SHOPEE", "AMAZON", "KABUM", "MAGALU", "ALIEXPRESS", "EXCLUSIVO", "DESCONTO",
               "OFF", "PIX", "APP", "LOJA", "OFICIAL", "PRIME", "MELI", "NIKE", "CENTAURO", "NETSHOES"}


def to_num(s: str):
    """'1.598' -> 1598, '1.598,90' -> 1598.9, '0,28' -> 0.28, '1852' -> 1852."""
    s = s.rstrip(".,")
    try:
        if "," in s:
            return float(s.replace(".", "").replace(",", "."))
        if re.search(r"\.\d{3}(\.|$)", s):
            return float(s.replace(".", ""))
        return float(s)
    except ValueError:
        return None


def parse_price(text: str):
    t = (text or "").replace("**", "").replace("__", "")
    m = DE_POR_RE.search(t)
    if m:
        return to_num(m.group(2))
    for m in PRECO_SOLTO_RE.finditer(t):
        if not m.group(1) and not m.group(3):
            return to_num(m.group(2))
    return None


def parse_coupon(text: str):
    t = text or ""
    m = CUPOM_CRASE_RE.search(t)
    if m:
        return m.group(1) or m.group(2)
    m = CUPOM_DOIS_PONTOS_RE.search(t)
    if m and m.group(1).upper() not in NAO_E_CUPOM:
        return m.group(1)
    for m in CUPOM_SOLTO_RE.finditer(t):
        if m.group(1) not in NAO_E_CUPOM:
            return m.group(1)
    return None


def watch_opt(cfg, key, default=None):
    """Lê uma opção do filtro. Aceita dentro de watch: ou solta no topo do config
    (max_price_parcelado e require_parcelado_for_dualsense às vezes ficam fora do watch:)."""
    w = cfg.get("watch") or {}
    if key in w:
        return w[key]
    return cfg.get(key, default)


def is_alert(text: str, cfg) -> bool:
    t = (text or "").lower()
    kws = watch_opt(cfg, "keywords", ["*"]) or ["*"]
    # "*" = filtros limpos, tudo vira alerta
    if "*" not in kws and not any(k.lower() in t for k in kws):
        return False
    # DualSense: só vale se parecer parcelado / dentro do teto
    if "dualsense" in t or "controle ps5" in t:
        price = parse_price(text)
        if watch_opt(cfg, "require_parcelado_for_dualsense") and not PARCELADO_RE.search(text or ""):
            return False
        teto = watch_opt(cfg, "max_price_parcelado")
        if price and teto and price > teto:
            return False
    return True


async def watch_config_reload():
    """Recarrega só o que o coletor caça, a cada 30s, sem reiniciar.
    É o que permite o Muse trocar o item pelo POST /config do servidor.
    Só muda watch.keywords / max_price / require_parcelado — grupo,
    api_id, api_hash e resto do config não são tocados aqui."""
    last_mtime = CONFIG_PATH.stat().st_mtime
    while True:
        await asyncio.sleep(30)
        try:
            mtime = CONFIG_PATH.stat().st_mtime
            if mtime == last_mtime:
                continue
            last_mtime = mtime
            new_cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
            new_watch = new_cfg.get("watch") if isinstance(new_cfg, dict) else None
            if not new_watch or not new_watch.get("keywords"):
                print("Config mudou, mas watch veio vazio — mantendo o anterior.")
                continue
            CFG["watch"] = new_watch
            for k in ("max_price_parcelado", "require_parcelado_for_dualsense"):
                if k in new_cfg:
                    CFG[k] = new_cfg[k]
            print(f"Config atualizada: caçando {new_watch.get('keywords')} teto R${watch_opt(CFG, 'max_price_parcelado')}")
        except Exception as e:
            print(f"Não consegui recarregar config.yaml: {e}")


def init_db(path: Path):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_name TEXT, group_id TEXT, message_id INTEGER,
        date TEXT, sender TEXT, text TEXT, price REAL,
        coupon TEXT, links TEXT, photo_path TEXT, is_alert INTEGER
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg ON messages(group_id, message_id)")
    conn.commit()
    return conn


async def main():
    tg = CFG["telegram"]
    if not tg["api_id"] or not tg["api_hash"]:
        print("Falta api_id / api_hash no config.yaml — pega em https://my.telegram.org/apps")
        sys.exit(1)

    db_path = ROOT / CFG["storage"]["db"]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = init_db(db_path)
    media_dir = ROOT / CFG["storage"]["media_dir"]
    media_dir.mkdir(parents=True, exist_ok=True)
    cu = CFG.get("catch_up") or {}
    max_messages = int(cu.get("max_messages", 300))
    max_hours = float(cu.get("max_hours", 24))

    client = TelegramClient(str(ROOT / tg["session_name"]), tg["api_id"], tg["api_hash"])
    await client.start()
    print("Logado. Ouvindo os grupos...")

    groups = []   # (nome, entidade, id no formato do chat_id: -100...)
    for g in CFG["groups"]:
        if not g.get("id"):
            continue
        try:
            entity = await client.get_entity(g["id"])
        except Exception as e:   # nome errado, canal apagado, privado sem ser membro: pula só esse
            print(f"Nao consegui abrir o grupo {g.get('name') or g['id']} ({g['id']}): {e}")
            continue
        groups.append((g.get("name") or str(g["id"]), entity, utils.get_peer_id(entity)))
        print(f"Fonte ativa: {g.get('name')} -> {entity.id}")

    if not groups:
        print("Nenhum grupo configurado ainda. Coloca o primeiro em config.yaml > groups.")
        return

    lock = asyncio.Lock()   # ao vivo e busca não gravam a mesma mensagem ao mesmo tempo

    def already_saved(chat_id, message_id) -> bool:
        return conn.execute("SELECT 1 FROM messages WHERE group_id=? AND message_id=? LIMIT 1",
                            (str(chat_id), message_id)).fetchone() is not None

    async def save(msg, chat_id, origem="ao vivo") -> bool:
        """Grava uma mensagem (uma vez só). Devolve True se era nova."""
        async with lock:
            if already_saved(chat_id, msg.id):
                return False
            text = msg.text or ""
            group_name = next((n for n, _, pid in groups if pid == chat_id), str(chat_id))
            alert = is_alert(text, CFG)
            # Foto só baixa se for alerta — é o que pesa no armazenamento.
            photo_path = None
            if msg.photo and alert:
                # nome único por grupo + mensagem: sem "foto (1).jpg" quando o download repete
                destino = Path(media_dir) / f"{abs(int(chat_id))}_{msg.id}.jpg"
                try:
                    if destino.is_file() and destino.stat().st_size > 0:
                        photo_path = str(destino)
                    else:
                        photo_path = str(await msg.download_media(file=str(destino)))
                        if not Path(photo_path).is_file() or Path(photo_path).stat().st_size == 0:
                            Path(photo_path).unlink(missing_ok=True)   # download vazio não fica salvo
                            photo_path = None
                except Exception as e:
                    print(f"Não consegui baixar a foto da mensagem {msg.id}: {e}")
                    destino.unlink(missing_ok=True)
                    photo_path = None
            rec = {
                "group": group_name,
                "group_id": str(chat_id),
                "message_id": msg.id,
                "date": (msg.date or datetime.now(timezone.utc)).isoformat(),
                "sender": str(getattr(msg.sender, "username", None) or getattr(msg.sender, "id", "") or ""),
                "text": text,
                "price": parse_price(text),
                "coupon": parse_coupon(text),
                "links": LINK_RE.findall(text),
                "photo": photo_path,
                "is_alert": alert,
            }
            conn.execute(
                "INSERT INTO messages(group_name,group_id,message_id,date,sender,text,price,coupon,links,photo_path,is_alert) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rec["group"], rec["group_id"], rec["message_id"], rec["date"], rec["sender"],
                 rec["text"], rec["price"], rec["coupon"], json.dumps(rec["links"], ensure_ascii=False),
                 rec["photo"], int(rec["is_alert"])),
            )
            conn.commit()
            with open(ROOT / CFG["storage"]["jsonl"], "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if rec["is_alert"]:
                with open(ROOT / CFG["storage"]["alerts"], "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                print(f"ALERTA ({origem}) [{group_name}] R${rec['price']} cupom={rec['coupon']} :: {text[:120]}")
        if rec["is_alert"] and CFG["telegram"].get("central_chat"):
            try:
                await client.send_message(
                    CFG["telegram"]["central_chat"],
                    f"[{group_name}] {text}\nPreço: R${rec['price']}\nCupom: {rec['coupon'] or '-'}\nFoto: {rec['photo'] or '-'}",
                )
            except Exception as e:
                print("Não consegui mandar pro chat central:", e)
        return True

    async def catch_up(primeira=False):
        """Busca no grupo o que chegou depois da última mensagem salva."""
        for name, entity, pid in groups:
            try:
                row = conn.execute("SELECT MAX(message_id) FROM messages WHERE group_id=?", (str(pid),)).fetchone()
                last_id = row[0] or 0
                limite = datetime.now(timezone.utc) - timedelta(hours=max_hours)
                pendentes = []
                async for m in client.iter_messages(entity, limit=max_messages, min_id=last_id):
                    if m.date and m.date < limite:
                        break
                    if getattr(m, "action", None):   # entrou/saiu, fixou mensagem etc.
                        continue
                    pendentes.append(m)
                novas = 0
                for m in reversed(pendentes):   # da mais antiga pra mais nova
                    if await save(m, pid, "busca"):
                        novas += 1
                if primeira or novas:
                    print(f"Busca [{name}]: {novas} mensagem(ns) que tinham passado foram trazidas.")
            except Exception as e:
                print(f"Não consegui buscar o que passou em {name}: {e}")

    async def resync_loop():
        while True:
            await asyncio.sleep(RESYNC_SECONDS)
            await catch_up()

    @client.on(events.NewMessage(chats=[e for _, e, _ in groups]))
    async def handler(event):
        try:
            await save(event.message, event.chat_id)
        except Exception as e:
            # nunca perde em silêncio: a busca de 1 em 1 minuto tenta de novo
            print(f"Erro ao salvar a mensagem {getattr(event.message, 'id', '?')}: {e}")

    print("Buscando o que passou enquanto o coletor estava desligado...")
    await catch_up(primeira=True)
    asyncio.create_task(watch_config_reload())
    asyncio.create_task(resync_loop())
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
