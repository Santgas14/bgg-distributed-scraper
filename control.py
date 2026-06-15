#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
====================================================================
 CONTROLE DAS INSTÂNCIAS — BGG SCRAPER (Proxmox)
====================================================================
Para / continua / reinicia o scraper em TODAS as instâncias de uma vez,
sem perder dados. A retomada é automática: o scraper relê os logs
('✅ Página N OK') e os CSVs, então continua exatamente de onde parou.

NÃO apaga nada (nem CSV nem log) — só controla o processo.

Uso:
  python control.py status      -> mostra o que está rodando
  python control.py parar        -> para (pausa) todas
  python control.py continuar    -> sobe de novo (retoma do ponto)
  python control.py reiniciar    -> para e sobe de novo (a pausa)
====================================================================
"""

import os
import sys
import time
import base64
import re

try:
    import paramiko
except ImportError:
    print("Falta paramiko. Rode:  python -m pip install paramiko")
    sys.exit(1)

# ===========================================================================
# CONFIGURAÇÃO
# ===========================================================================
import env_loader  # noqa: F401,E402  — carrega .env automaticamente
# Defina via variáveis de ambiente (.env) — NUNCA comite credenciais no repo.
PROXMOX_HOST = os.getenv("PVE_HOST", "")          # IP/host do Proxmox (ex: 192.168.0.10)
PROXMOX_SSH_PORT = int(os.getenv("PVE_SSH_PORT", "22"))
PROXMOX_USER = os.getenv("PVE_USER", "root")
PROXMOX_PASS = os.getenv("PVE_PASS", "")          # senha SSH do Proxmox

WORKDIR = "/opt/jupyter_work"
TMUX_SESSION = "scraper"

# Padrão que casa o processo do scraper (cobre scraper.py E scraper2.py,
# inclusive quando chamado pelo python do venv com caminho absoluto).
PROC_PAT = "python.*scrap"

# Credenciais BGG — necessárias para RELOGAR quando a sessão (bgg_state.json)
# expira. Preencha aqui OU passe por variável de ambiente antes de rodar:
#   $env:BGG_USER="seu_usuario"; $env:BGG_PASS="sua_senha"; python control.py ligar
BGG_USER = os.getenv("BGG_USER", "")
BGG_PASS = os.getenv("BGG_PASS", "")

# Container "saudável" cuja sessão (bgg_state.json) será copiada para os quebrados.
SOURCE_CTID = int(os.getenv("SOURCE_CTID", "109"))

# Candidatos (os que não existirem são ignorados automaticamente)
CONTAINERS = [109, 112, 113, 114, 115, 116, 117,
              118, 119, 121, 122, 123, 124, 125, 126]

# Pausa entre parar e continuar no "reiniciar" (segundos) — dá um respiro ao host
PAUSE_SECONDS = float(os.getenv("PAUSE_SECONDS", "10"))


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
        rc = stdout.channel.recv_exit_status()
        return rc, out

    def pct_exec(self, cid, inner, timeout=120):
        b = base64.b64encode(inner.encode("utf-8")).decode("ascii")
        return self.run(f'pct exec {cid} -- bash -c "echo {b} | base64 -d | bash"', timeout=timeout)

    def write_file(self, cid, remote_path, content):
        if isinstance(content, str):
            content = content.encode("utf-8")
        b = base64.b64encode(content).decode("ascii")
        return self.pct_exec(cid, f"echo {b} | base64 -d > {remote_path}", timeout=60)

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


def existing(host):
    return [c for c in CONTAINERS if ct_status(host, c) == "running"]


def all_existing(host):
    return [c for c in CONTAINERS if ct_status(host, c) != "absent"]


def wait_status(host, cid, target, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if ct_status(host, cid) == target:
            return True
        time.sleep(2)
    return False


def wait_exec_ready(host, cid, timeout=150):
    t0 = time.time()
    while time.time() - t0 < timeout:
        rc, out = host.pct_exec(cid, "echo READY", timeout=25)
        if "READY" in out:
            return True
        time.sleep(3)
    return False


def write_creds(host, cid):
    """Grava .bggcreds no container para o scraper poder RELOGAR se a sessão expirar."""
    if not (BGG_USER or BGG_PASS):
        return False
    content = ""
    if BGG_USER:
        content += f"BGG_USER={BGG_USER}\n"
    if BGG_PASS:
        content += f"BGG_PASS={BGG_PASS}\n"
    host.write_file(cid, f"{WORKDIR}/.bggcreds", content)
    return True


def count_running(host, cid):
    """Quantos processos do scraper estão vivos no container (0 = parado)."""
    rc, out = host.pct_exec(cid, f"pgrep -fc '{PROC_PAT}' 2>/dev/null || echo 0", timeout=40)
    nums = [int(x) for x in re.findall(r"\d+", out)]
    return nums[-1] if nums else 0


# ===========================================================================
# AÇÕES
# ===========================================================================
def do_status(host, cids):
    print(f"{'CT':>5}  {'estado':<9}  procs  comando")
    print("-" * 60)
    for cid in cids:
        rc, out = host.pct_exec(
            cid,
            f"echo N=$(pgrep -fc '{PROC_PAT}' 2>/dev/null || echo 0); "
            f"pgrep -fa '{PROC_PAT}' 2>/dev/null | head -n1",
            timeout=40,
        )
        n = 0
        cmdline = ""
        for line in out.splitlines():
            mn = re.match(r"N=(\d+)", line.strip())
            if mn:
                n = int(mn.group(1))
            elif line.strip() and "pgrep" not in line:
                cmdline = line.strip()
        print(f"{cid:>5}  {'RODANDO' if n else 'parado':<9}  {n:>5}  {cmdline[:48]}")


def do_stop(host, cids):
    for cid in cids:
        # Mata o processo direto pelo sinal (independe do nome do tmux):
        # SIGINT (gracioso, roda o finally) -> SIGTERM -> SIGKILL. Depois limpa
        # Chromium órfão (libera RAM) e o servidor tmux. Por fim VERIFICA.
        inner = (
            f"pkill -INT  -f '{PROC_PAT}' 2>/dev/null; sleep 6; "
            f"pkill -TERM -f '{PROC_PAT}' 2>/dev/null; sleep 2; "
            f"pkill -9    -f '{PROC_PAT}' 2>/dev/null; "
            f"pkill -9 -f 'chrom' 2>/dev/null; pkill -9 -f 'headless' 2>/dev/null; "
            f"tmux kill-server 2>/dev/null; sleep 1; "
            f"if pgrep -f '{PROC_PAT}' >/dev/null; then echo STILL; else echo STOPPED; fi"
        )
        rc, out = host.pct_exec(cid, inner, timeout=60)
        ok = "STOPPED" in out and "STILL" not in out
        print(f"  CT {cid}: {'parado ✓' if ok else 'AINDA RODANDO ✗ (verifique manualmente)'}")


def do_start(host, cids):
    for cid in cids:
        write_creds(host, cid)  # grava .bggcreds (se BGG_USER/PASS definidos)
        # Sobe o run_scraper.sh (que tem o PAGES) no tmux, carregando as
        # credenciais do .bggcreds antes (pra relogar se a sessão expirou).
        # O scraper retoma sozinho lendo os logs/CSVs presentes.
        inner = (
            f"cd {WORKDIR} && mkdir -p logs && "
            f"if [ ! -f run_scraper.sh ]; then echo NO_SCRIPT; exit 0; fi; "
            f"tmux kill-session -t {TMUX_SESSION} 2>/dev/null; "
            f"tmux new-session -d -s {TMUX_SESSION} -c {WORKDIR}; "
            f"tmux send-keys -t {TMUX_SESSION} "
            f'"set -a; [ -f .bggcreds ] && . ./.bggcreds; set +a; '
            f'./run_scraper.sh 2>&1 | tee -a logs/run.out" Enter; '
            f"sleep 6; "
            f"if pgrep -f '{PROC_PAT}' >/dev/null; then echo OK; else echo FAIL; fi"
        )
        rc, out = host.pct_exec(cid, inner, timeout=80)
        if "NO_SCRIPT" in out:
            print(f"  CT {cid}: SEM run_scraper.sh (rode o redistribute.py/provision.py antes)")
        elif "OK" in out:
            print(f"  CT {cid}: rodando ✓")
        else:
            print(f"  CT {cid}: NÃO subiu ✗ (sessão expirada? confira BGG_USER/BGG_PASS)")


# ---- Ações no NÍVEL DA LXC (pct stop / pct start) ----
def do_lxc_stop(host, cids):
    for cid in cids:
        # 1) encerra o scraper graciosamente (roda o finally e fecha o browser)
        host.pct_exec(cid, f"pkill -INT -f '{PROC_PAT}' 2>/dev/null; true", timeout=30)
        time.sleep(5)
        # 2) desliga o container de fato
        rc, out = host.run(f"pct shutdown {cid} --forceStop 1 --timeout 45", timeout=90)
        ok = wait_status(host, cid, "stopped", timeout=90)
        if not ok:
            host.run(f"pct stop {cid}", timeout=60)
            ok = wait_status(host, cid, "stopped", timeout=60)
        print(f"  CT {cid}: {'DESLIGADO ✓' if ok else 'ainda ligado ✗'}")


def do_lxc_start(host, cids):
    for cid in cids:
        rc, out = host.run(f"pct start {cid}", timeout=120)
        if not wait_status(host, cid, "running", timeout=120):
            print(f"  CT {cid}: não ligou ✗")
            continue
        if not wait_exec_ready(host, cid, timeout=180):
            print(f"  CT {cid}: ligou mas não respondeu ✗")
            continue
        # religa o scraper (retoma do ponto)
        do_start(host, [cid])


def find_broken(host):
    """Instâncias com a LXC ligada mas SEM o scraper rodando (sessão zerada)."""
    broken = []
    for c in CONTAINERS:
        if c == SOURCE_CTID:
            continue
        if ct_status(host, c) != "running":
            continue
        if count_running(host, c) == 0:
            broken.append(c)
    return broken


def do_fix_session(host, targets):
    """Copia o bgg_state.json do SOURCE_CTID para os targets (via host) e religa."""
    tmp = "/tmp/bgg_state_src.json"
    print(f"Puxando bgg_state.json do CT {SOURCE_CTID}...")
    rc, out = host.run(f"pct pull {SOURCE_CTID} {WORKDIR}/bgg_state.json {tmp} 2>&1", timeout=60)
    if rc != 0:
        print(f"  ✗ Falha ao puxar do {SOURCE_CTID}: {out.strip()[:140]}")
        return
    # confere que o arquivo veio e não está vazio
    rc, out = host.run(f"test -s {tmp} && wc -c < {tmp} || echo 0", timeout=30)
    size = re.findall(r"\d+", out)
    if not size or int(size[-1]) < 50:
        print(f"  ✗ bgg_state.json do {SOURCE_CTID} parece vazio/inválido.")
        return
    print(f"  ✓ Sessão de origem OK ({size[-1]} bytes).\n")

    for cid in targets:
        # mata qualquer zumbi, copia o estado válido e religa (sem precisar logar)
        host.pct_exec(cid, f"pkill -9 -f '{PROC_PAT}' 2>/dev/null; true", timeout=30)
        rc, out = host.run(f"pct push {cid} {tmp} {WORKDIR}/bgg_state.json 2>&1", timeout=60)
        if rc != 0:
            print(f"  CT {cid}: ✗ falha ao enviar estado: {out.strip()[:80]}")
            continue
        print(f"  CT {cid}: sessão copiada → religando...")
        do_start(host, [cid])


# ===========================================================================
# MAIN
# ===========================================================================
def main():
    action = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    aliases = {
        "status": "status", "ls": "status",
        "parar": "stop", "stop": "stop", "pausar": "stop", "pause": "stop",
        "continuar": "start", "start": "start", "iniciar": "start", "retomar": "start",
        "reiniciar": "restart", "restart": "restart",
        # Nível da LXC (desliga/liga o container de verdade)
        "desligar": "lxc_stop", "desligar-lxc": "lxc_stop", "parar-lxc": "lxc_stop",
        "ligar": "lxc_start", "ligar-lxc": "lxc_start",
        "reiniciar-lxc": "lxc_restart", "restart-lxc": "lxc_restart",
        # Copia a sessão do CT saudável p/ os quebrados
        "corrigir-sessao": "fix", "corrigir": "fix", "fix": "fix", "fix-sessao": "fix",
    }
    act = aliases.get(action)
    if not act:
        print("Ação inválida.")
        print("  Processo:  status | parar | continuar | reiniciar")
        print("  Container: desligar | ligar | reiniciar-lxc")
        print("  Sessão:    corrigir-sessao [ids...]   (copia bgg_state.json do CT %d)" % SOURCE_CTID)
        return

    host = Host()
    try:
        host.connect()
    except Exception as e:
        print(f"Falha SSH: {e}")
        return

    # --- Corrigir sessão: copia bgg_state.json do CT saudável p/ os quebrados ---
    if act == "fix":
        extra = [int(x) for x in sys.argv[2:] if x.isdigit()]
        targets = extra if extra else find_broken(host)
        if not targets:
            print("Nenhuma instância quebrada detectada (todas com scraper rodando).")
            host.close()
            return
        print(f"Origem da sessão: CT {SOURCE_CTID}")
        print(f"Alvos (sessão zerada): {', '.join(map(str, targets))}\n")
        do_fix_session(host, targets)
        host.close()
        return

    # Para ligar/desligar a LXC, precisamos dos que EXISTEM (mesmo parados).
    if act in ("lxc_start", "lxc_restart"):
        cids = all_existing(host)
    elif act == "lxc_stop":
        cids = [c for c in CONTAINERS if ct_status(host, c) == "running"]
    else:
        cids = existing(host)

    if not cids:
        print("Nenhuma instância encontrada para essa ação.")
        host.close()
        return
    print(f"Instâncias: {', '.join(map(str, cids))}\n")

    if act == "status":
        do_status(host, cids)
    elif act == "stop":
        print("⏸  Parando o scraper em todas...")
        do_stop(host, cids)
        print("\nFeito. Para continuar:  python control.py continuar")
    elif act == "start":
        print("▶  Continuando (retoma do ponto)...")
        do_start(host, cids)
    elif act == "restart":
        print("⏸  Parando o scraper...")
        do_stop(host, cids)
        print(f"\n⏳ Pausa de {PAUSE_SECONDS:.0f}s...\n")
        time.sleep(PAUSE_SECONDS)
        print("▶  Subindo de novo (retoma do ponto)...")
        do_start(host, cids)
    elif act == "lxc_stop":
        print("⏹  DESLIGANDO os containers (pct stop)...")
        do_lxc_stop(host, cids)
        print("\nContainers desligados. Para religar:  python control.py ligar")
    elif act == "lxc_start":
        print("⏼  Ligando os containers e religando o scraper...")
        do_lxc_start(host, cids)
    elif act == "lxc_restart":
        print("⏹  Desligando os containers...")
        running = [c for c in cids if ct_status(host, c) == "running"]
        do_lxc_stop(host, running)
        print(f"\n⏳ Pausa de {PAUSE_SECONDS:.0f}s...\n")
        time.sleep(PAUSE_SECONDS)
        print("⏼  Ligando de novo e religando o scraper...")
        do_lxc_start(host, all_existing(host))

    host.close()


if __name__ == "__main__":
    main()
