"""
Limpeza automática — roda 1x por dia (ex: agendador do Windows / cron).
Apaga mensagem comum com mais de retention.messages_days,
alerta com mais de retention.alerts_days e foto com mais de retention.media_days.
Texto é leve, foto é o que pesa — por isso só baixa foto de alerta.
Uso: python src/cleanup.py
"""
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CFG = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
RET = CFG.get("retention", {})
MSG_DAYS = RET.get("messages_days", 2)
ALERT_DAYS = RET.get("alerts_days", 7)
MEDIA_DAYS = RET.get("media_days", 2)


def prune_jsonl(path: Path, days: int, keep_alerts: bool = False):
    if not path.exists():
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kept, removed = [], 0
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            import json
            rec = json.loads(line)
            dt = datetime.fromisoformat(rec["date"])
            # alertas no messages.jsonl seguem o prazo de alerta, não o de mensagem comum
            limit = ALERT_DAYS if (keep_alerts and rec.get("is_alert")) else days
            if dt < datetime.now(timezone.utc) - timedelta(days=limit):
                removed += 1
                continue
        except Exception:
            pass
        kept.append(line)
    path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    return removed


def main():
    db_path = ROOT / CFG["storage"]["db"]
    if db_path.exists():
        conn = sqlite3.connect(db_path)
        cutoff_msg = (datetime.now(timezone.utc) - timedelta(days=MSG_DAYS)).isoformat()
        cutoff_alert = (datetime.now(timezone.utc) - timedelta(days=ALERT_DAYS)).isoformat()
        cur = conn.execute("DELETE FROM messages WHERE is_alert=0 AND date < ?", (cutoff_msg,))
        n1 = cur.rowcount
        cur = conn.execute("DELETE FROM messages WHERE is_alert=1 AND date < ?", (cutoff_alert,))
        n2 = cur.rowcount
        conn.execute("VACUUM")
        conn.commit()
        print(f"Banco: {n1} mensagens comuns + {n2} alertas antigos apagados")
    print(f"messages.jsonl: {prune_jsonl(ROOT / CFG['storage']['jsonl'], MSG_DAYS, keep_alerts=True)} linhas apagadas")
    print(f"alerts.jsonl: {prune_jsonl(ROOT / CFG['storage']['alerts'], ALERT_DAYS)} linhas apagadas")

    media_dir = ROOT / CFG["storage"]["media_dir"]
    cutoff = datetime.now(timezone.utc) - timedelta(days=MEDIA_DAYS)
    removed = 0
    for f in media_dir.glob("*"):
        if f.is_file() and datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc) < cutoff:
            f.unlink()
            removed += 1
    print(f"Fotos: {removed} apagadas (mais de {MEDIA_DAYS} dias)")


if __name__ == "__main__":
    main()
