#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 BGG SCRAPER — MONITOR DE INSTÂNCIAS (Proxmox + tmux + logs)
====================================================================
Dashboard de terminal que conecta no host Proxmox via SSH, entra em
cada container LXC com `pct exec` e coleta, em tempo real:

  • Jogos processados na sessão atual (do painel do scraper / tmux)
  • Total de jogos no CSV
  • Total de páginas do range da instância
  • Páginas já processadas
  • Páginas restantes
  • Taxa de jogos por minuto

Basta rodar:  python dashboard.py
Sair:         Ctrl+C
====================================================================
"""

import os
import re
import sys
import time
import socket
import threading
from dataclasses import dataclass, field

try:
    import paramiko
except ImportError:
    print("Falta a lib paramiko. Rode:  python -m pip install paramiko")
    sys.exit(1)

try:
    from rich.console import Console, Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    from rich.columns import Columns
    from rich.live import Live
    from rich.align import Align
except ImportError:
    print("Falta a lib rich. Rode:  python -m pip install rich")
    sys.exit(1)


# ===========================================================================
# CONFIGURAÇÃO  (ajuste aqui se mudar credenciais / containers / caminho)
# ===========================================================================
import env_loader  # noqa: F401,E402  — carrega .env automaticamente
# Defina via variáveis de ambiente (.env) — NUNCA comite credenciais no repo.
PROXMOX_HOST = os.getenv("PVE_HOST", "")          # IP/host do Proxmox
PROXMOX_SSH_PORT = int(os.getenv("PVE_SSH_PORT", "22"))   # SSH = 22 (8006 é a web UI)
PROXMOX_USER = os.getenv("PVE_USER", "root")
PROXMOX_PASS = os.getenv("PVE_PASS", "")          # senha SSH do Proxmox

# IDs dos containers a monitorar
CONTAINERS = [
    "109", "112", "113", "114", "115", "116", "117",  # frota original
    "118", "119", "120", "121", "122", "123", "124", "125", "126",  # novos (provision.py)
]

# Pasta onde o scraper roda dentro de cada container
REMOTE_WORKDIR = os.getenv("REMOTE_WORKDIR", "/opt/jupyter_work")

# Intervalo de atualização do painel (segundos)
REFRESH_SECONDS = float(os.getenv("REFRESH_SECONDS", "5"))

# Nome (ou número) do CSV principal a contar. Vazio = usa o maior .csv encontrado.
CSV_HINT = "ranking"

# Meta total de dados (somando todas as instâncias)
TARGET_TOTAL = int(os.getenv("TARGET_TOTAL", "100000"))

# Jogos por página do ranking do BGG (usado para estimar trabalho restante)
GAMES_PER_PAGE = int(os.getenv("GAMES_PER_PAGE", "100"))

console = Console()


# ===========================================================================
# SCRIPT REMOTO — roda 1x por ciclo no host e devolve tudo de uma vez
# ===========================================================================
REMOTE_TEMPLATE = r"""
for ID in __IDS__; do
  echo "@@@CT:$ID"
  STATUS=$(pct status $ID 2>/dev/null | awk '{print $2}')
  echo "@@@STATUS:$STATUS"
  NAME=$(pct config $ID 2>/dev/null | sed -n 's/^hostname: //p')
  echo "@@@NAME:$NAME"
  if [ "$STATUS" = "running" ]; then
    pct exec $ID -- bash -c '
      WD=__WD__
      cd "$WD" 2>/dev/null || cd /
      LOG=$(ls -t "$WD"/logs/bgg_scraper_*.log "$WD"/bgg_scraper_*.log 2>/dev/null | head -n1)
      echo "@@@LOGNAME:$LOG"
      echo "@@@LOG_START"
      [ -n "$LOG" ] && tail -n 150 "$LOG" 2>/dev/null
      echo "@@@LOG_END"
      echo "@@@CSV_START"
      for c in "$WD"/*.csv; do [ -f "$c" ] && printf "%s|%s\n" "$(basename "$c")" "$(wc -l < "$c")"; done 2>/dev/null
      echo "@@@CSV_END"
      echo "@@@PROG_START"
      cat "$WD"/scrape_progress.json 2>/dev/null
      echo "@@@PROG_END"
      echo "@@@TMUX_START"
      S=$(tmux ls 2>/dev/null | head -n1 | cut -d: -f1)
      [ -n "$S" ] && tmux capture-pane -pt "$S" 2>/dev/null | grep -v "^[[:space:]]*$" | tail -n 12
      echo "@@@TMUX_END"
    '
  fi
  echo "@@@CT_END"
done
"""


def build_remote_script():
    return (REMOTE_TEMPLATE
            .replace("__IDS__", " ".join(CONTAINERS))
            .replace("__WD__", REMOTE_WORKDIR))


# ===========================================================================
# CONEXÃO SSH
# ===========================================================================
class SSHSession:
    def __init__(self):
        self.client = None

    def connect(self):
        self.close()
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        cli.connect(
            hostname=PROXMOX_HOST,
            port=PROXMOX_SSH_PORT,
            username=PROXMOX_USER,
            password=PROXMOX_PASS,
            timeout=12,
            banner_timeout=12,
            auth_timeout=12,
            look_for_keys=False,
            allow_agent=False,
        )
        self.client = cli

    def run(self, script, timeout=40):
        if self.client is None:
            self.connect()
        stdin, stdout, stderr = self.client.exec_command(script, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        return out

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None


# ===========================================================================
# MODELO DE DADOS + PARSING
# ===========================================================================
@dataclass
class Instance:
    cid: str
    name: str = ""
    status: str = "offline"
    log_name: str = ""
    session_games: int = None
    csv_total: int = None
    grand_total: int = None
    start_page: int = None
    end_page: int = None
    current_page: int = None
    rate: float = None
    error: str = ""
    prog_assigned: int = None   # do scrape_progress.json (total de páginas atribuídas)
    prog_done: int = None       # do scrape_progress.json (páginas já concluídas)

    @property
    def total_pages(self):
        if self.prog_assigned is not None:
            return self.prog_assigned
        if self.start_page is not None and self.end_page is not None:
            return max(0, self.end_page - self.start_page + 1)
        return None

    @property
    def pages_done(self):
        if self.prog_done is not None:
            return max(0, min(self.prog_done, self.total_pages or 10**9))
        if self.current_page is not None and self.start_page is not None:
            return max(0, min(self.current_page - self.start_page, self.total_pages or 10**9))
        return None

    @property
    def pages_left(self):
        if self.total_pages is not None and self.pages_done is not None:
            return max(0, self.total_pages - self.pages_done)
        return None

    @property
    def pct(self):
        tp = self.total_pages
        if tp and self.pages_done is not None and tp > 0:
            return min(100.0, self.pages_done / tp * 100.0)
        return 0.0

    @property
    def remaining_games(self):
        """Estimativa de jogos restantes para concluir o range da instância."""
        if self.pages_left is None:
            return None
        return int(round(self.pages_left * GAMES_PER_PAGE))

    @property
    def eta_min(self):
        """Tempo estimado (min) para a instância concluir seu range."""
        if self.rate and self.rate > 0 and self.remaining_games is not None:
            return self.remaining_games / self.rate
        return None

    @property
    def done(self):
        tp = self.total_pages
        return tp is not None and self.pages_done is not None and self.pages_done >= tp


def _to_int(s):
    try:
        return int(re.sub(r"[^\d]", "", s))
    except Exception:
        return None


def _to_float(s):
    try:
        return float(s.replace(",", "."))
    except Exception:
        return None


def parse_remote(raw):
    """Quebra a saída do script remoto em blocos por container."""
    result = {}
    for block in raw.split("@@@CT:")[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        cid = lines[0].strip()
        d = {"status": "offline", "name": "", "log_name": "",
             "log": [], "csv": [], "tmux": [], "prog": []}
        mode = None
        for ln in lines[1:]:
            if ln.startswith("@@@STATUS:"):
                d["status"] = ln.split(":", 1)[1].strip() or "offline"
            elif ln.startswith("@@@NAME:"):
                d["name"] = ln.split(":", 1)[1].strip()
            elif ln.startswith("@@@LOGNAME:"):
                d["log_name"] = os.path.basename(ln.split(":", 1)[1].strip())
            elif ln == "@@@LOG_START":
                mode = "log"
            elif ln == "@@@CSV_START":
                mode = "csv"
            elif ln == "@@@PROG_START":
                mode = "prog"
            elif ln == "@@@TMUX_START":
                mode = "tmux"
            elif ln in ("@@@LOG_END", "@@@CSV_END", "@@@PROG_END", "@@@TMUX_END"):
                mode = None
            elif ln == "@@@CT_END":
                break
            elif mode:
                d[mode].append(ln)
        result[cid] = d
    return result


def compute_instance(cid, d):
    """Transforma os dados brutos de um container num objeto Instance."""
    inst = Instance(cid=cid, name=d.get("name", ""), status=d.get("status", "offline"),
                    log_name=d.get("log_name", ""))

    if inst.status != "running":
        return inst

    logtext = "\n".join(d.get("log", []))

    # --- Range de páginas: prioriza o nome do container (ex: scrap326-550) ---
    m = re.search(r"(\d+)\s*-\s*(\d+)", inst.name)
    if m:
        inst.start_page, inst.end_page = int(m.group(1)), int(m.group(2))
    else:
        m2 = re.search(r"P[áa]ginas\s+(\d+)\s+a\s+(\d+)", logtext)
        if m2:
            inst.start_page, inst.end_page = int(m2.group(1)), int(m2.group(2))

    # A tela do tmux ACUMULA várias linhas de progresso (uma "congelada" por
    # página já processada). Precisamos sempre da MAIS RECENTE — a última que
    # contém "jogos/min". Usar re.search no texto inteiro pegaria a primeira
    # (mais antiga) e exibiria números defasados.
    progress_line = ""
    for ln in d.get("tmux", []):
        if "jogos/min" in ln:
            progress_line = ln  # mantém sempre a última encontrada

    # --- Página atual: linha de progresso mais recente, ou último "Página X/Y" do log ---
    mt = re.search(r"\[P[áa]g\s+(\d+)\]", progress_line)
    if mt:
        inst.current_page = int(mt.group(1))
    else:
        last = None
        for mm in re.finditer(r"P[áa]gina\s+(\d+)\s*/\s*(\d+)", logtext):
            last = mm
        if last:
            inst.current_page = int(last.group(1))
            if inst.end_page is None:
                inst.end_page = int(last.group(2))

    # --- Jogos da sessão (linha de progresso mais recente) ---
    ms = re.search(r"Sess[ãa]o:\s*([\d.]+)", progress_line)
    if ms:
        inst.session_games = _to_int(ms.group(1))

    # --- Total CSV+sessão (do painel) ---
    mg = re.search(r"CSV\+sess[ãa]o\):\s*([\d.]+)", progress_line)
    if mg:
        inst.grand_total = _to_int(mg.group(1))

    # --- Taxa de jogos/min: linha mais recente; fallback no último valor do log ---
    mr = re.search(r"([\d.]+)\s*jogos/min", progress_line)
    if mr:
        inst.rate = _to_float(mr.group(1))
    else:
        allr = re.findall(r"([\d.]+)\s*jogos/min", logtext)
        if allr:
            inst.rate = _to_float(allr[-1])

    # --- Total no CSV: SOMA todas as linhas de TODOS os .csv (-1 cabeçalho cada).
    #     Assim o CSV antigo preservado + o novo (redistribuído) contam juntos. ---
    csv_sum = 0
    found_csv = False
    for row in d.get("csv", []):
        if "|" not in row:
            continue
        fn, cnt = row.rsplit("|", 1)
        n = _to_int(cnt)
        if n is None:
            continue
        csv_sum += max(0, n - 1)  # remove cabeçalho de cada arquivo
        found_csv = True
    inst.csv_total = csv_sum if found_csv else None

    # --- scrape_progress.json: fonte mais confiável p/ páginas/sessão/taxa,
    #     especialmente com ranges descontínuos (redistribuição). ---
    prog_raw = "\n".join(d.get("prog", [])).strip()
    if prog_raw:
        try:
            import json
            p = json.loads(prog_raw)
            if isinstance(p, dict):
                if p.get("assigned") is not None:
                    inst.prog_assigned = int(p["assigned"])
                if p.get("done") is not None:
                    inst.prog_done = int(p["done"])
                if p.get("current") is not None:
                    inst.current_page = int(p["current"])
                if p.get("session") is not None:
                    inst.session_games = int(p["session"])
                if p.get("rate") is not None:
                    inst.rate = float(p["rate"])
        except Exception:
            pass

    return inst


