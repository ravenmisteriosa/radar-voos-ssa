"""
Radar de Voos Salvador (SSA) — monitoramento automático de passagens baratas.

Funciona como um verdadeiro RADAR ABERTO (nacional + internacional, sem data fixa):
  1. Busca aberta em massa na API Travelpayouts (Aviasales v3) saindo de SSA
     cobrindo os próximos meses (múltiplas datas por destino) — roda em ~10 segundos!
  2. Classifica automaticamente cada destino descoberto em:
     - 🇧🇷 Brasil (Nacional): metas realistas em BRL (ida e volta, conexões aceitas)
     - 🌍 Internacional (Mundo): metas realistas em BRL (ida e volta)
  3. Usa o catálogo oficial em português da Travelpayouts (cities.json) para dar
     nome em português e país a QUALQUER destino surpresa encontrado no mundo!

Um alerta dispara no Telegram se acontecer qualquer um destes casos:
  1. 🏆 Menor preço histórico — mais barato que tudo já visto nessa rota
  2. 🔥 Queda forte           — >= ROLLING_DROP_PCT (20%) abaixo da média dos últimos 14 dias
  3. ✅ Abaixo do alvo        — abaixo do preço-alvo configurado em reais (BRL)

Stack 100% gratuita: Travelpayouts (Aviasales v3) + Telegram + GitHub Actions.
"""

import argparse
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from statistics import mean
from urllib.parse import quote_plus

import requests


# -------------------- Carregamento opcional de .env local --------------------

def load_dotenv(path: str = ".env") -> None:
    """Carrega variáveis de um arquivo .env local sem dependências extras."""
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8-sig") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


load_dotenv()


# -------------------- Helpers de configuração --------------------

def env_int(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    try:
        return int(v) if v else default
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    v = os.environ.get(name, "").strip()
    try:
        return float(v) if v else default
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "sim", "on")


CURRENCY = os.environ.get("CURRENCY", "BRL").strip().upper() or "BRL"
CURRENCY_API = CURRENCY.lower()
MARKET = os.environ.get("MARKET", "br").strip().lower()

_CURRENCY_SYMBOLS = {
    "BRL": "R$ ",
    "USD": "US$ ",
    "EUR": "€",
    "GBP": "£",
}
CURRENCY_SYMBOL = _CURRENCY_SYMBOLS.get(CURRENCY, f"{CURRENCY} ")


def fmt_price(amount: int | float) -> str:
    """Formata valores no padrão brasileiro: R$ 1.250."""
    val = int(round(amount))
    formatted = f"{val:,}".replace(",", ".")
    return f"{CURRENCY_SYMBOL}{formatted}"


ROLLING_WINDOW_DAYS = env_int("ROLLING_WINDOW_DAYS", 14)
ROLLING_DROP_PCT = env_float("ROLLING_DROP_PCT", 0.20)
TARGET_MARGIN_PCT = env_float("TARGET_MARGIN_PCT", 0.00)

ORIGINS = [
    o.strip().upper()
    for o in os.environ.get("ORIGINS", "").split(",")
    if o.strip()
] or ["SSA"]

WATCHLIST = [
    c.strip().upper()
    for c in os.environ.get("WATCHLIST", "").split(",")
    if c.strip()
]
FOCUS = {
    c.strip().upper()
    for c in os.environ.get("FOCUS", "").split(",")
    if c.strip()
}

WEEKEND_ONLY = env_bool("WEEKEND_ONLY", False)
MIN_NIGHTS = env_int("MIN_NIGHTS", 2)
MAX_NIGHTS = env_int("MAX_NIGHTS", 4)

_DAY_NAMES = {
    "mon": 0, "seg": 0,
    "tue": 1, "ter": 1,
    "wed": 2, "qua": 2,
    "thu": 3, "qui": 3,
    "fri": 4, "sex": 4,
    "sat": 5, "sab": 5,
    "sun": 6, "dom": 6,
}
_DAY_LABELS_PT = {0: "Seg", 1: "Ter", 2: "Qua", 3: "Qui", 4: "Sex", 5: "Sáb", 6: "Dom"}

_dep_raw = os.environ.get("DEP_DAYS", "thu,fri").strip().lower()
if _dep_raw in ("any", "all", "todos", ""):
    DEP_DAYS = set(range(7))
else:
    DEP_DAYS = {_DAY_NAMES[d.strip()] for d in _dep_raw.split(",") if d.strip() in _DAY_NAMES}
    if not DEP_DAYS:
        DEP_DAYS = {3, 4}

SCAN_MONTHS = env_int("SCAN_MONTHS", 6)
OPEN_DOMESTIC_MAX_BRL = env_int("OPEN_DOMESTIC_MAX_BRL", 750)
OPEN_INTERNATIONAL_MAX_BRL = env_int("OPEN_INTERNATIONAL_MAX_BRL", 3500)
DOMESTIC_DIRECT_ONLY = env_bool("DOMESTIC_DIRECT", False)
MAX_DEALS_PER_DIGEST = env_int("MAX_DEALS_PER_DIGEST", 20)

# Upgrade 1: Filtro de frescor de cotação (dias). 0 = desativado.
# Como a SerpAPI valida ao vivo, 4 dias amplia bem a variedade de destinos sem perder precisão.
MAX_QUOTE_AGE_DAYS = env_int("MAX_QUOTE_AGE_DAYS", 4)

# Selo especial para passagens super baratas (casa dos R$ 300–450 ida e volta)
ULTRA_CHEAP_BRL = env_int("ULTRA_CHEAP_BRL", 450)

# Vitrine Rotativa: envia destinos 100% diferentes em cada horário (sem repetir por 5 dias!)
ROTATING_SHOWCASE = env_bool("ROTATING_SHOWCASE", True)
SHOWCASE_PER_TIER = env_int("SHOWCASE_PER_TIER", 4)
ROTATION_COOLDOWN_DAYS = env_int("ROTATION_COOLDOWN_DAYS", 5)
SHOWCASE_MAX_DOMESTIC_BRL = env_int("SHOWCASE_MAX_DOMESTIC_BRL", 1600)
SHOWCASE_MAX_INTERNATIONAL_BRL = env_int("SHOWCASE_MAX_INTERNATIONAL_BRL", 5500)

# Google Travel Explore (via SerpAPI): 2 buscas/dia (Mundo + América do Sul/Brasil)
# = ~150 destinos REAIS AO VIVO do Google Flights (~60 créditos/mês, dentro dos 100 grátis!)
ENABLE_GOOGLE_EXPLORE = env_bool("ENABLE_GOOGLE_EXPLORE", True)

# Upgrade 2: Feed RSS oficial do Melhores Destinos (promoções de voos BR/SSA)
ENABLE_MD_RSS = env_bool("ENABLE_MD_RSS", True)
MD_RSS_URL = "https://www.melhoresdestinos.com.br/promocao/feed"
MD_RSS_MAX_AGE_DAYS = env_int("MD_RSS_MAX_AGE_DAYS", 3)

# Upgrade 2B: Radar Livelo (transferências bonificadas, clube/pontos, viagens e lojas parceiras)
ENABLE_LIVELO_RSS = env_bool("ENABLE_LIVELO_RSS", True)
LIVELO_RSS_MAX_AGE_DAYS = env_int("LIVELO_RSS_MAX_AGE_DAYS", 3)
_LIVELO_GN_QUERY = quote_plus("Livelo (promoção OR pontos OR bônus OR transferência OR clube) when:3d")
LIVELO_RSS_FEEDS = [
    ("Google News", f"https://news.google.com/rss/search?q={_LIVELO_GN_QUERY}&hl=pt-BR&gl=BR&ceid=BR:pt-419"),
    ("Passageiro de Primeira", "https://passageirodeprimeira.com/feed/"),
    ("Melhores Cartões", "https://www.melhorescartoes.com.br/feed"),
    ("Melhores Destinos", "https://www.melhoresdestinos.com.br/promocao/feed"),
    ("Melhores Destinos", "https://www.melhoresdestinos.com.br/feed"),
]

# Trava anti-repetição de voos (horas): não repete o mesmo destino por 4 dias (96h)
# salvo se o preço cair >= 10% abaixo do último envio!
ALERT_COOLDOWN_HOURS = env_int("ALERT_COOLDOWN_HOURS", 96)

# Upgrade 3: Validação AO VIVO no Google Flights via SerpAPI (opcional, grátis até 100/mês)
# Como o Google Travel Explore já traz ~150 destinos AO VIVO por 2 créditos/dia,
# deixamos no máximo 1 checagem avulsa por execução para sobrar cota o mês inteiro.
SERPAPI_MAX_CHECKS_PER_RUN = env_int("SERPAPI_MAX_CHECKS_PER_RUN", 1)
SERPAPI_MONTHLY_BUDGET = env_int("SERPAPI_MONTHLY_BUDGET", 90)
SERPAPI_TOLERANCE_PCT = env_float("SERPAPI_TOLERANCE_PCT", 0.10)
SERPAPI_STRICT = env_bool("SERPAPI_STRICT", True)


def _default_dashboard_url() -> str:
    explicit = os.environ.get("DASHBOARD_URL", "").strip()
    if explicit:
        return explicit
    gh_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in gh_repo:
        owner, repo = gh_repo.split("/", 1)
        return f"https://{owner}.github.io/{repo}/"
    return ""


DASHBOARD_URL = _default_dashboard_url()


# -------------------- Regras dos dois blocos --------------------

DOMESTIC = {
    "name": "domestic",
    "label": "Brasil",
    "arrow": "↔",
    "trip_word": "ida e volta",
    "trip_type": "rt",
    "direct_only": DOMESTIC_DIRECT_ONLY,
    "max_nights": env_int("DOMESTIC_MAX_NIGHTS", 12),
}

INTERNATIONAL = {
    "name": "international",
    "label": "Internacional",
    "arrow": "↔",
    "trip_word": "ida e volta",
    "trip_type": "rt",
    "direct_only": False,
    "max_nights": env_int("INTERNATIONAL_MAX_NIGHTS", 20),
}


# -------------------- Metas de preço (ida e volta saindo de SSA, em BRL) --------------------
# Travelpayouts usa códigos de cidade (SAO, RIO, BHZ, BUE, ORL, NYC, PAR, LON, ROM, TYO).
# Qualquer cidade descoberta fora destas listas também é rastreada automaticamente!

