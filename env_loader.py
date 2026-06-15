# -*- coding: utf-8 -*-
"""
Carregador simples de .env (sem dependências externas).

Importar este módulo já carrega o arquivo .env (se existir) para as
variáveis de ambiente do processo, SEM sobrescrever variáveis que já
estejam definidas no ambiente real (estas têm prioridade).

Uso nos scripts:
    import env_loader  # noqa: F401  -> carrega .env automaticamente
"""

import os


def _load():
    here = os.path.dirname(os.path.abspath(__file__))
    # procura um .env ao lado deste arquivo e também no diretório atual
    for path in (os.path.join(here, ".env"), os.path.join(os.getcwd(), ".env")):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    # variáveis reais do ambiente têm prioridade
                    os.environ.setdefault(key, val)
        except Exception:
            pass
        break


_load()
