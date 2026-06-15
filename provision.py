#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 PROVISIONADOR DE LXC — BGG SCRAPER (Proxmox)
====================================================================
Cria N novos containers LXC clonando um container-modelo que já
está totalmente configurado (venv + Playwright + Chromium +
scraper.py + sessão bgg_state.json) e sobe o scraper rodando em
tmux, cada um com seu range de páginas.

Como usa `pct` pelo host via SSH, NÃO precisa do IP de cada
container (o DHCP fica transparente). Para monitorar depois, basta
adicionar os novos VMIDs em CONTAINERS no dashboard.py.

Uso:   python provision.py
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
# CONFIGURAÇÃO  — ajuste aqui
# ===========================================================================
import env_loader  # noqa: F401,E402  — carrega .env automaticamente
# Defina via variáveis de ambiente (.env) — NUNCA comite credenciais no repo.
PROXMOX_HOST = os.getenv("PVE_HOST", "")
PROXMOX_SSH_PORT = int(os.getenv("PVE_SSH_PORT", "22"))
PROXMOX_USER = os.getenv("PVE_USER", "root")
PROXMOX_PASS = os.getenv("PVE_PASS", "")

# Container-modelo já configurado (será clonado). Use um que esteja saudável.
TEMPLATE_CTID = int(os.getenv("TEMPLATE_CTID", "117"))

# Caminhos dentro do container
WORKDIR = "/opt/jupyter_work"
VENV_ACTIVATE = "venv/bin/activate"
SCRAPER_FILE = "scraper.py"

# Credenciais BGG (normalmente não precisa: o clone já traz bgg_state.json).
# Preencha só se a sessão clonada puder estar expirada.
# Credenciais BGG (normalmente não precisa: o clone já traz bgg_state.json).
# Preencha via .env só se a sessão clonada puder estar expirada.
BGG_USER = os.getenv("BGG_USER", "")
BGG_PASS = os.getenv("BGG_PASS", "")

# Enviar o scraper.py LOCAL para padronizar a versão em todos os novos clones?
UPLOAD_SCRAPER = False
LOCAL_SCRAPER_PATH = os.getenv("LOCAL_SCRAPER_PATH", "scraper.py")

# Modo de clonagem:
#   "snapshot" -> tira snapshot do modelo e clona dele (NÃO para o modelo). [recomendado]
#   "stop"     -> para o modelo, clona a frio e reinicia (interrompe o modelo).
#   "auto"     -> tenta snapshot; se o storage não suportar, cai pra stop (se permitido).
CLONE_MODE = "snapshot"
FULL_CLONE = True          # clone independente (recomendado)
ALLOW_TEMPLATE_STOP = False  # permitir parar o modelo no fallback "stop"
TEMPLATE_RANGE = None      # (start, end) do modelo, p/ religar o scraper dele após stop. Ex: (1401, 1601)

ONBOOT = True              # iniciar os novos containers junto com o host
CLEAN_WORKDIR = True       # apagar CSV/log antigos do clone (começa limpo no novo range)
AUTO_CONFIRM = False       # True pula a confirmação interativa

# Só (re)startar o scraper em containers que JÁ existem e estão rodando,
# sem clonar nada. Use isto se os containers foram criados mas o código não subiu.
ONLY_LAUNCH = True

SNAPNAME = "provclone"
TMUX_SESSION = "scraper"

# ---------------------------------------------------------------------------
# OS NOVOS CONTAINERS  -> (VMID, hostname, START_PAGE, END_PAGE)
# CORRIGIDO: o BGG só tem páginas até ~1779. Estes 9 cobrem EXATAMENTE os
# buracos de páginas válidas que a frota atual não cobre:
#   • 1001–1050  (gap entre o 114 [776–1000] e o 115 [1051–1200])
#   • 1602–1779  (ponta final, após o 117 que para em 1601)
# Nada passa de 1779.
# ---------------------------------------------------------------------------
NEW_CONTAINERS = [
    (118, "scrap1001-1050", 1001, 1050),
    (119, "scrap1602-1624", 1602, 1624),
    (120, "scrap1625-1647", 1625, 1647),
    (121, "scrap1648-1670", 1648, 1670),
    (122, "scrap1671-1692", 1671, 1692),
    (123, "scrap1693-1714", 1693, 1714),
    (124, "scrap1715-1736", 1715, 1736),
    (125, "scrap1737-1758", 1737, 1758),
    (126, "scrap1759-1779", 1759, 1779),
]


