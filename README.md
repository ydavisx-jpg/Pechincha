# Pechincha

**[Ver o painel](https://ydavisx-jpg.github.io/Pechincha/web/pechincha.html)**

Centralizador de alertas de promoção: várias fontes (grupos do Telegram), um lugar só pra olhar — e um aviso automático no WhatsApp quando aparece algo que interessa. A ideia é a mesma de um SIEM de segurança: cada grupo é uma fonte de log, a ferramenta centraliza tudo e só te avisa do que bate com o que você está caçando.

## Como funciona

```
Telegram (grupos de promoção)
        │  Telethon escuta ao vivo + revarre o que passou (catch-up)
        ▼
  src/collector.py ──► data/messages.db / messages.jsonl   (histórico, nunca duplica)
        │                     │
        │ filtro (palavra-chave, preço, cupom)
        ▼                     │
  data/alerts.jsonl ◄─────────┘   (só o que bate com o filtro)
        │
        ▼
  src/server.py  — API local (porta 8000), exposta na internet por um
                   Cloudflare Tunnel (link temporário)
        │
        ▼
  Assistente de IA no WhatsApp (Muse) — consulta a API de tempos em
  tempos e manda o alerta pro WhatsApp. É ele quem decide quando puxar
  (a IA não aceita ser acionada de fora), não a ferramenta quem empurra.
```

Um painel web local (`painel-web.py`, porta 8001) liga/desliga o coletor, o servidor e o túnel com um clique, e mostra os alertas capturados em tempo real.

### Detalhes que importam

- **Nunca perde, mas também não te enche de coisa velha.** Se o coletor ficar desligado um tempo, ao religar ele busca o que passou (até um teto de horas/mensagens) só para manter o histórico sem duplicar — mas isso não vira alerta de WhatsApp. Só o que chega **ao vivo** interrompe você.
- **O filtro muda sem mexer no código.** O assistente de IA pode atualizar as palavras-chave via um endpoint próprio (`POST /config`), que só aceita mudar o filtro — nada de credenciais ou caminhos.
- **Retenção automática** (`src/cleanup.py`): apaga mensagem comum depois de alguns dias, alerta depois de mais tempo, e foto rapidinho — pra nunca empilhar dado antigo.

## Rodando localmente

1. Crie um app em https://my.telegram.org/apps e pegue `api_id` / `api_hash`.
2. Copie `config.example.yaml` para `config.yaml` e preencha:
   - `telegram.api_id` / `telegram.api_hash`
   - os grupos em `groups:` (o `id` é o `@` do grupo/canal do Telegram)
   - `watch.keywords` com o que você quer caçar (ou `"*"` pra pegar tudo)
3. Instale as dependências:
   ```
   pip install -r requirements.txt
   ```
4. Primeira vez, rode o coletor direto pra logar (pede número + código do Telegram):
   ```
   python src/collector.py
   ```
5. Pra usar o painel (liga coletor + servidor + túnel com um clique):
   ```
   python painel-web.py
   ```
   ou, no Windows, dois cliques em `Abrir Pechincha.bat`.

## Segurança

- Usa a sua própria conta Telegram, só em grupos/canais que você já participa — não é bot invasivo.
- `config.yaml` real (com `api_id`/`api_hash`), os arquivos `*.session` e a pasta `data/` **nunca** vão para o repositório — ficam de fora pelo `.gitignore`. Use `config.example.yaml` como modelo.
- A API local não tem autenticação por padrão (pensada pra rodar só na sua máquina); se for expor publicamente, defina a variável de ambiente `ALERTS_TOKEN`.
- O link do túnel (Cloudflare) é temporário e não deve ser compartilhado publicamente.

## Stack

Python (stdlib + [Telethon](https://github.com/LonamiWebs/Telethon)), SQLite, Cloudflare Tunnel, HTML/CSS/JS puro no painel.