# ===========================================================================
# RENDERIZAÇÃO (UI)
# ===========================================================================
def fmt(n):
    """Formata inteiro com separador de milhar pt-BR (1234 -> 1.234)."""
    if n is None:
        return "—"
    return f"{n:,}".replace(",", ".")


def fmt_rate(r):
    if r is None:
        return "—"
    return f"{r:.1f}"


def fmt_duration(minutes):
    """Converte minutos em texto legível: '2d 3h', '4h 12m', '37m 5s'."""
    if minutes is None:
        return "—"
    if minutes == float("inf"):
        return "∞"
    if minutes != minutes or minutes < 0:  # NaN ou negativo
        return "—"
    total = int(minutes * 60)
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    mm, ss = divmod(rem, 60)
    if d > 0:
        return f"{d}d {h}h {mm}m"
    if h > 0:
        return f"{h}h {mm}m"
    if mm > 0:
        return f"{mm}m {ss}s"
    return f"{ss}s"


def fmt_eta_clock(minutes):
    """Previsão de término como data/hora local."""
    if minutes is None or minutes == float("inf") or minutes != minutes or minutes < 0:
        return "—"
    finish = time.time() + minutes * 60
    return time.strftime("%d/%m %H:%M", time.localtime(finish))


def progress_bar(pct, width=24):
    filled = int(round(pct / 100.0 * width))
    filled = max(0, min(width, filled))
    if pct >= 100:
        color = "bright_green"
    elif pct >= 60:
        color = "green"
    elif pct >= 30:
        color = "yellow"
    else:
        color = "orange1"
    bar = Text()
    bar.append("█" * filled, style=color)
    bar.append("░" * (width - filled), style="grey37")
    return bar


