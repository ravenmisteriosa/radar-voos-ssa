# ✈️ Radar de Voos — Salvador (SSA)

Radar automático de passagens baratas saindo de **Salvador (`SSA`)** para o **Brasil** e para o **mundo todo**, sem datas fixas, com alertas no **Telegram** e painel visual — **100% gratuito**.

---

## O que o radar faz

Roda automaticamente **2x por dia** (08:00 e 20:00 no horário de Brasília) na nuvem via **GitHub Actions**:

1. **🔎 Radar Aberto (`SSA` → Brasil e Mundo):** varre automaticamente todas as rotas disponíveis na API Travelpayouts (Aviasales v3) nos próximos 6 meses, mostrando **horário exato da ida/volta**, **nº do voo**, **agência**, **data da cotação** e links diretos para **Google Flights, Skyscanner, Kayak e Aviasales**.
2. **🕒 Filtro de cotação fresca (`MAX_QUOTE_AGE_DAYS=2`):** descarta cotações antigas do cache para reduzir alertas defasados.
3. **📰 Promoções Melhores Destinos (RSS oficial):** acompanha o feed oficial de promoções de passagens aéreas (descartando hotéis, carros e ofertas exclusivas de outras capitais) e envia cada promoção nova apenas uma vez no Telegram.
4. **✅ Validação AO VIVO no Google Flights (opcional via `SERPAPI_KEY`):** se você adicionar uma chave gratuita da [SerpAPI](https://serpapi.com/) (100 buscas grátis/mês), o robô confirma os melhores achados **em tempo real no Google Flights** antes de enviar — e descarta automaticamente se o preço já tiver subido!

Um alerta dispara no Telegram sempre que uma rota bater qualquer um destes critérios:
* 🏆 **Menor preço histórico** já registrado nessa rota;
* 🔥 **Queda forte** (≥ 20% abaixo da média móvel dos últimos 14 dias);
* ✅ **Abaixo do preço-alvo** configurado em reais (`R$`).

---

## Passo a passo para colocar no ar (100% grátis)

### 1. Criar seu Bot no Telegram
1. Fale com o **[@BotFather](https://t.me/BotFather)** → `/newbot` → copie o token (`TELEGRAM_BOT_TOKEN`).
2. Abra seu novo bot e clique em **Iniciar / Start** (mande um "oi").
3. Pegue seu número `Id` em [@userinfobot](https://t.me/userinfobot) (`TELEGRAM_CHAT_ID`).

### 2. Pegar seu Token gratuito da Travelpayouts
1. Crie uma conta gratuita em **[travelpayouts.com](https://www.travelpayouts.com/)**.
2. Clique no ícone do perfil → **Profile → API token** (`TRAVELPAYOUTS_TOKEN`).

### 3. (Opcional) Validação AO VIVO no Google Flights (SerpAPI grátis)
1. Crie uma conta gratuita em **[serpapi.com](https://serpapi.com/)** (100 buscas grátis/mês, sem cartão).
2. Copie sua **Private API Key** (`SERPAPI_KEY`).
   * O robô já tem **proteção automática de cota** (`SERPAPI_MONTHLY_BUDGET=90` e cache no mesmo dia), então nunca estoura o plano gratuito.

### 4. Subir no GitHub e deixar rodando 24/7
1. Crie um repositório em **[github.com/new](https://github.com/new)** (ex.: `radar-voos-ssa`).
2. Suba todos os arquivos desta pasta **exceto o `.env`**.
3. Vá em **Settings → Secrets and variables → Actions → New repository secret** e cadastre:
   * `TRAVELPAYOUTS_TOKEN`
   * `TELEGRAM_BOT_TOKEN`
   * `TELEGRAM_CHAT_ID`
   * `SERPAPI_KEY` *(opcional, para confirmação ao vivo no Google Flights)*
4. Vá em **Actions → Radar de Voos SSA → Run workflow** para testar na hora!

### 5. (Opcional) Ativar o Painel Visual grátis (GitHub Pages)
Vá em **Settings → Pages → Branch `main` / `/ (root)` → Save**. Seu painel ficará no ar em `https://SEU-USUARIO.github.io/radar-voos-ssa/`.

---

## Variáveis de personalização (Settings → Variables no GitHub)

| Variável | Padrão | O que faz |
|---|---|---|
| `ORIGINS` | `SSA` | Aeroportos de origem |
| `MAX_QUOTE_AGE_DAYS` | `2` | Ignora tarifas de cache com mais de N dias (`0` = desativa) |
| `ENABLE_MD_RSS` | `true` | Ativa/desativa promoções de voo do Melhores Destinos |
| `MD_RSS_MAX_AGE_DAYS` | `3` | Idade máxima (dias) das promoções do RSS |
| `SERPAPI_MAX_CHECKS_PER_RUN` | `3` | Máximo de confirmações ao vivo no Google Flights por execução |
| `SERPAPI_MONTHLY_BUDGET` | `90` | Teto mensal de segurança para ficar dentro da cota grátis (100/mês) |
| `SERPAPI_STRICT` | `true` | Descarta alerta se o preço ao vivo subiu >10% acima do alvo |
| `WATCHLIST` | *(vazio)* | Destinos pra ver todo dia (ex.: `LIS,BUE,FLN`) |
| `FOCUS` | *(vazio)* | Se preenchido (ex.: `LIS,MAD,SAO`), escaneia só esses |
| `WEEKEND_ONLY` | `false` | Se `true`, só escapadas curtas (`MIN_NIGHTS`..`MAX_NIGHTS`) |
| `HEARTBEAT` | `true` | Avisa nos dias sem promoção que o robô continua ativo |
| `MUTE` | `false` | Silencia o Telegram mantendo o histórico ativo |

---

## Teste local no Windows

```powershell
pip install -r requirements.txt
python check_flights.py --dry-run   # testa sem enviar ao Telegram
python check_flights.py             # roda de verdade e envia ao Telegram
```
