# -*- coding: utf-8 -*-
"""
ROBÔ ClickUp (quadro interno N2) -> Oracle (pkg_nivel1)

Regras:
- Lê tarefas e subtarefas diretamente do quadro N2 (lista 1400560000005425)
- Só processa SUBTAREFAS com status "a fazer" e sem responsável
- Identifica a operação exclusivamente pelo título: CANCELAR ou REABRIR
- Extrai os números dos chamados da descrição da própria tarefa ou da tarefa-pai
- Executa a procedure Oracle correspondente
- Após sucesso, comenta e finaliza a própria tarefa do N2
- Não consulta o quadro CS, Linked Tasks ou tarefas espelhadas

Agendamento:
- Verifica a cada 10 minutos (INTERVALO_MINUTOS no .env, se quiser mudar)
- Só roda no horário comercial: 08:00-12:00 e 13:00-18:00
- Fora do horário o script NÃO encerra: fica aguardando a próxima janela
- SOMENTE_DIAS_UTEIS=1 no .env restringe a segunda a sexta (padrão: todos os dias)
- --force / FORCE_RUN=1 ignora o horário; --once executa um único ciclo

Execução:
- Efetiva por padrão; --dry-run/DRY_RUN=1 simula e --live/--efetivo libera execução real
"""

import os
import re
import sys
import time
import unicodedata
import socket
from pathlib import Path
import requests
from dotenv import load_dotenv
from datetime import datetime, time as dt_time, timedelta

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_PATH = SCRIPT_DIR / ".env"
load_dotenv(dotenv_path=ENV_PATH)

try:
    import oracledb
except ModuleNotFoundError:
    oracledb = None

DRY_RUN_ENV = os.getenv("DRY_RUN", "0").strip().lower()
DRY_RUN = DRY_RUN_ENV in ("1", "true", "yes")
DRY_RUN_CLI = any(arg in ("--dry-run", "--simular") for arg in sys.argv[1:])
LIVE_RUN_CLI = any(arg in ("--live", "--efetivo") for arg in sys.argv[1:])
# --dry-run tem precedência por segurança; --live libera execução efetiva
# mesmo que DRY_RUN=1 esteja definido no ambiente/.env.
if DRY_RUN_CLI:
    DRY_RUN = True
elif LIVE_RUN_CLI:
    DRY_RUN = False
FORCE_RUN = (os.getenv("FORCE_RUN") or "").strip().lower() in ("1", "true", "yes")
FORCE_RUN_CLI = any(arg in ("--force", "-f") for arg in sys.argv[1:])
SINGLE_RUN = any(arg in ("--once", "-1") for arg in sys.argv[1:]) or (os.getenv("RUN_ONCE") or "").strip().lower() in ("1", "true", "yes")
if FORCE_RUN_CLI:
    FORCE_RUN = True

# =========================
# Agendamento
# =========================
JANELAS_COMERCIAIS = [
    (dt_time(8, 0), dt_time(12, 0)),
    (dt_time(13, 0), dt_time(18, 0)),
]
SOMENTE_DIAS_UTEIS = (os.getenv("SOMENTE_DIAS_UTEIS") or "").strip().lower() in ("1", "true", "yes")

try:
    INTERVALO_MINUTOS = max(1, int(os.getenv("INTERVALO_MINUTOS") or 10))
except ValueError:
    INTERVALO_MINUTOS = 10
INTERVALO_SEGUNDOS = INTERVALO_MINUTOS * 60

# Fora do horário, o script dorme no máximo isso por vez e reavalia (evita sleep gigante)
ESPERA_MAX_FORA_HORARIO = 30 * 60

# =========================
# ClickUp config
# =========================
CLICKUP_TOKEN = os.getenv("CLICKUP_TOKEN")
# Única lista monitorada: quadro interno / N2.
CLICKUP_LIST_ID = (
    os.getenv("CLICKUP_N2_LIST_ID")
    or os.getenv("CLICKUP_DEST_LIST_ID")
    or "1400560000005425"
).strip()
CLICKUP_BASE_URL = os.getenv("CLICKUP_BASE_URL", "https://api.clickup.com/api/v2")

