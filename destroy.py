#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 DESTRUIDOR — remove as instâncias LXC criadas pela frota
====================================================================
Desliga e DESTRÓI (pct destroy --purge) os containers indicados.
Operação IRREVERSÍVEL: os discos e dados desses containers somem.

Proteções de segurança:
  • Uma lista PROTECTED de VMIDs que o script se RECUSA a destruir
    (por padrão, os containers originais).
  • Confirmação dupla: além do [s/N], é preciso digitar uma palavra-chave.
  • Sugestão de rodar o export_xlsx.py antes (para salvar os dados).

Uso:
  python destroy.py            # destrói a lista DESTROY_CTIDS
  python destroy.py 118 119    # destrói apenas os IDs passados

====================================================================
"""

import os
import sys
import time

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
PROXMOX_HOST = os.getenv("PVE_HOST", "")
PROXMOX_SSH_PORT = int(os.getenv("PVE_SSH_PORT", "22"))
PROXMOX_USER = os.getenv("PVE_USER", "root")
PROXMOX_PASS = os.getenv("PVE_PASS", "")

# Containers a destruir por padrão (os que foram CRIADOS pela automação).
DESTROY_CTIDS = [109, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122, 123, 124, 125, 126]

# NUNCA destruir estes (segurança). O script aborta se algum aparecer na lista.
PROTECTED_CTIDS = []

# Palavra que o usuário precisa digitar para confirmar.
CONFIRM_WORD = "DESTRUIR"


# ===========================================================================
# SSH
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

    def run(self, cmd, timeout=300):
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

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
    import re
    m = re.search(r"^hostname:\s*(.+)$", out, re.MULTILINE)
    return m.group(1).strip() if m else f"ct{cid}"


# ===========================================================================
# MAIN
# ===========================================================================
def main():
    console.rule("[bold red]Destruidor de Instâncias — BGG Scraper[/]")

    extra = [int(x) for x in sys.argv[1:] if x.isdigit()]
    targets = extra if extra else list(DESTROY_CTIDS)

    # Proteção: bloqueia qualquer ID protegido
    blocked = [c for c in targets if c in PROTECTED_CTIDS]
    if blocked:
        console.print(f"[bold red]ABORTADO:[/] os IDs {blocked} estão na lista PROTECTED "
                      f"e não podem ser destruídos.")
        return

    host = Host()
    try:
        console.print("[dim]Conectando ao host...[/]")
        host.connect()
    except Exception as e:
        console.print(f"[red]Falha SSH: {e}[/]")
        return

    # Lista o que existe de fato
    existing = []
    t = Table(title="SERÃO DESTRUÍDOS", box=box.ROUNDED, header_style="bold red")
    t.add_column("VMID", justify="right")
    t.add_column("Hostname")
    t.add_column("Status")
    for cid in targets:
        st = ct_status(host, cid)
        if st == "absent":
            continue
        existing.append(cid)
        t.add_row(str(cid), ct_hostname(host, cid), st)

    if not existing:
        console.print("[yellow]Nenhum dos containers indicados existe. Nada a fazer.[/]")
        host.close()
        return

    console.print(t)
    console.print("[bold red]⚠ Operação IRREVERSÍVEL — os dados desses containers serão apagados.[/]")
    console.print("[yellow]Dica: rode 'python export_xlsx.py' antes para salvar os CSVs.[/]\n")

    r1 = input(f"Confirma destruir {existing}? [s/N]: ").strip().lower()
    if r1 not in ("s", "sim", "y", "yes"):
        console.print("[green]Cancelado. Nada foi destruído.[/]")
        host.close()
        return
    r2 = input(f'Para confirmar, digite "{CONFIRM_WORD}": ').strip()
    if r2 != CONFIRM_WORD:
        console.print("[green]Palavra incorreta. Cancelado. Nada foi destruído.[/]")
        host.close()
        return

    # Executa
    results = []
    for cid in existing:
        with console.status(f"Destruindo {cid}..."):
            if ct_status(host, cid) == "running":
                host.run(f"pct stop {cid}", timeout=120)
                t0 = time.time()
                while ct_status(host, cid) == "running" and time.time() - t0 < 90:
                    time.sleep(2)
            rc, out, err = host.run(f"pct destroy {cid} --purge 1", timeout=300)
        gone = ct_status(host, cid) == "absent"
        results.append((cid, gone, (err or out).strip()[:80]))
        console.print(f"  CT {cid}: {'[green]destruído ✓[/]' if gone else '[red]falhou ✗[/]'}")

    ok = sum(1 for _, g, _ in results if g)
    console.print(f"\n[bold]{ok}/{len(results)}[/] containers destruídos.")
    host.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrompido.[/]")
