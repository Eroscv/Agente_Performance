# Semente: agente de performance

> Padrão Guará, Fase 5. Cole este arquivo no Claude Code, aberto na pasta `agente-performance/` do repositório, para operar, explicar, monitorar ou alterar o agente de performance.
> **Nunca contém valor de segredo:** só o nome, para que serve e onde está.
> Atualize a cada deploy que mude arquitetura, credenciais, comandos ou armadilhas.

**Atualizada em:** 30/11/2026
**Versão em produção:**
- bot e rotinas (`guara-performance`): `400faeb`, branch `migracao-vps-feq`
- carga do BigQuery (`guara-bq`): `6e214f6`, branch `main`

**Fase do padrão:** produção ⏳ (falta a revisão desta semente por alguém que não escreveu o app)

## 1. O que é

O agente de performance da Guará:
- junta os dados de **Shopify, Meta Ads, Google Ads e Yampi/Dooki** dos clientes Source Of (`source_of`), POD Kombucha (`pod_kombucha`) e Botica (`botica`);
- grava esses dados no BigQuery, no projeto `guara-db`;
- responde no Slack, por slash commands (`/hoje`, `/semana`, `/relatorio`…) e por menção ao bot em linguagem natural;
- posta no Slack o relatório diário, o post de saúde e os alertas de carga e de qualidade.

**Repositório:** `Eroscv/Agente_Performance`. É **público** e já teve segredos commitados: nunca abra nem imprima valores. Guia de uso do bot: `README_AGENTE.md`.
**Onde roda:** VPS 1 da FEQ `144.33.22.236` (Oracle, 952 MB de RAM, 2 CPUs). A máquina é compartilhada com a ATENA, que é crítica e atende 24/7.
**URL:** `https://guara.144.33.22.236.sslip.io` (domínio provisório). O Caddy expõe só `/slack/events` e `/health`.

## 2. Como acessar

| Acesso | Como pedir |
|---|---|
| SSH `ubuntu@144.33.22.236` (chave `oracle-b.key`) | Vitor (dono técnico da VM) |
| Comandos como o usuário do app | Depois de entrar por SSH: `sudo -u guara bash -c '…'`. O usuário `ubuntu` não entra em `/home/guara` |
| BigQuery `guara-db` | Console do Google Cloud, com conta liberada no projeto, ou pela VM (seção 6) |
| Slack: canal de alertas `#alertas-tecnicos` | Pedir entrada ao Vitor |
| GitHub `Eroscv/Agente_Performance` | Eros (dono do repositório) |

## Operações em linguagem natural

Pedidos que o Claude pode atender com esta semente. **Exige aprovação** quer dizer que o Claude prepara tudo e só executa depois do "sim" de quem pediu. Toda operação que grava dado, posta mensagem, reinicia serviço ou publica código exige aprovação.

Atalhos usados na tabela:
- `vm '…'` = `ssh -i ~/.ssh/oracle-b.key -o IdentitiesOnly=yes ubuntu@144.33.22.236 '…'`
- `bq` = rodar SQL como na seção 6

As consultas de leitura foram testadas em 27 e 30/11/2026.