# Status confirmado no exemplo enviado pelo usuário: "a fazer".
# Mantido fixo para impedir que um valor antigo no .env (ex.: "em rascunho")
# faça o robô descartar as subtarefas corretas.
CLICKUP_STATUS_TODO = "a fazer"
CLICKUP_STATUS_DONE = (os.getenv("CLICKUP_STATUS_DONE") or "finalizada").strip().lower()

# Custom Field IDs (mantidos só para carregar dropdowns, não são mais usados na extração)
FIELD_ACAO_ID = os.getenv("CLICKUP_FIELD_ACAO_ID") or "a6a965c2-01f2-444a-afbc-570e85b3b6d7"
FIELD_CHAMADOS_ID = os.getenv("CLICKUP_FIELD_CHAMADOS_ID") or "ed01473c-8b23-4230-b8f1-a25a15ba7bce"

if not CLICKUP_TOKEN and not DRY_RUN:
    sys.exit("❌ Falta CLICKUP_TOKEN no .env")
elif not CLICKUP_TOKEN and DRY_RUN:
    print("🧪 DRY_RUN ativado: CLICKUP_TOKEN não informado; a automação não fará chamadas reais.")

# =========================
# Oracle config
# =========================
ORACLE_USER = os.getenv("ORACLE_USER")
ORACLE_PASSWORD = os.getenv("ORACLE_PASSWORD")
ORACLE_DSN = os.getenv("ORACLE_DSN")
ORACLE_CLIENT = os.getenv("ORACLE_CLIENT")

if not ORACLE_USER or not ORACLE_PASSWORD or not ORACLE_DSN:
    if DRY_RUN:
        print("🧪 DRY_RUN ativado: ORACLE_USER/ORACLE_PASSWORD/ORACLE_DSN não informados; a execução será simulada.")
    else:
        sys.exit("❌ Faltam variáveis Oracle no .env: ORACLE_USER, ORACLE_PASSWORD, ORACLE_DSN")

if not ORACLE_CLIENT:
    print("⚠️ ORACLE_CLIENT não configurado no .env (pasta do Instant Client).")
    print("ℹ️ O script tentará usar o Oracle Client do sistema ou modo thin.")
else:
    try:
        if oracledb is not None:
            oracledb.init_oracle_client(lib_dir=ORACLE_CLIENT)
            print(f"✅ Oracle Client inicializado: {ORACLE_CLIENT}")
    except Exception as e:
        print(f"⚠️ Erro ao inicializar Oracle Client: {e}")
        print("ℹ️ O script tentará usar o modo thin (conexão direta sem cliente local).")

# =========================
# Utils
# =========================
def norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in s if not unicodedata.combining(ch))

# =========================
# Oracle functions
# =========================
def normalizar_dsn(dsn: str) -> str:
    if not dsn:
        return ""
    dsn = dsn.strip()
    if dsn.lower().startswith("jdbc:oracle:thin:@"):
        dsn = dsn[len("jdbc:oracle:thin:@"):]
    return dsn


def criar_conexao_oracle():
    if oracledb is None:
        raise RuntimeError("Módulo 'oracledb' não disponível. Instale-o ou ative DRY_RUN.")
    try:
        dsn = normalizar_dsn(ORACLE_DSN)
        print(f"Tentando conectar com: {dsn}")
        conn = oracledb.connect(user=ORACLE_USER, password=ORACLE_PASSWORD, dsn=dsn)
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM DUAL")
            if cursor.fetchone()[0] == 1:
                print("✅ Conexão e teste bem-sucedidos")
        return conn
    except Exception as e:
        print(f"⚠️ Falha na conexão: {e}")
    print("❌ Não foi possível conectar ao banco de dados")
    return None

def verificar_conexao_oracle(conn):
    """Verifica se a conexão Oracle está viva; retorna True/False"""
    if conn is None:
        return False
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM DUAL")
            cursor.fetchone()
        return True
    except Exception:
        return False