def make_panel(inst: Instance):
    running = inst.status == "running"

    if running:
        dot = "[bold green]●[/]"
        border = "green"
    elif inst.status == "stopped":
        dot = "[bold red]●[/]"
        border = "red"
    else:
        dot = "[bold grey50]●[/]"
        border = "grey37"

    name = inst.name or "?"
    title = f"{dot} [bold white]{inst.cid}[/] [bright_cyan]({name})[/]"

    if not running:
        body = Align.center(
            Text(f"{inst.status.upper()}", style="bold red" if inst.status == "stopped" else "grey50"),
            vertical="middle",
        )
        return Panel(body, title=title, border_style=border, padding=(1, 2), height=9)

    # Barra de progresso de páginas
    bar = progress_bar(inst.pct)
    pct_txt = Text(f" {inst.pct:5.1f}%", style="bold")
    bar.append_text(pct_txt)

    pages_line = Text()
    pages_line.append(f"{fmt(inst.pages_done)}", style="bold white")
    pages_line.append(f" / {fmt(inst.total_pages)} págs", style="white")
    pages_line.append(f"   faltam {fmt(inst.pages_left)}", style="yellow")

    grid = Table.grid(padding=(0, 2))
    grid.add_column(justify="right", style="cyan", no_wrap=True)
    grid.add_column(justify="left", no_wrap=True)

    grid.add_row("Páginas", pages_line)
    grid.add_row("Progresso", bar)

    sess_txt = Text(fmt(inst.session_games), style="bold bright_green")
    grid.add_row("Sessão", sess_txt)

    csv_txt = Text(fmt(inst.csv_total), style="bold bright_blue")
    grid.add_row("CSV total", csv_txt)

    rate_txt = Text()
    rate_txt.append(fmt_rate(inst.rate), style="bold magenta")
    rate_txt.append(" jogos/min", style="magenta")
    grid.add_row("Taxa", rate_txt)

    if inst.done:
        eta_txt = Text("✓ concluído", style="bold bright_green")
    else:
        eta_txt = Text()
        eta_txt.append(fmt_duration(inst.eta_min), style="bold orange1")
        eta_txt.append(f"  (~{fmt_eta_clock(inst.eta_min)})", style="dim")
    grid.add_row("ETA", eta_txt)

    foot = Text(inst.log_name or "—", style="dim")

    body = Group(grid, Text(""), foot)
    return Panel(body, title=title, border_style=border, padding=(1, 2), height=12)


