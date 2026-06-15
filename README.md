# 🎲 BGG Scraper Cluster

> Coleta distribuída e resiliente de dados do **BoardGameGeek** usando uma frota de containers **LXC no Proxmox**, com orquestração e monitoramento em tempo real via terminal.

<p align="left">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white">
  <img alt="Playwright" src="https://img.shields.io/badge/Playwright-Chromium-2EAD33?logo=playwright&logoColor=white">
  <img alt="Proxmox" src="https://img.shields.io/badge/Proxmox-LXC-E57000?logo=proxmox&logoColor=white">
  <img alt="Rich" src="https://img.shields.io/badge/Rich-TUI-FFD43B">
</p>

---

## 📑 Índice

- [Visão geral](#-visão-geral)
- [Objetivo](#-objetivo)
- [Arquitetura](#-arquitetura)
- [Como funciona (o raciocínio)](#-como-funciona-o-raciocínio)
- [Stack tecnológica](#-stack-tecnológica)
- [Estrutura do repositório](#-estrutura-do-repositório)
- [Pré-requisitos](#-pré-requisitos)
- [Instalação](#-instalação)
- [Configuração](#-configuração)
- [Uso](#-uso)
- [Estratégias de resiliência](#-estratégias-de-resiliência)
- [Resultado final](#-resultado-final)
- [Desafios e aprendizados](#-desafios-e-aprendizados)
- [Aviso legal](#-aviso-legal)

---

## 🔭 Visão geral

O **BoardGameGeek (BGG)** lista mais de 150 mil jogos de tabuleiro — cerca de **1.779 páginas** de ranking, com ~100 jogos cada. Raspar tudo a partir de uma única máquina é lento e frágil: leva dias e qualquer queda recomeça o trabalho.

Este projeto resolve isso transformando a coleta em um **cluster horizontal**: cada página do ranking é atribuída a um *worker* rodando em seu próprio container LXC no Proxmox. Um conjunto de scripts de **orquestração** cuida de criar, distribuir, monitorar, pausar e até **reconstruir** containers cujo IP foi bloqueado — tudo de fora, conversando com o host Proxmox via SSH.

## 🎯 Objetivo

- Coletar dados estruturados de **todos** os jogos do BGG (jogadores, tempo, idade, complexidade, designers, artistas, editoras, categorias, mecânicas e relações).
- Fazer isso **rápido**, dividindo o trabalho entre várias instâncias em paralelo.
- Ser **resiliente**: retomar de onde parou, contornar rate-limit/Cloudflare e nunca perder dados já coletados.
- Ter **observabilidade**: um painel no terminal mostrando progresso, ritmo e projeção de término (ETA) por instância e da frota inteira.

## 🏗 Arquitetura

```mermaid
flowchart TD
    subgraph PC["💻 Máquina de controle"]
        D[dashboard.py<br/>monitor em tempo real]
        P[provision.py<br/>cria os LXC]
        R[redistribute.py<br/>divide as páginas]
        C[control.py<br/>start / stop / restart]
        B[rebuild.py<br/>recria IP bloqueado]
    end

    subgraph PVE["🖥 Host Proxmox"]
        direction LR
        CT1["LXC #1<br/>scraper.py<br/>tmux"]
        CT2["LXC #2<br/>scraper.py<br/>tmux"]
        CTN["LXC #N<br/>scraper.py<br/>tmux"]
    end

    PC -- "SSH + pct exec" --> PVE
    CT1 & CT2 & CTN -- "HTTPS" --> BGG["🎲 BoardGameGeek"]
    CT1 & CT2 & CTN -- "CSV + logs + progress.json" --> PVE
```

**Dois planos bem separados:**

| Plano | Onde roda | Papel |
|-------|-----------|-------|
| **Worker** (`scraper.py`) | Dentro de cada container LXC | Faz a raspagem de verdade |
| **Orquestração** (demais scripts) | Na sua máquina | Gerencia a frota via SSH/`pct`, sem precisar do IP de cada container |

> A comunicação com os containers é feita pelo host Proxmox com `pct exec`/`pct push`/`pct pull`. Isso torna o **IP dinâmico (DHCP) de cada container irrelevante** para a operação — não é preciso saber o IP de ninguém.

## 🧠 Como funciona (o raciocínio)

1. **Particionamento do trabalho.** O universo (páginas `1..1779`) é dividido em faixas; cada container recebe a sua via variáveis de ambiente (`START_PAGE`/`END_PAGE`) ou uma **lista explícita** de páginas (`PAGES="60-140,1001-1020"`), o que permite divisões não-contíguas e perfeitamente iguais.

2. **Coleta idempotente.** Cada jogo aparece em **uma única** página. O worker deduplica por título lendo **todos os CSVs** da pasta e pula o que já existe — então reiniciar ou redistribuir nunca gera retrabalho nem duplicata.

3. **Retomada automática.** Ao subir, o worker relê os logs (`✅ Página N OK`) e continua exatamente de onde parou.

4. **Anti-detecção.** Personas de navegador coerentes (User-Agent + viewport + timezone + plataforma), headers realistas, scripts *stealth* que escondem o `navigator.webdriver`, e *delays* humanizados (distribuição log-normal) reduzem o risco de bloqueio.

5. **Observabilidade.** O worker grava um `scrape_progress.json` a cada página; o `dashboard.py` lê esse arquivo (e a tela do `tmux`) e desenha um painel com progresso, ritmo (jogos/min) e ETA por instância e agregado.

## 🧰 Stack tecnológica

- **Linguagem:** Python 3.10+ (`asyncio` para concorrência).
- **Automação de navegador:** [Playwright](https://playwright.dev/python/) (Chromium headless).
- **Parsing HTML:** BeautifulSoup4 + lxml.
- **Acesso remoto:** Paramiko (SSH) falando com o host Proxmox.
- **Interface de terminal:** [Rich](https://github.com/Textualize/rich) (painéis, tabelas, barras de progresso).
- **Infraestrutura:** Proxmox VE + containers LXC + `tmux` (sessões persistentes).

| Biblioteca | Uso |
|------------|-----|
| `playwright` | Abrir páginas, contornar JS/Angular, simular navegador real |
| `beautifulsoup4` / `lxml` | Extrair os campos do HTML das páginas de crédito |
| `paramiko` | Executar `pct ...` no host Proxmox por SSH |
| `rich` | Dashboard e relatórios bonitos no terminal |

## 📂 Estrutura do repositório

```
bgg-scraper-cluster/
├── scraper.py          # WORKER — roda dentro de cada container e coleta os dados
├── dashboard.py        # Monitor em tempo real da frota (Rich TUI)
├── provision.py        # Cria N containers LXC clonando um modelo saudável
├── redistribute.py     # Lê o progresso de todos e redistribui as páginas restantes
├── control.py          # Start / stop / restart / corrigir-sessão da frota
├── rebuild.py          # Reconstrói containers com IP bloqueado (clona + transplanta dados)
├── export_xlsx.py      # Baixa todos os CSVs da frota, junta e gera um único .xlsx
├── destroy.py          # Desliga e destrói as instâncias criadas (com proteções)
├── requirements.txt
├── .env.example        # Modelo de configuração (copie para .env)
└── .gitignore
```

## ✅ Pré-requisitos

- Um host **Proxmox VE** acessível por SSH, com um container LXC já configurado para servir de **modelo** (Python + venv + Playwright + Chromium + `scraper.py`).
- Python 3.10+ na máquina de controle.
- Acesso de rede do host Proxmox à internet.

## ⚙️ Instalação

```bash
git clone https://github.com/<voce>/bgg-scraper-cluster.git
cd bgg-scraper-cluster

python -m venv venv
source venv/bin/activate      # Windows: venv\Scripts\activate

pip install -r requirements.txt
python -m playwright install chromium   # necessário para o worker
```

## 🔧 Configuração

Copie `.env.example` para `.env` e preencha. As credenciais **nunca** ficam no código — todos os scripts leem de variáveis de ambiente.

```bash
cp .env.example .env
```

| Variável | Descrição |
|----------|-----------|
| `PVE_HOST` / `PVE_USER` / `PVE_PASS` | Acesso SSH ao host Proxmox |
| `PVE_SSH_PORT` | Porta SSH (22 — **não** a 8006 da web UI) |
| `BGG_USER` / `BGG_PASS` | Login no BGG (só usado se a sessão precisar ser regerada) |
| `LOCAL_SCRAPER_PATH` | Caminho do `scraper.py` enviado aos containers |
| `TARGET_TOTAL` | Meta de dados para o cálculo de ETA do dashboard |

> No Windows/PowerShell você também pode exportar na hora:
> `\$env:PVE_PASS="..."; python dashboard.py`

## ▶️ Uso

```bash
# 1) Criar a frota de containers (clonando um modelo)
python provision.py

# 2) Distribuir as páginas restantes igualmente entre todos
python redistribute.py

# 3) Acompanhar tudo em tempo real
python dashboard.py

# 4) Controlar a frota
python control.py status          # ver quem está rodando
python control.py parar           # pausar a coleta
python control.py continuar       # retomar do ponto
python control.py desligar        # pct stop nos containers
python control.py ligar           # pct start + religa o scraper
python control.py corrigir-sessao # copia a sessão de um CT saudável p/ os quebrados

# 5) Reconstruir containers com IP bloqueado pela Cloudflare
python rebuild.py

# 6) Exportar tudo: baixa os CSVs de todas as instâncias e gera um XLSX único
python export_xlsx.py

# 7) Encerrar o projeto: destruir as instâncias criadas (irreversível)
python destroy.py
```

Rodar o worker isolado (dentro de um container, para testes):

```bash
PAGES="100-120" OUTPUT_CSV=bgg.csv python scraper.py
```

## 🛡 Estratégias de resiliência

Este projeto nasceu de problemas reais de produção e cada script encapsula uma lição:

- **Retomada sem perda** — logs + dedup por título permitem parar/reiniciar à vontade.
- **Distribuição justa** (`redistribute.py`) — lê quanto cada instância já fez, calcula o que falta no universo `1..1779` e divide **igualmente**, suportando faixas descontínuas (`PAGES`).
- **Anti-cascata** — as tasks pendentes são canceladas antes de fechar o navegador, evitando o "efeito dominó" de falhas quando a sessão expira.
- **Pausa/retomada da frota** (`control.py`) — encerra graciosamente (roda o `finally`, fecha o Chromium, libera RAM) e religa retomando o ponto.
- **Contorno de bloqueio por IP** (`rebuild.py`) — quando a Cloudflare barra o IP de um container, ele é reconstruído clonando um container saudável: o clone ganha **MAC novo → IP novo** e herda uma **sessão válida**, e os dados já coletados são transplantados de volta. Nada é perdido.

## 📊 Resultado final

- Um **CSV consolidado** por instância com os campos de cada jogo: `rank, title, year, description, geek_rating, avg_rating, num_voters, price, num_players, play_time, suggested_age, complexity, designers, artists, publishers, developer, categories, mechanisms, relationship`.
- O `export_xlsx.py` baixa **todos** os CSVs de todas as instâncias (incluindo os de execuções anteriores), junta, **deduplica por título** (preferindo linhas extraídas com sucesso), faz conversão de tipos e gera um **único arquivo `.xlsx`** consolidado na sua máquina — o dataset final pronto para análise.
- Coleta paralela que reduz o tempo total de dias para **horas**, proporcional ao número de instâncias.
- Um **painel de monitoramento** com progresso por instância, totais da frota, ritmo combinado e **ETA até a meta**.

## 💡 Desafios e aprendizados

- **Concorrência assíncrona** com `asyncio` + Playwright e o gerenciamento correto do ciclo de vida de browser/contexto/página.
- **Detecção de bots** (Cloudflare/Turnstile) e os limites do navegador *headless* em páginas de login.
- **Orquestração de infraestrutura** via `pct` sem depender de IPs dinâmicos.
- **Idempotência e tolerância a falhas** como requisitos de primeira classe, não como remendo.

## ⚠️ Aviso legal

Projeto com fins **educacionais**. Respeite os [Termos de Serviço](https://boardgamegeek.com/terms) do BoardGameGeek, o `robots.txt` e use limites de requisição responsáveis. O BGG oferece uma [API XML oficial](https://boardgamegeek.com/wiki/page/BGG_XML_API2) que costuma ser o caminho recomendado para acesso a dados em escala. Use este código por sua conta e risco.
