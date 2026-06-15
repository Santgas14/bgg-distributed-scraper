#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 REDISTRIBUIDOR DE PÁGINAS — BGG SCRAPER (Proxmox)
====================================================================
Lê os logs de TODAS as instâncias, descobre quais páginas já foram
concluídas, calcula o que falta dentro do range válido (1..1779) e
REDISTRIBUI as páginas restantes igualmente entre todas as instâncias.

REGRAS DE SEGURANÇA:
  • NUNCA apaga CSVs das máquinas originais (109, 112–117).
  • Os CSVs existentes continuam contando no total (o scraper lê todos
    os CSVs da pasta e não reprocessa títulos já salvos).
  • Limpa SOMENTE os logs (depois de extrair as páginas concluídas).
  • Containers novos (118+), que só têm lixo, têm CSV+log limpos.

Como o que sobra é descontínuo, o scraper.py foi ensinado a aceitar
uma LISTA de páginas via env PAGES (ex: "60-140,1001-1020,1602").

Uso:  python redistribute.py
====================================================================
"""

import os
import sys
import time
import base64

try:
    import paramiko
except ImportError:
    print("Falta paramiko. Rode:  python -m pip install paramiko")
    sys.exit(1)

try:
    from rich.console import Console
    from rich.table import Table
    from rich import box
except ImportError:
    print("Falta rich. Rode:  python -m pip install rich")
    sys.exit(1)

console = Console()

# ===========================================================================
# CONFIGURAÇÃO
# ===========================================================================
import env_loader  # noqa: F401,E402  — carrega .env automaticamente
# Defina via variáveis de ambiente (.env) — NUNCA comite credenciais no repo.
PROXMOX_HOST = os.getenv("PVE_HOST", "")
PROXMOX_SSH_PORT = int(os.getenv("PVE_SSH_PORT", "22"))
PROXMOX_USER = os.getenv("PVE_USER", "root")
PROXMOX_PASS = os.getenv("PVE_PASS", "")

WORKDIR = "/opt/jupyter_work"
VENV_ACTIVATE = "venv/bin/activate"
SCRAPER_FILE = "scraper.py"
LOCAL_SCRAPER_PATH = os.getenv("LOCAL_SCRAPER_PATH", "scraper.py")
REDIS_CSV = "bgg_ranking_redis.csv"   # CSV NOVO p/ os dados redistribuídos (não colide com os antigos)
TMUX_SESSION = "scraper"

# Universo de páginas VÁLIDAS do BGG
MIN_PAGE = 1
MAX_PAGE = 1779

# Originais: PRESERVAR CSV, limpar só log. Novos: limpar CSV+log.
ORIGINAL_CTIDS = [109, 112, 113, 114, 115, 116, 117]
NEW_CTIDS = [118, 119, 120, 121, 122, 123, 124, 125, 126]

BGG_USER = os.getenv("BGG_USER", "")
BGG_PASS = os.getenv("BGG_PASS", "")

RENAME_HOSTS = True        # renomear containers p/ refletir o novo span
AUTO_CONFIRM = False


# ===========================================================================
# SSH / HOST
# ===========================================================================
class Host:
    def __init__(self):
        self.client = None

    def connect(self):
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        cli.connect(hostname=PROXMOX_HOST, port=PROXMOX_SSH_PORT,
                    username=PROXMOX_USER, password=PROXMOX_PASS,
                    timeout=15, look_for_keys=False, allow_agent=False)
        self.client = cli

    def run(self, cmd, timeout=600):
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def pct_exec(self, cid, inner_bash, timeout=180):
        b = base64.b64encode(inner_bash.encode("utf-8")).decode("ascii")
        cmd = f'pct exec {cid} -- bash -c "echo {b} | base64 -d | bash"'
        return self.run(cmd, timeout=timeout)

    def write_file(self, cid, remote_path, content, make_exec=False):
        if isinstance(content, str):
            content = content.encode("utf-8")
        b = base64.b64encode(content).decode("ascii")
        chmod = f" && chmod +x {remote_path}" if make_exec else ""
        inner = f"echo {b} | base64 -d > {remote_path}{chmod}"
        return self.pct_exec(cid, inner, timeout=120)

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass


# ===========================================================================
# HELPERS
# ===========================================================================
import re


def ct_status(host, cid):
    rc, out, err = host.run(f"pct status {cid}")
    if rc != 0:
        return "absent"
    parts = out.strip().split()
    return parts[-1] if parts else "unknown"


def ct_hostname(host, cid):
    rc, out, err = host.run(f"pct config {cid}")
    m = re.search(r"^hostname:\s*(.+)$", out, re.MULTILINE)
    return m.group(1).strip() if m else f"ct{cid}"


def wait_status(host, cid, target="running", timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ct_status(host, cid) == target:
            return True
        time.sleep(2)
    return False


def wait_exec_ready(host, cid, timeout=150):
    t0 = time.time()
    while time.time() - t0 < timeout:
        rc, out, err = host.pct_exec(cid, "echo READY", timeout=25)
        if "READY" in out:
            return True
        time.sleep(3)
    return False


def collect_state(host, cid):
    """Lê logs e CSVs do container. Retorna dict com done(set), csv_rows(int)."""
    logs = f"{WORKDIR}/logs/bgg_scraper_*.log {WORKDIR}/bgg_scraper_*.log"
    inner = (
        f"echo '@@OK'; grep -hoE 'Página [0-9]+ OK' {logs} 2>/dev/null; "
        f"echo '@@SKIP'; grep -hoE 'da página [0-9]+ já' {logs} 2>/dev/null; "
        f"echo '@@CSV'; for c in {WORKDIR}/bgg_ranking*.csv; do "
        f"[ -f \"$c\" ] && wc -l \"$c\"; done 2>/dev/null"
    )
    rc, out, err = host.pct_exec(cid, inner, timeout=120)
    done = set()
    csv_rows = 0
    section = None
    for line in out.splitlines():
        if line.strip() == "@@OK":
            section = "ok"; continue
        if line.strip() == "@@SKIP":
            section = "skip"; continue
        if line.strip() == "@@CSV":
            section = "csv"; continue
        if section in ("ok", "skip"):
            m = re.search(r"(\d+)", line)
            if m:
                done.add(int(m.group(1)))
        elif section == "csv":
            m = re.match(r"\s*(\d+)\s", line)
            if m:
                csv_rows += max(0, int(m.group(1)) - 1)  # tira cabeçalho
    return {"done": done, "csv_rows": csv_rows}


def compress_pages(pages):
    """[60,61,62,1001] -> '60-62,1001'."""
    if not pages:
        return ""
    pages = sorted(pages)
    parts = []
    start = prev = pages[0]
    for p in pages[1:]:
        if p == prev + 1:
            prev = p
        else:
            parts.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = p
    parts.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ",".join(parts)


def split_equally(items, n):
    """Divide a lista em n fatias quase iguais (contíguas por índice)."""
    out, idx = [], 0
    k, m = divmod(len(items), n)
    for i in range(n):
        size = k + (1 if i < m else 0)
        out.append(items[idx:idx + size])
        idx += size
    return out


# ===========================================================================
# LAUNCH
# ===========================================================================
def build_launch_script(pages_spec):
    lines = [
        "#!/bin/bash",
        f"cd {WORKDIR}",
        f"source {VENV_ACTIVATE}",
        f"export PAGES='{pages_spec}'",
        f"export OUTPUT_CSV='{REDIS_CSV}'",
    ]
    if BGG_USER:
        lines.append(f"export BGG_USER='{BGG_USER}'")
    if BGG_PASS:
        lines.append(f"export BGG_PASS='{BGG_PASS}'")
    lines.append(f"exec python {SCRAPER_FILE}")
    return "\n".join(lines) + "\n"


def clean_container(host, cid, is_original):
    """Limpa logs (e CSVs só dos novos). NUNCA apaga CSV de original."""
    if is_original:
        # SÓ logs/progresso/screenshots. CSVs preservados.
        inner = (
            f"cd {WORKDIR} && "
            f"rm -f bgg_scraper_*.log logs/run.out scrape_progress.json 2>/dev/null; "
            f"rm -rf screenshots logs/bgg_scraper_*.log 2>/dev/null; "
            f"mkdir -p logs; true"
        )
    else:
        inner = (
            f"cd {WORKDIR} && "
            f"rm -f bgg_ranking*.csv bgg_scraper_*.log logs/run.out scrape_progress.json 2>/dev/null; "
            f"rm -rf screenshots logs/bgg_scraper_*.log 2>/dev/null; "
            f"mkdir -p logs; true"
        )
    host.pct_exec(cid, inner, timeout=60)


def launch(host, cid, pages_spec):
    """Sobe o scraper no tmux com a lista de páginas e verifica com pgrep."""
    script = build_launch_script(pages_spec)
    host.write_file(cid, f"{WORKDIR}/run_scraper.sh", script, make_exec=True)
    launch_cmd = (
        f"cd {WORKDIR} && mkdir -p logs && "
        f"tmux kill-session -t {TMUX_SESSION} 2>/dev/null; "
        f"tmux new-session -d -s {TMUX_SESSION} -c {WORKDIR}; "
        f"tmux send-keys -t {TMUX_SESSION} "
        f"'./run_scraper.sh 2>&1 | tee -a logs/run.out' Enter; true"
    )
    host.pct_exec(cid, launch_cmd, timeout=60)

    verify = (
        "sleep 5; echo '@@PG'; pgrep -fa 'scraper.py' 2>/dev/null | head -n 2; "
        f"echo '@@OUT'; tail -n 10 {WORKDIR}/logs/run.out 2>/dev/null"
    )
    rc, out, err = host.pct_exec(cid, verify, timeout=60)
    pg = out.split("@@PG", 1)[-1].split("@@OUT", 1)[0]
    outtail = out.split("@@OUT", 1)[-1].strip()
    running = "scraper.py" in pg
    return running, (outtail[-260:] if not running else "")


# ===========================================================================
# MAIN
# ===========================================================================
def main():
    console.rule("[bold]Redistribuidor de Páginas — BGG Scraper[/]")
    host = Host()
    try:
        console.print("[dim]Conectando ao host...[/]")
        host.connect()
    except Exception as e:
        console.print(f"[red]Falha SSH: {e}[/]")
        return

    # 1) Descobre containers existentes
    console.print("[dim]Verificando containers...[/]")
    originals, news = [], []
    for cid in ORIGINAL_CTIDS:
        if ct_status(host, cid) != "absent":
            originals.append(cid)
    for cid in NEW_CTIDS:
        if ct_status(host, cid) != "absent":
            news.append(cid)
    workers = sorted(originals + news)
    if not workers:
        console.print("[red]Nenhum container encontrado.[/]")
        return

    # 2) Lê estado dos ORIGINAIS (páginas concluídas + linhas de CSV)
    console.print("[dim]Lendo logs e CSVs (isso não altera nada)...[/]")
    done_global = set()
    csv_total_existing = 0
    per_ct = {}  # cid -> dict(done, csv_rows, hostname, is_original)
    for cid in workers:
        is_orig = cid in originals
        st = collect_state(host, cid)
        hn = ct_hostname(host, cid)
        per_ct[cid] = {"done": st["done"], "csv_rows": st["csv_rows"],
                       "hostname": hn, "is_original": is_orig}
        csv_total_existing += st["csv_rows"]
        if is_orig:
            # Só as concluídas dos ORIGINAIS contam como "feito" (CSV preservado).
            done_global |= st["done"]

    # 3) Calcula o que falta dentro do universo válido
    universe = set(range(MIN_PAGE, MAX_PAGE + 1))
    remaining = sorted(universe - done_global)

    # 4) Distribui igualmente entre todos os workers
    slices = split_equally(remaining, len(workers))
    assignment = {}  # cid -> (spec, count, min, max)
    for cid, sl in zip(workers, slices):
        spec = compress_pages(sl)
        assignment[cid] = {
            "spec": spec, "count": len(sl),
            "min": (sl[0] if sl else 0), "max": (sl[-1] if sl else 0),
        }

    # 5) Relatório
    rep = Table(title="ESTADO ATUAL + NOVA DISTRIBUIÇÃO", box=box.ROUNDED, header_style="bold cyan")
    rep.add_column("CT", justify="right")
    rep.add_column("Hostname atual")
    rep.add_column("Tipo")
    rep.add_column("Págs concluídas", justify="right")
    rep.add_column("Linhas CSV", justify="right")
    rep.add_column("Novo lote (págs)", justify="right")
    rep.add_column("Novo range", justify="center")
    for cid in workers:
        info = per_ct[cid]
        a = assignment[cid]
        rep.add_row(
            str(cid), info["hostname"],
            "original" if info["is_original"] else "novo",
            str(len(info["done"])) if info["is_original"] else "—",
            str(info["csv_rows"]),
            str(a["count"]),
            f"{a['min']}–{a['max']}" if a["count"] else "—",
        )
    console.print(rep)
    console.print(
        f"[bold]Universo:[/] {MIN_PAGE}–{MAX_PAGE} ({len(universe)} págs)   "
        f"[bold]Já concluídas:[/] {len(done_global)}   "
        f"[bold]Faltam:[/] {len(remaining)}   "
        f"[bold]Workers:[/] {len(workers)}   "
        f"[bold]~págs/worker:[/] {len(remaining)//len(workers)}"
    )
    console.print(
        f"[bold green]Dados já existentes nos CSVs (preservados, somados):[/] {csv_total_existing}"
    )
    console.print("[yellow]CSVs dos originais NÃO serão apagados. Só os logs (após esta leitura).[/]")

    if not AUTO_CONFIRM:
        resp = input("\nAplicar a redistribuição e reiniciar todos? [s/N]: ").strip().lower()
        if resp not in ("s", "sim", "y", "yes"):
            console.print("[yellow]Cancelado. Nada foi alterado.[/]")
            return

    # 6) Upload do scraper.py patcheado para todos
    console.print("\n[dim]Enviando scraper.py (com suporte a PAGES) para todos...[/]")
    try:
        with open(LOCAL_SCRAPER_PATH, "rb") as f:
            scraper_bytes = f.read()
    except Exception as e:
        console.print(f"[red]Não consegui ler o scraper local: {e}[/]")
        return

    # 7) Aplica em cada worker
    results = []
    for cid in workers:
        info = per_ct[cid]
        a = assignment[cid]
        console.print(f"\n[bold cyan]▶ {cid} ({info['hostname']})[/]  "
                      f"{a['count']} págs → {a['min']}–{a['max']}")
        with console.status(f"Configurando {cid}..."):
            if ct_status(host, cid) != "running":
                host.run(f"pct start {cid}", timeout=120)
                wait_status(host, cid, "running", timeout=120)
            if not wait_exec_ready(host, cid, timeout=180):
                results.append((cid, "[red]sem resposta[/]", ""))
                console.print("   [red]container não respondeu[/]")
                continue

            host.write_file(cid, f"{WORKDIR}/{SCRAPER_FILE}", scraper_bytes)
            clean_container(host, cid, info["is_original"])
            if RENAME_HOSTS and a["count"]:
                host.run(f"pct set {cid} --hostname scrap{a['min']}-{a['max']}", timeout=60)

            if not a["spec"]:
                results.append((cid, "[yellow]sem páginas[/]", ""))
                console.print("   [yellow]nada a fazer (lote vazio)[/]")
                continue

            running, diag = launch(host, cid, a["spec"])
        if running:
            results.append((cid, "[green]rodando[/]", ""))
            console.print("   [green]✓ scraper rodando[/]")
        else:
            results.append((cid, "[red]não subiu[/]", diag))
            console.print(f"   [red]✗ não subiu[/]  [dim]{diag}[/]")

    # 8) Resumo
    console.print()
    t = Table(title="RESULTADO", box=box.ROUNDED, header_style="bold green")
    t.add_column("CT", justify="right")
    t.add_column("Novo range", justify="center")
    t.add_column("Págs", justify="right")
    t.add_column("Status")
    for cid in workers:
        a = assignment[cid]
        status = next((s for (c, s, d) in results if c == cid), "—")
        t.add_row(str(cid), f"{a['min']}–{a['max']}" if a["count"] else "—",
                  str(a["count"]), status)
    console.print(t)
    ok = sum(1 for (_, s, _) in results if "rodando" in s)
    console.print(f"\n[bold]{ok}/{len(workers)}[/] instâncias rodando com a nova distribuição.")
    console.print(f"[dim]Dados preservados nos CSVs: {csv_total_existing} (continuam contando).[/]")
    host.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrompido.[/]")