DOMESTIC_TARGETS: dict[str, tuple[str, int]] = {
    # --- Bahia & Nordeste ---
    "BPS": ("Porto Seguro", 620),
    "IOS": ("Ilhéus", 580),
    "LEC": ("Lençóis (Chapada Diamantina)", 620),
    "VDC": ("Vitória da Conquista", 580),
    "BRA": ("Barreiras", 620),
    "PNZ": ("Petrolina", 650),
    "AJU": ("Aracaju", 650),
    "MCZ": ("Maceió", 680),
    "REC": ("Recife", 620),
    "JPA": ("João Pessoa", 750),
    "NAT": ("Natal", 780),
    "FOR": ("Fortaleza", 720),
    "JJD": ("Jericoacoara", 880),
    "THE": ("Teresina", 780),
    "SLZ": ("São Luís (Lençóis Maranhenses)", 850),
    "FEN": ("Fernando de Noronha", 1350),
    # --- Sudeste ---
    "SAO": ("São Paulo", 650),
    "GRU": ("São Paulo (Guarulhos)", 650),
    "CGH": ("São Paulo (Congonhas)", 680),
    "VCP": ("Campinas", 650),
    "RIO": ("Rio de Janeiro", 720),
    "GIG": ("Rio de Janeiro (Galeão)", 720),
    "SDU": ("Rio de Janeiro (Santos Dumont)", 750),
    "BHZ": ("Belo Horizonte", 720),
    "CNF": ("Belo Horizonte (Confins)", 720),
    "VIX": ("Vitória", 750),
    "CFB": ("Cabo Frio / Arraial do Cabo", 820),
    "SJP": ("São José do Rio Preto", 650),
    "RAO": ("Ribeirão Preto", 680),
    "UDI": ("Uberlândia", 780),
    # --- Centro-Oeste ---
    "BSB": ("Brasília", 750),
    "GYN": ("Goiânia", 850),
    "CGB": ("Cuiabá", 920),
    "CGR": ("Campo Grande (Bonito)", 920),
    # --- Sul ---
    "CWB": ("Curitiba", 880),
    "FLN": ("Florianópolis", 950),
    "NVT": ("Navegantes / Baln. Camboriú", 950),
    "POA": ("Porto Alegre (Gramado)", 980),
    "IGU": ("Foz do Iguaçu", 980),
    # --- Norte ---
    "BEL": ("Belém", 950),
    "MAO": ("Manaus", 1050),
    "PMW": ("Palmas (Jalapão)", 920),
    "STM": ("Santarém (Alter do Chão)", 1050),
}

# Destinos prioritários consultados de forma dedicada se não vierem na busca aberta
PRIORITY_DESTINATIONS: tuple[str, ...] = (
    # Brasil (baratos, praias, natureza e grandes capitais)
    "BPS", "IOS", "LEC", "AJU", "MCZ", "REC", "JPA", "NAT", "FOR", "JJD",
    "SLZ", "FEN", "FLN", "NVT", "POA", "CWB", "IGU", "MAO", "PMW", "STM",
    "BEL", "RIO", "SAO", "BHZ", "BSB", "CFB", "CGR",
    # Colômbia, América do Sul, Caribe, EUA e Europa
    "BOG", "CTG", "MDE", "ADZ", "SCL", "MVD", "BUE", "BRC", "MDZ", "LIM",
    "CUZ", "CUN", "PUJ", "AUA", "CUR", "PTY", "NYC", "MIA", "ORL",
    "LIS", "OPO", "MAD", "BCN", "PAR", "ROM", "LON", "AMS", "CPT", "DXB",
)

INTERNATIONAL_TARGETS: dict[str, tuple[str, int]] = {
    # --- América do Sul (sem visto / Mercosul) ---
    "BUE": ("Buenos Aires", 2150),
    "EZE": ("Buenos Aires", 2150),
    "AEP": ("Buenos Aires", 2150),
    "MVD": ("Montevidéu", 2200),
    "PDP": ("Punta del Este", 2400),
    "SCL": ("Santiago", 2450),
    "BRC": ("Bariloche", 3100),
    "MDZ": ("Mendoza", 2600),
    "COR": ("Córdoba", 2400),
    "ASU": ("Assunção", 2300),
    "LIM": ("Lima", 2650),
    "CUZ": ("Cusco (Machu Picchu)", 3100),
    "BOG": ("Bogotá", 2850),
    "CTG": ("Cartagena", 3000),
    "MDE": ("Medellín", 3000),
    "ADZ": ("San Andrés", 3150),
    "UIO": ("Quito", 3000),
    "VVI": ("Santa Cruz de la Sierra", 2500),
    # --- Caribe & América Central / México ---
    "PTY": ("Cidade do Panamá", 3100),
    "CUN": ("Cancún", 3600),
    "MEX": ("Cidade do México", 3500),
    "PUJ": ("Punta Cana", 3600),
    "SDQ": ("Santo Domingo", 3500),
    "AUA": ("Aruba", 3700),
    "CUR": ("Curaçao", 3700),
    "SJO": ("San José (Costa Rica)", 3500),
    "HAV": ("Havana", 3700),
    # --- América do Norte (visto necessário) ---
    "MIA": ("Miami (visto)", 3600),
    "FLL": ("Fort Lauderdale (visto)", 3600),
    "ORL": ("Orlando (visto)", 3700),
    "MCO": ("Orlando (visto)", 3700),
    "NYC": ("Nova York (visto)", 3850),
    "JFK": ("Nova York (visto)", 3850),
    "BOS": ("Boston (visto)", 4000),
    "LAX": ("Los Angeles (visto)", 4200),
    "LAS": ("Las Vegas (visto)", 4200),
    "SFO": ("São Francisco (visto)", 4300),
    "YTO": ("Toronto (visto/eTA)", 4100),
    "YYZ": ("Toronto (visto/eTA)", 4100),
    "YMQ": ("Montreal (visto/eTA)", 4200),
    # --- Europa (SSA tem voos diretos p/ Lisboa, Madri e Paris!) ---
    "LIS": ("Lisboa", 3900),
    "OPO": ("Porto", 4000),
    "FAO": ("Faro (Algarve)", 4100),
    "FNC": ("Ilha da Madeira", 4200),
    "MAD": ("Madri", 3900),
    "BCN": ("Barcelona", 4050),
    "PAR": ("Paris", 4150),
    "CDG": ("Paris", 4150),
    "ROM": ("Roma", 4200),
    "FCO": ("Roma", 4200),
    "MIL": ("Milão", 4200),
    "VCE": ("Veneza", 4300),
    "LON": ("Londres", 4300),
    "AMS": ("Amsterdã", 4250),
    "FRA": ("Frankfurt", 4300),
    "MUC": ("Munique", 4350),
    "BER": ("Berlim", 4400),
    "ZRH": ("Zurique", 4400),
    "GVA": ("Genebra", 4400),
    "BRU": ("Bruxelas", 4300),
    "DUB": ("Dublin", 4400),
    "PRG": ("Praga", 4450),
    "VIE": ("Viena", 4450),
    "ATH": ("Atenas", 4550),
    "BUD": ("Budapeste", 4500),
    "IST": ("Istambul", 4600),
    # --- África & Oriente Médio ---
    "SID": ("Ilha do Sal (Cabo Verde)", 3900),
    "CPT": ("Cidade do Cabo", 4300),
    "JNB": ("Joanesburgo", 4200),
    "CAS": ("Casablanca", 4300),
    "CMN": ("Casablanca", 4300),
    "RAK": ("Marrakech", 4400),
    "CAI": ("Cairo", 4900),
    "DXB": ("Dubai", 5200),
    "DOH": ("Doha", 5300),
    "AUH": ("Abu Dhabi", 5300),
    # --- Ásia & Oceania ---
    "TYO": ("Tóquio", 6200),
    "OSA": ("Osaka", 6300),
    "SEL": ("Seul", 6300),
    "BKK": ("Bangkok", 5900),
    "HKT": ("Phuket", 6100),
    "DPS": ("Bali", 6300),
    "SIN": ("Singapura", 6100),
    "KUL": ("Kuala Lumpur", 6100),
    "DEL": ("Nova Délhi (visto)", 5900),
    "MLE": ("Maldivas", 6600),
    "SYD": ("Sydney (visto)", 6900),
    "MEL": ("Melbourne (visto)", 7000),
    "AKL": ("Auckland (NZeTA)", 7000),
}

# Países por código ISO-2 (usado junto com cities.json para exibir país em PT-BR)
COUNTRY_CODE_PT: dict[str, str] = {
    "BR": "Brasil", "AR": "Argentina", "UY": "Uruguai", "CL": "Chile", "PY": "Paraguai",
    "PE": "Peru", "CO": "Colômbia", "EC": "Equador", "BO": "Bolívia", "PA": "Panamá",
    "MX": "México", "DO": "Rep. Dominicana", "AW": "Aruba", "CW": "Curaçao",
    "CR": "Costa Rica", "CU": "Cuba", "US": "EUA", "CA": "Canadá",
    "PT": "Portugal", "ES": "Espanha", "FR": "França", "IT": "Itália",
    "GB": "Reino Unido", "NL": "Holanda", "DE": "Alemanha", "CH": "Suíça",
    "BE": "Bélgica", "IE": "Irlanda", "CZ": "Rep. Tcheca", "AT": "Áustria",
    "GR": "Grécia", "HU": "Hungria", "TR": "Turquia", "CV": "Cabo Verde",
    "ZA": "África do Sul", "MA": "Marrocos", "EG": "Egito", "AE": "Emirados Árabes",
    "QA": "Catar", "JP": "Japão", "KR": "Coreia do Sul", "TH": "Tailândia",
    "ID": "Indonésia", "SG": "Singapura", "MY": "Malásia", "IN": "Índia",
    "MV": "Maldivas", "AU": "Austrália", "NZ": "Nova Zelândia", "VN": "Vietnã",
    "RU": "Rússia", "KZ": "Cazaquistão", "PL": "Polônia", "SE": "Suécia",
    "NO": "Noruega", "DK": "Dinamarca", "FI": "Finlândia", "IS": "Islândia",
}

AIRLINE_NAMES: dict[str, str] = {
    "LA": "LATAM", "JJ": "LATAM", "G3": "GOL", "AD": "Azul", "2Z": "Voepass",
    "TP": "TAP", "UX": "Air Europa", "AF": "Air France", "IB": "Iberia",
    "KL": "KLM", "LH": "Lufthansa", "LX": "Swiss", "BA": "British Airways",
    "AZ": "ITA Airways", "AR": "Aerolíneas Argentinas", "JA": "JetSMART",
    "WJ": "JetSMART", "H2": "SKY Airline", "AV": "Avianca", "CM": "Copa Airlines",
    "AM": "Aeromexico", "AA": "American", "UA": "United", "DL": "Delta",
    "AC": "Air Canada", "EK": "Emirates", "QR": "Qatar Airways", "TK": "Turkish",
    "ET": "Ethiopian", "AT": "Royal Air Maroc", "DT": "TAAG", "NK": "Spirit",
    "F9": "Frontier", "FR": "Ryanair", "W6": "Wizz Air", "U2": "easyJet",
    "VY": "Vueling", "P5": "Wingo",
}

_ULTRA_LOW_COST_CARRIERS = {
    "JA", "WJ", "H2", "P5", "NK", "F9", "FR", "RK",
    "W6", "W4", "W9", "WZZ", "U2", "EC", "VY", "VB", "Y4",
}