| Pedido (exemplo) | Como se resolve | Exige aprovação? |
|---|---|---|
| "O agente está no ar?" | `curl -s -o /dev/null -w '%{http_code}' https://guara.144.33.22.236.sslip.io/health` (esperado `200`) | Não |
| "Como está a saúde hoje?" | `vm 'sudo -u guara bash -c "cd /home/guara/guara-performance/agente-performance && ../.venv/bin/python scripts/saude.py --ver"'`. Com `--ver` só imprime: não posta | Não |
| "A última carga do BigQuery deu certo?" | `vm 'systemctl show -p Result -p ExecMainExitTimestamp guara-carga-bq'` e o fim de `logs/cron_master_sync.log` (seção 6) | Não |
| "Os dados da Source Of estão atualizados?" | `bq`: `SELECT * FROM correlacao.v_status_cargas WHERE dia = CURRENT_DATE('America/Sao_Paulo') AND cliente = 'source_of'` (fonte, execuções, sucessos, último erro) | Não |
| "Quanto a SO vendeu ontem e hoje?" | `bq`: `SELECT cliente, data, receita, pedidos, novos_clientes FROM guara_performance.shopify_diario WHERE data >= DATE_SUB(CURRENT_DATE('America/Sao_Paulo'), INTERVAL 1 DAY) ORDER BY cliente, data`. Hoje é parcial | Não |
| "Quanto investimos em anúncios ontem?" | `bq`: `SELECT cliente, plataforma, SUM(investimento) FROM guara_performance.ads_diario WHERE data = DATE_SUB(CURRENT_DATE('America/Sao_Paulo'), INTERVAL 1 DAY) GROUP BY 1, 2` | Não |
| "Tem pedido duplicado?" | `bq`: `SELECT COUNT(*) FROM (SELECT cliente, order_id FROM guara_performance.pedidos_diario GROUP BY 1, 2 HAVING COUNT(*) > 1)` (esperado `0`). Para itens, a chave é `cliente, order_id, line_item_id` | Não |
| "Qual o ROAS / as campanhas da semana?" | No Slack: `/semana`, `/top 5 roas`, `/campanha <nome>` (guia em `README_AGENTE.md`) | Não |
| "Rode uma carga agora" | `vm 'sudo systemctl start --no-block guara-carga-bq'`. Antes, confira que não há outra rodando (`systemctl is-active guara-carga-bq`). Leva uns 22 min | **Sim** |
| "Renove o token da Shopify" | `vm 'sudo systemctl start guara-job@renovar_tokens_shopify'`. O drop-in reinicia o `guara-performance` | **Sim** |
| "Gere e publique o relatório" | No Slack: `/relatorio`, `/relatorio mes`, `/relatorio pod`. Publica no Notion | **Sim** |
| "Publique a versão nova" | Seção 4 | **Sim** |
| "Volte a versão anterior" | Seção 4, rollback | **Sim** |

## 3. Arquitetura e fluxos

```
Slack ─► Caddy (HTTPS) ─► guara-performance :8102 (127.0.0.1, uvicorn main:app) ─► BigQuery guara-db / SQLite locais
                                                                                └► LLM: Gemini (utils/llm.py); Claude só se houver ANTHROPIC_API_KEY

Timers systemd (usuário guara, MemoryMax=300M cada):
  guara-carga-bq      02:10 UTC e a cada 3 h   cron_master_sync.sh: tokens Shopify → Shopify → pedidos → Google → Meta
                                               → Yampi/Dooki → clientes POD → Meta semanal (seg) → camadas silver/gold
                                               → comparação BigQuery × API (1×/semana). Código da main, pasta /home/guara/guara-bq
  guara-ciclo-3h      00:50 UTC e a cada 3 h   ciclo_3h (sincroniza e confere com a API)
  guara-sync-meta     06:00 · guara-sync-gads 06:30 · guara-sync-shopify 12:30 · guara-sync-sessoes 12:40
  guara-shopify-token 06:20 e 18:20            renova os tokens Shopify (client_credentials de ~24 h)
  guara-tokens        11:00 · guara-qualidade 07:30 (teste-ouro: banco e relatórios × API)
  guara-relatorio-diario 13:00 · guara-saude 13:30 (post diário em #alertas-tecnicos)
  guara-meta-semanal  seg 09:00 · guara-transcricao a cada 30 min · guara-backup 05:30 (SQLite)
  Desligados de propósito: guara-dashboard-ingest (sem DASHBOARD_INGEST_TOKEN) e guara-relatorio-pod
  (enviaria ao cliente sem a conferência do relatorio_diario)
```

**Camadas no BigQuery:**
- **Bronze:** `guara_performance` (`shopify_diario`, `pedidos_diario`, `pedido_itens`, `ads_diario`, `dooki_pedidos`…).
- **Silver:** `ingestao` (`ing_*`) e o log por cliente/fonte em `ingestao.log_cargas_fontes`.
- **Gold:** `correlacao` (`fato_pedidos`, `fato_performance_diaria`, `fato_cac_campanha_adset`, `v_status_cargas`).
- **Gravação:** sempre por MERGE com chave (`db/bq_writer.py`). Rodar de novo não duplica (testado em 27/11).
- **Detalhes:** `bigquery/README.md` e `bigquery/docs/`.

**Carga, nova tentativa e alerta:**
- Cada etapa é tentada 3 vezes, com 120 s entre as tentativas.
- Cada cliente/fonte é registrado em `db/sync_alerts`.
- No fim sai um aviso só em `#alertas-tecnicos`, com cliente, fonte e erro de quem seguiu falhando.
- Fluxograma: `bigquery/docs/carga_fluxo.md`.

