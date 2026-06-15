#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 RECONSTRUTOR DE CONTAINERS BLOQUEADOS — BGG SCRAPER (Proxmox)
====================================================================
Containers cujo IP foi bloqueado/barrado pela Cloudflare não conseguem
mais acessar o BGG. Este script RECONSTRÓI cada um clonando o container
saudável (109), o que resolve dois problemas de uma vez:

  • O clone recebe um MAC NOVO  -> novo IP via DHCP -> sai do bloqueio.
  • O clone herda a SESSÃO VÁLIDA do 109 (bgg_state.json) -> não precisa
    logar (não encosta no /login protegido por Cloudflare/Turnstile).

E preserva 100% dos dados do container quebrado:
  1. Faz backup (no host) dos CSVs + logs + run_scraper.sh + progresso.
  2. Destrói o container bloqueado (libera o VMID e o IP ruim).
  3. Clona o 109 para o MESMO VMID/hostname (IP novo + sessão boa).
  4. Restaura os dados do container quebrado por cima (mantém o
     bgg_state.json do 109).
  5. Relança o scraper, que retoma o range dele sem relogar.

Os backups ficam guardados no host (não são apagados).

Uso:  python rebuild.py
====================================================================
"""

import os
import re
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
TMUX_SESSION = "scraper"

# Container saudável que será clonado (IP limpo + sessão válida).
SOURCE_CTID = int(os.getenv("SOURCE_CTID", "109"))

# Containers bloqueados a reconstruir.
BROKEN_CTIDS = [122, 125, 126]

# Onde guardar os backups no host (NÃO são apagados).
HOST_BACKUP_DIR = "/root/bgg_rebuild_backups"

ONBOOT = True
FULL_CLONE = True
SNAPNAME = "rebuildsnap"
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

    def run(self, cmd, timeout=900):
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def pct_exec(self, cid, inner, timeout=180):
        b = base64.b64encode(inner.encode("utf-8")).decode("ascii")
        return self.run(f'pct exec {cid} -- bash -c "echo {b} | base64 -d | bash"', timeout=timeout)

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass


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


def wait_status(host, cid, target, timeout=180):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ct_status(host, cid) == target:
            return True
        time.sleep(2)
    return False


def wait_exec_ready(host, cid, timeout=200):
    t0 = time.time()
    while time.time() - t0 < timeout:
        rc, out, err = host.pct_exec(cid, "echo READY", timeout=25)
        if "READY" in out:
            return True
        time.sleep(3)
    return False


def get_ip(host, cid):
    rc, out, err = host.pct_exec(cid, "hostname -I 2>/dev/null | awk '{print $1}'", timeout=30)
    ips = [l.strip() for l in out.splitlines() if l.strip()]
    return ips[-1] if ips else "—"


# ===========================================================================
# ETAPAS DA RECONSTRUÇÃO
# ===========================================================================
def backup_container(host, cid):
    """Empacota dados do container (CSV+logs+run_scraper.sh+progresso) e puxa
    pro host. NÃO inclui bgg_state.json (vamos usar a sessão boa do 109).
    Retorna (host_tgz_path, hostname, pages_spec) ou (None, ...) em falha."""
    hostname = ct_hostname(host, cid)

    # lê o PAGES do run_scraper.sh atual (pra registro/relatório)
    rc, out, err = host.pct_exec(
        cid, f"grep -hoE \"PAGES='[^']*'\" {WORKDIR}/run_scraper.sh 2>/dev/null | head -1", timeout=40)
    mp = re.search(r"PAGES='([^']*)'", out)
    pages_spec = mp.group(1) if mp else ""

    # empacota dentro do container
    pack = (
        f"cd {WORKDIR} && rm -f /tmp/ct_backup.tgz 2>/dev/null; "
        f"tar czf /tmp/ct_backup.tgz "
        f"bgg_ranking*.csv bgg_scraper_*.log run_scraper.sh scrape_progress.json logs "
        f"2>/dev/null; ls -l /tmp/ct_backup.tgz 2>/dev/null | awk '{{print $5}}'"
    )
    rc, out, err = host.pct_exec(cid, pack, timeout=300)
    size = re.findall(r"\d+", out)
    if not size:
        return None, hostname, pages_spec

    # puxa pro host
    host.run(f"mkdir -p {HOST_BACKUP_DIR}", timeout=30)
    ts = time.strftime("%Y%m%d_%H%M%S")
    host_tgz = f"{HOST_BACKUP_DIR}/ct{cid}_{ts}.tgz"
    rc, out, err = host.run(f"pct pull {cid} /tmp/ct_backup.tgz {host_tgz} 2>&1", timeout=300)
    if rc != 0:
        return None, hostname, pages_spec
    # confere que o backup no host não está vazio
    rc, out, err = host.run(f"test -s {host_tgz} && stat -c%s {host_tgz} || echo 0", timeout=30)
    bytes_ = re.findall(r"\d+", out)
    if not bytes_ or int(bytes_[-1]) < 100:
        return None, hostname, pages_spec
    return host_tgz, hostname, pages_spec


def restore_into(host, cid, host_tgz):
    """Manda o backup pro container novo e restaura por cima, limpando os dados
    herdados do 109 mas PRESERVANDO o bgg_state.json (sessão válida do 109)."""
    rc, out, err = host.run(f"pct push {cid} {host_tgz} /tmp/ct_restore.tgz 2>&1", timeout=300)
    if rc != 0:
        return False, f"push falhou: {(err or out)[:80]}"
    restore = (
        f"cd {WORKDIR} && "
        # remove os dados herdados do 109 (mantém venv, scraper.py, bgg_state.json)
        f"rm -f bgg_ranking*.csv bgg_scraper_*.log scrape_progress.json 2>/dev/null; "
        f"rm -rf logs screenshots 2>/dev/null; mkdir -p logs; "
        # restaura os dados do container quebrado por cima
        f"tar xzf /tmp/ct_restore.tgz -C {WORKDIR} 2>/dev/null; "
        f"echo DONE"
    )
    rc, out, err = host.pct_exec(cid, restore, timeout=300)
    return ("DONE" in out), ("ok" if "DONE" in out else (err or out)[:80])


def relaunch(host, cid):
    """Sobe o scraper (run_scraper.sh restaurado, com o PAGES) no tmux e verifica."""
    launch = (
        f"cd {WORKDIR} && mkdir -p logs && "
        f"if [ ! -f run_scraper.sh ]; then echo NO_SCRIPT; exit 0; fi; "
        f"tmux kill-session -t {TMUX_SESSION} 2>/dev/null; "
        f"tmux new-session -d -s {TMUX_SESSION} -c {WORKDIR}; "
        f"tmux send-keys -t {TMUX_SESSION} './run_scraper.sh 2>&1 | tee -a logs/run.out' Enter; "
        f"sleep 8; "
        f"echo '@@PG'; pgrep -f 'python.*scrap' >/dev/null && echo OK || echo FAIL; "
        f"echo '@@OUT'; tail -n 8 logs/run.out 2>/dev/null"
    )
    rc, out, err = host.pct_exec(cid, launch, timeout=90)
    running = "OK" in out.split("@@PG", 1)[-1].split("@@OUT", 1)[0]
    diag = out.split("@@OUT", 1)[-1].strip()[-260:]
    return running, diag


# ===========================================================================
# MAIN
# ===========================================================================
def main():
    console.rule("[bold]Reconstrutor de Containers Bloqueados — BGG Scraper[/]")
    console.print(
        f"Vai reconstruir {BROKEN_CTIDS} clonando o CT {SOURCE_CTID} (IP novo + sessão válida)."
    )
    console.print("[yellow]Os containers bloqueados serão DESTRUÍDOS e recriados com os mesmos "
                  "VMIDs. Os dados (CSV/logs) são preservados via backup no host.[/]")

    host = Host()
    try:
        console.print("[dim]Conectando ao host...[/]")
        host.connect()
    except Exception as e:
        console.print(f"[red]Falha SSH: {e}[/]")
        return

    # valida fonte
    if ct_status(host, SOURCE_CTID) != "running":
        console.print(f"[red]CT fonte {SOURCE_CTID} não está running. Abortando.[/]")
        return
    src_hostname = ct_hostname(host, SOURCE_CTID)

    # quais alvos existem
    targets = [c for c in BROKEN_CTIDS if ct_status(host, c) != "absent"]
    missing = [c for c in BROKEN_CTIDS if ct_status(host, c) == "absent"]
    if missing:
        console.print(f"[yellow]Ignorando (não existem): {missing}[/]")
    if not targets:
        console.print("[red]Nenhum alvo válido.[/]")
        return

    if not AUTO_CONFIRM:
        resp = input(f"\nConfirma reconstruir {targets} a partir do {SOURCE_CTID}? [s/N]: ").strip().lower()
        if resp not in ("s", "sim", "y", "yes"):
            console.print("[yellow]Cancelado. Nada foi alterado.[/]")
            return

    # ----- 1) BACKUP de todos ANTES de destruir qualquer coisa -----
    console.print("\n[bold]1) Backup dos dados (no host)...[/]")
    backups = {}  # cid -> (host_tgz, hostname, pages)
    for cid in list(targets):
        host_tgz, hn, pages = backup_container(host, cid)
        if not host_tgz:
            console.print(f"  [red]CT {cid}: BACKUP FALHOU — será PULADO (não vou destruir sem backup).[/]")
            targets.remove(cid)
            continue
        backups[cid] = (host_tgz, hn, pages)
        console.print(f"  [green]CT {cid}[/] ({hn}): backup ok → {host_tgz}  [dim]PAGES={pages[:40]}[/]")

    if not targets:
        console.print("[red]Nenhum backup bem-sucedido. Abortando sem destruir nada.[/]")
        return

    # ----- 2) Snapshot do 109 para clonar sem pará-lo -----
    console.print(f"\n[bold]2) Snapshot do CT {SOURCE_CTID}...[/]")
    host.run(f"pct delsnapshot {SOURCE_CTID} {SNAPNAME}", timeout=120)  # remove antigo (ignora erro)
    rc, out, err = host.run(f"pct snapshot {SOURCE_CTID} {SNAPNAME}", timeout=600)
    if rc != 0:
        console.print(f"  [red]Falha no snapshot: {(err or out).strip()[:120]}[/]")
        console.print("  [yellow]Storage pode não suportar snapshot. Abortando (backups preservados).[/]")
        return
    console.print(f"  [green]✓ snapshot '{SNAPNAME}' criado (109 segue rodando).[/]")

    # ----- 3) Reconstruir cada alvo -----
    results = []
    try:
        for cid in targets:
            host_tgz, hn, pages = backups[cid]
            console.print(f"\n[bold cyan]▶ Reconstruindo {cid} ({hn})[/]")
            old_ip = get_ip(host, cid) if ct_status(host, cid) == "running" else "—"

            with console.status(f"[{cid}] parando e destruindo..."):
                host.pct_exec(cid, "pkill -9 -f 'python.*scrap' 2>/dev/null; true", timeout=30)
                host.run(f"pct stop {cid}", timeout=120)
                wait_status(host, cid, "stopped", timeout=120)
                rc, out, err = host.run(f"pct destroy {cid} --purge 1", timeout=300)
                if ct_status(host, cid) != "absent":
                    results.append((cid, hn, old_ip, "—", "[red]destroy falhou[/]"))
                    console.print(f"  [red]✗ destroy falhou: {(err or out)[:80]}[/]")
                    continue

            with console.status(f"[{cid}] clonando do {SOURCE_CTID}..."):
                opts = f"--hostname {hn} --snapname {SNAPNAME}"
                if FULL_CLONE:
                    opts += " --full"
                rc, out, err = host.run(f"pct clone {SOURCE_CTID} {cid} {opts}", timeout=3600)
                if rc != 0:
                    results.append((cid, hn, old_ip, "—", "[red]clone falhou[/]"))
                    console.print(f"  [red]✗ clone falhou: {(err or out)[:100]}[/]")
                    continue
                if ONBOOT:
                    host.run(f"pct set {cid} --onboot 1", timeout=60)
                host.run(f"pct start {cid}", timeout=120)
                if not wait_status(host, cid, "running", timeout=150) or not wait_exec_ready(host, cid, timeout=200):
                    results.append((cid, hn, old_ip, "—", "[red]não subiu[/]"))
                    console.print(f"  [red]✗ container não respondeu após clone[/]")
                    continue

            new_ip = get_ip(host, cid)
            with console.status(f"[{cid}] restaurando dados e religando..."):
                ok, msg = restore_into(host, cid, host_tgz)
                if not ok:
                    results.append((cid, hn, old_ip, new_ip, f"[red]restore: {msg}[/]"))
                    console.print(f"  [red]✗ restore falhou: {msg}[/]")
                    continue
                running, diag = relaunch(host, cid)

            if running:
                results.append((cid, hn, old_ip, new_ip, "[green]rodando[/]"))
                console.print(f"  [green]✓ reconstruído e rodando[/]  IP {old_ip} → [bold]{new_ip}[/]")
            else:
                results.append((cid, hn, old_ip, new_ip, "[red]não subiu o scraper[/]"))
                console.print(f"  [red]✗ scraper não subiu[/]  [dim]{diag}[/]")
    finally:
        host.run(f"pct delsnapshot {SOURCE_CTID} {SNAPNAME}", timeout=120)
        console.print(f"\n[dim]Snapshot '{SNAPNAME}' removido do {SOURCE_CTID}.[/]")

    # ----- Resumo -----
    console.print()
    t = Table(title="RESULTADO DA RECONSTRUÇÃO", box=box.ROUNDED, header_style="bold green")
    t.add_column("CT", justify="right")
    t.add_column("Hostname")
    t.add_column("IP antigo")
    t.add_column("IP novo")
    t.add_column("Status")
    for cid, hn, oip, nip, st in results:
        t.add_row(str(cid), hn, oip, nip, st)
    console.print(t)
    ok = sum(1 for r in results if "rodando" in r[4])
    console.print(f"\n[bold]{ok}/{len(results)}[/] reconstruídos e rodando.")
    console.print(f"[dim]Backups guardados em {HOST_BACKUP_DIR} (no host) — não foram apagados.[/]")
    host.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrompido.[/]")