_SEASON_PRECISE: dict[str, str] = {
    "BPS": "Ago–Mar (mais sol)", "IOS": "Set–Mar (mais seco)",
    "AJU": "Out–Mar (sol firme)", "MCZ": "Set–Fev (mar mais claro)",
    "REC": "Set–Fev (menos chuva)", "JPA": "Set–Fev (seco)",
    "NAT": "Set–Fev (menos chuva)", "FOR": "Ago–Dez (sol e vento)",
    "JJD": "Jul–Dez (seco)", "SLZ": "Jun–Set (Lençóis cheios)",
    "FEN": "Ago–Out (mar calmo)", "SAO": "Abr–Set (mais seco)",
    "RIO": "Abr–Set (ameno) ou Dez–Mar (praia)", "BHZ": "Abr–Set (seco)",
    "BSB": "Mai–Set (seco)", "FLN": "Dez–Mar (praia)", "NVT": "Dez–Mar (praia)",
    "POA": "Abr–Ago (Serra Gaúcha)", "CWB": "Abr–Set (mais seco)",
    "IGU": "Mar–Mai & Ago–Out", "MAO": "Jul–Nov (seca) ou Mar–Jun (rios cheios)",
    "BEL": "Jul–Nov (menos chuva)", "CFB": "Set–Abr (praia e sol)",
    "BUE": "Out–Nov & Mar–Mai (ameno)", "BRC": "Jul–Set (neve) ou Dez–Mar (lagos)",
    "MDZ": "Mar–Abr (vindima) & Out–Nov", "MVD": "Nov–Mar (quente)",
    "SCL": "Out–Abr (ameno) ou Jun–Ago (neve)", "LIM": "Dez–Abr (mais sol)",
    "CUZ": "Mai–Set (seco)", "BOG": "Dez–Mar & Jul–Ago", "CTG": "Dez–Abr (seco)",
    "MDE": "Dez–Mar & Jul–Ago", "CUN": "Nov–Abr (seco)", "MEX": "Nov–Abr (seco)",
    "PUJ": "Dez–Abr (seco)", "MIA": "Nov–Abr (seco)", "ORL": "Mar–Mai & Set–Nov",
    "NYC": "Abr–Jun & Set–Nov", "LIS": "Abr–Jun & Set–Out (clima ótimo)",
    "OPO": "Mai–Set", "MAD": "Abr–Jun & Set–Out", "BCN": "Mai–Jun & Set–Out",
    "PAR": "Abr–Jun & Set–Out", "ROM": "Abr–Jun & Set–Out", "MIL": "Abr–Jun & Set–Out",
    "LON": "Mai–Set", "AMS": "Abr–Set", "ZRH": "Mai–Set (verão) ou Dez–Mar (neve)",
    "BER": "Mai–Set", "DUB": "Mai–Set", "IST": "Abr–Jun & Set–Out",
    "CPT": "Nov–Mar (verão seco)", "DXB": "Nov–Mar (ameno)", "DOH": "Nov–Mar (ameno)",
    "TYO": "Mar–Abr (sakura) & Out–Nov (outono)", "BKK": "Nov–Fev (seco)",
    "DPS": "Abr–Out (seco)", "SYD": "Set–Nov & Mar–Mai",
}

HISTORY_FILE = "price_history.json"
API_V3 = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
API_V2_LATEST = "https://api.travelpayouts.com/v2/prices/latest"
API_V1_CHEAP = "https://api.travelpayouts.com/v1/prices/cheap"
CITIES_CATALOG_URL = "https://api.travelpayouts.com/data/pt/cities.json"
AVIASALES_BASE = "https://www.aviasales.com"

# Mapeia aeroportos metropolitanos para o código de cidade canônico (evita duplicar GIG/RIO, GRU/SAO, FCO/ROM...)
AIRPORT_TO_CITY: dict[str, str] = {
    "GRU": "SAO", "CGH": "SAO", "VCP": "SAO",
    "GIG": "RIO", "SDU": "RIO",
    "CNF": "BHZ", "PLU": "BHZ",
    "AEP": "BUE", "EZE": "BUE",
    "MCO": "ORL",
    "JFK": "NYC", "EWR": "NYC", "LGA": "NYC",
    "CDG": "PAR", "ORY": "PAR", "BVA": "PAR",
    "FCO": "ROM", "CIA": "ROM",
    "MXP": "MIL", "LIN": "MIL", "BGY": "MIL",
    "LHR": "LON", "LGW": "LON", "STN": "LON", "LTN": "LON",
    "NRT": "TYO", "HND": "TYO",
    "KIX": "OSA",
    "YYZ": "YTO", "YUL": "YMQ",
    "ICN": "SEL", "GMP": "SEL",
    "CMN": "CAS", "SVO": "MOW", "DME": "MOW", "VKO": "MOW",
    "SAW": "IST",
}


def canonical_dest(code: str) -> str:
    c = (code or "").upper().strip()
    return AIRPORT_TO_CITY.get(c, c)

_pacing_seconds = env_float("PACING_SECONDS", 0.35)


# -------------------- Catálogo de cidades PT-BR --------------------

def load_city_catalog() -> dict[str, tuple[str, str]]:
    """Baixa o catálogo em português da Travelpayouts: code -> (nome_pt, country_code)."""
    try:
        r = requests.get(CITIES_CATALOG_URL, timeout=20)
        if r.status_code == 200:
            catalog: dict[str, tuple[str, str]] = {}
            for item in r.json():
                code = (item.get("code") or "").upper()
                if not code:
                    continue
                name = item.get("name") or (item.get("name_translations") or {}).get("en") or code
                cc = (item.get("country_code") or "").upper()
                catalog[code] = (name, cc)
            return catalog
    except Exception as e:  # noqa: BLE001
        print(f"  ! catálogo de cidades indisponível ({e}); usando tabela interna", file=sys.stderr)
    return {}


def resolve_destination_info(code: str, catalog: dict[str, tuple[str, str]]) -> tuple[str, str, str, int, bool]:
    """Retorna (tier_name, city_display, country_pt, target_brl, is_discovery)."""
    if code in DOMESTIC_TARGETS:
        name, target = DOMESTIC_TARGETS[code]
        return "domestic", name, "Brasil", target, False

    if code in INTERNATIONAL_TARGETS:
        raw_name, target = INTERNATIONAL_TARGETS[code]
        _, cc = catalog.get(code, ("", ""))
        country = COUNTRY_CODE_PT.get(cc, cc) if cc else ""
        display = _attach_country(raw_name, country)
        return "international", display, country or "Internacional", target, False

    # Destino surpresa descoberto pelo radar aberto!
    cat_name, cc = catalog.get(code, (f"Destino {code}", ""))
    if cc == "BR":
        return "domestic", cat_name, "Brasil", OPEN_DOMESTIC_MAX_BRL, True

    country = COUNTRY_CODE_PT.get(cc, cc) if cc else "Internacional"
    display = _attach_country(cat_name, country if country != "Internacional" else "")
    return "international", display, country, OPEN_INTERNATIONAL_MAX_BRL, True


def _attach_country(city: str, country: str) -> str:
    if not country or country == "Brasil":
        return city
    m = re.match(r"^(.*?)\s*\((.+)\)\s*$", city)
    if m:
        if country.lower() in m.group(2).lower():
            return city
        return f"{m.group(1)} ({country}, {m.group(2)})"
    return f"{city} ({country})"


# -------------------- Funções utilitárias --------------------

def upcoming_months(n: int) -> list[str]:
    today = date.today()
    months = []
    y, m = today.year, today.month
    for _ in range(n):
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return months


def fmt_date(d: str) -> str:
    if not d:
        return "flexível"
    try:
        return date.fromisoformat(d).strftime("%d/%m/%Y")
    except ValueError:
        return d


def trip_nights(dep: str, ret: str) -> int | None:
    if not dep or not ret:
        return None
    try:
        return (date.fromisoformat(ret) - date.fromisoformat(dep)).days
    except ValueError:
        return None


def passes_filter(
    dep: str,
    nights: int | None,
    transfers,
    cfg: dict,
    quote_age_days: int | None = None,
) -> bool:
    if MAX_QUOTE_AGE_DAYS > 0 and quote_age_days is not None and quote_age_days > MAX_QUOTE_AGE_DAYS:
        return False
    if cfg.get("direct_only") and transfers is not None and transfers > 0:
        return False
    cap = cfg.get("max_nights")
    if cap is not None and nights is not None and nights > cap:
        return False
    if nights is not None and nights < 1:
        return False
    if not WEEKEND_ONLY:
        return True
    if nights is None or not (MIN_NIGHTS <= nights <= MAX_NIGHTS):
        return False
    try:
        return date.fromisoformat(dep).weekday() in DEP_DAYS
    except ValueError:
        return False


def airline_label(code: str) -> str:
    if not code or code == "?":
        return "Cia a confirmar"
    if len(code.strip()) > 3:
        return code.strip()
    return AIRLINE_NAMES.get(code.upper(), code.upper())


def baggage_hint(airline: str) -> str:
    if airline and airline.upper() in _ULTRA_LOW_COST_CARRIERS:
        return " · <i>~só mochila/mão?</i>"
    return ""


def stops_label(transfers) -> str:
    if transfers is None:
        return ""
    if transfers == 0:
        return " · direto"
    if transfers == 1:
        return " · 1 escala"
    return f" · {transfers} escalas"


def google_flights_url(origin: str, airport_or_city: str, dep: str, ret: str) -> str:
    if dep and ret:
        q = f"Flights from {origin} to {airport_or_city} on {dep} through {ret}"
    elif dep:
        q = f"Flights from {origin} to {airport_or_city} on {dep}"
    else:
        q = f"Flights from {origin} to {airport_or_city}"
    return f"https://www.google.com/travel/flights?q={quote_plus(q)}&curr={CURRENCY}&hl=pt-BR"


def skyscanner_url(origin: str, airport_or_city: str, dep: str, ret: str) -> str:
    def _yymmdd(iso: str) -> str:
        try:
            return date.fromisoformat(iso).strftime("%y%m%d")
        except ValueError:
            return ""
    o = origin.lower()
    d = airport_or_city.lower()
    d1 = _yymmdd(dep)
    d2 = _yymmdd(ret)
    if d1 and d2:
        return f"https://www.skyscanner.com.br/transporte/passagens-aereas/{o}/{d}/{d1}/{d2}/"
    if d1:
        return f"https://www.skyscanner.com.br/transporte/passagens-aereas/{o}/{d}/{d1}/"
    return f"https://www.skyscanner.com.br/transporte/passagens-aereas/{o}/{d}/"


def kayak_url(origin: str, airport_or_city: str, dep: str, ret: str) -> str:
    if dep and ret:
        return f"https://www.kayak.com.br/flights/{origin}-{airport_or_city}/{dep}/{ret}?sort=price_a"
    if dep:
        return f"https://www.kayak.com.br/flights/{origin}-{airport_or_city}/{dep}?sort=price_a"
    return f"https://www.kayak.com.br/flights/{origin}-{airport_or_city}?sort=price_a"


def _extract_time(iso_dt: str) -> str:
    """Extrai 'HH:MM' de '2027-05-12T00:15:00-03:00' se disponível."""
    if not iso_dt or "T" not in iso_dt:
        return ""
    m = re.search(r"T(\d{2}:\d{2})", iso_dt)
    return m.group(1) if m else ""


def _extract_quote_info(raw_link: str, found_at: str = "") -> tuple[str, int | None]:
    """Retorna (rótulo legível da cotação, idade em dias) a partir de found_at ou search_date."""
    q_date: date | None = None
    if found_at and len(found_at) >= 10:
        try:
            q_date = date.fromisoformat(found_at[:10])
        except ValueError:
            q_date = None
    if q_date is None and raw_link:
        m = re.search(r"search_date=(\d{2})(\d{2})(\d{4})", raw_link)
        if m:
            try:
                q_date = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                q_date = None
    if q_date is None:
        return "", None
    age = max(0, (date.today() - q_date).days)
    if age == 0:
        return "cotado hoje", 0
    if age == 1:
        return "cotado ontem", 1
    return f"cotado em {q_date.strftime('%d/%m')} ({age}d)", age