**Janela de dados:**
- Pedidos: dia corrente (parcial, refeito a cada 3 h) e os 7 dias anteriores.
- Anúncios: 15 dias.
- Yampi: 45 dias.
- Semanais (`meta_campaign_totals`, `novos_clientes_semanal`): só semana fechada, gravada na segunda.

## 4. Deploy e rollback

O kit fica em `deploy/` no repositório (`deploy/README.md`).
- **Portão:** os testes rodam no Mac antes; se falharem, nada é publicado.
- **Envio:** o código vai por `git archive`, nunca pelo working tree.
- **O que sobrevive à troca:** `.env`, `.venv`, `data`, `logs` e os bancos.

```bash
# Bot e rotinas (branch migracao-vps-feq)
deploy/deploy.sh ~/guara-ops/Agente_Performance <commit> agente-performance/requirements.txt \
  guara-performance agente-performance transcricao landing_page ':!transcricao/credentials'

# Carga do BigQuery (branch main), sem reiniciar nada; a próxima execução do timer já usa o código novo
deploy/deploy.sh ~/guara-ops/Agente_Performance origin/main agente-performance/deploy/vm/requirements-cron.txt guara-bq agente-performance
```

**Depois de publicar:**
- `vm 'free -m'`: precisa ter mais de 300 MB *available*.
- `/health` deve responder 200.
- `https://feq.vitoraugolis.com.br` (ATENA) deve responder 200.

**Rollback:**
- A versão anterior fica em `/home/guara/<app>.old`, com o commit em `REVISION`.
- Para voltar, publique esse commit com o mesmo comando.
- Se o `/health` falhar depois do deploy, o `deploy.sh` do repositório volta sozinho, e a versão que falhou fica em `<app>.falhou`.

**Unit ou timer novo/alterado:** copiar para `/etc/systemd/system/`, rodar `sudo systemctl daemon-reload` e depois `deploy/ligar.sh sem-carga`.

## 5. Credenciais (só nomes)

Todas ficam no `.env` da VM: `/home/guara/guara-performance/agente-performance/.env`, modo 600, dono `guara`. A carga usa o mesmo arquivo por symlink. Modelo com as chaves vazias: `deploy/performance.env.modelo`. Item do Bitwarden: ⏳ o cofre ainda não foi criado; até lá, os valores são pedidos ao Vitor, que os reemite.

| Nome | Para quê |
|---|---|
| `SLACK_BOT_TOKEN`, `SLACK_SIGNING_SECRET` | Bot no Slack (respostas, posts e alertas) |
| `SLACK_CHANNEL`, `SLACK_ALERT_CHANNEL`, `SLACK_ATAS_CHANNEL`, `SLACK_IMAGE_GEN_CHANNEL`, `FLORA_SLACK_CHANNEL` | IDs de canal (não são segredo, mas ficam fora do repositório público) |
| `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` | LLM. O Gemini é o principal; a Anthropic é opcional |
| `SHOPIFY_STORE`/`SHOPIFY_TOKEN` (SO), `SHOPIFY_POD_*`, `SHOPIFY_BOTICA_*` | Lojas Shopify. Os tokens são renovados pelo timer `guara-shopify-token` |
| `GOOGLE_ADS_DEVELOPER_TOKEN`, `GOOGLE_ADS_CLIENT_ID`, `GOOGLE_ADS_CLIENT_SECRET`, `GOOGLE_ADS_REFRESH_TOKEN`, `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | Google Ads |
| `WINDSOR_API_KEY` | Conector de anúncios |
| `GOOGLE_APPLICATION_CREDENTIALS`, `BQ_READONLY_CREDENTIALS` | Caminhos das contas de serviço do BigQuery (escrita e só leitura) |
| `NOTION_TOKEN`, `NOTION_API_KEY` | Publicar relatórios no Notion |
| `MONGODB_URI`, `DASHBOARD_INGEST_TOKEN` | Ingestão do dashboard (timer desligado) |
| `GUARA_BACKUP_BUCKET` | Destino do backup diário |
| `API_TOKEN` | Protege a API do app |

## 6. Logs, métricas e consultas úteis

```bash
vm 'journalctl -u guara-performance -n 200 --no-pager'                  # bot
vm 'journalctl -u guara-job@<script> -n 100 --no-pager'                 # rotina (ex.: ciclo_3h, saude)
vm 'systemctl list-timers "guara-*" --no-pager'                         # agenda e última execução
vm 'sudo -u guara tail -n 80 /home/guara/guara-bq/agente-performance/logs/cron_master_sync.log'   # carga BQ
vm 'free -m; systemctl show -p MemoryCurrent guara-performance'         # memória
```

Para rodar SQL pela VM, com a conta de serviço do `.env` e sem imprimir nenhum segredo:

```python
# consulta.py: salve no Mac, copie com scp para /tmp e rode na VM:
#   vm 'sudo -u guara bash -c "cd /home/guara/guara-bq/agente-performance && ../.venv/bin/python /tmp/consulta.py"; rm /tmp/consulta.py'
import os
from dotenv import load_dotenv
load_dotenv(".env")
from google.cloud import bigquery as bq
from google.oauth2 import service_account as sa
c = bq.Client(project="guara-db", credentials=sa.Credentials.from_service_account_file(os.environ["GOOGLE_APPLICATION_CREDENTIALS"]))
for r in c.query("SELECT ...").result():
    print(dict(r))