def make_header(cycle, last_err=""):
    t = Text()
    t.append("  BGG SCRAPER ", style="bold white on blue")
    t.append("  Monitor de Instâncias  ", style="bold blue")
    t.append(f"  {PROXMOX_HOST}  ", style="cyan")
    t.append(f"· atualizado {time.strftime('%H:%M:%S')} ", style="dim")
    t.append(f"· ciclo #{cycle} ", style="dim")
    if last_err:
        t.append(f"  ⚠ {last_err}", style="bold red")
    return Panel(Align.center(t), border_style="blue", padding=(0, 1))


def make_totals(instances):
    running = [i for i in instances if i.status == "running"]
    tot_sess = sum(i.session_games or 0 for i in running)
    tot_csv = sum(i.csv_total or 0 for i in instances if i.csv_total)
    tot_rate = sum(i.rate or 0 for i in running)
    tot_done = sum(i.pages_done or 0 for i in running)
    tot_pages = sum(i.total_pages or 0 for i in running)
    tot_left = sum(i.pages_left or 0 for i in running)
    n_done = sum(1 for i in running if i.done)
    avg_rate = (tot_rate / len(running)) if running else 0.0
    overall_pct = (tot_done / tot_pages * 100.0) if tot_pages else 0.0

    bar = progress_bar(overall_pct, width=40)
    bar.append(Text(f" {overall_pct:5.1f}%", style="bold"))

    t = Table.grid(padding=(0, 3))
    for _ in range(4):
        t.add_column(justify="left")
    t.add_row(
        Text.assemble(("Instâncias ativas: ", "cyan"), (f"{len(running)}/{len(instances)}", "bold white")),
        Text.assemble(("Concluídas: ", "cyan"), (f"{n_done}", "bold bright_green")),
        Text.assemble(("Sessão (soma): ", "cyan"), (fmt(tot_sess), "bold bright_green")),
        Text.assemble(("CSV (soma): ", "cyan"), (fmt(tot_csv), "bold bright_blue")),
    )
    t.add_row(
        Text.assemble(("Taxa combinada: ", "cyan"), (f"{tot_rate:.1f}", "bold magenta"), (" j/min", "magenta")),
        Text.assemble(("Média/inst: ", "cyan"), (f"{avg_rate:.1f}", "bold magenta"), (" j/min", "magenta")),
        Text.assemble(("Páginas: ", "cyan"), (f"{fmt(tot_done)}/{fmt(tot_pages)}", "bold white"),
                      ("  faltam ", "cyan"), (fmt(tot_left), "bold yellow")),
        bar,
    )
    return Panel(t, title="[bold]TOTAIS DA FROTA[/]", border_style="bright_blue", padding=(0, 2))