# ===========================================================================
# SSH / HOST
# ===========================================================================
class Host:
    def __init__(self):
        self.client = None

    def connect(self):
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        cli.connect(
            hostname=PROXMOX_HOST, port=PROXMOX_SSH_PORT,
            username=PROXMOX_USER, password=PROXMOX_PASS,
            timeout=15, look_for_keys=False, allow_agent=False,
        )
        self.client = cli

    def run(self, cmd, timeout=600):
        """Executa um comando no HOST Proxmox. Retorna (rc, stdout, stderr)."""
        stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def pct_exec(self, cid, inner_bash, timeout=180):
        """Executa um script bash DENTRO do container (via base64, sem dor de aspas)."""
        b = base64.b64encode(inner_bash.encode("utf-8")).decode("ascii")
        cmd = f'pct exec {cid} -- bash -c "echo {b} | base64 -d | bash"'
        return self.run(cmd, timeout=timeout)

    def write_file(self, cid, remote_path, content, make_exec=False):
        """Escreve um arquivo dentro do container a partir de bytes locais."""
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
# HELPERS DE ESTADO
# ===========================================================================
def ct_exists(host, cid):
    rc, out, err = host.run(f"pct status {cid}")
    return rc == 0


def ct_status(host, cid):
    rc, out, err = host.run(f"pct status {cid}")
    # saída: "status: running"
    if rc != 0:
        return "absent"
    parts = out.strip().split()
    return parts[-1] if parts else "unknown"