def season_note(code: str, tier_name: str) -> str:
    if code in _SEASON_PRECISE:
        return _SEASON_PRECISE[code]
    if tier_name == "domestic":
        return "Abr–Nov (menos chuva na maior parte do Brasil)"
    return "Abr–Jun & Set–Out (meia-estação costuma ser ótima)"


# -------------------- Consultas abertas na API Travelpayouts --------------------

def _api_get(url: str, params: dict, token: str, label: str) -> list[dict]:
    attempts = 0
    while True:
        attempts += 1
        try:
            r = requests.get(
                url,
                params=params,
                headers={"X-Access-Token": token},
                timeout=30,
            )
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "0")) or min(15, 3 * attempts)
                print(f"  ~ {label}: limite 429, aguardando {wait}s (tentativa {attempts})", file=sys.stderr)
                time.sleep(wait)
                if attempts < 5:
                    continue
                return []
            if r.status_code == 400:
                return []
            r.raise_for_status()
            return r.json().get("data", []) or []
        except Exception as e:  # noqa: BLE001
            print(f"  ! {label}: erro na API ({e})", file=sys.stderr)
            return []


def collect_open_radar(origin: str, token: str) -> dict[str, list[dict]]:
    """Coleta TODAS as ofertas abertas saindo de `origin` em ~8 chamadas rápidas."""
    by_dest: dict[str, list[dict]] = {}

    def ingest(items: list[dict], source: str) -> None:
        for item in items:
            raw_dest = (item.get("destination") or "").upper()
            dest = canonical_dest(raw_dest)
            if not dest or dest == origin:
                continue
            price = item.get("price") or item.get("value")
            if price is None:
                continue
            raw_dep = item.get("departure_at") or item.get("depart_date") or ""
            raw_ret = item.get("return_at") or item.get("return_date") or ""
            dep = raw_dep[:10]
            ret = raw_ret[:10]
            airport = (item.get("destination_airport") or dest).upper()
            raw_link = item.get("link", "")
            transfers = item.get("transfers")
            if transfers is None:
                transfers = item.get("number_of_changes")
            quote_label, quote_age = _extract_quote_info(raw_link, item.get("found_at") or "")
            by_dest.setdefault(dest, []).append({
                "price": int(round(price)),
                "airline": item.get("airline") or "?",
                "flight_number": str(item.get("flight_number") or "").strip(),
                "gate": (item.get("gate") or "").strip(),
                "quote_date": quote_label,
                "quote_age_days": quote_age,
                "departure_at": dep,
                "return_at": ret,
                "dep_time": _extract_time(raw_dep),
                "ret_time": _extract_time(raw_ret),
                "nights": trip_nights(dep, ret),
                "transfers": transfers,
                "airport": airport,
                "link": (AVIASALES_BASE + raw_link) if raw_link else None,
                "source": source,
            })

    base_v3 = {
        "origin": origin,
        "currency": CURRENCY_API,
        "one_way": "false",
        "sorting": "price",
        "token": token,
    }
    if MARKET:
        base_v3["market"] = MARKET

    # 1. Visão global: 1 menor tarifa por destino (máxima amplitude de cidades)
    items_unique = _api_get(API_V3, {**base_v3, "unique": "true", "limit": 200}, token, f"{origin}->ALL unique")
    ingest(items_unique, "v3-unique")
    time.sleep(_pacing_seconds)

    # 2. Visão multi-datas global: várias durações/datas para cada cidade popular
    items_multi = _api_get(API_V3, {**base_v3, "unique": "false", "limit": 1000}, token, f"{origin}->ALL multi")
    ingest(items_multi, "v3-multi")
    time.sleep(_pacing_seconds)

    # 3. Varredura mensal aberta (pega datas curtas em cada mês específico)
    for ym in upcoming_months(SCAN_MONTHS):
        items_ym = _api_get(
            API_V3,
            {**base_v3, "departure_at": ym, "unique": "false", "limit": 300},
            token,
            f"{origin}->ALL {ym}",
        )
        ingest(items_ym, f"v3-{ym}")
        time.sleep(_pacing_seconds)

    # 4. Complemento v2/latest (às vezes traz destinos extras recém-pesquisados)
    items_v2 = _api_get(
        API_V2_LATEST,
        {
            "origin": origin,
            "currency": CURRENCY_API,
            "one_way": "false",
            "period_type": "year",
            "limit": 1000,
            "sorting": "price",
            "token": token,
        },
        token,
        f"{origin}->ALL v2-latest",
    )
    ingest(items_v2, "v2-latest")
    time.sleep(_pacing_seconds)

    # 4B. Complemento v1/prices/cheap (traz destinos adicionais do Brasil/mundo como FLN, MAO, PMW/Jalapão, BOG)
    try:
        r_cheap = requests.get(
            API_V1_CHEAP,
            params={"origin": origin, "currency": CURRENCY, "token": token},
            headers={"X-Access-Token": token},
            timeout=20,
        )
        if r_cheap.status_code == 200:
            cheap_data = r_cheap.json().get("data") or {}
            if isinstance(cheap_data, dict):
                for dest_code, variants in cheap_data.items():
                    if not isinstance(variants, dict):
                        continue
                    for transfers_key, item in variants.items():
                        if not isinstance(item, dict):
                            continue
                        price = item.get("price")
                        if price is None:
                            continue
                        raw_dep = item.get("departure_at") or ""
                        raw_ret = item.get("return_at") or ""
                        dep, ret = raw_dep[:10], raw_ret[:10]
                        c_dest = canonical_dest(dest_code)
                        if not c_dest or c_dest == origin:
                            continue
                        try:
                            tr = int(transfers_key)
                        except ValueError:
                            tr = None
                        by_dest.setdefault(c_dest, []).append({
                            "price": int(round(price)),
                            "airline": item.get("airline") or "?",
                            "flight_number": str(item.get("flight_number") or "").strip(),
                            "gate": "Aviasales",
                            "quote_date": "tarifa recente",
                            "quote_age_days": 0,
                            "departure_at": dep,
                            "return_at": ret,
                            "dep_time": _extract_time(raw_dep),
                            "ret_time": _extract_time(raw_ret),
                            "nights": trip_nights(dep, ret),
                            "transfers": tr,
                            "airport": dest_code.upper(),
                            "link": None,
                            "source": "v1-cheap",
                        })
    except Exception as e:  # noqa: BLE001
        print(f"  ! {origin}->ALL v1-cheap: erro ({e})", file=sys.stderr)
    time.sleep(_pacing_seconds)

    # 5. Consulta dedicada para destinos prioritários + FOCUS/WATCHLIST que faltaram na busca aberta
    priority_pool = set(PRIORITY_DESTINATIONS) if not FOCUS else set()
    extra_targets = (priority_pool | FOCUS | set(WATCHLIST)) - set(by_dest.keys())
    if extra_targets:
        print(f"  [busca dedicada] consultando {len(extra_targets)} destino(s) prioritário(s) extra(s)...")
    for dest in sorted(extra_targets):
        items_d = _api_get(
            API_V3,
            {**base_v3, "destination": dest, "unique": "false", "limit": 20},
            token,
            f"{origin}->{dest} dedicado",
        )
        ingest(items_d, "v3-direct")
        time.sleep(_pacing_seconds)

    return by_dest


def collect_google_explore(
    origin: str,
    by_dest: dict[str, list[dict]],
    history: dict,
    today_iso: str,
    serpapi_key: str,
) -> int:
    """Usa SerpAPI Google Travel Explore (2 créditos/dia, com cache diário) para descobrir
    ~150 destinos REAIS AO VIVO saindo de Salvador no Mundo todo e na América do Sul/Brasil!"""
    if not ENABLE_GOOGLE_EXPLORE or not serpapi_key:
        return 0

    ym = today_iso[:7]
    usage = history.setdefault("_serpapi_usage", {})
    used_month = int(usage.get(ym, 0))
    explore_cache = history.setdefault("_explore_cache", {})
    # Limpa caches de dias anteriores para manter price_history.json leve
    for k in list(explore_cache.keys()):
        if not k.startswith(f"{today_iso}|"):
            explore_cache.pop(k, None)

    scopes = [
        ("world", None),            # Mundo inteiro (~90 destinos ao vivo)
        ("south_america", "/m/06n3y"),  # Brasil + América do Sul + Caribe Sul (~85 destinos ao vivo)
    ]
    added = 0

    for scope_name, area_id in scopes:
        cache_key = f"{today_iso}|{origin}|{scope_name}"
        cached_list = explore_cache.get(cache_key)

        if cached_list is None:
            if used_month >= SERPAPI_MONTHLY_BUDGET:
                print(
                    f"  [explore] cota mensal segura atingida ({used_month}/{SERPAPI_MONTHLY_BUDGET}); pulando {scope_name}.",
                    file=sys.stderr,
                )
                continue
            params = {
                "engine": "google_travel_explore",
                "departure_id": origin,
                "currency": CURRENCY,
                "hl": "pt",
                "gl": "br",
                "type": "1",
                "api_key": serpapi_key,
            }
            if area_id:
                params["arrival_area_id"] = area_id
            try:
                r = requests.get("https://serpapi.com/search.json", params=params, timeout=30)
                if r.status_code != 200:
                    print(f"  ! [explore] {origin} ({scope_name}): HTTP {r.status_code}", file=sys.stderr)
                    continue
                used_month += 1
                usage[ym] = used_month
                raw_dests = r.json().get("destinations") or []
                cached_list = []
                for x in raw_dests:
                    price = x.get("flight_price")
                    ap = ((x.get("destination_airport") or {}).get("code") or "").upper()
                    if not ap or not isinstance(price, (int, float)):
                        continue
                    cached_list.append({
                        "airport": ap,
                        "name": (x.get("name") or "").strip(),
                        "country": (x.get("country") or "").strip(),
                        "price": int(round(price)),
                        "start_date": (x.get("start_date") or "")[:10],
                        "end_date": (x.get("end_date") or "")[:10],
                        "airline": (x.get("airline") or "").strip(),
                        "stops": x.get("number_of_stops"),
                    })
                explore_cache[cache_key] = cached_list
                print(f"  [google explore] {origin} ({scope_name}): {len(cached_list)} destinos AO VIVO (crédito {used_month}/{SERPAPI_MONTHLY_BUDGET})")
            except Exception as e:  # noqa: BLE001
                print(f"  ! [explore] {origin} ({scope_name}): erro ({e})", file=sys.stderr)
                continue
        else:
            print(f"  [google explore] {origin} ({scope_name}): {len(cached_list)} destinos do cache de hoje (0 créditos)")

        for x in cached_list or []:
            ap = x["airport"]
            dest = canonical_dest(ap)
            if not dest or dest == origin:
                continue
            dep, ret = x["start_date"], x["end_date"]
            by_dest.setdefault(dest, []).append({
                "price": x["price"],
                "airline": x["airline"] or "?",
                "flight_number": "",
                "gate": "Google Flights",
                "quote_date": "ao vivo hoje",
                "quote_age_days": 0,
                "departure_at": dep,
                "return_at": ret,
                "dep_time": "",
                "ret_time": "",
                "nights": trip_nights(dep, ret),
                "transfers": x["stops"],
                "airport": ap,
                "link": None,
                "source": "google-explore",
                "live_verified": True,
                "explore_name": x["name"],
                "explore_country": x["country"],
            })
            added += 1
    return added