def make_projections(instances):
    running = [i for i in instances if i.status == "running"]
    tot_csv = sum(i.csv_total or 0 for i in instances if i.csv_total)
    tot_rate = sum(i.rate or 0 for i in running)

    # ETA da frota: termina quando a instância mais lenta concluir (rodam em paralelo)
    etas = [i.eta_min for i in running if i.eta_min is not None and not i.done]
    fleet_eta = max(etas) if etas else (0.0 if running else None)

    # ETA para a meta global (todas contribuem em paralelo na taxa combinada)
    remaining_goal = max(0, TARGET_TOTAL - tot_csv)
    goal_eta = (remaining_goal / tot_rate) if tot_rate > 0 else float("inf")
    if remaining_goal == 0:
        goal_eta = 0.0
    goal_pct = (tot_csv / TARGET_TOTAL * 100.0) if TARGET_TOTAL else 0.0

    goal_bar = progress_bar(goal_pct, width=40)
    goal_bar.append(Text(f" {goal_pct:5.1f}%", style="bold"))

    t = Table.grid(padding=(0, 3))
    for _ in range(3):
        t.add_column(justify="left")

    t.add_row(
        Text.assemble(("Meta de dados: ", "cyan"), (f"{fmt(tot_csv)} / {fmt(TARGET_TOTAL)}", "bold white")),
        Text.assemble(("Faltam p/ meta: ", "cyan"), (fmt(remaining_goal), "bold yellow")),
        goal_bar,
    )
    t.add_row(
        Text.assemble(("ETA meta (", "cyan"), (f"{fmt(TARGET_TOTAL)}", "bold white"), ("): ", "cyan"),
                      (fmt_duration(goal_eta), "bold bright_magenta")),
        Text.assemble(("Previsão meta: ", "cyan"), (fmt_eta_clock(goal_eta), "bold bright_magenta")),
        Text.assemble(("ETA frota (todas): ", "cyan"), (fmt_duration(fleet_eta), "bold orange1"),
                      ("  ~", "dim"), (fmt_eta_clock(fleet_eta), "dim")),
    )
    return Panel(t, title=f"[bold]PROJEÇÕES — META {fmt(TARGET_TOTAL)}[/]",
                 border_style="bright_magenta", padding=(0, 2))


