#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 BGG SCRAPER (worker) — coletor de dados de jogos do BoardGameGeek
====================================================================
Este é o WORKER que roda dentro de cada container. Ele percorre a
lista de ranking do BoardGameGeek (https://boardgamegeek.com/browse/boardgame),
abre a página de créditos de cada jogo e extrai os dados estruturados
(jogadores, tempo, idade, complexidade, designers, artistas, editoras,
categorias, mecânicas, etc.), salvando tudo de forma incremental em CSV.

Principais recursos:
  • Playwright (Chromium headless) com técnicas anti-detecção (personas
    de navegador, headers realistas, scripts stealth, delays humanizados).
  • Concorrência controlada por semáforo + retry com backoff exponencial.
  • Re-login automático e detecção de rate-limit/sessão expirada.
  • Retomada idempotente: relê os logs ('Página N OK') e os CSVs já
    existentes (dedup por título) para nunca reprocessar o que já foi feito.
  • Aceita uma LISTA de páginas via env PAGES (ex: "60-140,1001-1020"),
    permitindo distribuição não-contígua entre vários workers.
  • Escreve scrape_progress.json para o painel de monitoramento.

Configuração por variáveis de ambiente:
  START_PAGE / END_PAGE  -> intervalo contíguo de páginas (padrão).
  PAGES                  -> lista explícita de páginas (tem prioridade).
  OUTPUT_CSV             -> nome do arquivo de saída.
  BGG_USER / BGG_PASS    -> credenciais (só usadas se precisar relogar).
====================================================================
"""

import asyncio
import random
import os
import csv
import re
import sys
import time
import logging
import math
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

# ===========================================================================
# CONFIGURAÇÕES DA EXTRAÇÃO E AUTENTICAÇÃO
# ===========================================================================
START_PAGE = int(os.getenv("START_PAGE", 100))
END_PAGE = int(os.getenv("END_PAGE", 325))

# Lista explícita de páginas (redistribuição). Se definida, tem prioridade sobre
# START_PAGE/END_PAGE. Formato: "60-140,1001-1020,1602" (ranges e/ou avulsas).
PAGES_SPEC = os.getenv("PAGES", "").strip()


def _parse_pages_spec(spec):
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                a, b = int(a), int(b)
            except ValueError:
                continue
            if a > b:
                a, b = b, a
            out.extend(range(a, b + 1))
        else:
            try:
                out.append(int(part))
            except ValueError:
                continue
    return sorted(set(out))


if PAGES_SPEC:
    PAGE_LIST = _parse_pages_spec(PAGES_SPEC)
    if PAGE_LIST:
        START_PAGE = PAGE_LIST[0]
        END_PAGE = PAGE_LIST[-1]
    else:
        PAGE_LIST = list(range(START_PAGE, END_PAGE + 1))
else:
    PAGE_LIST = list(range(START_PAGE, END_PAGE + 1))

# Arquivo de progresso lido pelo monitor (preciso mesmo com páginas descontínuas).
PROGRESS_FILE = "scrape_progress.json"

# Credenciais de Login passadas pelo terminal
BGG_USER = os.getenv("BGG_USER", "")
BGG_PASS = os.getenv("BGG_PASS", "")
AUTH_STATE_FILE = "bgg_state.json"

# CSV FIXO — sempre o mesmo arquivo independente das páginas processadas.
OUTPUT_CSV = os.getenv("OUTPUT_CSV", "bgg_ranking.csv")

# Configuração do Arquivo de Log
LOG_FILE = f"bgg_scraper_{START_PAGE}_a_{END_PAGE}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)

# Concorrência otimizada — 4 tabs simultâneos reduz timeouts de render do Angular
CONCURRENCY_LIMIT = 4
MAX_RETRIES = 3
MAX_CONSECUTIVE_FAILURES = 5

BASE_URL = "https://boardgamegeek.com/browse/boardgame"
BGG_ROOT = "https://boardgamegeek.com"

# ===========================================================================
# ANTI-DETECÇÃO: FINGERPRINTS REALISTAS
# ===========================================================================
# Combinações coerentes de User-Agent + viewport + plataforma + idioma
# Cada "persona" simula um navegador real diferente
BROWSER_PERSONAS = [
    {
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "viewport": {"width": 1920, "height": 1080},
        "locale": "en-US",
        "timezone": "America/New_York",
        "platform": "Win32",
    },
    {
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "viewport": {"width": 1366, "height": 768},
        "locale": "en-US",
        "timezone": "America/Chicago",
        "platform": "Win32",
    },
    {
        "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "viewport": {"width": 1440, "height": 900},
        "locale": "en-US",
        "timezone": "America/Los_Angeles",
        "platform": "MacIntel",
    },
    {
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0",
        "viewport": {"width": 1920, "height": 1080},
        "locale": "en-US",
        "timezone": "America/New_York",
        "platform": "Win32",
    },
    {
        "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
        "viewport": {"width": 1680, "height": 1050},
        "locale": "en-US",
        "timezone": "America/Denver",
        "platform": "MacIntel",
    },
    {
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
        "viewport": {"width": 1536, "height": 864},
        "locale": "en-GB",
        "timezone": "Europe/London",
        "platform": "Win32",
    },
    {
        "user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "viewport": {"width": 1920, "height": 1080},
        "locale": "en-US",
        "timezone": "America/New_York",
        "platform": "Linux x86_64",
    },
    {
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36 Edg/125.0.0.0",
        "viewport": {"width": 1920, "height": 1080},
        "locale": "en-US",
        "timezone": "America/New_York",
        "platform": "Win32",
    },
]

# Headers HTTP que um navegador real envia
REALISTIC_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

CREDITS_MAP = {
    "fullcredits-boardgamedesigner":  "designers",
    "fullcredits-boardgameartist":    "artists",
    "fullcredits-boardgamepublisher": "publishers",
    "fullcredits-boardgamedeveloper": "developer",
    "fullcredits-boardgamecategory":  "categories",
    "fullcredits-boardgamemechanic":  "mechanisms",
}


# ===========================================================================
# ANTI-DETECÇÃO: DELAYS HUMANIZADOS
# ===========================================================================
def human_delay(base_min=0.8, base_max=2.5):
    """
    Gera um delay que imita comportamento humano.
    Usa distribuição log-normal: maioria dos delays são curtos,
    com picos ocasionais maiores (como se a pessoa se distraísse).
    """
    delay = random.lognormvariate(math.log(base_min + (base_max - base_min) / 2), 0.35)
    return max(base_min, min(delay, base_max * 2.0))


def page_transition_delay():
    """Delay entre páginas — simula humano lendo resultados antes de clicar."""
    # Às vezes o humano demora mais (lendo, pensando)
    if random.random() < 0.15:  # 15% chance de "pausa longa"
        return random.uniform(12.0, 25.0)
    return random.uniform(5.0, 12.0)


def micro_delay():
    """Micro-delay entre ações rápidas na mesma página."""
    return random.uniform(0.3, 1.2)


# ===========================================================================
# ANTI-DETECÇÃO: STEALTH BROWSER CONTEXT
# ===========================================================================
async def create_stealth_context(browser, persona=None):
    """
    Cria um contexto de navegador com anti-detecção completa.
    Emula um navegador real com fingerprint consistente.
    """
    if persona is None:
        persona = random.choice(BROWSER_PERSONAS)

    # Falha rápido e limpo se o browser já caiu (evita erros de cascata).
    if not browser.is_connected():
        raise RuntimeError("Browser desconectado antes de criar contexto")

    context = await browser.new_context(
        storage_state=AUTH_STATE_FILE,
        user_agent=persona["user_agent"],
        viewport=persona["viewport"],
        locale=persona["locale"],
        timezone_id=persona["timezone"],
        extra_http_headers=REALISTIC_HEADERS,
        # Simula tela real
        screen={"width": persona["viewport"]["width"], "height": persona["viewport"]["height"]},
        # Cor scheme aleatória (a maioria usa light)
        color_scheme="light" if random.random() < 0.85 else "dark",
    )

    return context, persona


async def apply_stealth_scripts(page, persona):
    """
    Injeta scripts anti-detecção na página para esconder que é Playwright.
    Sobrescreve propriedades que sites usam para detectar automação.
    """
    platform = persona.get("platform", "Win32")

    await page.add_init_script(f"""
        // Remove marcadores de automação do navigator
        Object.defineProperty(navigator, 'webdriver', {{ get: () => undefined }});
        Object.defineProperty(navigator, 'platform', {{ get: () => '{platform}' }});
        Object.defineProperty(navigator, 'languages', {{ get: () => ['en-US', 'en'] }});
        Object.defineProperty(navigator, 'hardwareConcurrency', {{ get: () => {random.choice([4, 8, 12, 16])} }});
        Object.defineProperty(navigator, 'deviceMemory', {{ get: () => {random.choice([4, 8, 16])} }});
        
        // Simula plugins reais (Chrome tem plugins)
        Object.defineProperty(navigator, 'plugins', {{
            get: () => [
                {{ name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' }},
                {{ name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' }},
                {{ name: 'Native Client', filename: 'internal-nacl-plugin' }}
            ]
        }});
        
        // Remove Playwright/Automation da stack de erros
        const originalError = Error;
        Error = class extends originalError {{
            constructor(...args) {{
                super(...args);
                if (this.stack) {{
                    this.stack = this.stack.replace(/playwright|automation|puppeteer/gi, '');
                }}
            }}
        }};
        
        // Chrome Runtime (só Chrome tem)
        if (!window.chrome) {{
            window.chrome = {{
                runtime: {{ id: undefined }},
                loadTimes: function() {{ return {{}} }},
                csi: function() {{ return {{}} }},
            }};
        }}
        
        // Permissions API realista
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (params) => (
            params.name === 'notifications' ?
                Promise.resolve({{ state: Notification.permission }}) :
                originalQuery(params)
        );
        
        // WebGL com vendor real
        const getParameter = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function(parameter) {{
            if (parameter === 37445) return 'Intel Inc.';
            if (parameter === 37446) return 'Intel Iris OpenGL Engine';
            return getParameter.call(this, parameter);
        }};
    """)


async def simulate_human_behavior(page):
    """
    Simula comportamento humano na página: scroll suave, mouse moves.
    Isso ajuda a evitar detecção por análise comportamental.
    """
    # Scroll suave para baixo (como alguém lendo)
    viewport = page.viewport_size
    if viewport:
        # Pequeno movimento de mouse aleatório
        await page.mouse.move(
            random.randint(100, viewport["width"] - 100),
            random.randint(100, viewport["height"] - 100)
        )
        await asyncio.sleep(micro_delay())

        # Scroll parcial (não vai direto pro fundo)
        scroll_amount = random.randint(200, 500)
        await page.evaluate(f"window.scrollBy(0, {scroll_amount})")
        await asyncio.sleep(micro_delay())


# ===========================================================================
# FUNÇÃO DE LOGIN E GERAÇÃO DE SESSÃO
# ===========================================================================
async def perform_login(playwright):
    """Acessa o BGG, faz login e salva os cookies de sessão num arquivo JSON."""
    logging.info("🔐 Iniciando Login no BGG...")

    if not BGG_USER or not BGG_PASS:
        logging.error("ERRO CRÍTICO: Variáveis BGG_USER e BGG_PASS não foram definidas.")
        sys.exit(1)

    persona = BROWSER_PERSONAS[0]
    browser = await playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"]
    )
    context = await browser.new_context(
        user_agent=persona["user_agent"],
        viewport=persona["viewport"],
        locale=persona["locale"],
        timezone_id=persona["timezone"],
    )
    page = await context.new_page()
    await apply_stealth_scripts(page, persona)

    try:
        await page.goto("https://boardgamegeek.com/login", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(human_delay(1.0, 3.0))

        # Digita como humano (com delay entre teclas)
        username_field = page.get_by_placeholder("Username")
        await username_field.click()
        await asyncio.sleep(micro_delay())
        await username_field.type(BGG_USER, delay=random.randint(50, 150))

        await asyncio.sleep(micro_delay())

        password_field = page.get_by_placeholder("Password")
        await password_field.click()
        await asyncio.sleep(micro_delay())
        await password_field.type(BGG_PASS, delay=random.randint(50, 150))

        await asyncio.sleep(human_delay(0.5, 1.5))

        logging.info("Enviando credenciais...")
        await page.get_by_role("button", name="Sign In").click()

        await page.wait_for_url(lambda url: "login" not in url, timeout=20000)
        logging.info("✅ Login efetuado com sucesso!")

        await context.storage_state(path=AUTH_STATE_FILE)

    except Exception as e:
        logging.error(f"❌ Falha no login. Verifique o usuário e senha. Erro: {e}")
        sys.exit(1)
    finally:
        await browser.close()


async def validate_session(playwright):
    """Verifica se a sessão salva ainda é válida."""
    if not os.path.exists(AUTH_STATE_FILE):
        return False

    persona = random.choice(BROWSER_PERSONAS)
    browser = await playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-blink-features=AutomationControlled"]
    )
    try:
        context = await browser.new_context(
            storage_state=AUTH_STATE_FILE,
            user_agent=persona["user_agent"],
            viewport=persona["viewport"],
        )
        page = await context.new_page()
        await apply_stealth_scripts(page, persona)
        await page.goto("https://boardgamegeek.com/browse/boardgame", wait_until="domcontentloaded", timeout=20000)

        try:
            await page.wait_for_selector("#collectionitems", timeout=10000)
            is_valid = True
        except Exception:
            is_valid = False

        await page.close()
        await context.close()
        return is_valid
    except Exception:
        return False
    finally:
        await browser.close()


async def ensure_valid_session(playwright):
    """Garante que temos uma sessão válida. Re-loga se necessário."""
    if await validate_session(playwright):
        logging.info("✅ Sessão BGG validada com sucesso.")
        return

    logging.warning("⚠️ Sessão expirada ou inválida. Fazendo re-login...")
    if os.path.exists(AUTH_STATE_FILE):
        os.remove(AUTH_STATE_FILE)
    await perform_login(playwright)


# ===========================================================================
# FUNÇÕES DE REDE, BLOQUEIO E EXTRAÇÃO
# ===========================================================================
async def check_internet_connection():
    """Verifica se há conexão com a internet."""
    try:
        import urllib.request
        req = urllib.request.Request(
            "https://www.google.com",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        await asyncio.to_thread(urllib.request.urlopen, req, timeout=10)
        return True
    except Exception:
        return False


async def block_aggressively(route):
    """Bloqueia recursos pesados mas permite o essencial."""
    url = route.request.url
    resource = route.request.resource_type

    # Bloqueia tracking/analytics (reduz fingerprinting reverso)
    blocked_domains = ["google-analytics", "doubleclick", "facebook", "hotjar", "segment"]
    if any(d in url for d in blocked_domains):
        await route.abort()
        return

    if resource in ["image", "media", "font"]:
        await route.abort()
    elif resource == "stylesheet":
        # Bloqueia CSS externo mas permite o do BGG e seu CDN (geekdo),
        # necessários para o app Angular da página de créditos renderizar.
        if "boardgamegeek" not in url and "geekdo" not in url:
            await route.abort()
        else:
            await route.continue_()
    else:
        await route.continue_()


def is_session_expired_page(html):
    """Detecta se o HTML indica sessão expirada."""
    if not html:
        return True
    indicators = [
        '<form id="loginform"',
        'action="/login"',
        "Sign In</button>",
        "You must be logged in",
    ]
    return any(indicator in html for indicator in indicators)


def is_rate_limited(html):
    """Detecta se fomos rate-limited ou bloqueados.
    Só considera rate-limit se NÃO encontrar o conteúdo esperado da página."""
    if not html:
        return False
    # Se a tabela de ranking está presente, NÃO é rate-limit
    if "#collectionitems" in html or 'id="collectionitems"' in html:
        return False
    # Se a página de créditos está presente, NÃO é rate-limit
    if "ul.gameplay" in html or "class=\"gameplay\"" in html:
        return False
    # Só então checa por indicadores de bloqueio no corpo principal
    indicators = [
        "429 Too Many Requests",
        "Rate limit exceeded",
        "Access denied",
        "Please try again later",
        "automated access",
    ]
    return any(indicator.lower() in html.lower() for indicator in indicators)


async def screenshot_on_issue(page, reason="unknown"):
    """Tira screenshot e salva HTML quando algo inesperado acontece. Mantém no máximo 5 screenshots."""
    try:
        screenshots_dir = "screenshots"
        os.makedirs(screenshots_dir, exist_ok=True)

        # Limita a 5 screenshots — se já tem 5, para de salvar
        existing = [f for f in os.listdir(screenshots_dir) if f.endswith(".png")]
        if len(existing) >= 5:
            logging.warning(f"⚠️ Limite de 5 screenshots atingido. Não salvando mais.")
            return

        timestamp = time.strftime("%Y%m%d_%H%M%S")

        # Salva PNG
        png_filename = f"{screenshots_dir}/{reason}_{timestamp}.png"
        await page.screenshot(path=png_filename, full_page=True)
        logging.info(f"📸 Screenshot salvo: {png_filename}")

        # Salva HTML cru pra diagnóstico
        html_filename = f"{screenshots_dir}/{reason}_{timestamp}.html"
        html_content = await page.content()
        with open(html_filename, "w", encoding="utf-8") as f:
            f.write(html_content)
        logging.info(f"📄 HTML salvo: {html_filename}")
    except Exception as e:
        logging.warning(f"Falha ao salvar screenshot/HTML: {e}")


# ===========================================================================
# EXTRAÇÃO DE DETALHES COM STEALTH
# ===========================================================================
async def get_credits_details(browser, game, semaphore, session_state):
    """Extrai detalhes de créditos/gameplay com comportamento humanizado."""
    url = f"{BGG_ROOT}{game['game_path']}/credits"

    async with semaphore:
        # Delay humanizado DENTRO do semáforo
        await asyncio.sleep(human_delay(2.0, 5.0))

        for attempt in range(1, MAX_RETRIES + 1):
            context = None
            page = None
            try:
                context, persona = await create_stealth_context(browser)
                page = await context.new_page()
                await apply_stealth_scripts(page, persona)
                await page.route("**/*", block_aggressively)

                # Navega com referer realista (como se viesse do ranking)
                await page.goto(url, wait_until="domcontentloaded", timeout=30000,
                                referer=f"{BGG_ROOT}/browse/boardgame")

                # Checa sessão expirada
                early_html = await page.content()
                if is_session_expired_page(early_html):
                    await screenshot_on_issue(page, "session_expired")
                    session_state["expired"] = True
                    raise Exception("Sessão expirada detectada")

                # Checa rate limiting
                if is_rate_limited(early_html):
                    await screenshot_on_issue(page, "rate_limited")
                    wait_time = random.uniform(30, 60)
                    logging.warning(f"⚠️ Rate-limited! Aguardando {wait_time:.0f}s...")
                    await asyncio.sleep(wait_time)
                    raise Exception("Rate limited")

                # Espera o app Angular renderizar. 'gameplay' é o bloco principal.
                await page.wait_for_selector("ul.gameplay", timeout=25000)
                # Full credits (outline) é opcional: se demorar, segue com extração
                # parcial em vez de marcar o jogo inteiro como falha.
                try:
                    await page.wait_for_selector("ul.outline li.outline-item", timeout=15000)
                except Exception:
                    logging.debug(
                        f"Full credits não renderizou a tempo para "
                        f"'{game.get('title', '?')}'. Extração parcial."
                    )

                # Simula humano olhando a página
                await simulate_human_behavior(page)
                await asyncio.sleep(human_delay(0.8, 2.0))

                html = await page.content()
                soup = BeautifulSoup(html, "lxml")

                # --- Extração de Relacionamentos ---
                relationship_parts = []
                classifications = soup.select_one("div.game-header-classifications")
                if classifications:
                    for subtype_div in classifications.select("div.game-header-subtype"):
                        raw_text = subtype_div.get_text(separator=" ", strip=True)
                        label_match = re.search(r'^([A-Za-z ]+:)', raw_text)
                        label = label_match.group(1).strip() if label_match else ""
                        links = [a.get_text(strip=True) for a in subtype_div.select("a.ng-binding")]
                        if label and links:
                            relationship_parts.append(f"{label} {' / '.join(links)}")
                        elif label:
                            relationship_parts.append(raw_text)
                game["relationship"] = " | ".join(relationship_parts)

                # --- Extração de Gameplay ---
                gameplay = soup.select_one("ul.gameplay")
                if gameplay:
                    items = gameplay.select("li.gameplay-item")
                    if len(items) > 0 and items[0].select_one("p.gameplay-item-primary"):
                        game["num_players"] = "".join([
                            s.get_text(strip=True)
                            for s in items[0].select_one("p.gameplay-item-primary").find_all("span", class_="ng-binding")
                        ])
                    if len(items) > 1 and items[1].select_one("p.gameplay-item-primary"):
                        game["play_time"] = "".join([
                            s.get_text(strip=True)
                            for s in items[1].select_one("p.gameplay-item-primary").find_all("span", class_="ng-binding")
                        ])
                    if len(items) > 2 and items[2].select_one("p.gameplay-item-primary"):
                        age_span = items[2].select_one("p.gameplay-item-primary").select_one("span[itemprop='suggestedMinAge']")
                        if age_span:
                            game["suggested_age"] = age_span.get_text(strip=True) + "+"
                    if len(items) > 3 and items[3].select_one("p.gameplay-item-primary"):
                        weight_span = items[3].select_one("p.gameplay-item-primary").select_one("span.ng-binding[class*='gameplay-weight']")
                        if weight_span:
                            game["complexity"] = weight_span.get_text(strip=True) + " / 5"

                # --- Extração de Créditos ---
                for li in soup.select("ul.outline li.outline-item"):
                    title_span = li.select_one("span.ng-binding[id^='fullcredits-']")
                    if not title_span:
                        continue
                    span_id = title_span.get("id", "")
                    if span_id not in CREDITS_MAP:
                        continue
                    field = CREDITS_MAP[span_id]
                    desc_div = li.select_one("div.outline-item-description")
                    if not desc_div:
                        continue
                    links = desc_div.select("a.ng-binding")
                    if links:
                        game[field] = " / ".join(a.get_text(strip=True) for a in links)
                    else:
                        raw = desc_div.get_text(strip=True)
                        game[field] = raw if raw else "N/A"

                session_state["consecutive_failures"] = 0
                game["_extracted"] = True
                return game

            except Exception as e:
                if attempt == MAX_RETRIES:
                    # Screenshot da última falha pra diagnóstico
                    if page:
                        safe_title = re.sub(r'[^\w\-]', '_', game.get('title', 'unknown'))[:30]
                        await screenshot_on_issue(page, f"game_fail_{safe_title}")
                    session_state["consecutive_failures"] = session_state.get("consecutive_failures", 0) + 1
                    logging.warning(
                        f"Jogo '{game.get('title', 'Desconhecido')}' falhou após {MAX_RETRIES} tentativas. "
                        f"Erro: {str(e)[:80]}"
                    )
                    for key in ["num_players", "play_time", "suggested_age", "complexity",
                                "designers", "artists", "publishers", "developer",
                                "categories", "mechanisms", "relationship"]:
                        if not game.get(key):
                            game[key] = "Falha"
                else:
                    # Backoff exponencial com jitter
                    backoff = (2 ** attempt) + random.uniform(1.0, 3.0)
                    await asyncio.sleep(backoff)
            finally:
                if page:
                    await page.close()
                if context:
                    await context.close()

    # Só chega aqui se todas as tentativas falharam.
    game["_extracted"] = False
    return game


# ===========================================================================
# PARSING E PERSISTÊNCIA
# ===========================================================================
def parse_list_page(html):
    """Extrai lista de jogos da página de ranking do BGG."""
    soup = BeautifulSoup(html, "lxml")
    games = []
    for row in soup.select("tr[id^='row_']"):
        game = {
            "rank": "", "title": "", "year": "", "description": "", "geek_rating": "",
            "avg_rating": "", "num_voters": "", "price": "", "game_path": "",
            "num_players": "", "play_time": "", "suggested_age": "", "complexity": "",
            "designers": "", "artists": "", "publishers": "", "developer": "",
            "categories": "", "mechanisms": "", "relationship": ""
        }

        rank_td = row.select_one("td.collection_rank")
        if not rank_td:
            continue
        game["rank"] = rank_td.get_text(strip=True)

        name_div = row.select_one("div[id^='results_objectname']")
        if name_div:
            title_a = name_div.select_one("a.primary")
            if title_a:
                game["title"] = title_a.get_text(strip=True)
                game["game_path"] = title_a["href"]
            year_span = name_div.select_one("span.smallerfont.dull")
            if year_span:
                game["year"] = year_span.get_text(strip=True).strip("()")

        desc_p = row.select_one("p.smallefont.dull")
        if desc_p:
            game["description"] = desc_p.get_text(strip=True)

        rtds = row.select("td.collection_bggrating")
        if len(rtds) > 0:
            game["geek_rating"] = rtds[0].get_text(strip=True)
        if len(rtds) > 1:
            game["avg_rating"] = rtds[1].get_text(strip=True)
        if len(rtds) > 2:
            game["num_voters"] = rtds[2].get_text(strip=True)

        price_span = row.select_one("td.collection_shop span.positive")
        if price_span:
            pt = price_span.get_text(strip=True)
            game["price"] = pt if pt.startswith("$") else ""

        games.append(game)
    return games


def _is_failed_row(row):
    """Uma linha do CSV é considerada falha de extração quando o campo principal
    (num_players) foi marcado como 'Falha' pelo fluxo de erro."""
    return row.get("num_players") == "Falha"


def get_processed_titles(directory="."):
    """Lê TODOS os CSVs da pasta.
    Retorna (processados, extraidos_com_sucesso):
      - processados: todos os títulos já presentes nos CSVs (para não reprocessar)
      - extraidos_com_sucesso: títulos cujos dados foram de fato extraídos.
        Jogos que falharam NÃO entram nesta contagem."""
    processed = set()
    extracted = set()
    for filename in os.listdir(directory):
        if filename.endswith(".csv"):
            filepath = os.path.join(directory, filename)
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        title = row.get("title")
                        if title:
                            processed.add(title)
                            if not _is_failed_row(row):
                                extracted.add(title)
            except Exception as e:
                logging.warning(f"Não foi possível ler {filename}: {e}")
    return processed, extracted


def append_to_csv(games_list, path):
    """Salva jogos no CSV de forma incremental."""
    fields = [
        "rank", "title", "year", "description", "geek_rating", "avg_rating", "num_voters", "price",
        "num_players", "play_time", "suggested_age", "complexity", "designers", "artists",
        "publishers", "developer", "categories", "mechanisms", "relationship"
    ]
    file_exists = os.path.isfile(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerows(games_list)


def get_last_successful_page_from_log(log_file=None):
    """
    Lê todos os arquivos .log da pasta (ou um específico) e encontra a última página
    concluída com sucesso. Procura por linhas como: '✅ Página 105 OK | 30.2 jogos/min'
    Retorna o número da página mais alta encontrada ou None.
    """
    last_page = None

    if log_file and os.path.exists(log_file):
        log_files = [log_file]
    else:
        # Busca todos os .log na pasta atual
        log_files = [f for f in os.listdir(".") if f.endswith(".log")]

    for fname in log_files:
        try:
            with open(fname, "r", encoding="utf-8") as f:
                for line in f:
                    match = re.search(r"✅ Página (\d+) OK", line)
                    if match:
                        page_num = int(match.group(1))
                        if last_page is None or page_num > last_page:
                            last_page = page_num
        except Exception as e:
            logging.warning(f"Não foi possível ler o log {fname} para retomada: {e}")

    return last_page


def get_done_pages_from_log(log_file=None):
    """Retorna o CONJUNTO de páginas já concluídas ('✅ Página N OK') nos logs presentes.
    Usado tanto para retomada quanto para o redistribuidor saber o que já foi feito."""
    done = set()
    if log_file and os.path.exists(log_file):
        log_files = [log_file]
    else:
        log_files = [f for f in os.listdir(".") if f.endswith(".log")]
    for fname in log_files:
        try:
            with open(fname, "r", encoding="utf-8") as f:
                for line in f:
                    m = re.search(r"Página (\d+) OK", line)
                    if m:
                        done.add(int(m.group(1)))
        except Exception:
            pass
    return done


def write_progress(assigned, done, current, session, csv_total, rate):
    """Grava o progresso num JSON simples para o monitor ler (exato p/ ranges descontínuos)."""
    try:
        import json
        tmp = PROGRESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "assigned": assigned,
                "done": done,
                "current": current,
                "session": session,
                "csv_total": csv_total,
                "rate": round(rate or 0, 2),
                "ts": time.time(),
            }, f)
        os.replace(tmp, PROGRESS_FILE)
    except Exception:
        pass


# ===========================================================================
# LOOP PRINCIPAL DO SCRAPER
# ===========================================================================
async def main():
    global START_PAGE

    # Silencia o ruído benigno: quando o browser é fechado (re-login/crash),
    # futuros internos do Playwright sobram com TargetClosedError e o asyncio
    # loga "Future exception was never retrieved". Não afeta a lógica nem os dados.
    def _quiet_handler(loop, context):
        msg = str(context.get("message", ""))
        exc = context.get("exception")
        if ("Target page, context or browser has been closed" in msg or
                (exc is not None and "TargetClosedError" in type(exc).__name__)):
            return
        loop.default_exception_handler(context)
    try:
        asyncio.get_running_loop().set_exception_handler(_quiet_handler)
    except Exception:
        pass

    start_time = time.time()
    total_games_collected = 0
    pages_since_long_pause = 0

    # --- Retomada: pula páginas já concluídas nos logs presentes ---
    done_pages = get_done_pages_from_log()
    pages_to_do = [p for p in PAGE_LIST if p not in done_pages]
    assigned_total = len(PAGE_LIST)
    pages_done_count = assigned_total - len(pages_to_do)
    if done_pages:
        logging.info(f"📌 Retomada: {pages_done_count} páginas já concluídas; restam {len(pages_to_do)}.")

    logging.info(f"🚀 Iniciando BGG Scraper Stealth ({assigned_total} páginas atribuídas; "
                 f"intervalo {START_PAGE}–{END_PAGE})")
    logging.info(f"📄 Arquivo de saída: {OUTPUT_CSV}")
    logging.info(f"🛡️ Anti-detecção: {len(BROWSER_PERSONAS)} personas | Concorrência: {CONCURRENCY_LIMIT}")

    processed_titles, extracted_titles = get_processed_titles()
    initial_csv_count = len(extracted_titles)
    if processed_titles:
        logging.info(
            f"♻️ Retomando: {len(processed_titles)} jogos já nos CSVs "
            f"({initial_csv_count} extraídos com sucesso)."
        )

    # Progresso inicial para o monitor
    write_progress(assigned_total, pages_done_count,
                   pages_to_do[0] if pages_to_do else START_PAGE,
                   0, initial_csv_count, 0)

    async with async_playwright() as playwright:

        await ensure_valid_session(playwright)

        browser = await playwright.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--no-sandbox",
                "--disable-extensions",
                "--disable-blink-features=AutomationControlled",  # Esconde flag de automação
                "--disable-features=IsolateOrigins,site-per-process",
            ]
        )
        semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)
        session_state = {"expired": False, "consecutive_failures": 0}

        try:
            for page_num in pages_to_do:
                # --- Re-login se necessário ---
                if session_state["expired"] or session_state["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES:
                    logging.warning("⚠️ Sessão possivelmente expirada. Re-login...")
                    await browser.close()
                    # Pausa grande antes de re-logar (simula humano que saiu e voltou)
                    await asyncio.sleep(random.uniform(10, 20))
                    await ensure_valid_session(playwright)
                    session_state["expired"] = False
                    session_state["consecutive_failures"] = 0
                    browser = await playwright.chromium.launch(
                        headless=True,
                        args=[
                            "--disable-dev-shm-usage", "--no-sandbox",
                            "--disable-extensions",
                            "--disable-blink-features=AutomationControlled",
                        ]
                    )
                    logging.info("🔄 Sessão renovada.")

                # --- Pausa longa periódica (simula humano fazendo outra coisa) ---
                pages_since_long_pause += 1
                if pages_since_long_pause >= random.randint(8, 15):
                    long_pause = random.uniform(30, 90)
                    logging.info(f"☕ Pausa longa de {long_pause:.0f}s (anti-padrão)...")
                    await asyncio.sleep(long_pause)
                    pages_since_long_pause = 0

                # --- Checa internet ---
                if not await check_internet_connection():
                    logging.error("❌ Sem conexão. Aguardando 30s...")
                    await asyncio.sleep(30)
                    if not await check_internet_connection():
                        logging.error("❌ Conexão não restaurada. Encerrando.")
                        break

                logging.info(f"📋 Página {page_num}/{END_PAGE}")
                url_ranking = f"{BASE_URL}/page/{page_num}" if page_num > 1 else BASE_URL

                html_lista = None
                for attempt in range(1, MAX_RETRIES + 1):
                    context_ranking = None
                    list_page = None
                    try:
                        context_ranking, persona = await create_stealth_context(browser)
                        list_page = await context_ranking.new_page()
                        await apply_stealth_scripts(list_page, persona)
                        await list_page.route("**/*", block_aggressively)

                        await list_page.goto(url_ranking, wait_until="domcontentloaded",
                                             timeout=45000, referer=BGG_ROOT)

                        # Popup de cookies
                        try:
                            btn_privacy = list_page.locator("button:has-text(\"I'm OK with that\")").first
                            await btn_privacy.click(timeout=2000)
                        except Exception:
                            pass

                        await list_page.wait_for_selector("#collectionitems", timeout=30000)

                        # Simula leitura da página
                        await simulate_human_behavior(list_page)
                        await asyncio.sleep(human_delay(1.0, 3.0))

                        html_lista = await list_page.content()

                        if is_session_expired_page(html_lista):
                            await screenshot_on_issue(list_page, "session_expired_list")
                            session_state["expired"] = True
                            html_lista = None
                            raise Exception("Sessão expirada")

                        if is_rate_limited(html_lista):
                            await screenshot_on_issue(list_page, "rate_limited_list")
                            wait_time = random.uniform(45, 90)
                            logging.warning(f"⚠️ Rate-limited na lista! Pausa de {wait_time:.0f}s...")
                            await asyncio.sleep(wait_time)
                            raise Exception("Rate limited")

                        break
                    except Exception as e:
                        logging.warning(f"Tentativa {attempt} falhou pág {page_num}: {str(e).splitlines()[0]}")
                        if attempt < MAX_RETRIES:
                            await asyncio.sleep(random.uniform(5.0, 12.0))
                    finally:
                        if list_page:
                            await list_page.close()
                        if context_ranking:
                            await context_ranking.close()

                if not html_lista:
                    if session_state["expired"]:
                        continue
                    logging.error(f"Falha definitiva pág {page_num}. Pulando.")
                    continue

                games = parse_list_page(html_lista)

                if not games:
                    logging.warning(f"Tabela vazia na página {page_num}.")
                    continue

                # Filtra jogos já processados
                tasks = []
                for game in games:
                    if game["title"] in processed_titles:
                        continue
                    if game["game_path"]:
                        tasks.append(get_credits_details(browser, game, semaphore, session_state))

                total_in_page = len(tasks)

                if total_in_page == 0:
                    logging.info(f"⏭️ Todos da página {page_num} já processados.")
                    pages_done_count += 1
                    write_progress(assigned_total, pages_done_count, page_num,
                                   total_games_collected,
                                   initial_csv_count + total_games_collected, 0)
                    continue

                logging.info(f"🔍 {total_in_page} jogos novos. Extraindo...")

                # Reseta o contador no início de cada página. Sem isso, falhas de
                # páginas anteriores (ou de tasks órfãs) contaminam esta página e
                # disparam re-login em loop (o "espiral da morte").
                session_state["consecutive_failures"] = 0

                completed_in_page = 0
                speed_min = 0

                # Cria tasks REAIS para poder cancelá-las caso precisemos abortar a página.
                task_objs = [asyncio.create_task(coro) for coro in tasks]
                try:
                    for future in asyncio.as_completed(task_objs):
                        game_result = await future

                        # Se muitas falhas consecutivas, aborta página e força re-login
                        if session_state["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES:
                            logging.warning(
                                f"⚠️ {MAX_CONSECUTIVE_FAILURES} falhas seguidas na página {page_num}. "
                                f"Abortando para re-login..."
                            )
                            session_state["expired"] = True
                            break

                        if game_result.get("_extracted") and game_result["title"] \
                                and game_result["title"] not in processed_titles:
                            append_to_csv([game_result], OUTPUT_CSV)
                            processed_titles.add(game_result["title"])
                            total_games_collected += 1

                        completed_in_page += 1
                        grand_total = initial_csv_count + total_games_collected

                        elapsed_seconds = time.time() - start_time
                        speed_min = (total_games_collected / elapsed_seconds) * 60 if elapsed_seconds > 0 else 0

                        sys.stdout.write(
                            f"\r   🔄 [Pág {page_num}] {completed_in_page}/{total_in_page} "
                            f"| Sessão: {total_games_collected} "
                            f"| Total (CSV+sessão): {grand_total} "
                            f"| {speed_min:.1f} jogos/min"
                        )
                        sys.stdout.flush()
                finally:
                    # Cancela e aguarda QUALQUER task pendente antes que o browser
                    # possa ser fechado no re-login. Sem isto, as tasks órfãs tentariam
                    # criar contexto num browser fechado e falhariam em cascata,
                    # incrementando consecutive_failures e travando o scraper de vez.
                    pending = [t for t in task_objs if not t.done()]
                    for t in pending:
                        t.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                        logging.info(f"🧹 {len(pending)} tasks pendentes canceladas (limpeza).")

                # Se abortou por falhas, pula o log de sucesso e vai pro re-login
                if session_state["expired"]:
                    sys.stdout.write("\n")
                    continue

                sys.stdout.write("\n")
                logging.info(f"✅ Página {page_num} OK | {speed_min:.1f} jogos/min")
                pages_done_count += 1
                write_progress(assigned_total, pages_done_count, page_num,
                               total_games_collected,
                               initial_csv_count + total_games_collected, speed_min)

                # Delay entre páginas — humanizado
                if page_num < END_PAGE:
                    delay = page_transition_delay()
                    logging.info(f"⏳ Próxima página em {delay:.1f}s...")
                    await asyncio.sleep(delay)

        finally:
            await browser.close()
            elapsed = time.time() - start_time
            logging.info(
                f"🏁 Finalizado! {total_games_collected} jogos extraídos nesta sessão "
                f"em {elapsed/60:.1f} min. "
                f"Total acumulado (CSV + sessão): {initial_csv_count + total_games_collected}. "
                f"Arquivo: {OUTPUT_CSV}"
            )


if __name__ == "__main__":
    asyncio.run(main())