def pick_best_offer(offers: list[dict], cfg: dict) -> dict | None:
    def richness(o: dict) -> int:
        return (
            int(bool(o.get("live_verified"))) * 4
            + int(bool(o.get("dep_time"))) * 2
            + int(bool(o.get("gate")))
            + int(bool(o.get("link")))
        )

    valid = [
        o for o in offers
        if passes_filter(o["departure_at"], o["nights"], o["transfers"], cfg, o.get("quote_age_days"))
    ]
    if not valid:
        return None
    # Prefere ofertas AO VIVO do Google Flights Explore quando disponíveis e competitivas
    live_valid = [o for o in valid if o.get("source") == "google-explore"]
    best_live = min(live_valid, key=lambda o: o["price"], default=None)
    v3_valid = [o for o in valid if o.get("source") not in ("v2-latest", "google-explore")]
    best_v3 = min(v3_valid, key=lambda o: (o["price"], -richness(o)), default=None)
    best_all = min(valid, key=lambda o: (o["price"], -richness(o)))

    if best_live and best_live["price"] <= best_all["price"] * 1.12:
        return best_live
    if best_v3 and best_all["price"] >= best_v3["price"] * 0.97:
        return best_v3
    return best_all


# -------------------- Histórico --------------------

def load_history() -> dict:
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                return {}
    return {}


def save_history(history: dict) -> None:
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)


def rolling_avg(prices: list[dict]) -> float | None:
    if len(prices) < 3:
        return None
    recent = prices[-ROLLING_WINDOW_DAYS:]
    return mean(p["price"] for p in recent)


# -------------------- Telegram --------------------

def _post_telegram(text: str, bot_token: str, chat_id: str) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    r = requests.post(url, json=payload, timeout=30)
    if not r.ok:
        print(f"Erro no Telegram {r.status_code}: {r.text}", file=sys.stderr)
        r.raise_for_status()


def send_telegram(text: str, bot_token: str, chat_id: str, dry_run: bool = False) -> None:
    chat_ids = [c.strip() for c in (chat_id or "").split(",") if c.strip()]
    if dry_run:
        print(f"\n[DRY-RUN] Mensagem ({len(text)} chars) -> {', '.join(chat_ids) or 'local'}:\n{text}\n")
        return
    if env_bool("MUTE", False):
        print(f"[silenciado] Enviaria {len(text)} chars ao Telegram.")
        return

    LIMIT = 3500
    if len(text) <= LIMIT:
        chunks = [text]
    else:
        lines = text.split("\n")
        chunks = []
        chunk: list[str] = []
        size = 0
        for line in lines:
            if size + len(line) + 1 > LIMIT and chunk:
                chunks.append("\n".join(chunk))
                chunk = []
                size = 0
            chunk.append(line)
            size += len(line) + 1
        if chunk:
            chunks.append("\n".join(chunk))

    total = len(chunks)
    for cid in chat_ids:
        for i, c in enumerate(chunks, 1):
            suffix = f"\n\n<i>(parte {i}/{total})</i>" if total > 1 else ""
            _post_telegram(c + suffix, bot_token, cid)
            time.sleep(0.5)


def fmt_deal(d: dict) -> str:
    origin = d["origin"]
    dest = d["dest"]
    airport = d.get("airport") or dest
    route_code = f"{origin}↔{airport}" if airport != dest else f"{origin}↔{dest}"
    city = d["city"]
    price = d["price"]
    target = d["target"]
    dep = d["departure_at"] or ""
    ret = d["return_at"] or ""
    dep_time = d.get("dep_time") or ""
    ret_time = d.get("ret_time") or ""
    air = airline_label(d["airline"])
    flight_num = d.get("flight_number") or ""
    air_str = f"{air} {d['airline'].upper()}{flight_num}" if (flight_num and d["airline"] != "?") else air

    dep_str = f"{fmt_date(dep)} ({dep_time})" if dep_time else fmt_date(dep)
    ret_str = f"{fmt_date(ret)} ({ret_time})" if (ret and ret_time) else fmt_date(ret)
    when = f"{dep_str} → {ret_str}" if ret else dep_str
    nights = d.get("nights")
    if nights:
        when += f" · {nights} noite{'s' if nights != 1 else ''}"

    tag = ""
    if price <= ULTRA_CHEAP_BRL:
        tag += " ⚡ SUPER BARATO"
    if d.get("all_time_low"):
        lo = d.get("prev_lo")
        tag += " 🏆 recorde" + (f" (antes {fmt_price(lo)})" if lo else "")
    if d["below_target"]:
        tag += f" (alvo {fmt_price(target)})"
    if d["big_drop"] and d.get("avg"):
        tag += f" ↓ média {fmt_price(d['avg'])}"
    if d.get("is_discovery"):
        tag += " ✨"

    g_url = d.get("google_link") or google_flights_url(origin, airport, dep, ret)
    s_url = d.get("skyscanner_link") or skyscanner_url(origin, airport, dep, ret)
    k_url = d.get("kayak_link") or kayak_url(origin, airport, dep, ret)
    links = [
        f'<a href="{g_url}">Google Flights</a>',
        f'<a href="{s_url}">Skyscanner</a>',
        f'<a href="{k_url}">Kayak</a>',
    ]
    if d.get("link"):
        links.append(f'<a href="{d["link"]}">Aviasales</a>')

    meta_parts = []
    if d.get("live_verified"):
        live_tag = "✅ Confirmado AO VIVO (Google Flights)"
        if d.get("cache_price") and d["cache_price"] != price:
            live_tag += f" · cache era {fmt_price(d['cache_price'])}"
        meta_parts.append(live_tag)
    else:
        if d.get("gate"):
            meta_parts.append(f"via {d['gate']}")
        if d.get("quote_date"):
            meta_parts.append(d["quote_date"])
    source_line = f"\n   🏷 {' · '.join(meta_parts)}" if meta_parts else ""

    line = (
        f"<b>{city}</b> ({route_code}) · <b>{fmt_price(price)}</b>{tag}\n"
        f"   📅 {when}\n"
        f"   ✈️ {air_str}{stops_label(d.get('transfers'))}{baggage_hint(d['airline'])}{source_line}\n"
        f"   🔗 {' | '.join(links)}\n"
        f"   🌤 melhor época: {season_note(dest, d['tier'])}"
    )
    return line


def build_digest(deals: list[dict], header: str) -> str | None:
    firing = [d for d in deals if d.get("is_deal") or d.get("is_showcase")]
    if not firing:
        return None

    real_deals = [d for d in firing if d.get("is_deal")]

    ultra = sorted(
        [d for d in real_deals if d["price"] <= ULTRA_CHEAP_BRL],
        key=lambda d: d["price"],
    )
    ultra_keys = {(d["origin"], d["dest"]) for d in ultra}

    lows = sorted(
        [d for d in real_deals if d.get("all_time_low") and (d["origin"], d["dest"]) not in ultra_keys],
        key=lambda d: d["score"],
        reverse=True,
    )
    low_keys = ultra_keys | {(d["origin"], d["dest"]) for d in lows}

    big = sorted(
        [d for d in real_deals if d["big_drop"] and (d["origin"], d["dest"]) not in low_keys],
        key=lambda d: d["score"],
        reverse=True,
    )
    big_keys = low_keys | {(d["origin"], d["dest"]) for d in big}

    cheap = sorted(
        [d for d in real_deals if d["below_target"] and (d["origin"], d["dest"]) not in big_keys],
        key=lambda d: d["score"],
        reverse=True,
    )
    cheap_keys = big_keys | {(d["origin"], d["dest"]) for d in cheap}

    showcase = sorted(
        [d for d in firing if d.get("is_showcase") and (d["origin"], d["dest"]) not in cheap_keys],
        key=lambda d: d["price"],
    )

    # Limita a quantidade máxima por mensagem mantendo as melhores ofertas no topo
    remaining = MAX_DEALS_PER_DIGEST
    ultra = ultra[:remaining]
    remaining -= len(ultra)
    lows = lows[:max(0, remaining)]
    remaining -= len(lows)
    big = big[:max(0, remaining)]
    remaining -= len(big)
    cheap = cheap[:max(0, remaining)]
    remaining -= len(cheap)
    showcase = showcase[:max(0, remaining)]
    hidden_count = len(firing) - (len(ultra) + len(lows) + len(big) + len(cheap) + len(showcase))

    lines = [header, ""]
    if ultra:
        lines.append(f"⚡ <b>Achados relâmpago (até {fmt_price(ULTRA_CHEAP_BRL)})</b>")
        lines.append("")
        lines += ["\n".join([fmt_deal(d), "", "<code>──────────</code>", ""]) for d in ultra]
    if lows:
        lines.append("🏆 <b>Menor preço histórico</b>")
        lines.append("")
        lines += ["\n".join([fmt_deal(d), "", "<code>──────────</code>", ""]) for d in lows]
    if big:
        lines.append("🔥 <b>Queda forte vs média recente</b>")
        lines.append("")
        lines += ["\n".join([fmt_deal(d), "", "<code>──────────</code>", ""]) for d in big]
    if cheap:
        lines.append("✅ <b>Abaixo do preço-alvo</b>")
        lines.append("")
        lines += ["\n".join([fmt_deal(d), "", "<code>──────────</code>", ""]) for d in cheap]
    if showcase:
        lines.append("🧭 <b>Vitrine do dia (destinos variados)</b>")
        lines.append("")
        lines += ["\n".join([fmt_deal(d), "", "<code>──────────</code>", ""]) for d in showcase]

    if hidden_count > 0:
        lines.append(f"<i>+ {hidden_count} outra(s) oferta(s) no painel completo.</i>")

    shown = ultra + lows + big + cheap + showcase
    if any((d["airline"] or "").upper() in _ULTRA_LOW_COST_CARRIERS for d in shown):
        lines.append(
            "<i>~só mochila/mão? = companhia ultra low-cost. "
            "Confirme a bagagem antes de comprar.</i>"
        )
    return "\n".join(lines).strip()