```

## 7. Decisões e armadilhas conhecidas

**Regras da VM:**
- Não mexer na ATENA nem nos blocos do Caddy que não são nossos. O bloco do Guará fica em `/etc/caddy/guara.caddy`.
- Reload do Caddy: `sudo caddy reload --config /etc/caddy/Caddyfile`. O `systemctl reload caddy` falha.
- Todo serviço com `MemoryMax=300M` e escutando só em `127.0.0.1`.
- Manter mais de 300 MB livres.
- Nada de `apt upgrade` ou reboot sem combinar.

**Duas branches em produção:**
- O bot roda a `migracao-vps-feq`; a carga do BigQuery roda a `main`.
- Os mesmos arquivos podem estar diferentes nas duas: o `sync_pedidos_diario.py` é um exemplo.
- Conserto que precisa valer nos dois lados vai para as duas branches.

**Uma carga por vez:**
- O crontab do notebook foi desligado em 20/11.
- Duas máquinas carregando ao mesmo tempo brigam pelos mesmos dados.
- Na VM, um `flock` impede duas cargas simultâneas.

**Swap:** cada carga de 3 h empurra páginas paradas dos serviços para o swap, e elas ficam lá. Isso é normal. O post de saúde só alarma quando sobram menos de 300 MB de swap livre ou de RAM disponível (PR #30). Esvaziar o swap não resolve, só zera o contador.

**`deploy.sh` troca a pasta inteira:**
- Só sobrevive o que está na lista `KEEP`.
- Antes de 23/11, os logs da carga se perdiam a cada deploy.
- Estado novo gravado em disco precisa entrar no `KEEP`.

**Tokens Shopify:**
- São client_credentials de cerca de 24 h.
- Shopify devolvendo 401: olhe primeiro o timer `guara-shopify-token`.
- O token da SO não tem `read_reports`, por isso as sessões da SO ficam vazias.

**Pedidos do dia:**
- Desde 27/11 (PR #31), `pedidos_diario` inclui o dia corrente, parcial e refeito a cada 3 h.
- Antes parava em ontem, enquanto o `shopify_diario` já trazia o dia.

**`silver_check_01`:** desde 24/11 falha às vezes na etapa "Reconstruir camadas" e passa na nova tentativa. Ainda não foi investigado.

**RPTN (Shopify → Reportana):**
- É outro app, `Eroscv/reportana_api_shopify`, serviço `guara-rptn`.
- Os clientes presos em HTTP 500 aparecem no post de saúde e dependem do suporte da Reportana.

**Não rodar script de produção como "teste de sintaxe".** Para testar, use `pytest` (offline por padrão) ou `--ver`/`--dry-run` quando o script tiver.

**`.env` aponta para `/home/guara/...`:** no Mac, os scripts precisam de outro `.env`. Nunca copie o da VM para fora dela.

## 8. Documentos

`README_AGENTE.md` (uso do bot) · `bigquery/README.md` · `bigquery/docs/carga_fluxo.md` · `deploy/README.md` (na raiz do repositório) · `alteracoes/` (histórico de mudanças) · `STATUS.md`