def wait_status(host, cid, target="running", timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ct_status(host, cid) == target:
            return True
        time.sleep(2)
    return False


def wait_exec_ready(host, cid, timeout=150):
    """Espera o container responder a comandos (rede/FS prontos)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        rc, out, err = host.pct_exec(cid, "echo READY", timeout=25)
        if "READY" in out:
            return True
        time.sleep(3)
    return False


def get_ip(host, cid):
    rc, out, err = host.pct_exec(cid, "hostname -I 2>/dev/null | awk '{print $1}'", timeout=30)
    ip = out.strip().splitlines()[-1].strip() if out.strip() else ""
    return ip or "—"


# ===========================================================================
# BUILD DO SCRIPT DE LANÇAMENTO
# ===========================================================================
def build_launch_script(start, end):
    csv_name = f"bgg_ranking_{start}_a_{end}.csv"
    lines = [
        "#!/bin/bash",
        f"cd {WORKDIR}",
        f"source {VENV_ACTIVATE}",
        f"export START_PAGE={start}",
        f"export END_PAGE={end}",
        f"export OUTPUT_CSV='{csv_name}'",
    ]
    if BGG_USER:
        lines.append(f"export BGG_USER='{BGG_USER}'")
    if BGG_PASS:
        lines.append(f"export BGG_PASS='{BGG_PASS}'")
    lines.append(f"exec python {SCRAPER_FILE}")
    return "\n".join(lines) + "\n"


# ===========================================================================
# AÇÕES DE PROVISIONAMENTO
# ===========================================================================
def setup_and_launch(host, cid, start, end):
    """Prepara o workdir do clone e sobe o scraper no tmux.
    Retorna (ok, msg, diag) — diag traz as últimas linhas de saída p/ debug."""
    # 1. Limpa dados antigos herdados do modelo (mantém bgg_state.json)
    if CLEAN_WORKDIR:
        clean = (
            f"cd {WORKDIR} && "
            f"rm -f bgg_ranking*.csv bgg_scraper_*.log logs/run.out 2>/dev/null; "
            f"rm -rf screenshots 2>/dev/null; mkdir -p logs; true"
        )
        host.pct_exec(cid, clean, timeout=60)

    # 2. (Opcional) sobe o scraper.py local pra padronizar a versão
    if UPLOAD_SCRAPER:
        try:
            with open(LOCAL_SCRAPER_PATH, "rb") as f:
                data = f.read()
            rc, out, err = host.write_file(cid, f"{WORKDIR}/{SCRAPER_FILE}", data)
            if rc != 0:
                return False, f"upload scraper falhou: {err[:60]}", ""
        except Exception as e:
            return False, f"erro lendo scraper local: {e}", ""

    # 3. Escreve o script de lançamento
    script = build_launch_script(start, end)
    rc, out, err = host.write_file(cid, f"{WORKDIR}/run_scraper.sh", script, make_exec=True)
    if rc != 0:
        return False, f"escrita do run_scraper.sh falhou: {err[:60]}", ""

    # 4. Sobe um tmux com SHELL persistente e injeta o comando via send-keys.
    #    Assim a sessão sobrevive mesmo se o scraper crashar (dá pra ler o erro),
    #    e a saída fica salva em logs/run.out para diagnóstico.
    launch = (
        f"cd {WORKDIR} && mkdir -p logs && "
        f"tmux kill-session -t {TMUX_SESSION} 2>/dev/null; "
        f"tmux new-session -d -s {TMUX_SESSION} -c {WORKDIR}; "
        f"tmux send-keys -t {TMUX_SESSION} "
        f"'./run_scraper.sh 2>&1 | tee -a logs/run.out' Enter; "
        f"true"
    )
    host.pct_exec(cid, launch, timeout=60)

    # 5. Verifica de fato se o processo do scraper está vivo.
    verify = (
        "sleep 5; "
        "echo '@@PGREP'; pgrep -fa 'scraper.py' 2>/dev/null | head -n 3; "
        f"echo '@@RUNOUT'; tail -n 12 {WORKDIR}/logs/run.out 2>/dev/null; "
        f"echo '@@TMUX'; tmux ls 2>/dev/null"
    )
    rc, out, err = host.pct_exec(cid, verify, timeout=60)

    pgrep_part = out.split("@@PGREP", 1)[-1].split("@@RUNOUT", 1)[0].strip()
    runout_part = out.split("@@RUNOUT", 1)[-1].split("@@TMUX", 1)[0].strip()
    diag = runout_part[-300:] if runout_part else "(logs/run.out vazio)"

    is_running = "scraper.py" in pgrep_part
    if is_running:
        return True, "rodando", diag
    return False, "scraper não está vivo (crashou ao iniciar)", diag


def provision_one(host, vmid, hostname, start, end, snapname):
    """Clona, configura e inicia um novo container. Retorna dict de resultado."""
    res = {"vmid": vmid, "hostname": hostname, "range": f"{start}-{end}",
           "status": "—", "ip": "—", "msg": "", "diag": ""}

    if ct_exists(host, vmid):
        res["status"] = "[yellow]pulado[/]"
        res["msg"] = "VMID já existe"
        return res

    # --- Clone ---
    opts = f"--hostname {hostname}"
    if FULL_CLONE:
        opts += " --full"
    if snapname:
        opts += f" --snapname {snapname}"
    rc, out, err = host.run(f"pct clone {TEMPLATE_CTID} {vmid} {opts}", timeout=3600)
    if rc != 0:
        res["status"] = "[red]falhou[/]"
        res["msg"] = f"clone: {(err or out).strip()[:70]}"
        return res

    if ONBOOT:
        host.run(f"pct set {vmid} --onboot 1", timeout=60)

    # --- Start ---
    rc, out, err = host.run(f"pct start {vmid}", timeout=120)
    if rc != 0:
        res["status"] = "[red]falhou[/]"
        res["msg"] = f"start: {(err or out).strip()[:70]}"
        return res

    if not wait_status(host, vmid, "running", timeout=120):
        res["status"] = "[red]falhou[/]"
        res["msg"] = "não ficou running"
        return res

    if not wait_exec_ready(host, vmid, timeout=180):
        res["status"] = "[red]falhou[/]"
        res["msg"] = "container não respondeu (rede/FS)"
        return res

    # --- Setup + launch ---
    ok, msg, diag = setup_and_launch(host, vmid, start, end)
    res["ip"] = get_ip(host, vmid)
    res["diag"] = diag
    if ok:
        res["status"] = "[green]ativo[/]"
        res["msg"] = msg
    else:
        res["status"] = "[red]erro setup[/]"
        res["msg"] = msg
    return res


# ===========================================================================
# PLANO / CONFIRMAÇÃO
# ===========================================================================
def show_plan():
    t = Table(title="PLANO DE PROVISIONAMENTO", box=box.ROUNDED, header_style="bold cyan")
    t.add_column("VMID", justify="right")
    t.add_column("Hostname")
    t.add_column("Páginas", justify="center")
    t.add_column("Qtd págs", justify="right")
    for vmid, hostname, start, end in NEW_CONTAINERS:
        t.add_row(str(vmid), hostname, f"{start}–{end}", str(end - start + 1))
    console.print(t)
    console.print(
        f"[dim]Host:[/] {PROXMOX_HOST}   "
        f"[dim]Modelo:[/] {TEMPLATE_CTID}   "
        f"[dim]Modo clone:[/] {CLONE_MODE}   "
        f"[dim]Upload scraper:[/] {UPLOAD_SCRAPER}"
    )


# ===========================================================================
# CONTROLE DO SNAPSHOT / TEMPLATE
# ===========================================================================
def prepare_clone_source(host):
    """Decide como clonar. Retorna (snapname_ou_None, stopped_template_bool)."""
    status = ct_status(host, TEMPLATE_CTID)
    if status == "absent":
        console.print(f"[red]Container-modelo {TEMPLATE_CTID} não existe. Abortando.[/]")
        sys.exit(1)
    template_running = (status == "running")
    console.print(f"[dim]Modelo {TEMPLATE_CTID} está:[/] {status}")

    if CLONE_MODE in ("snapshot", "auto"):
        # remove snapshot antigo (ignora erro) e cria um novo
        host.run(f"pct delsnapshot {TEMPLATE_CTID} {SNAPNAME}", timeout=120)
        rc, out, err = host.run(f"pct snapshot {TEMPLATE_CTID} {SNAPNAME}", timeout=600)
        if rc == 0:
            console.print(f"[green]✓ Snapshot '{SNAPNAME}' criado (modelo segue rodando).[/]")
            return SNAPNAME, False
        if CLONE_MODE == "snapshot":
            console.print(f"[red]Falha ao criar snapshot: {(err or out).strip()[:120]}[/]")
            console.print("[yellow]Seu storage pode não suportar snapshot. "
                          "Tente CLONE_MODE='stop' (interrompe o modelo).[/]")
            sys.exit(1)
        # auto -> tenta fallback stop

    # ----- Modo stop (ou fallback) -----
    if template_running:
        if not ALLOW_TEMPLATE_STOP:
            console.print("[red]Clone a frio exige parar o modelo, mas ALLOW_TEMPLATE_STOP=False.[/]")
            console.print("[yellow]Opções: use um modelo já parado, habilite ALLOW_TEMPLATE_STOP, "
                          "ou use CLONE_MODE='snapshot'.[/]")
            sys.exit(1)
        console.print(f"[yellow]Parando o modelo {TEMPLATE_CTID} para clone a frio...[/]")
        host.run(f"pct stop {TEMPLATE_CTID}", timeout=120)
        wait_status(host, TEMPLATE_CTID, "stopped", timeout=120)
        return None, True
    return None, False


def restore_template(host, snapname, stopped_template):
    if snapname:
        host.run(f"pct delsnapshot {TEMPLATE_CTID} {snapname}", timeout=120)
        console.print(f"[dim]Snapshot '{snapname}' removido.[/]")
    if stopped_template:
        console.print(f"[yellow]Reiniciando o modelo {TEMPLATE_CTID}...[/]")
        host.run(f"pct start {TEMPLATE_CTID}", timeout=120)
        wait_status(host, TEMPLATE_CTID, "running", timeout=120)
        wait_exec_ready(host, TEMPLATE_CTID, timeout=180)
        if TEMPLATE_RANGE:
            s, e = TEMPLATE_RANGE
            ok, msg, diag = setup_and_launch(host, TEMPLATE_CTID, s, e)
            console.print(f"[dim]Religando scraper do modelo ({s}-{e}): {msg}[/]")
        else:
            console.print("[yellow]⚠ TEMPLATE_RANGE não definido — religue o scraper do modelo manualmente.[/]")


# ===========================================================================
# MAIN
# ===========================================================================
def launch_only_one(host, vmid, hostname, start, end):
    """Apenas (re)starta o scraper num container que já existe e roda."""
    res = {"vmid": vmid, "hostname": hostname, "range": f"{start}-{end}",
           "status": "—", "ip": "—", "msg": "", "diag": ""}
    status = ct_status(host, vmid)
    if status == "absent":
        res["status"] = "[red]ausente[/]"
        res["msg"] = "container não existe"
        return res
    if status != "running":
        # tenta iniciar
        host.run(f"pct start {vmid}", timeout=120)
        if not wait_status(host, vmid, "running", timeout=120):
            res["status"] = "[red]falhou[/]"
            res["msg"] = f"não iniciou (status={status})"
            return res
    if not wait_exec_ready(host, vmid, timeout=180):
        res["status"] = "[red]falhou[/]"
        res["msg"] = "container não respondeu (rede/FS)"
        return res
    # Corrige o hostname pra bater com o range real (o monitor calcula o total
    # de páginas pelo nome do container).
    host.run(f"pct set {vmid} --hostname {hostname}", timeout=60)
    ok, msg, diag = setup_and_launch(host, vmid, start, end)
    res["ip"] = get_ip(host, vmid)
    res["diag"] = diag
    res["status"] = "[green]ativo[/]" if ok else "[red]erro setup[/]"
    res["msg"] = msg
    return res


def main():
    console.rule("[bold]Provisionador LXC — BGG Scraper[/]")
    if ONLY_LAUNCH:
        console.print("[bold yellow]MODO ONLY_LAUNCH:[/] apenas iniciando o scraper "
                      "em containers já existentes (sem clonar).")
    show_plan()

    if not AUTO_CONFIRM:
        console.print()
        acao = "iniciar o scraper" if ONLY_LAUNCH else f"criar {len(NEW_CONTAINERS)} containers clonando o {TEMPLATE_CTID}"
        resp = input(f"Confirmar {acao}? [s/N]: ").strip().lower()
        if resp not in ("s", "sim", "y", "yes"):
            console.print("[yellow]Cancelado.[/]")
            return

    host = Host()
    try:
        console.print("[dim]Conectando ao host...[/]")
        host.connect()
    except Exception as e:
        console.print(f"[red]Falha na conexão SSH: {e}[/]")
        return

    results = []

    if ONLY_LAUNCH:
        for vmid, hostname, start, end in NEW_CONTAINERS:
            console.print(f"\n[bold cyan]▶ {vmid} ({hostname})[/]  páginas {start}-{end}")
            with console.status(f"Iniciando scraper em {vmid}..."):
                r = launch_only_one(host, vmid, hostname, start, end)
            results.append(r)
            console.print(f"   {r['status']}  {r['msg']}  [dim]ip={r['ip']}[/]")
            if "ativo" not in r["status"] and r.get("diag"):
                console.print(f"   [dim]saída:[/] {r['diag']}")
    else:
        snapname, stopped_template = prepare_clone_source(host)
        try:
            for vmid, hostname, start, end in NEW_CONTAINERS:
                console.print(f"\n[bold cyan]▶ {vmid} ({hostname})[/]  páginas {start}-{end}")
                with console.status(f"Clonando e configurando {vmid}..."):
                    r = provision_one(host, vmid, hostname, start, end, snapname)
                results.append(r)
                console.print(f"   {r['status']}  {r['msg']}  [dim]ip={r['ip']}[/]")
                if "ativo" not in r["status"] and r.get("diag"):
                    console.print(f"   [dim]saída:[/] {r['diag']}")
        finally:
            restore_template(host, snapname, stopped_template)

    # --- Resumo ---
    console.print()
    t = Table(title="RESULTADO", box=box.ROUNDED, header_style="bold green")
    t.add_column("VMID", justify="right")
    t.add_column("Hostname")
    t.add_column("Páginas", justify="center")
    t.add_column("Status")
    t.add_column("IP")
    t.add_column("Obs", overflow="fold")
    for r in results:
        t.add_row(str(r["vmid"]), r["hostname"], r["range"], r["status"], r["ip"], r["msg"])
    console.print(t)

    ativos = sum(1 for r in results if "ativo" in r["status"])
    console.print(f"\n[bold]{ativos}/{len(results)}[/] containers ativos e coletando.")
    novos_ids = ", ".join(str(r["vmid"]) for r in results if "ativo" in r["status"])
    if novos_ids:
        console.print(f"[dim]Para monitorar, adicione em CONTAINERS no dashboard.py:[/] {novos_ids}")

    host.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrompido.[/]")