def build_watchlist_digest(all_deals: list[dict], today: str) -> str | None:
    if not WATCHLIST:
        return None
    by_code: dict[str, dict] = {}
    for d in all_deals:
        code = d["dest"]
        if code in WATCHLIST and (code not in by_code or d["price"] < by_code[code]["price"]):
            by_code[code] = d

    lines = [f"<b>👀 Acompanhando (Watchlist) — {fmt_date(today)}</b>", ""]
    for code in WATCHLIST:
        d = by_code.get(code)
        if not d:
            lines.append(f"<b>{code}</b>: sem tarifa disponível no cache hoje")
            lines += ["", "<code>──────────</code>", ""]
            continue
        trend = ""
        if d.get("avg"):
            if d["price"] <= d["avg"] * 0.95:
                trend = f" ↘ (média {fmt_price(d['avg'])})"
            elif d["price"] >= d["avg"] * 1.05:
                trend = f" ↗ (média {fmt_price(d['avg'])})"
            else:
                trend = f" → (média {fmt_price(d['avg'])})"
        flag = " 🎯 <b>OFERTA!</b>" if d["is_deal"] else ""
        lo_str = f" · mín {fmt_price(d['prev_lo'])}" if d.get("prev_lo") else ""
        dep, ret = d["departure_at"], d["return_at"]
        when = f"{fmt_date(dep)} → {fmt_date(ret)}" if ret else fmt_date(dep)
        if d.get("nights"):
            when += f" ({d['nights']} noites)"
        links = [f'<a href="{d["google_link"]}">Google Flights</a>']
        if d.get("link"):
            links.append(f'<a href="{d["link"]}">Aviasales</a>')
        lines.append(
            f"<b>{d['city']}</b> ({d['origin']}↔{d.get('airport', code)}) · <b>{fmt_price(d['price'])}</b>{trend}"
            f" (alvo {fmt_price(d['target'])}){flag}{lo_str}\n"
            f"   📅 {when} · {airline_label(d['airline'])}{stops_label(d.get('transfers'))}\n"
            f"   🔗 {' | '.join(links)}"
        )
        lines += ["", "<code>──────────</code>", ""]
    return "\n".join(lines).strip()