# ===========================================================================
# LOOP PRINCIPAL
# ===========================================================================
def collect(ssh):
    """Roda o script remoto e devolve a lista de Instances (na ordem de CONTAINERS)."""
    raw = ssh.run(build_remote_script())
    parsed = parse_remote(raw)
    instances = []
    for cid in CONTAINERS:
        d = parsed.get(cid)
        if d is None:
            instances.append(Instance(cid=cid, status="offline"))
        else:
            instances.append(compute_instance(cid, d))
    return instances


def make_dashboard(instances, cycle, last_err=""):
    panels = [make_panel(i) for i in instances]
    grid = Columns(panels, equal=True, expand=True, column_first=False)
    return Group(
        make_header(cycle, last_err),
        grid,
        make_totals(instances),
        make_projections(instances),
    )


def main():
    ssh = SSHSession()
    cycle = 0
    last_err = ""

    # placeholder enquanto não há dados ainda
    placeholder = [Instance(cid=c, status="...") for c in CONTAINERS]

    with Live(make_dashboard(placeholder, 0, "conectando..."),
              console=console, screen=True, refresh_per_second=4) as live:
        while True:
            cycle += 1
            try:
                instances = collect(ssh)
                last_err = ""
            except (paramiko.SSHException, socket.error, EOFError, OSError) as e:
                last_err = f"SSH: {str(e)[:50]} (reconectando...)"
                ssh.close()
                instances = [Instance(cid=c, status="offline") for c in CONTAINERS]
            except Exception as e:
                last_err = f"{type(e).__name__}: {str(e)[:50]}"
                instances = [Instance(cid=c, status="offline") for c in CONTAINERS]

            live.update(make_dashboard(instances, cycle, last_err))

            # dorme em pequenos passos pra reagir rápido ao Ctrl+C
            slept = 0.0
            while slept < REFRESH_SECONDS:
                time.sleep(0.25)
                slept += 0.25


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[bold yellow]Monitor encerrado.[/]")
