#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 EXPORTADOR — baixa todos os CSVs da frota e gera um XLSX único
====================================================================
Percorre todas as instâncias, baixa QUALQUER arquivo .csv presente em
/opt/jupyter_work (há vários, de execuções diferentes), junta tudo,
remove duplicatas (por título, preferindo linhas extraídas com sucesso),
faz uma conversão de tipos leve e salva um único arquivo .xlsx aqui na
sua máquina.

Caminho dos dados:  container --(tar + pct pull)--> host --(SFTP)--> seu PC

Uso:  python export_xlsx.py
====================================================================
"""

import os
import sys
import time
import tarfile
import tempfile
import glob

try:
    import paramiko
except ImportError:
    print("Falta paramiko. Rode:  python -m pip install paramiko")
    sys.exit(1)

try:
    import pandas as pd
except ImportError:
    print("Falta pandas/openpyxl. Rode:  python -m pip install pandas openpyxl")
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

WORKDIR = "/opt/jupyter_work"

# Instâncias de onde baixar (as que não existirem/estiverem paradas são puladas)
CONTAINERS = [109, 112, 113, 114, 115, 116, 117,
              118, 119, 120, 121, 122, 123, 124, 125, 126]

# Saída local
OUTPUT_XLSX = os.getenv("OUTPUT_XLSX", "bgg_dataset.xlsx")
DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "export_download")

# Chave de deduplicação ("title" ou "game_path" se existir nos CSVs)
DEDUP_KEY = "title"

# Colunas que tentaremos converter para número
NUMERIC_COLS = ["year", "geek_rating", "avg_rating", "num_voters"]

# Ordem canônica das colunas no XLSX final
COLUMNS = [
    "rank", "title", "year", "description", "geek_rating", "avg_rating",
    "num_voters", "price", "num_players", "play_time", "suggested_age",
    "complexity", "designers", "artists", "publishers", "developer",
    "categories", "mechanisms", "relationship",
]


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

    def run(self, cmd, timeout=600):
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out

    def pct_exec(self, cid, inner, timeout=300):
        import base64
        b = base64.b64encode(inner.encode("utf-8")).decode("ascii")
        return self.run(f'pct exec {cid} -- bash -c "echo {b} | base64 -d | bash"', timeout=timeout)

    def sftp_get(self, remote, local):
        sftp = self.client.open_sftp()
        try:
            sftp.get(remote, local)
        finally:
            sftp.close()

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass


def ct_status(host, cid):
    rc, out = host.run(f"pct status {cid}")
    if rc != 0:
        return "absent"
    parts = out.strip().split()
    return parts[-1] if parts else "unknown"


# ===========================================================================
# DOWNLOAD
# ===========================================================================
def download_csvs(host, cid, dest_dir):
    """Empacota os .csv do container, traz pro host e baixa via SFTP. Extrai
    em dest_dir/ct<cid>/. Retorna a quantidade de arquivos .csv obtidos."""
    pack = (
        f"cd {WORKDIR} && rm -f /tmp/export_csv.tgz 2>/dev/null; "
        f"n=$(ls -1 *.csv 2>/dev/null | wc -l); "
        f"if [ \"$n\" -gt 0 ]; then tar czf /tmp/export_csv.tgz *.csv 2>/dev/null; fi; "
        f"echo COUNT=$n"
    )
    rc, out = host.pct_exec(cid, pack, timeout=300)
    n = 0
    for line in out.splitlines():
        if line.strip().startswith("COUNT="):
            try:
                n = int(line.strip().split("=", 1)[1])
            except ValueError:
                n = 0
    if n == 0:
        return 0

    host_tmp = f"/tmp/export_ct{cid}.tgz"
    rc, out = host.run(f"pct pull {cid} /tmp/export_csv.tgz {host_tmp} 2>&1", timeout=300)
    if rc != 0:
        console.print(f"    [red]falha no pct pull: {out.strip()[:80]}[/]")
        return 0

    ct_dir = os.path.join(dest_dir, f"ct{cid}")
    os.makedirs(ct_dir, exist_ok=True)
    local_tgz = os.path.join(ct_dir, "csvs.tgz")
    host.sftp_get(host_tmp, local_tgz)
    host.run(f"rm -f {host_tmp}", timeout=30)

    with tarfile.open(local_tgz, "r:gz") as tf:
        tf.extractall(ct_dir)
    os.remove(local_tgz)
    return len(glob.glob(os.path.join(ct_dir, "*.csv")))


# ===========================================================================
# MERGE + XLSX
# ===========================================================================
def merge_and_export(download_dir, output_xlsx):
    csv_files = glob.glob(os.path.join(download_dir, "**", "*.csv"), recursive=True)
    if not csv_files:
        console.print("[red]Nenhum CSV baixado para juntar.[/]")
        return None

    frames = []
    total_rows = 0
    for path in csv_files:
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False)
            if df.empty:
                continue
            frames.append(df)
            total_rows += len(df)
        except Exception as e:
            console.print(f"[yellow]Ignorando {os.path.basename(path)}: {e}[/]")

    if not frames:
        console.print("[red]Todos os CSVs estavam vazios/ilegíveis.[/]")
        return None

    df = pd.concat(frames, ignore_index=True)

    # Garante todas as colunas canônicas
    for c in COLUMNS:
        if c not in df.columns:
            df[c] = ""

    # Dedup: prefere linhas extraídas com sucesso (num_players != "Falha")
    if DEDUP_KEY in df.columns:
        df["_failed"] = (df.get("num_players", "") == "Falha").astype(int)
        df = (df.sort_values("_failed")
                .drop_duplicates(subset=DEDUP_KEY, keep="first")
                .drop(columns="_failed"))

    # Conversão de tipos leve nas colunas numéricas
    for col in NUMERIC_COLS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col].str.replace(",", "", regex=False),
                                    errors="coerce")

    # Reordena e salva
    df = df[[c for c in COLUMNS if c in df.columns]]
    df = df.sort_values("rank", key=lambda s: pd.to_numeric(s, errors="coerce"),
                        na_position="last")

    df.to_excel(output_xlsx, index=False, engine="openpyxl")
    return {"linhas_lidas": total_rows, "linhas_unicas": len(df),
            "arquivos": len(csv_files), "saida": os.path.abspath(output_xlsx)}


# ===========================================================================
# MAIN
# ===========================================================================
def main():
    console.rule("[bold]Exportador de Dados — BGG Scraper[/]")
    host = Host()
    try:
        console.print("[dim]Conectando ao host...[/]")
        host.connect()
    except Exception as e:
        console.print(f"[red]Falha SSH: {e}[/]")
        return

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    console.print(f"[dim]Baixando CSVs para ./{DOWNLOAD_DIR}/ ...[/]\n")

    summary = []
    for cid in CONTAINERS:
        st = ct_status(host, cid)
        if st != "running":
            if st != "absent":
                console.print(f"  CT {cid}: [yellow]{st} (precisa estar 'running' para baixar) — pulado[/]")
            continue
        with console.status(f"Baixando do CT {cid}..."):
            n = download_csvs(host, cid, DOWNLOAD_DIR)
        summary.append((cid, n))
        console.print(f"  CT {cid}: [green]{n} CSV(s) baixado(s)[/]")

    host.close()

    console.print("\n[dim]Juntando e convertendo para XLSX...[/]")
    result = merge_and_export(DOWNLOAD_DIR, OUTPUT_XLSX)
    if not result:
        return

    t = Table(title="RESULTADO DA EXPORTAÇÃO", box=box.ROUNDED, header_style="bold green")
    t.add_column("Métrica")
    t.add_column("Valor", justify="right")
    t.add_row("Arquivos CSV processados", str(result["arquivos"]))
    t.add_row("Linhas lidas (com duplicatas)", f'{result["linhas_lidas"]:,}'.replace(",", "."))
    t.add_row("Jogos únicos no XLSX", f'{result["linhas_unicas"]:,}'.replace(",", "."))
    console.print(t)
    console.print(f"\n[bold green]✓ Salvo em:[/] {result['saida']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrompido.[/]")