def write_site_data(domestic_deals: list[dict], international_deals: list[dict], origins_list: list[str]) -> None:
    def clean(dl: list[dict]) -> list[dict]:
        return [
            {
                "tier": d["tier"],
                "city": d["city"],
                "country": d["country"],
                "origin": d["origin"],
                "dest": d["dest"],
                "airport": d.get("airport", d["dest"]),
                "price": d["price"],
                "target": d["target"],
                "avg": round(d["avg"]) if d.get("avg") is not None else None,
                "prev_lo": round(d["prev_lo"]) if d.get("prev_lo") is not None else None,
                "airline": d["airline"],
                "flight_number": d.get("flight_number", ""),
                "gate": d.get("gate", ""),
                "quote_date": d.get("quote_date", ""),
                "departure_at": d["departure_at"],
                "return_at": d["return_at"],
                "dep_time": d.get("dep_time", ""),
                "ret_time": d.get("ret_time", ""),
                "nights": d.get("nights"),
                "transfers": d.get("transfers"),
                "link": d.get("link") or d.get("google_link"),
                "google_link": d.get("google_link"),
                "skyscanner_link": d.get("skyscanner_link"),
                "kayak_link": d.get("kayak_link"),
                "is_deal": d["is_deal"],
                "is_discovery": d["is_discovery"],
                "below_target": d["below_target"],
                "big_drop": d["big_drop"],
                "all_time_low": d["all_time_low"],
                "cabin": d["cabin"],
                "score": d["score"],
            }
            for d in sorted(dl, key=lambda x: x["price"])
        ]

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "currency": CURRENCY,
        "origins": origins_list,
        "counts": {
            "domestic": len(domestic_deals),
            "international": len(international_deals),
        },
        "domestic": clean(domestic_deals),
        "international": clean(international_deals),
    }
    with open("deals.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1, ensure_ascii=False)
    print(f"Salvo deals.json: {len(domestic_deals)} nacionais + {len(international_deals)} internacionais")


# -------------------- Upgrade 2: Feed RSS Melhores Destinos --------------------

_FLIGHT_PROMO_KEYWORDS = (
    "passagen", "voo", "voos", "aérea", "aerea", "ida e volta", "tarifa",
    "milhas", "azul", "gol ", "latam", "tap ", "qatar", "emirates", "iberia",
    "air europa", "copa", "american", "sky ", "jetsmart", "aerolíneas",
)
_NON_FLIGHT_EXCLUSIONS = (
    "hoteis.com", "hotéis.com", "booking.com", "hospedagen", "diárias",
    "rentcars", "alugue um carro", "aluguel de carro", "beto carrero",
    "mala de bordo", "seguro viagem", "cartão de crédito", "conta global",
    "parques e restaurantes", "atrações", "ingressos",
)
_OTHER_CITY_ONLY_PATTERNS = (
    "saindo de são paulo", "saindo do rio", "saindo de bh", "saindo de belo horizonte",
    "saindo de curitiba", "saindo de brasília", "saindo de porto alegre",
    "saindo de recife", "saindo de fortaleza", "saindo de campinas",
    "saindo de florianópolis", "saindo de manaus", "saindo de belém",
    "de são paulo para", "do rio para", "de bh para", "de curitiba para",
)
_SALVADOR_HIGHLIGHT_KEYWORDS = ("salvador", "(ssa)", " ssa", "bahia", "nordeste")


def _strip_html(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()


def fetch_melhores_destinos_promos(history: dict, today_iso: str) -> list[dict]:
    """Lê o feed oficial /promocao/feed do Melhores Destinos e filtra promos de voos."""
    if not ENABLE_MD_RSS:
        return []
    seen = set(history.get("_rss_seen", []))
    today_dt = date.fromisoformat(today_iso)
    promos: list[dict] = []

    try:
        r = requests.get(MD_RSS_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        if r.status_code != 200:
            print(f"  ! RSS Melhores Destinos retornou {r.status_code}", file=sys.stderr)
            return []
        root = ET.fromstring(r.content)
    except Exception as e:  # noqa: BLE001
        print(f"  ! erro ao ler RSS Melhores Destinos ({e})", file=sys.stderr)
        return []

    for it in root.findall(".//item")[:40]:
        title = _strip_html(it.findtext("title") or "")
        link = (it.findtext("link") or "").strip()
        desc = _strip_html(it.findtext("description") or "")
        pub_raw = (it.findtext("pubDate") or "").strip()
        if not title or not link or link in seen:
            continue

        pub_label = ""
        if pub_raw:
            try:
                pub_date = parsedate_to_datetime(pub_raw).date()
                age = (today_dt - pub_date).days
                if age > MD_RSS_MAX_AGE_DAYS:
                    continue
                pub_label = pub_date.strftime("%d/%m")
            except Exception:  # noqa: BLE001
                pass

        low_title = title.lower()
        low_all = f"{low_title} {desc.lower()}"

        # Só promoções de passagens aéreas (descarta hotéis, carros, malas, parques)
        if any(ex in low_title for ex in _NON_FLIGHT_EXCLUSIONS):
            continue
        if not any(kw in low_all for kw in _FLIGHT_PROMO_KEYWORDS):
            continue

        mentions_ssa = any(k in low_all for k in _SALVADOR_HIGHLIGHT_KEYWORDS)
        # Se o título restringe explicitamente a outra capital sem citar Salvador/Nordeste, pula
        if not mentions_ssa and any(p in low_title for p in _OTHER_CITY_ONLY_PATTERNS):
            continue

        promos.append({
            "title": title,
            "link": link,
            "pub": pub_label,
            "mentions_ssa": mentions_ssa,
        })

    if promos:
        updated_seen = list(history.get("_rss_seen", [])) + [p["link"] for p in promos]
        history["_rss_seen"] = updated_seen[-200:]
    return promos


def build_rss_digest(promos: list[dict], today_disp: str) -> str | None:
    if not promos:
        return None
    lines = [
        f"<b>📰 Promoções de Voos (Melhores Destinos) — {today_disp}</b>",
        "<i>Ofertas verificadas em cias brasileiras/agências (abra o link e filtre saindo de Salvador)</i>",
        "",
    ]
    for p in promos[:10]:
        badge = "🎯 <b>Cita Salvador/NE!</b> · " if p["mentions_ssa"] else ""
        dt = f" ({p['pub']})" if p["pub"] else ""
        lines.append(f"• {badge}<a href=\"{p['link']}\">{html.escape(p['title'])}</a>{dt}")
    return "\n".join(lines).strip()


# -------------------- Upgrade 2B: Radar Livelo (tudo da Livelo) --------------------

def _classify_livelo(title: str, desc: str) -> str:
    txt = f"{title} {desc}".lower()
    if any(k in txt for k in ("transfer", "smiles", "tudoazul", "azul fidelidade",
                              "latam pass", "tap ", "iberia", "avios", "accor", "flying blue")):
        return "🔄 Transferência"
    if any(k in txt for k in ("clube livelo", "compra de pontos", "comprar pontos", "cpm", "milheiro")):
        return "💎 Pontos/Clube"
    if any(k in txt for k in ("passagen", "voo", "hotel", "hospedag", "resgate", "viagem", "aluguel de carro")):
        return "✈️ Viagens"
    return "🛍️ Parceiros"


def _title_fingerprint(title: str) -> str:
    """Normaliza palavras-chave do título para evitar enviar a mesma promo de 2 portais."""
    cleaned = re.sub(r"[^a-z0-9à-ú\s]", " ", title.lower())
    stop = {"para", "com", "dos", "das", "nos", "nas", "uma", "mais", "por", "ate", "até", "livelo", "pontos", "real"}
    words = [w for w in cleaned.split() if len(w) >= 4 and w not in stop]
    return " ".join(sorted(set(words))[:6])


def _is_similar_seen(fp: str, seen_fps: set[str]) -> bool:
    if not fp:
        return False
    w1 = set(fp.split())
    if len(w1) < 2:
        return fp in seen_fps
    for prev in seen_fps:
        w2 = set(prev.split())
        if len(w1 & w2) >= max(2, min(len(w1), len(w2)) - 1):
            return True
    return False


def fetch_livelo_promos(history: dict, today_iso: str, exclude_links: set[str] | None = None) -> list[dict]:
    """Monitora promoções da Livelo nos principais feeds brasileiros + Google News RSS."""
    if not ENABLE_LIVELO_RSS:
        return []
    seen = set(history.get("_livelo_seen", []))
    seen_fps = set(history.get("_livelo_seen_titles", []))
    excluded = exclude_links or set()
    today_dt = date.fromisoformat(today_iso)
    promos: list[dict] = []
    seen_this_run: set[str] = set()

    for source_name, feed_url in LIVELO_RSS_FEEDS:
        try:
            r = requests.get(feed_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if r.status_code != 200:
                continue
            root = ET.fromstring(r.content)
        except Exception as e:  # noqa: BLE001
            print(f"  ! erro ao ler feed Livelo ({source_name}): {e}", file=sys.stderr)
            continue

        for it in root.findall(".//item")[:40]:
            raw_title = _strip_html(it.findtext("title") or "")
            link = (it.findtext("link") or "").strip()
            desc = _strip_html(it.findtext("description") or "")
            pub_raw = (it.findtext("pubDate") or "").strip()
            if not raw_title or not link or link in seen or link in excluded or link in seen_this_run:
                continue

            # No Google News, separa "Título da notícia - Nome do Portal"
            display_source = source_name
            title = raw_title
            if source_name == "Google News":
                src_el = it.find("source")
                if src_el is not None and src_el.text:
                    display_source = src_el.text.strip()
                    suffix = f" - {display_source}"
                    if title.endswith(suffix):
                        title = title[: -len(suffix)].strip()
                elif " - " in title:
                    parts = title.rsplit(" - ", 1)
                    title, display_source = parts[0].strip(), parts[1].strip()

            if "livelo" not in f"{title} {desc}".lower():
                continue

            pub_label = ""
            if pub_raw:
                try:
                    pub_date = parsedate_to_datetime(pub_raw).date()
                    if (today_dt - pub_date).days > LIVELO_RSS_MAX_AGE_DAYS:
                        continue
                    pub_label = pub_date.strftime("%d/%m")
                except Exception:  # noqa: BLE001
                    pass

            fp = _title_fingerprint(title)
            if _is_similar_seen(fp, seen_fps):
                continue

            seen_this_run.add(link)
            seen_fps.add(fp)
            promos.append({
                "title": title,
                "link": link,
                "source": display_source,
                "pub": pub_label,
                "category": _classify_livelo(title, desc),
            })

    if promos:
        updated_seen = list(history.get("_livelo_seen", [])) + [p["link"] for p in promos]
        history["_livelo_seen"] = updated_seen[-300:]
        history["_livelo_seen_titles"] = list(seen_fps)[-200:]
    return promos


def build_livelo_digest(promos: list[dict], today_disp: str) -> str | None:
    if not promos:
        return None
    lines = [
        f"<b>💜 Radar Livelo — {today_disp}</b>",
        "<i>Transferências bonificadas, pontos/clube, viagens e lojas parceiras</i>",
        "",
    ]
    for p in promos[:12]:
        meta = f"{p['source']} · {p['pub']}" if p["pub"] else p["source"]
        lines.append(
            f"• <b>{p['category']}</b> · <a href=\"{p['link']}\">{html.escape(p['title'])}</a> "
            f"<i>({meta})</i>"
        )
    return "\n".join(lines).strip()


# -------------------- Upgrade 3: Validação AO VIVO Google Flights (SerpAPI) --------------------

def verify_deals_with_serpapi(deals: list[dict], history: dict, today_iso: str, serpapi_key: str) -> None:
    """Confirma os melhores achados AO VIVO no Google Flights via SerpAPI (respeitando cota grátis)."""
    if not serpapi_key:
        return
    ym = today_iso[:7]
    usage = history.setdefault("_serpapi_usage", {})
    used_month = int(usage.get(ym, 0))
    cache = history.setdefault("_serpapi_cache", {})
    # Limpa entradas antigas do cache (mantém só o dia de hoje)
    for k in list(cache.keys()):
        if not k.startswith(f"{today_iso}|"):
            cache.pop(k, None)

    candidates = sorted(
        [
            d for d in deals
            if d.get("is_deal") and not d.get("live_verified") and d.get("departure_at") and d.get("return_at")
        ],
        key=lambda d: d["score"],
        reverse=True,
    )
    checks_done = 0

    for d in candidates:
        if checks_done >= SERPAPI_MAX_CHECKS_PER_RUN:
            break
        airport = d.get("airport") or d["dest"]
        cache_key = f"{today_iso}|{d['origin']}|{airport}|{d['departure_at']}|{d['return_at']}"
        live = cache.get(cache_key)

        if live is None:
            if used_month >= SERPAPI_MONTHLY_BUDGET:
                print(
                    f"  [serpapi] cota mensal segura atingida ({used_month}/{SERPAPI_MONTHLY_BUDGET}); pulando validação ao vivo.",
                    file=sys.stderr,
                )
                break
            try:
                r = requests.get(
                    "https://serpapi.com/search.json",
                    params={
                        "engine": "google_flights",
                        "departure_id": d["origin"],
                        "arrival_id": airport,
                        "outbound_date": d["departure_at"],
                        "return_date": d["return_at"],
                        "currency": CURRENCY,
                        "hl": "pt",
                        "gl": "br",
                        "type": "1",
                        "api_key": serpapi_key,
                    },
                    timeout=30,
                )
                if r.status_code != 200:
                    print(f"  ! [serpapi] {d['origin']}->{airport}: HTTP {r.status_code}", file=sys.stderr)
                    continue
                payload = r.json()
                used_month += 1
                usage[ym] = used_month
                checks_done += 1

                flights = (payload.get("best_flights") or []) + (payload.get("other_flights") or [])
                priced = [f for f in flights if isinstance(f.get("price"), (int, float))]
                if not priced:
                    cache[cache_key] = {"found": False}
                    continue
                cheapest = min(priced, key=lambda f: f["price"])
                legs = cheapest.get("flights") or []
                first_leg = legs[0] if legs else {}
                dep_t = _extract_time(
                    (first_leg.get("departure_airport") or {}).get("time", "").replace(" ", "T")
                )
                live = {
                    "found": True,
                    "price": int(round(cheapest["price"])),
                    "airline": first_leg.get("airline") or "",
                    "flight_number": first_leg.get("flight_number") or "",
                    "dep_time": dep_t,
                    "transfers": max(0, len(legs) - 1) if legs else d.get("transfers"),
                }
                cache[cache_key] = live
            except Exception as e:  # noqa: BLE001
                print(f"  ! [serpapi] {d['origin']}->{airport}: erro ({e})", file=sys.stderr)
                continue

        if not live or not live.get("found"):
            continue

        old_price = d["price"]
        live_price = live["price"]
        d["cache_price"] = old_price
        d["price"] = live_price
        d["live_verified"] = True
        if live.get("dep_time"):
            d["dep_time"] = live["dep_time"]
        if live.get("transfers") is not None:
            d["transfers"] = live["transfers"]

        # Reavalia se continua sendo uma boa oferta no preço AO VIVO
        max_ok = d["target"] * (1 + SERPAPI_TOLERANCE_PCT)
        if SERPAPI_STRICT and live_price > max_ok and not d.get("big_drop"):
            d["is_deal"] = False
            d["below_target"] = False
            d["serpapi_rejected"] = True
            print(
                f"  [serpapi] {d['origin']}->{airport} descartado: cache era {fmt_price(old_price)}, "
                f"mas AO VIVO está {fmt_price(live_price)} (acima do alvo {fmt_price(d['target'])})"
            )
        else:
            d["below_target"] = live_price <= max_ok
            d["score"] = (d["target"] - live_price) / max(d["target"], 1)
            print(
                f"  [serpapi] {d['origin']}->{airport} CONFIRMADO AO VIVO: {fmt_price(live_price)} "
                f"(cache era {fmt_price(old_price)})"
            )


def filter_fresh_flight_alerts(deals: list[dict], history: dict) -> list[dict]:
    """Trava anti-repetição forte: não repete o MESMO destino por ALERT_COOLDOWN_HOURS (96h = 4 dias),
    mesmo se a data variar, a menos que o preço caia >= 10% abaixo do último envio."""
    if ALERT_COOLDOWN_HOURS <= 0:
        return deals
    now = datetime.now(timezone.utc)
    sent_map: dict = history.setdefault("_sent_deals", {})
    # Limpa registros antigos (>10 dias) para não inchar price_history.json
    for k in list(sent_map.keys()):
        try:
            old_ts = datetime.fromisoformat(sent_map[k]["ts"])
            if (now - old_ts).total_seconds() > 10 * 86400:
                sent_map.pop(k, None)
        except Exception:  # noqa: BLE001
            sent_map.pop(k, None)

    # Indexa último envio recente por (origin, dest)
    recent_by_dest: dict[tuple[str, str], tuple[float, int]] = {}
    for sig, meta in sent_map.items():
        try:
            age_h = (now - datetime.fromisoformat(meta["ts"])).total_seconds() / 3600
            if age_h >= ALERT_COOLDOWN_HOURS:
                continue
            parts = sig.split("-")
            if len(parts) >= 2:
                pair = (parts[0], canonical_dest(parts[1]))
                prev_price = int(meta.get("price", 0))
                if pair not in recent_by_dest or age_h < recent_by_dest[pair][0]:
                    recent_by_dest[pair] = (age_h, prev_price)
        except Exception:  # noqa: BLE001
            pass

    out = []
    for d in deals:
        if not d.get("is_deal"):
            out.append(d)
            continue
        pair = (d["origin"], canonical_dest(d["dest"]))
        prev = recent_by_dest.get(pair)
        if prev:
            age_h, prev_price = prev
            if prev_price > 0 and d["price"] >= prev_price * 0.90:
                print(
                    f"  [anti-repetição] {d['origin']}->{d['dest']} ({fmt_price(d['price'])}) "
                    f"já enviado há {age_h:.1f}h (por {fmt_price(prev_price)}) — pulando duplicata."
                )
                copy_d = dict(d)
                copy_d["is_deal"] = False
                copy_d["cooldown_blocked"] = True
                out.append(copy_d)
                continue
        out.append(d)
    return out


def mark_sent_flight_alerts(deals: list[dict], history: dict) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    sent_map: dict = history.setdefault("_sent_deals", {})
    rot_map: dict = history.setdefault("_rotation_sent", {})
    for d in deals:
        if not (d.get("is_deal") or d.get("is_showcase")):
            continue
        cdest = canonical_dest(d["dest"])
        sig = f"{d['origin']}-{cdest}-{d.get('departure_at','')}-{d.get('return_at','')}"
        sent_map[sig] = {"ts": now_iso, "price": d["price"]}
        rot_map[cdest] = now_iso


def apply_rotating_showcase(deals: list[dict], tier_name: str, history: dict, today_iso: str) -> list[dict]:
    """Completa CADA horário (08:00, 14:00, 18:00) com destinos 100% NOVOS que NÃO foram
    enviados nos últimos ROTATION_COOLDOWN_DAYS dias (5 dias!), priorizando tarifas AO VIVO."""
    if not ROTATING_SHOWCASE:
        return deals

    already_firing = [d for d in deals if d.get("is_deal")]
    slots = max(0, SHOWCASE_PER_TIER - len(already_firing))
    if slots == 0:
        return deals

    now = datetime.now(timezone.utc)
    rot_map: dict = history.get("_rotation_sent", {})
    sent_map: dict = history.get("_sent_deals", {})
    recently_sent_dests = set()
    for sig, meta in sent_map.items():
        try:
            if (now - datetime.fromisoformat(meta["ts"])).total_seconds() < ROTATION_COOLDOWN_DAYS * 86400:
                parts = sig.split("-")
                if len(parts) >= 2:
                    recently_sent_dests.add(canonical_dest(parts[1]))
        except Exception:  # noqa: BLE001
            pass

    max_price = SHOWCASE_MAX_DOMESTIC_BRL if tier_name == "domestic" else SHOWCASE_MAX_INTERNATIONAL_BRL
    priority_set = set(PRIORITY_DESTINATIONS)
    firing_dests = {canonical_dest(d["dest"]) for d in already_firing} | recently_sent_dests

    candidates = []
    for d in deals:
        cdest = canonical_dest(d["dest"])
        if (
            d.get("is_deal")
            or d.get("serpapi_rejected")
            or d.get("cooldown_blocked")
            or cdest in firing_dests
            or d["price"] > max_price
        ):
            continue
        last_ts = rot_map.get(cdest) or rot_map.get(d["dest"])
        if last_ts:
            try:
                if (now - datetime.fromisoformat(last_ts)).total_seconds() < ROTATION_COOLDOWN_DAYS * 86400:
                    continue
            except Exception:  # noqa: BLE001
                pass
        # Prioriza: 1) destinos AO VIVO do Google Explore, 2) destinos prioritários desejados, 3) melhor custo-benefício
        is_live = 0 if d.get("live_verified") else 1
        is_prio = 0 if cdest in priority_set else 1
        candidates.append((is_live, is_prio, d["price"] / max(d["target"], 1), d["price"], d))

    candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    chosen_dests = {c[4]["dest"] for c in candidates[:slots]}
    if not chosen_dests:
        return deals

    out = []
    for d in deals:
        if d["dest"] in chosen_dests:
            copy_d = dict(d)
            copy_d["is_showcase"] = True
            out.append(copy_d)
        else:
            out.append(d)
    return out


def _mode_label() -> str:
    if not WEEKEND_ONLY:
        return " (ida e volta)"
    dep_str = "qualquer dia" if DEP_DAYS == set(range(7)) else "/".join(_DAY_LABELS_PT[d] for d in sorted(DEP_DAYS))
    len_str = f"{MIN_NIGHTS} noites" if MIN_NIGHTS == MAX_NIGHTS else f"{MIN_NIGHTS}-{MAX_NIGHTS} noites"
    return f" · {len_str}, saída {dep_str}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Radar de Voos Salvador (SSA) para Telegram")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Roda o radar e imprime no terminal sem enviar ao Telegram e sem salvar arquivos",
    )
    args = parser.parse_args(argv)
    dry_run = args.dry_run or env_bool("DRY_RUN", False)

    token = os.environ.get("TRAVELPAYOUTS_TOKEN", "").strip()
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    serpapi_key = os.environ.get("SERPAPI_KEY", "").strip()

    if not token:
        print("ERRO: defina TRAVELPAYOUTS_TOKEN.", file=sys.stderr)
        return 1
    if not dry_run and (not bot_token or not chat_id):
        print("ERRO: defina TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID (ou use --dry-run).", file=sys.stderr)
        return 1

    brt = timezone(timedelta(hours=-3))
    today = datetime.now(brt).strftime("%Y-%m-%d")
    today_disp = fmt_date(today)
    history = load_history()
    catalog = load_city_catalog()

    print(f"=== Radar Aberto {', '.join(ORIGINS)} ({CURRENCY}) — {today_disp} ===")

    domestic_deals: list[dict] = []
    international_deals: list[dict] = []

    for origin in ORIGINS:
        by_dest = collect_open_radar(origin, token)
        explore_added = collect_google_explore(origin, by_dest, history, today, serpapi_key)
        print(
            f"  [radar aberto] {origin}: {len(by_dest)} destinos únicos "
            f"(Travelpayouts + {explore_added} ofertas Google Explore AO VIVO)"
        )

        for dest, offers in sorted(by_dest.items()):
            if FOCUS and dest not in FOCUS:
                continue
            tier_name, city, country, target, is_discovery = resolve_destination_info(dest, catalog)
            cfg = DOMESTIC if tier_name == "domestic" else INTERNATIONAL
            best = pick_best_offer(offers, cfg)
            if best is None:
                continue
            # Se era um destino surpresa do Google Explore sem nome no catálogo, usa o nome oficial do Google!
            if is_discovery and best.get("explore_name"):
                ex_country = best.get("explore_country") or country
                if ex_country.lower() in ("brasil", "brazil"):
                    tier_name, city, country = "domestic", best["explore_name"], "Brasil"
                    target = OPEN_DOMESTIC_MAX_BRL
                else:
                    country = ex_country or country
                    city = _attach_country(best["explore_name"], country if country != "Internacional" else "")

            key = f"{origin}-{dest}-{cfg['trip_type']}"
            price = best["price"]
            entry = history.get(key, {})
            if isinstance(entry, list):
                entry = {"series": entry, "lo": None}
            series = entry.get("series", [])
            prev_lo = entry.get("lo")

            avg = rolling_avg(series)
            below_target = price <= target * (1 - TARGET_MARGIN_PCT)
            big_drop = avg is not None and price <= avg * (1 - ROLLING_DROP_PCT)
            all_time_low = prev_lo is not None and len(series) >= 3 and price < prev_lo
            is_deal = below_target or big_drop or all_time_low

            print(
                f"  [{tier_name[:3]}] {origin}->{dest} ({best['airport']}) {city}: {fmt_price(price)}"
                f" | alvo {fmt_price(target)}"
                f" | média {fmt_price(avg) if avg else 'n/d'}"
                f" | {'ACHADO!' if is_deal else '-'}"
            )

            # Atualiza histórico (evita duplicar o mesmo dia se rodar 2x/dia, mantendo o menor preço do dia)
            if series and series[-1].get("date") == today:
                series[-1]["price"] = min(series[-1]["price"], price)
            else:
                series.append({"date": today, "price": price})
            new_lo = price if prev_lo is None else min(prev_lo, price)
            history[key] = {
                "series": series[-(ROLLING_WINDOW_DAYS * 2):],
                "lo": new_lo,
            }

            dep, ret = best["departure_at"], best["return_at"]
            record = {
                "is_deal": is_deal,
                "is_discovery": is_discovery,
                "tier": tier_name,
                "origin": origin,
                "dest": dest,
                "airport": best["airport"],
                "city": city,
                "country": country,
                "price": price,
                "target": target,
                "avg": avg,
                "prev_lo": prev_lo,
                "airline": best["airline"],
                "flight_number": best.get("flight_number", ""),
                "gate": best.get("gate", ""),
                "quote_date": best.get("quote_date", ""),
                "departure_at": dep,
                "return_at": ret,
                "dep_time": best.get("dep_time", ""),
                "ret_time": best.get("ret_time", ""),
                "nights": best["nights"],
                "transfers": best["transfers"],
                "link": best["link"],
                "google_link": google_flights_url(origin, best["airport"], dep, ret),
                "skyscanner_link": skyscanner_url(origin, best["airport"], dep, ret),
                "kayak_link": kayak_url(origin, best["airport"], dep, ret),
                "below_target": below_target,
                "big_drop": big_drop,
                "all_time_low": all_time_low,
                "live_verified": bool(best.get("live_verified", False)),
                "cabin": (best["airline"] or "").upper() in _ULTRA_LOW_COST_CARRIERS,
                "score": (target - price) / max(target, 1),
            }
            if tier_name == "domestic":
                domestic_deals.append(record)
            else:
                international_deals.append(record)

    total_found = len(domestic_deals) + len(international_deals)

    # Upgrade 3: Validação AO VIVO no Google Flights (se SERPAPI_KEY estiver configurada)
    if serpapi_key and total_found > 0:
        verify_deals_with_serpapi(domestic_deals + international_deals, history, today, serpapi_key)

    # Upgrade 2: Promoções recentes do Melhores Destinos (RSS oficial)
    md_promos = fetch_melhores_destinos_promos(history, today)
    if md_promos:
        print(f"  [rss] Melhores Destinos: {len(md_promos)} nova(s) promoção(ões) de voo encontrada(s)")

    # Upgrade 2B: Promoções da Livelo (transferências, pontos/clube, viagens e parceiros)
    livelo_promos = fetch_livelo_promos(history, today, exclude_links={p["link"] for p in md_promos})
    if livelo_promos:
        print(f"  [livelo] {len(livelo_promos)} nova(s) promoção(ões) Livelo encontrada(s)")

    if total_found == 0 and not md_promos and not livelo_promos:
        print(
            "! Nenhuma rota retornou tarifa válida — API pode estar instável ou filtros muito restritos.",
            file=sys.stderr,
        )
        return 0

    # Aplica trava anti-repetição + Vitrine Rotativa (destinos variados 1x/dia, sem repetir por 3 dias)
    dom_to_send = apply_rotating_showcase(filter_fresh_flight_alerts(domestic_deals, history), "domestic", history, today)
    int_to_send = apply_rotating_showcase(filter_fresh_flight_alerts(international_deals, history), "international", history, today)

    mode = _mode_label()
    dash_line = f'\n📊 <a href="{DASHBOARD_URL}">Abrir painel completo</a>' if DASHBOARD_URL else ""

    dom_digest = build_digest(
        dom_to_send,
        f"<b>🇧🇷 Radar Brasil ({'/'.join(ORIGINS)}) — {today_disp}</b>{mode}{dash_line}",
    )
    int_digest = build_digest(
        int_to_send,
        f"<b>🌍 Radar Internacional ({'/'.join(ORIGINS)}) — {today_disp}</b>{mode}{dash_line}",
    )
    watch_digest = build_watchlist_digest(domestic_deals + international_deals, today)
    rss_digest = build_rss_digest(md_promos, today_disp)
    livelo_digest = build_livelo_digest(livelo_promos, today_disp)

    sent = 0
    if dom_digest:
        send_telegram(dom_digest, bot_token, chat_id, dry_run=dry_run)
        mark_sent_flight_alerts(dom_to_send, history)
        if any(d.get("is_showcase") for d in dom_to_send):
            history.setdefault("_showcase_last_date", {})["domestic"] = today
        sent += 1
    if int_digest:
        send_telegram(int_digest, bot_token, chat_id, dry_run=dry_run)
        mark_sent_flight_alerts(int_to_send, history)
        if any(d.get("is_showcase") for d in int_to_send):
            history.setdefault("_showcase_last_date", {})["international"] = today
        sent += 1
    if rss_digest:
        send_telegram(rss_digest, bot_token, chat_id, dry_run=dry_run)
        sent += 1
    if livelo_digest:
        send_telegram(livelo_digest, bot_token, chat_id, dry_run=dry_run)
        sent += 1
    if watch_digest:
        send_telegram(watch_digest, bot_token, chat_id, dry_run=dry_run)
        sent += 1

    if not dry_run:
        save_history(history)
        if total_found > 0:
            write_site_data(domestic_deals, international_deals, list(ORIGINS))

    heartbeat_on = env_bool("HEARTBEAT", False)
    if heartbeat_on and not dom_digest and not int_digest and not rss_digest and not livelo_digest:
        cheapest_dom = min(domestic_deals, key=lambda d: d["price"], default=None)
        cheapest_int = min(international_deals, key=lambda d: d["price"], default=None)
        extras = []
        if cheapest_dom:
            extras.append(f"• Menor no Brasil hoje: <b>{cheapest_dom['city']}</b> por {fmt_price(cheapest_dom['price'])}")
        if cheapest_int:
            extras.append(f"• Menor internacional hoje: <b>{cheapest_int['city']}</b> por {fmt_price(cheapest_int['price'])}")
        extra_txt = ("\n" + "\n".join(extras)) if extras else ""
        send_telegram(
            f"<b>✈️ Radar de Voos ({'/'.join(ORIGINS)}) — {today_disp}</b>\n"
            f"Varredura concluída ({total_found} destinos analisados), mas nenhuma tarifa bateu a meta hoje.{extra_txt}{dash_line}",
            bot_token,
            chat_id,
            dry_run=dry_run,
        )
        sent += 1

    print(
        f"Concluído: {sent} msg(s) | "
        f"{sum(1 for d in domestic_deals if d['is_deal'])} achados no Brasil ({len(domestic_deals)} rastreados) + "
        f"{sum(1 for d in international_deals if d['is_deal'])} internacionais ({len(international_deals)} rastreados)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