def is_oracle_connection_error(exc):
    if exc is None:
        return False
    text = str(exc).upper()
    return any(err in text for err in ["DPY-4011", "DPY-1001", "NOT CONNECTED TO DATABASE", "CONNECTION CLOSED"])


def executar_procedure(conn, numero, tipo):
    if DRY_RUN:
        print(f"🧪 DRY_RUN: simulando execução da procedure para o chamado {numero} ({tipo})")
        return
    if conn is None:
        raise RuntimeError("Conexão Oracle não disponível")
    with conn.cursor() as cursor:
        if tipo == "CANCELAR":
            print(f"Executando: aero.pkg_nivel1.cancelar_chamado('{numero}')")
            cursor.callproc("aero.pkg_nivel1.cancelar_chamado", [numero])
        elif tipo == "REABRIR":
            print(f"Executando: aero.pkg_nivel1.abrir_chamado('{numero}')")
            cursor.callproc("aero.pkg_nivel1.abrir_chamado", [numero])
    conn.commit()

# =========================
# ClickUp API helpers
# =========================
def headers():
    return {
        "Authorization": CLICKUP_TOKEN,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

def cu_get(url, params=None):
    max_tentativas = 3
    delay_inicial = 2
    for tentativa in range(max_tentativas):
        try:
            r = requests.get(url, headers=headers(), params=params, timeout=30)
            if r.status_code != 200:
                raise RuntimeError(f"❌ GET {url} -> {r.status_code} - {r.text}")
            return r.json()
        except (socket.gaierror, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if tentativa < max_tentativas - 1:
                delay = delay_inicial * (2 ** tentativa)
                print(f"⚠️ Erro de conexão (tentativa {tentativa+1}/{max_tentativas}): {type(e).__name__}. Aguardando {delay}s...")
                time.sleep(delay)
            else:
                raise RuntimeError(f"❌ GET {url} falhou após {max_tentativas} tentativas: {e}")
        except Exception as e:
            raise RuntimeError(f"❌ GET {url} -> Erro inesperado: {e}")

def cu_post(url, payload):
    max_tentativas = 3
    delay_inicial = 2
    for tentativa in range(max_tentativas):
        try:
            r = requests.post(url, headers=headers(), json=payload, timeout=30)
            if r.status_code not in (200, 201):
                raise RuntimeError(f"❌ POST {url} -> {r.status_code} - {r.text}")
            return r.json() if r.text else {}
        except (socket.gaierror, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if tentativa < max_tentativas - 1:
                delay = delay_inicial * (2 ** tentativa)
                print(f"⚠️ Erro de conexão (tentativa {tentativa+1}/{max_tentativas}): {type(e).__name__}. Aguardando {delay}s...")
                time.sleep(delay)
            else:
                raise RuntimeError(f"❌ POST {url} falhou após {max_tentativas} tentativas: {e}")
        except Exception as e:
            raise RuntimeError(f"❌ POST {url} -> Erro inesperado: {e}")

def cu_put(url, payload):
    max_tentativas = 3
    delay_inicial = 2
    for tentativa in range(max_tentativas):
        try:
            r = requests.put(url, headers=headers(), json=payload, timeout=30)
            if r.status_code not in (200, 204):
                raise RuntimeError(f"❌ PUT {url} -> {r.status_code} - {r.text}")
            return r.json() if r.text else {}
        except (socket.gaierror, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if tentativa < max_tentativas - 1:
                delay = delay_inicial * (2 ** tentativa)
                print(f"⚠️ Erro de conexão (tentativa {tentativa+1}/{max_tentativas}): {type(e).__name__}. Aguardando {delay}s...")
                time.sleep(delay)
            else:
                raise RuntimeError(f"❌ PUT {url} falhou após {max_tentativas} tentativas: {e}")
        except Exception as e:
            raise RuntimeError(f"❌ PUT {url} -> Erro inesperado: {e}")

def list_fields():
    return (cu_get(f"{CLICKUP_BASE_URL}/list/{CLICKUP_LIST_ID}/field").get("fields") or [])

def get_list_statuses(list_id):
    """Busca os status reais de uma lista para evitar erro de status inválido."""
    data = cu_get(f"{CLICKUP_BASE_URL}/list/{list_id}")
    return data.get("statuses") or []

def find_real_status_name(target_name, statuses):
    """Tenta encontrar o nome exato do status na lista do ClickUp"""
    target_norm = norm(target_name)
    for s in statuses:
        status_real = s.get("status", "")
        if norm(status_real) == target_norm:
            return status_real
    return None


def validar_status_lista_n2():
    """Valida os status da única lista monitorada: N2."""
    statuses = get_list_statuses(CLICKUP_LIST_ID)
    if not statuses:
        raise RuntimeError("A lista N2 não retornou status do ClickUp.")

    todo = find_real_status_name(CLICKUP_STATUS_TODO, statuses)
    if not todo:
        raise RuntimeError(
            f"Status de entrada '{CLICKUP_STATUS_TODO}' não existe na lista N2."
        )

    done = find_real_status_name(CLICKUP_STATUS_DONE, statuses)
    if not done:
        done = find_real_status_name("finalizada", statuses)
    if not done:
        done = find_real_status_name("concluída", statuses)
    if not done:
        for st in statuses:
            if st.get("type") in ("done", "closed") and norm(st.get("status")) not in (
                "cancelada", "cancelado"
            ):
                done = st.get("status")
                break

    if not done:
        raise RuntimeError("Não encontrei um status de conclusão válido na lista N2.")

    return todo, done

def get_tasks_from_list(list_id, include_timl=False):
    """Busca todas as páginas de tarefas e subtarefas de uma lista.

    include_timl=True é importante no quadro N2: o ClickUp pode omitir da
    consulta tarefas que também estão vinculadas a outra lista.
    """
    url = f"{CLICKUP_BASE_URL}/list/{list_id}/task"
    page = 0
    tasks = []
    while True:
        params = {
            "include_closed": "false",
            "page": page,
            "subtasks": "true",
        }
        if include_timl:
            params["include_timl"] = "true"
        data = cu_get(url, params=params)
        batch = data.get("tasks") or []
        tasks.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return tasks


def get_tasks():
    """Busca tarefas abertas do quadro N2, incluindo subtarefas e tarefas compartilhadas."""
    return get_tasks_from_list(CLICKUP_LIST_ID, include_timl=True)

def get_task(task_id: str):
    return cu_get(f"{CLICKUP_BASE_URL}/task/{task_id}")

def add_comment(task_id: str, text: str):
    cu_post(f"{CLICKUP_BASE_URL}/task/{task_id}/comment", {"comment_text": text, "notify_all": False})

def update_status(task_id: str, new_status: str):
    cu_put(f"{CLICKUP_BASE_URL}/task/{task_id}", {"status": new_status})


def finalizar_tarefa_n2(task_id: str, status_final: str, comentario: str):
    """Comenta e finaliza a própria tarefa monitorada no quadro N2."""
    if not task_id:
        raise RuntimeError("ID da tarefa N2 não foi informado.")
    update_status(task_id, status_final)
    add_comment(task_id, comentario)

# =========================
# Dropdown decoding (mantido por compatibilidade)
# =========================
def build_dropdown_option_maps(fields_def):
    maps = {}
    for f in fields_def:
        fid = f.get("id")
        if not fid: continue
        tc = f.get("type_config") or {}
        opts = tc.get("options") or []
        if not isinstance(opts, list) or not opts: continue
        by_id = {}
        by_index = []
        for o in opts:
            oid = o.get("id")
            oname = (o.get("name") or "").strip()
            by_index.append(oname)
            if oid is not None: by_id[str(oid)] = oname
        maps[fid] = {"by_id": by_id, "by_index": by_index}
    return maps

# =========================
# Decodificação: título (ação) + descrição da pai (chamados)
# =========================
def extrair_tipo_do_titulo(nome: str):
    n = norm(nome)
    cancelar = "cancel" in n
    reabrir = "reabr" in n
    if cancelar and not reabrir:
        return "CANCELAR"
    if reabrir and not cancelar:
        return "REABRIR"
    return None  # nenhum ou ambíguo -> não processa

def extrair_numeros_da_descricao(task):
    texto = task.get("text_content") or task.get("description") or ""
    # Os números ficam antes do "Cliente:"; corta aí para não pegar outros campos
    corte = re.search(r"cliente\s*:", texto, re.I)
    if corte:
        texto = texto[:corte.start()]
    chamados, seen = [], set()
    for c in re.findall(r"(?<!\d)(\d{6,15})(?!\d)", texto):
        if c not in seen:
            seen.add(c)
            chamados.append(c)
    return chamados, texto

def extrair_tipo_e_chamados(task, dropdown_maps=None):
    nome = (task.get("name") or "").strip()
    tipo = extrair_tipo_do_titulo(nome)

    # 1) tenta na própria subtarefa; 2) senão, na descrição da tarefa-pai
    chamados, trecho = extrair_numeros_da_descricao(task)
    parent_id = task.get("parent")
    if not chamados and parent_id:
        pai = get_task(parent_id)
        chamados, trecho = extrair_numeros_da_descricao(pai)

    if not tipo:
        print(f"   ↪ Título sem ação clara (cancelar/reabrir): '{nome}'")
    if not chamados:
        print("   ↪ Nenhum chamado encontrado na descrição")
    return tipo, chamados, nome, trecho

# =========================
# Filtros do quadro N2
# =========================
def task_candidata_basico(t, status_todo_real):
    status_name = (t.get("status") or {}).get("status") or ""
    assignees = t.get("assignees") or []
    nome = (t.get("name") or "").strip()

    match_status = (norm(status_name) == norm(status_todo_real))
    match_assignee = (len(assignees) == 0)
    match_acao = extrair_tipo_do_titulo(nome) is not None
    match_subtarefa = bool(t.get("parent"))  # só subtarefas

    return match_status and match_assignee and match_acao and match_subtarefa


def diagnosticar_tarefas(tasks, status_todo_real):
    """Mostra qual filtro está eliminando tarefas, sem alterar nada no ClickUp."""
    total = len(tasks)
    subtarefas = [t for t in tasks if t.get("parent")]
    status_ok = [
        t for t in tasks
        if norm((t.get("status") or {}).get("status") or "") == norm(status_todo_real)
    ]
    sem_responsavel = [t for t in tasks if not (t.get("assignees") or [])]
    com_acao = [t for t in tasks if extrair_tipo_do_titulo(t.get("name") or "")]
    candidatos = [t for t in tasks if task_candidata_basico(t, status_todo_real)]

    print("📊 Diagnóstico da leitura do ClickUp:")
    print(f"   Tarefas retornadas pela API: {total}")
    print(f"   Subtarefas (com parent): {len(subtarefas)}")
    print(f"   Com status '{status_todo_real}': {len(status_ok)}")
    print(f"   Sem responsável: {len(sem_responsavel)}")
    print(f"   Título com CANCELAR/REABRIR: {len(com_acao)}")
    print(f"   Aprovadas em todos os filtros: {len(candidatos)}")

    if not candidatos:
        # Lista tarefas com indício de serem as desejadas para identificar o filtro pendente.
        relevantes = [t for t in tasks if t.get("parent") or extrair_tipo_do_titulo(t.get("name") or "")]
        if not relevantes:
            relevantes = tasks[:15]
        print("🔎 Amostra para diagnóstico (máximo 20):")
        for t in relevantes[:20]:
            status = (t.get("status") or {}).get("status") or "<sem status>"
            assignees = t.get("assignees") or []
            print(
                "   - "
                f"'{(t.get('name') or '').strip()}' | status='{status}' | "
                f"subtarefa={'sim' if t.get('parent') else 'não'} | "
                f"responsáveis={len(assignees)} | parent={t.get('parent') or '-'}"
            )
    return candidatos

# =========================
# Horário comercial
# =========================
def dentro_do_horario_comercial(agora=None):
    """True se agora está numa janela comercial (ou se FORCE_RUN estiver ativo)."""
    if FORCE_RUN:
        return True
    agora = agora or datetime.now()
    if SOMENTE_DIAS_UTEIS and agora.weekday() >= 5:
        return False
    t = agora.time()
    return any(inicio <= t <= fim for inicio, fim in JANELAS_COMERCIAIS)


def proxima_abertura(agora=None):
    """Retorna o datetime do início da próxima janela comercial."""
    agora = agora or datetime.now()
    for dias in range(0, 9):
        dia = agora.date() + timedelta(days=dias)
        if SOMENTE_DIAS_UTEIS and dia.weekday() >= 5:
            continue
        for inicio, _ in JANELAS_COMERCIAIS:
            candidato = datetime.combine(dia, inicio)
            if candidato > agora:
                return candidato
    return agora + timedelta(hours=1)  # segurança; não deve acontecer

# =========================
# Main
# =========================
def main():
    if not CLICKUP_TOKEN:
        sys.exit("❌ Falta CLICKUP_TOKEN no .env")

    if DRY_RUN:
        print("🧪 MODO DRY-RUN: Oracle e ClickUp não receberão alterações.")
    else:
        print("🚨 MODO EFETIVO: procedures Oracle habilitadas.")
        print("📌 Após sucesso, a própria tarefa N2 será comentada e finalizada.")

    if FORCE_RUN:
        print("⚠️ FORCE_RUN ativado: executando independentemente do horário comercial.")
    else:
        dias = "segunda a sexta" if SOMENTE_DIAS_UTEIS else "todos os dias"
        print(f"🕗 Horário comercial: 08:00-12:00 e 13:00-18:00 ({dias}) | intervalo: {INTERVALO_MINUTOS} min")

    print(f"📌 Quadro monitorado: N2 - {CLICKUP_LIST_ID}")
    print("📌 Validando os status do quadro N2...")
    try:
        status_todo_real, status_done_real = validar_status_lista_n2()
    except Exception as e:
        sys.exit(
            f"❌ Pré-validação de status falhou. Nenhum chamado foi processado: {e}"
        )

    print(f"✅ Status de entrada: '{status_todo_real}'")
    print(f"✅ Status de conclusão: '{status_done_real}'")

    print("🔌 Preparando conexão com Oracle...")
    conn = None
    if DRY_RUN:
        print("🧪 DRY_RUN ativo: nenhuma conexão Oracle será aberta.")
    else:
        conn = criar_conexao_oracle()
        if conn is None:
            sys.exit("❌ Encerrando: não foi possível estabelecer conexão Oracle.")

    try:
        if SINGLE_RUN:
            print("ℹ️ Modo execução única ativado: farei apenas um ciclo de verificação.")

        while True:
            # Fora do horário: não encerra, só aguarda a próxima janela
            if not (SINGLE_RUN or dentro_do_horario_comercial()):
                retomada = proxima_abertura()
                espera = (retomada - datetime.now()).total_seconds()
                print(f"🌙 Fora do horário comercial. Próxima verificação a partir de {retomada.strftime('%d/%m %H:%M')}.")
                time.sleep(max(1, min(espera, ESPERA_MAX_FORA_HORARIO)))
                continue

            inicio_ciclo = datetime.now()
            print(f"\n⏰ Verificação em {inicio_ciclo.strftime('%H:%M:%S')}")

            if not DRY_RUN and not verificar_conexao_oracle(conn):
                print("⚠️ Conexão Oracle perdida. Tentando reconectar...")
                try:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    conn = criar_conexao_oracle()
                    if conn is None:
                        print("❌ Falha ao reconectar. Pulando ciclo.")
                        if SINGLE_RUN:
                            break
                        time.sleep(60)
                        continue
                except Exception as e:
                    print(f"❌ Erro durante reconexão: {e}")
                    if SINGLE_RUN:
                        break
                    time.sleep(60)
                    continue

            try:
                tasks = get_tasks()
                print(f"📥 Total de tarefas lidas do N2: {len(tasks)}")
                candidatos = diagnosticar_tarefas(tasks, status_todo_real)

                if not candidatos:
                    print("ℹ️ Nenhuma tarefa candidata encontrada nesta verificação.")
                else:
                    for resumo in candidatos:
                        task_id = str(resumo.get("id") or "")
                        if not task_id:
                            continue

                        try:
                            task = get_task(task_id)
                            nome = (task.get("name") or "").strip()
                            custom_id = task.get("custom_id") or task_id
                            print(f"\n🔍 Tarefa N2 {custom_id} (ID {task_id}) - {nome}")

                            tipo, chamados, _, _ = extrair_tipo_e_chamados(task)
                            if not tipo:
                                print("   ↪ Ignorando: o título não identifica CANCELAR ou REABRIR.")
                                continue
                            if not chamados:
                                print("   ↪ Ignorando: nenhum número de chamado encontrado na descrição da tarefa ou da tarefa-pai.")
                                continue

                            status_atual = ((task.get("status") or {}).get("status") or "")
                            if norm(status_atual) != norm(status_todo_real):
                                print(f"   ↪ Ignorando: status atual '{status_atual}' diferente de '{status_todo_real}'.")
                                continue

                            print(f"➡️ Ação identificada pelo título: {tipo}")
                            print(f"➡️ Chamados encontrados: {', '.join(chamados)}")

                            erros = 0
                            for numero in chamados:
                                print(f"⚙️ Executando {tipo.lower()} chamado {numero}")
                                try:
                                    executar_procedure(conn, numero, tipo)
                                except Exception as e:
                                    if not DRY_RUN and is_oracle_connection_error(e):
                                        print("⚠️ Erro de conexão Oracle detectado. Tentando reconectar e reexecutar...")
                                        try:
                                            if conn is not None:
                                                try:
                                                    conn.close()
                                                except Exception:
                                                    pass
                                            conn = criar_conexao_oracle()
                                            if conn is not None:
                                                executar_procedure(conn, numero, tipo)
                                                continue
                                            print("❌ Reconexão falhou.")
                                        except Exception as e2:
                                            print(f"❌ Erro após reconectar: {e2}")
                                    erros += 1
                                    print(f"❌ Erro ao executar procedure para {numero}: {e}")

                            if DRY_RUN:
                                print("🧪 DRY_RUN: procedures simuladas; nenhuma alteração será feita no ClickUp.")
                                print(f"🧪 DRY_RUN: a tarefa N2 {custom_id} seria movida para '{status_done_real}'.")
                            elif erros == 0:
                                msg = "Chamados cancelados." if tipo == "CANCELAR" else "Chamados reabertos."
                                finalizar_tarefa_n2(task_id, status_done_real, msg)
                                print(f"✅ Tarefa N2 {custom_id} comentada e movida para '{status_done_real}'.")
                            else:
                                add_comment(
                                    task_id,
                                    f"⚠️ Processamento concluído com {erros} erro(s). A tarefa não foi finalizada."
                                )
                                print("⚠️ Houve erro(s). A tarefa N2 foi mantida no status atual.")
                        except Exception as e:
                            print(f"❌ Erro ao processar tarefa N2 {task_id}: {e}")
                            continue
            except Exception as e:
                print(f"⚠️ Erro na verificação: {e}")

            print(f"🕒 Fim do ciclo: {datetime.now().strftime('%H:%M:%S')}")
            if SINGLE_RUN:
                break

            # Mantém o intervalo de 10 min contado a partir do INÍCIO do ciclo
            restante = INTERVALO_SEGUNDOS - (datetime.now() - inicio_ciclo).total_seconds()
            if restante > 0:
                proxima = datetime.now() + timedelta(seconds=restante)
                print(f"⏳ Próxima verificação às {proxima.strftime('%H:%M:%S')} (a cada {INTERVALO_MINUTOS} min).")
                time.sleep(restante)
    except KeyboardInterrupt:
        print("\n🛑 Script interrompido")
    finally:
        if conn is not None:
            conn.close()
            print("\n✅ Conexão Oracle fechada.")

if __name__ == "__main__":
    print(f"🚀 Iniciando script em {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}")
    main()
