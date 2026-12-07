#!/usr/bin/env python3
"""
setup_database.py — Inizializzazione cross-platform di PostgreSQL per Foliarium.

Funziona su Windows, Linux e macOS. Eseguito automaticamente dall'installer
o manualmente dopo l'estrazione del pacchetto.

Operazioni (modalità bundle — pgsql/ incluso nell'installer):
  1. Rileva la porta libera (5432, 5433, 5434)
  2. initdb — crea cluster PostgreSQL in pg_data/
  3. Configura pg_hba.conf (scram-sha-256) e postgresql.conf
  4. Registra come servizio (Windows Service / systemd / launchd)
  5. Avvia il servizio e attende che sia pronto
  6. Crea ruolo applicativo e database catasto_storico
  7. Esegue gli script SQL (schema, procedure, user management)
  8. Scrive config.ini con le credenziali generate

Modalità sviluppo (PostgreSQL di sistema già installato):
  python setup_database.py --pg-bin "C:\\Program Files\\PostgreSQL\\16\\bin"
  python setup_database.py --pg-bin auto            # ricerca automatica nel PATH
  python setup_database.py --pg-bin auto --admin-password MiaPass

  Usa un PostgreSQL già in esecuzione: salta initdb, pg_ctl e registrazione
  servizio. Richiede che postgres sia raggiungibile su 127.0.0.1:5432 senza
  password (trust) o con la password passata via --postgres-password.

Uso (modalità bundle):
  python setup_database.py                        # auto-detect install_dir
  python setup_database.py --install-dir /opt/foliarium
  python setup_database.py --db-password MyPass   # password specifica
  python setup_database.py --skip-service         # no servizio, solo DB
  python setup_database.py --uninstall            # rimuove servizio e dati
  
  # 1. (opzionale) elimina il DB vecchio per ripartire pulito
psql -U postgres -c "DROP DATABASE IF EXISTS catasto_storico;"
psql -U postgres -c "DROP ROLE IF EXISTS foliarium;"

# 2. Setup completo in un colpo solo
python setup_database.py --pg-bin "C:\Program Files\PostgreSQL\17\bin" --postgres-password <password_di_postgres> --admin-password <password_admin_app>

# 3. Avvia l'app
python gui_main.py
"""
from __future__ import annotations

import argparse
import configparser
import os
import platform
import secrets
import shutil
import socket
import string
import subprocess
import sys
import textwrap
import time
from pathlib import Path

# ============================================================================
# Costanti
# ============================================================================
# Nome del database. Deve restare allineato a setup_database.bat, a
# config.example.ini, al default di config.ENV_DB_NAME e alla pipeline CI:
# documentazione e script di backup assumono tutti "catasto_storico".
DB_NAME = "catasto_storico"
DB_USER = "foliarium"
SERVICE_NAME = "FoliariumDB"
DEFAULT_PORT = 5432

SYSTEM = platform.system()  # "Windows", "Linux", "Darwin"
IS_WIN = SYSTEM == "Windows"
IS_MAC = SYSTEM == "Darwin"
IS_LINUX = SYSTEM == "Linux"
EXE = ".exe" if IS_WIN else ""

# Ordine di applicazione su DB fresco. Il bootstrap admin (07a) e' gestito
# a parte perche' richiede la variabile psql admin_password (vedi codice).
# Da v1.0.0: lookup tipo_possesso/tipo_localita, soft-delete e tabella sessioni
# sono integrati in 02 e 07_user-management (vedi sql_scripts/README.md).
#
# admin/01_users.sql sta in mezzo alle funzioni di proposito: crea
# catasto.utente, su cui functions/06_audit.sql costruisce una vista e una
# chiave esterna, e a sua volta usa update_modified_column() di
# functions/01_core.sql. Dopo 06_audit.sql, come stava prima, quelle due
# istruzioni fallivano e la chiave esterna non veniva mai creata.
#
# docker/postgres/init.sh applica lo stesso elenco: vanno cambiati insieme
# (li confronta tests/unit/test_docker_db_init.py).
SQL_SCRIPTS = [
    "schema/01_tables.sql",
    "functions/01_core.sql",
    "functions/02_crud.sql",
    "functions/03_workflow.sql",
    "functions/04_search.sql",
    "functions/05_reporting.sql",
    "admin/01_users.sql",
    "functions/06_audit.sql",
    "functions/07_features.sql",
    "admin/02_backup.sql",
    "admin/03_performance.sql",
    "schema/02_trigram_indexes.sql",  # CONCURRENTLY: deve stare fuori transazione
]

BOOTSTRAP_ADMIN_SCRIPT = "admin/04_bootstrap_admin.sql"


# ============================================================================
# Utilità
# ============================================================================

def find_system_pgbin() -> Path | None:
    """Cerca psql nel PATH o nelle posizioni comuni su Windows/Linux/macOS."""
    found = shutil.which("psql")
    if found:
        return Path(found).parent
    if IS_WIN:
        for ver in range(20, 13, -1):
            for base in [r"C:\Program Files\PostgreSQL", r"C:\Program Files (x86)\PostgreSQL"]:
                candidate = Path(base) / str(ver) / "bin"
                if (candidate / "psql.exe").exists():
                    return candidate
    return None


# File di log, impostato da configure_logfile(). L'installer esegue questo
# programma con la console nascosta: senza un log su file, una installazione
# fallita non lascerebbe nulla da leggere all'assistenza.
_LOG_FILE: Path | None = None


def configure_logfile(path: Path | None) -> None:
    """Apre (troncando) il file di log e ci scrive l'intestazione."""
    global _LOG_FILE
    _LOG_FILE = path
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"Foliarium — log di inizializzazione database\n"
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} — {SYSTEM}\n"
            f"{'=' * 60}\n",
            encoding="utf-8",
        )
    except OSError as e:
        # Il log e' diagnostica: se non e' scrivibile si continua senza.
        _LOG_FILE = None
        print(f"  ATTENZIONE: log non scrivibile in {path}: {e}", flush=True)


# Password da oscurare nel file di log. La console le mostra (il riepilogo
# finale serve a chi esegue il setup a mano), ma il file resta sul disco e la
# documentazione invita a inviarlo all'assistenza: le credenziali del cliente
# non devono viaggiare in allegato a una segnalazione.
_SECRETS: list[str] = []


def register_secret(value: str | None) -> None:
    """Registra una password da sostituire con *** nel file di log."""
    # Le stringhe corte darebbero falsi positivi su parole comuni.
    if value and len(value) >= 6:
        _SECRETS.append(value)


def redact(msg: str) -> str:
    """Sostituisce le password registrate con ***."""
    for secret in _SECRETS:
        msg = msg.replace(secret, "***")
    return msg


def log(msg: str) -> None:
    print(f"  {msg}", flush=True)
    if _LOG_FILE is not None:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"{redact(msg)}\n")
        except OSError:
            pass  # non vale la pena far fallire il setup per il log


def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    """Esegue un comando e logga. Su errore, stampa stdout/stderr catturati."""
    display = " ".join(str(c) for c in cmd)
    log(f"$ {display}")
    try:
        return subprocess.run(cmd, check=True, **kw)
    except subprocess.CalledProcessError as e:
        # Se l'output era catturato, mostralo per non perdere il messaggio reale
        if e.stdout:
            sys.stdout.write(e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else e.stdout)
        if e.stderr:
            sys.stderr.write(e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else e.stderr)
        raise


def run_quiet(cmd: list, **kw) -> subprocess.CompletedProcess:
    """Esegue un comando senza check, catturando output."""
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def exe(pg_bin: Path, name: str) -> str:
    """Ritorna il percorso completo dell'eseguibile PostgreSQL."""
    return str(pg_bin / f"{name}{EXE}")


def generate_password(length: int = 16) -> str:
    """Genera una password casuale alfanumerica."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def find_free_port(start: int = 5432, attempts: int = 3) -> int:
    """Trova la prima porta libera partendo da start."""
    for port in range(start, start + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                log(f"Porta {port} occupata, provo la successiva...")
    # Fallback: restituisce la porta di partenza
    return start


def avvia_postgres(pg_bin: Path, pg_data: Path, pg_log: Path,
                   porta: int | None = None) -> bool:
    """
    Avvia il server con ``pg_ctl start`` e attende che sia pronto.

    L'output di pg_ctl NON va catturato. Su Windows il server avviato da
    pg_ctl eredita i canali di uscita di pg_ctl e, restando acceso, non li
    chiude mai: se l'output è catturato, Python aspetta per sempre la
    loro chiusura. Era il blocco dell'installer su «Configurazione del
    database in corso». L'output va quindi su un file, che il server può
    tenere aperto senza fermare nessuno, e in caso di errore finisce nel log.
    """
    cmd = [exe(pg_bin, "pg_ctl"), "start",
           "-D", str(pg_data), "-l", str(pg_log),
           "-w", "-t", "30"]
    if porta is not None:
        cmd += ["-o", f"-p {porta} -h 127.0.0.1"]
    uscita_pg_ctl = pg_log.with_name("pg_ctl_avvio.log")
    log(f"$ {' '.join(cmd)}")
    with open(uscita_pg_ctl, "w", encoding="utf-8", errors="replace") as uscita:
        esito = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                               stdout=uscita, stderr=subprocess.STDOUT)
    if esito.returncode == 0:
        return True
    log(f"ERRORE: pg_ctl start è terminato con codice {esito.returncode}.")
    try:
        for riga in uscita_pg_ctl.read_text(encoding="utf-8", errors="replace").splitlines():
            if riga.strip():
                log(f"    {riga}")
    except OSError:
        pass
    log(f"Registro del server: {pg_log}")
    return False


def ferma_server_esistente(pg_bin: Path, pg_data: Path) -> bool:
    """
    Ferma il PostgreSQL che sta già usando la cartella dei dati.

    Aggiornando sopra un'installazione funzionante, il servizio FoliariumDB
    ha già acceso il server su questa cartella; dopo un'installazione
    interrotta può esserci un server rimasto acceso. Senza fermarlo, il
    setup sceglieva un'altra porta e avviava un secondo server sulla stessa
    cartella, che non può partire («un altro server potrebbe essere in
    esecuzione»). Il servizio viene registrato e riavviato a fine setup.

    Ritorna False se il server resta acceso: il setup non può proseguire.
    """
    if not (pg_data / "postmaster.pid").exists():
        return True
    if IS_WIN and run_quiet(["sc", "query", SERVICE_NAME]).returncode == 0:
        log(f"Fermo il servizio {SERVICE_NAME} per aggiornare il database...")
        run_quiet(["net", "stop", SERVICE_NAME])
    pg_ctl = exe(pg_bin, "pg_ctl")
    if run_quiet([pg_ctl, "status", "-D", str(pg_data)]).returncode != 0:
        return True   # postmaster.pid rimasto da un server già spento
    log("Un server PostgreSQL usa già la cartella dei dati (installazione "
        "precedente o interrotta): lo fermo.")
    esito = run_quiet([pg_ctl, "stop", "-D", str(pg_data), "-m", "fast",
                       "-w", "-t", "60"])
    if esito.returncode == 0:
        return True
    log(f"ERRORE: impossibile fermare il server (codice {esito.returncode}).")
    for riga in f"{esito.stdout or ''}\n{esito.stderr or ''}".splitlines():
        if riga.strip():
            log(f"    {riga}")
    return False


def wait_ready(pg_bin: Path, port: int, attempts: int = 30) -> bool:
    """Attende che PostgreSQL sia pronto."""
    pg_isready = exe(pg_bin, "pg_isready")
    for i in range(attempts):
        r = run_quiet([pg_isready, "-h", "127.0.0.1", "-p", str(port)])
        if r.returncode == 0:
            return True
        log(f"Attesa server... ({i+1}/{attempts})")
        time.sleep(1)
    return False


def run_psql(pg_bin: Path, port: int, sql: str,
             dbname: str = "postgres", password: str = "") -> None:
    """Esegue SQL tramite psql."""
    env = os.environ.copy()
    env["PGPASSWORD"] = password
    run(
        [exe(pg_bin, "psql"), "-h", "127.0.0.1", "-p", str(port),
         "-U", "postgres", "-d", dbname, "-c", sql],
        env=env, capture_output=True,
    )


def run_psql_file(pg_bin: Path, port: int, sql_file: Path,
                  dbname: str = "postgres", password: str = "",
                  variables: dict | None = None, strict: bool = True) -> int:
    """
    Esegue un file SQL tramite psql, opzionalmente con variabili -v.

    strict=True   psql si ferma al primo errore (ON_ERROR_STOP) e viene
                  sollevata CalledProcessError. E' il modo giusto su un
                  database nuovo, dove qualunque errore e' un difetto.
    strict=False  psql prosegue oltre gli errori. Serve quando gli script
                  vengono riapplicati a un database che esiste gia'.

    In entrambi i casi i messaggi di errore finiscono nel log. Prima
    l'output di psql veniva catturato e scartato: un'istruzione fallita non
    lasciava traccia, ed e' cosi' che per anni la chiave esterna
    audit_log -> utente non e' stata creata senza che nessuno lo sapesse.

    Ritorna il numero di errori incontrati (sempre 0 se strict).
    """
    env = os.environ.copy()
    env["PGPASSWORD"] = password
    # Su stderr devono arrivare i soli errori: NOTICE e WARNING lo
    # riempirebbero di «already exists, skipping». Cosi' inoltre gli errori
    # si contano senza interpretarne il testo, che cambia con la lingua del
    # server (ERROR, ERRORE, ...). Le opzioni gia' impostate restano.
    env["PGOPTIONS"] = f"{env.get('PGOPTIONS', '')} -c client_min_messages=error".strip()

    cmd = [exe(pg_bin, "psql"), "-h", "127.0.0.1", "-p", str(port),
           "-U", "postgres", "-d", dbname]
    if strict:
        cmd += ["-v", "ON_ERROR_STOP=1"]
    for k, v in (variables or {}).items():
        # psql -v admin_password=valore  → variabile letterale "valore",
        # poi :'admin_password' nel file aggiunge le virgolette per il SQL.
        # NB: NON usare repr() qui, altrimenti la quotatura diventa doppia.
        cmd += ["-v", f"{k}={v}"]
    cmd += ["-f", str(sql_file)]

    log(f"$ {' '.join(str(c) for c in cmd)}")
    r = subprocess.run(cmd, env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")

    righe = [riga for riga in (r.stderr or "").splitlines() if riga.strip()]
    for riga in righe:
        # log() oscura le password registrate: un errore puo' riportare
        # l'istruzione fallita, e con essa il valore di una variabile.
        log(f"    {riga}")

    if r.returncode != 0:
        raise subprocess.CalledProcessError(r.returncode, cmd, r.stdout, r.stderr)

    # Con -f ogni messaggio comincia con «psql:<file>:<riga>:»; le righe di
    # contesto che lo seguono (LINE, DETAIL, HINT) no.
    return sum(1 for riga in righe if riga.startswith("psql:"))


def apply_sql_scripts(pg_bin: Path, port: int, sql_dir: Path,
                      dbname: str, password: str, database_nuovo: bool) -> None:
    """
    Applica SQL_SCRIPTS, in ordine, al database indicato.

    Database appena creato: modalita' rigorosa. L'elenco deve applicarsi
    senza errori (lo verifica tests/integration/test_schema_database_nuovo.py)
    e un errore significa schema incompleto: meglio un setup fallito con la
    causa nel log che un archivio a cui manca un vincolo.

    Database gia' esistente: e' una reinstallazione, o un aggiornamento,
    sopra l'archivio del cliente. Gli script non sono idempotenti (CREATE
    TABLE, CREATE INDEX e CREATE TRIGGER senza IF NOT EXISTS) e producono
    decine di «already exists» innocui: fermarsi al primo renderebbe
    impossibile reinstallare. Li' si prosegue, ma gli errori vengono
    scritti nel log e contati.

    Nota: se un setup rigoroso fallisce a meta', il database resta. Un
    secondo tentativo lo trova e lo tratta come esistente.
    """
    if not database_nuovo:
        log("Database gia' esistente: gli script vengono riapplicati sopra lo")
        log("schema presente. Gli errori «already exists» sono attesi e non")
        log("fermano il setup; sono riportati qui sotto, script per script.")

    tollerati = 0
    for script_name in SQL_SCRIPTS:
        sql_file = sql_dir / script_name
        if sql_file.exists():
            log(f"→ {script_name}")
            tollerati += run_psql_file(pg_bin, port, sql_file, dbname=dbname,
                                       password=password, strict=database_nuovo)
        else:
            log(f"ATTENZIONE: {script_name} non trovato, saltato.")

    if tollerati:
        log(f"Errori SQL non bloccanti durante la riapplicazione: {tollerati}.")


# ============================================================================
# Gestione servizi per piattaforma
# ============================================================================

def register_service_windows(pg_bin: Path, pg_data: Path) -> bool:
    """Registra PostgreSQL come servizio Windows."""
    # Rimuovi servizio esistente se presente
    r = run_quiet(["sc", "query", SERVICE_NAME])
    if r.returncode == 0:
        run_quiet(["net", "stop", SERVICE_NAME])
        time.sleep(2)
        run_quiet(["sc", "delete", SERVICE_NAME])
        time.sleep(2)

    r = run_quiet([exe(pg_bin, "pg_ctl"), "register",
                   "-N", SERVICE_NAME, "-D", str(pg_data), "-S", "auto"])
    if r.returncode == 0:
        log(f"Servizio Windows '{SERVICE_NAME}' registrato (avvio automatico).")
        return True
    log(f"Registrazione servizio fallita: {r.stderr}")
    return False


def start_service_windows() -> bool:
    """Avvia il servizio Windows."""
    r = run_quiet(["net", "start", SERVICE_NAME])
    return r.returncode == 0


def unregister_service_windows(pg_bin: Path) -> None:
    """Ferma e rimuove il servizio Windows."""
    run_quiet(["net", "stop", SERVICE_NAME])
    time.sleep(3)
    run_quiet([exe(pg_bin, "pg_ctl"), "unregister", "-N", SERVICE_NAME])
    if run_quiet(["sc", "query", SERVICE_NAME]).returncode == 0:
        run_quiet(["sc", "delete", SERVICE_NAME])


def register_service_linux(pg_bin: Path, pg_data: Path, port: int) -> bool:
    """Crea e abilita un'unità systemd per PostgreSQL."""
    unit_name = f"{SERVICE_NAME.lower()}.service"
    unit_path = Path(f"/etc/systemd/system/{unit_name}")

    # Determina l'utente che eseguirà postgres
    pg_user = os.environ.get("SUDO_USER", os.environ.get("USER", "postgres"))

    unit_content = textwrap.dedent(f"""\
        [Unit]
        Description=Foliarium PostgreSQL Database Server
        After=network.target

        [Service]
        Type=forking
        User={pg_user}
        ExecStart={exe(pg_bin, 'pg_ctl')} start -D {pg_data} -l {pg_data}/postgresql.log -w
        ExecStop={exe(pg_bin, 'pg_ctl')} stop -D {pg_data} -m fast
        ExecReload={exe(pg_bin, 'pg_ctl')} reload -D {pg_data}
        TimeoutSec=30
        Restart=on-failure

        [Install]
        WantedBy=multi-user.target
    """)

    try:
        unit_path.write_text(unit_content, encoding="utf-8")
        run(["systemctl", "daemon-reload"], capture_output=True)
        run(["systemctl", "enable", unit_name], capture_output=True)
        log(f"Unità systemd '{unit_name}' creata e abilitata.")
        return True
    except (PermissionError, subprocess.CalledProcessError) as e:
        log(f"Impossibile creare unità systemd: {e}")
        log("Suggerimento: eseguire con sudo per registrare il servizio.")
        return False


def start_service_linux() -> bool:
    """Avvia il servizio systemd."""
    unit_name = f"{SERVICE_NAME.lower()}.service"
    r = run_quiet(["systemctl", "start", unit_name])
    return r.returncode == 0


def unregister_service_linux() -> None:
    """Ferma, disabilita e rimuove l'unità systemd."""
    unit_name = f"{SERVICE_NAME.lower()}.service"
    run_quiet(["systemctl", "stop", unit_name])
    run_quiet(["systemctl", "disable", unit_name])
    unit_path = Path(f"/etc/systemd/system/{unit_name}")
    if unit_path.exists():
        unit_path.unlink()
    run_quiet(["systemctl", "daemon-reload"])


def register_service_macos(pg_bin: Path, pg_data: Path, port: int) -> bool:
    """Crea e carica un plist launchd per PostgreSQL."""
    plist_label = f"com.foliarium.{SERVICE_NAME.lower()}"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{plist_label}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)

    plist_content = textwrap.dedent(f"""\
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
          "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
            <key>Label</key>
            <string>{plist_label}</string>
            <key>ProgramArguments</key>
            <array>
                <string>{exe(pg_bin, 'postgres')}</string>
                <string>-D</string>
                <string>{pg_data}</string>
                <string>-p</string>
                <string>{port}</string>
            </array>
            <key>RunAtLoad</key>
            <true/>
            <key>KeepAlive</key>
            <true/>
            <key>StandardErrorPath</key>
            <string>{pg_data}/postgresql.log</string>
            <key>StandardOutPath</key>
            <string>{pg_data}/postgresql.log</string>
        </dict>
        </plist>
    """)

    try:
        plist_path.write_text(plist_content, encoding="utf-8")
        run(["launchctl", "load", str(plist_path)], capture_output=True)
        log(f"Agente launchd '{plist_label}' creato e caricato.")
        return True
    except (PermissionError, subprocess.CalledProcessError) as e:
        log(f"Impossibile creare agente launchd: {e}")
        return False


def start_service_macos() -> bool:
    """Avvia l'agente launchd."""
    plist_label = f"com.foliarium.{SERVICE_NAME.lower()}"
    r = run_quiet(["launchctl", "start", plist_label])
    return r.returncode == 0


def unregister_service_macos() -> None:
    """Scarica e rimuove l'agente launchd."""
    plist_label = f"com.foliarium.{SERVICE_NAME.lower()}"
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{plist_label}.plist"
    run_quiet(["launchctl", "unload", str(plist_path)])
    if plist_path.exists():
        plist_path.unlink()


# ============================================================================
# Funzioni dispatcher cross-platform
# ============================================================================

def register_service(pg_bin: Path, pg_data: Path, port: int) -> bool:
    if IS_WIN:
        return register_service_windows(pg_bin, pg_data)
    elif IS_LINUX:
        return register_service_linux(pg_bin, pg_data, port)
    elif IS_MAC:
        return register_service_macos(pg_bin, pg_data, port)
    log(f"Piattaforma '{SYSTEM}' non supportata per la registrazione del servizio.")
    return False


def start_service() -> bool:
    if IS_WIN:
        return start_service_windows()
    elif IS_LINUX:
        return start_service_linux()
    elif IS_MAC:
        return start_service_macos()
    return False


def unregister_service(pg_bin: Path) -> None:
    if IS_WIN:
        unregister_service_windows(pg_bin)
    elif IS_LINUX:
        unregister_service_linux()
    elif IS_MAC:
        unregister_service_macos()


# ============================================================================
# Modalità sviluppo: PostgreSQL di sistema già in esecuzione
# ============================================================================

def _setup_on_external_pg(
    install_dir: Path,
    pg_bin: Path,
    db_password: str,
    admin_password: str,
    postgres_password: str,
    port: int,
    db_name: str = DB_NAME,
    db_user: str = DB_USER,
    config_file: Path | None = None,
    credentials_file: Path | None = None,
) -> bool:
    """
    Crea il DB su un PostgreSQL già in esecuzione (modalità sviluppo).
    Non esegue initdb, non modifica pg_hba.conf, non registra servizi.
    """
    sql_dir = resolve_sql_dir(install_dir)
    if config_file is None:
        config_file = install_dir / "config.ini"

    register_secret(db_password)
    register_secret(admin_password)
    register_secret(postgres_password)

    print(f"\n{'='*60}")
    print(f" Foliarium — Setup DB su PostgreSQL di sistema ({SYSTEM})")
    print(f"{'='*60}")
    log(f"PostgreSQL bin: {pg_bin}")
    log(f"Host/porta:     127.0.0.1:{port}")
    log(f"Database:       {db_name}")
    log(f"Utente app:     {db_user}")

    if not (pg_bin / f"psql{EXE}").exists():
        log(f"ERRORE: psql non trovato in '{pg_bin}'")
        return False

    if not wait_ready(pg_bin, port, attempts=5):
        log(f"ERRORE: PostgreSQL non risponde su 127.0.0.1:{port}.")
        log("Verificare che il servizio sia in esecuzione.")
        return False

    print(f"\n[1/4] Creazione ruolo '{db_user}' e database '{db_name}'...")
    try:
        # Il ruolo applicativo e' creato SUPERUSER: REFRESH MATERIALIZED VIEW,
        # CREATE VIEW e le migrazioni di schema auto-applicate all'avvio
        # richiedono privilegi DDL/ownership che un ruolo limitato non ha.
        run_psql(pg_bin, port,
                 f"DO $$ BEGIN "
                 f"IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{db_user}') THEN "
                 f"CREATE ROLE {db_user} LOGIN SUPERUSER PASSWORD '{db_password}'; "
                 f"END IF; END $$;",
                 password=postgres_password)

        env = os.environ.copy()
        env["PGPASSWORD"] = postgres_password
        r = run_quiet([exe(pg_bin, "psql"),
                       "-h", "127.0.0.1", "-p", str(port),
                       "-U", "postgres", "-d", "postgres",
                       "-tc", f"SELECT 1 FROM pg_database WHERE datname='{db_name}'"],
                      env=env)
        database_nuovo = "1" not in r.stdout
        if database_nuovo:
            run_psql(pg_bin, port,
                     f"CREATE DATABASE {db_name} OWNER postgres ENCODING 'UTF8';",
                     password=postgres_password)
            log(f"Database '{db_name}' creato.")
        else:
            log(f"Database '{db_name}' già esistente.")

        run_psql(pg_bin, port,
                 f"GRANT CONNECT ON DATABASE {db_name} TO {db_user};",
                 dbname=db_name, password=postgres_password)

    except subprocess.CalledProcessError as e:
        log(f"ERRORE nella creazione del DB: {e}")
        log("Suggerimento: usare --postgres-password se postgres richiede autenticazione.")
        return False

    print("\n[2/4] Esecuzione script SQL...")
    try:
        apply_sql_scripts(pg_bin, port, sql_dir, db_name, postgres_password,
                          database_nuovo=database_nuovo)

        admin_esistente = admin_esiste(pg_bin, port, db_name, postgres_password)
        bootstrap_file = sql_dir / BOOTSTRAP_ADMIN_SCRIPT
        if bootstrap_file.exists():
            log(f"→ {BOOTSTRAP_ADMIN_SCRIPT}")
            run_psql_file(pg_bin, port, bootstrap_file,
                          dbname=db_name, password=postgres_password,
                          variables={
                              "admin_password": admin_password,
                              "admin_email": "admin@archivio.local",
                          })
        else:
            log(f"ATTENZIONE: {BOOTSTRAP_ADMIN_SCRIPT} non trovato — admin non creato!")

        run_psql(pg_bin, port,
                 f"GRANT USAGE ON SCHEMA catasto TO {db_user}; "
                 f"GRANT USAGE ON SCHEMA public TO {db_user}; "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA catasto TO {db_user}; "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {db_user}; "
                 f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA catasto TO {db_user}; "
                 f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA catasto "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA catasto "
                 f"GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                 f"GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA catasto "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA catasto "
                 f"GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {db_user};",
                 dbname=db_name, password=postgres_password)

        # Le materialized view ereditano postgres come owner; il REFRESH
        # richiede l'ownership, quindi le trasferiamo all'utente applicativo.
        run_psql(pg_bin, port,
                 "DO $$ DECLARE r RECORD; BEGIN "
                 "FOR r IN (SELECT matviewname FROM pg_matviews WHERE schemaname = 'catasto') "
                 "LOOP EXECUTE 'ALTER MATERIALIZED VIEW catasto.' || quote_ident(r.matviewname) "
                 f"|| ' OWNER TO {db_user}'; END LOOP; END $$;",
                 dbname=db_name, password=postgres_password)

    except subprocess.CalledProcessError as e:
        log(f"ERRORE nell'esecuzione degli script SQL: {e}")
        log("Il messaggio di PostgreSQL e' riportato qui sopra.")
        return False

    print("\n[3/4] Scrittura config.ini...")
    config = configparser.ConfigParser()
    config["database"] = {
        "host": "127.0.0.1",
        "port": str(port),
        "dbname": db_name,
        "user": db_user,
        "password": db_password,
    }
    config["service"] = {
        "name": "external",
        "pg_bin": str(pg_bin),
        "pg_data": "",
        "platform": SYSTEM,
    }
    with open(config_file, "w", encoding="utf-8") as f:
        f.write("# Foliarium — Configurazione database (PostgreSQL di sistema)\n")
        f.write(f"# Generato da setup_database.py --pg-bin ({SYSTEM})\n\n")
        config.write(f)
    log(f"config.ini scritto in: {config_file}")

    print("\n[4/4] Verifica connessione finale...")
    if not wait_ready(pg_bin, port, attempts=3):
        log("ATTENZIONE: verifica finale non superata.")
    else:
        log("Connessione OK.")

    print(f"\n{'='*60}")
    print(" Setup completato!")
    print(f"{'='*60}")
    log(f"Porta:    {port}  |  Database: {db_name}")
    log(f"Utente DB app:   {db_user}")
    log(f"Config:          {config_file}")
    if admin_esistente:
        log("Utente admin:    già esistente, password invariata.")
    else:
        log(f"Utente admin:    admin  /  {admin_password}")
        log("IMPORTANTE: cambiare la password admin al primo accesso!")
    if credentials_file is not None:
        write_credentials_file(credentials_file, admin_password, db_name, db_user, port,
                               admin_esistente=admin_esistente)
    print(f"{'='*60}\n")
    return True


# ============================================================================
# Setup principale
# ============================================================================

def detect_install_dir() -> Path:
    """Rileva la directory di installazione (dove si trova questo script)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


def resolve_sql_dir(install_dir: Path) -> Path:
    """
    Trova la cartella sql_scripts/.

    Nel bundle PyInstaller 'onedir' di Foliarium gli script SQL sono una
    risorsa, quindi finiscono in `_internal/sql_scripts` e non accanto
    all'eseguibile: cercarli solo in install_dir/ li mancherebbe, e il setup
    creerebbe un database vuoto senza segnalare nulla di preciso.

    Ordine: install_dir/ > install_dir/_internal/ > risorse di questo
    eseguibile (sys._MEIPASS, se un giorno venissero impacchettate qui).
    Se nessuna esiste ritorna la prima, cosi' l'errore a valle nomina il
    percorso atteso.
    """
    candidates = [install_dir / "sql_scripts", install_dir / "_internal" / "sql_scripts"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "sql_scripts")

    for candidate in candidates:
        if (candidate / BOOTSTRAP_ADMIN_SCRIPT).exists():
            return candidate
    return candidates[0]


def password_db_precedente(config_file: Path) -> str | None:
    """
    La password del database scritta dall'installazione precedente.

    Aggiornando sopra un archivio esistente, il ruolo applicativo c'è già e
    l'applicazione può avere la sua password salvata (QSettings o keyring).
    Riusare quella di config.ini lascia valide tutte e due; generarne una
    nuova cambiava config.ini ma non il ruolo, e l'applicazione non entrava.
    """
    if not config_file.exists():
        return None
    config = configparser.ConfigParser()
    try:
        config.read(config_file, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        return None
    password = config.get("database", "password", fallback="").strip()
    return password or None


def admin_esiste(pg_bin: Path, port: int, db_name: str, password: str) -> bool:
    """
    L'utente applicativo admin c'è già? Su un archivio esistente lo script di
    bootstrap non lo tocca, quindi la password generata in questa esecuzione
    non vale. Se la domanda fallisce si risponde no: è il caso dell'archivio
    nuovo, in cui la password generata è quella giusta.
    """
    env = os.environ.copy()
    env["PGPASSWORD"] = password
    r = run_quiet([exe(pg_bin, "psql"), "-h", "127.0.0.1", "-p", str(port),
                   "-U", "postgres", "-d", db_name,
                   "-tc", "SELECT 1 FROM catasto.utente WHERE username = 'admin'"],
                  env=env)
    return r.returncode == 0 and "1" in (r.stdout or "")


def write_credentials_file(
    path: Path, admin_password: str, db_name: str, db_user: str, port: int,
    admin_esistente: bool = False,
) -> None:
    """
    Scrive il promemoria delle credenziali di primo accesso.

    La password dell'utente applicativo `admin` e' generata a caso e non
    esiste in nessun altro posto leggibile: `config.ini` contiene quella del
    ruolo PostgreSQL, non questa, e in DB c'e' solo l'hash bcrypt. Se l'utente
    non la vede qui, l'installazione e' riuscita ma nessuno puo' entrare.
    """
    if admin_esistente:
        # L'installer apre questo file alla fine: una password nuova, che non
        # vale, manderebbe l'utente fuori strada. Riscriverlo serve anche a
        # togliere un'eventuale copia vecchia con la password in chiaro.
        intestazione = (
            "Foliarium — credenziali di accesso\n"
            "==================================\n\n"
            "Aggiornamento di un archivio esistente.\n\n"
            "L'utente admin esisteva già: la sua password non è cambiata.\n"
            "Accedere con le credenziali usate finora.\n\n"
        )
    else:
        intestazione = (
            "Foliarium — credenziali di primo accesso\n"
            "========================================\n\n"
            "Utente:   admin\n"
            f"Password: {admin_password}\n\n"
            "CAMBIARE LA PASSWORD AL PRIMO ACCESSO\n"
            "(Impostazioni -> Gestione Utenti), poi eliminare questo file.\n\n"
        )
    try:
        path.write_text(
            intestazione
            + "--- Dati tecnici (per l'assistenza) ---\n"
            f"Database: {db_name}\n"
            f"Utente DB: {db_user}\n"
            f"Porta:    {port}\n",
            encoding="utf-8",
        )
        log(f"Credenziali di primo accesso scritte in: {path}")
    except OSError as e:
        # Non e' un motivo per fallire l'installazione: la password resta
        # comunque nel riepilogo a schermo e nel log.
        log(f"ATTENZIONE: impossibile scrivere {path}: {e}")


def setup(
    install_dir: Path,
    db_password: str | None = None,
    skip_service: bool = False,
    admin_password: str | None = None,
    config_file: Path | None = None,
    db_name: str = DB_NAME,
    db_user: str = DB_USER,
    credentials_file: Path | None = None,
) -> bool:
    """
    Esegue l'intera sequenza di setup del database.
    Ritorna True se tutto è andato a buon fine.
    """
    pg_bin = install_dir / "pgsql" / "bin"
    # Su Windows, pg_data deve stare FUORI da Program Files perche' initdb
    # droppa i privilegi e l'utente non-admin non puo' scrivere li'.
    # Location standard Windows per dati condivisi: %ProgramData%\Foliarium\pg_data
    if IS_WIN:
        data_root = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Foliarium"
        data_root.mkdir(parents=True, exist_ok=True)
        pg_data = data_root / "pg_data"
    else:
        pg_data = install_dir / "pg_data"
    sql_dir = resolve_sql_dir(install_dir)
    if config_file is None:
        config_file = install_dir / "config.ini"

    if not pg_bin.exists():
        log(f"ERRORE: cartella pgsql/bin non trovata in '{install_dir}'")
        log("Assicurarsi che PostgreSQL sia incluso nel pacchetto di installazione.")
        return False

    if db_password is None and (pg_data / "PG_VERSION").exists():
        db_password = password_db_precedente(config_file)
        if db_password is not None:
            log("Archivio esistente: riuso la password del database di config.ini.")
    if db_password is None:
        db_password = generate_password(16)
    if admin_password is None:
        admin_password = generate_password(16)

    register_secret(db_password)
    register_secret(admin_password)

    print(f"\n{'='*60}")
    print(f" Foliarium — Inizializzazione Database ({SYSTEM})")
    print(f"{'='*60}")
    log(f"Directory installazione: {install_dir}")
    log(f"PostgreSQL bin:          {pg_bin}")
    log(f"Data directory:          {pg_data}")

    # --- 0. Server già acceso sulla stessa cartella dei dati ---
    # Prima di cercare la porta: quella del server da fermare risulterebbe
    # occupata, e il setup ripiegherebbe su un'altra.
    if (pg_data / "PG_VERSION").exists() and not ferma_server_esistente(pg_bin, pg_data):
        log("ERRORE: un altro PostgreSQL usa la cartella dei dati e non si ferma.")
        log(f"Fermarlo a mano ({SERVICE_NAME} nei Servizi di Windows, oppure")
        log(f"  {exe(pg_bin, 'pg_ctl')} stop -D {pg_data})")
        log("e ripetere l'installazione.")
        return False

    # --- 1. Trova porta libera ---
    print("\n[1/8] Ricerca porta libera...")
    port = find_free_port(DEFAULT_PORT)
    log(f"Porta selezionata: {port}")

    # --- 2. initdb ---
    print("\n[2/8] Inizializzazione cluster PostgreSQL...")
    if (pg_data / "PG_VERSION").exists():
        log("Cluster già esistente, skip initdb.")
    else:
        env = os.environ.copy()
        env.pop("PGDATA", None)
        try:
            run([exe(pg_bin, "initdb"),
                 "-D", str(pg_data),
                 "-U", "postgres",
                 "--locale=C",
                 "--encoding=UTF8",
                 "--no-instructions"],
                env=env, capture_output=True)
        except subprocess.CalledProcessError as e:
            log(f"ERRORE initdb: {e}")
            return False

    # --- 3. Configurazione ---
    print("\n[3/8] Configurazione PostgreSQL...")

    # pg_hba.conf
    hba = pg_data / "pg_hba.conf"
    hba.write_text(
        "# TYPE  DATABASE  USER       ADDRESS        METHOD\n"
        "local   all       all                       scram-sha-256\n"
        "host    all       all        127.0.0.1/32   scram-sha-256\n"
        "host    all       all        ::1/128        scram-sha-256\n",
        encoding="utf-8",
    )

    # postgresql.conf
    conf = pg_data / "postgresql.conf"
    conf_text = conf.read_text(encoding="utf-8") if conf.exists() else ""
    conf_overrides = (
        f"\n# === Foliarium (generato da setup_database.py) ===\n"
        f"port = {port}\n"
        f"listen_addresses = '127.0.0.1'\n"
        f"max_connections = 30\n"
        f"shared_buffers = 64MB\n"
        f"work_mem = 4MB\n"
        f"logging_collector = on\n"
        f"log_directory = 'log'\n"
        f"log_min_messages = warning\n"
        f"password_encryption = scram-sha-256\n"
    )
    conf.write_text(conf_text + conf_overrides, encoding="utf-8")

    # --- 4. Avvio temporaneo per impostare password superuser ---
    print("\n[4/8] Avvio temporaneo per configurazione iniziale...")

    # Prima: avvia con trust per impostare la password postgres
    # (pg_hba.conf è scram, ma initdb era trust → sovrascriviamo temporaneamente)
    hba_temp = (
        "# Configurazione temporanea per setup iniziale\n"
        "local   all       all                       trust\n"
        "host    all       all        127.0.0.1/32   trust\n"
        "host    all       all        ::1/128        trust\n"
    )
    hba.write_text(hba_temp, encoding="utf-8")

    pg_log = pg_data / "pg_setup.log"
    if not avvia_postgres(pg_bin, pg_data, pg_log, porta=port):
        log("ERRORE avvio PostgreSQL.")
        return False

    if not wait_ready(pg_bin, port):
        log("ERRORE: PostgreSQL non risponde.")
        return False

    try:
        # Imposta password superuser
        run_psql(pg_bin, port,
                 f"ALTER USER postgres PASSWORD '{db_password}';")
        log("Password superuser impostata.")

        # Ora ripristina pg_hba.conf con scram-sha-256
        hba.write_text(
            "# TYPE  DATABASE  USER       ADDRESS        METHOD\n"
            "local   all       all                       scram-sha-256\n"
            "host    all       all        127.0.0.1/32   scram-sha-256\n"
            "host    all       all        ::1/128        scram-sha-256\n",
            encoding="utf-8",
        )

        # Ricarica configurazione
        run_quiet([exe(pg_bin, "pg_ctl"), "reload", "-D", str(pg_data)])
        time.sleep(1)

        # --- 5/6. Creazione ruolo e database ---
        print(f"\n[5/8] Creazione ruolo '{db_user}' e database '{db_name}'...")

        env = os.environ.copy()
        env["PGPASSWORD"] = db_password

        # Il ruolo applicativo e' creato SUPERUSER: REFRESH MATERIALIZED VIEW,
        # CREATE VIEW e le migrazioni di schema auto-applicate all'avvio
        # richiedono privilegi DDL/ownership che un ruolo limitato non ha.
        # Se esiste gia' riceve comunque la password che va in config.ini:
        # altrimenti, su un archivio esistente, config.ini avrebbe una
        # password che il ruolo non accetta.
        run_psql(pg_bin, port,
                 f"DO $$ BEGIN "
                 f"IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{db_user}') THEN "
                 f"CREATE ROLE {db_user} LOGIN SUPERUSER PASSWORD '{db_password}'; "
                 f"ELSE ALTER ROLE {db_user} PASSWORD '{db_password}'; "
                 f"END IF; END $$;",
                 password=db_password)

        # Verifica se DB esiste
        r = run_quiet([exe(pg_bin, "psql"),
                       "-h", "127.0.0.1", "-p", str(port),
                       "-U", "postgres", "-d", "postgres",
                       "-tc", f"SELECT 1 FROM pg_database WHERE datname='{db_name}'"],
                      env=env)

        database_nuovo = "1" not in r.stdout
        if database_nuovo:
            run_psql(pg_bin, port,
                     f"CREATE DATABASE {db_name} OWNER postgres ENCODING 'UTF8';",
                     password=db_password)
            log(f"Database '{db_name}' creato.")
        else:
            log(f"Database '{db_name}' già esistente.")

        run_psql(pg_bin, port,
                 f"GRANT CONNECT ON DATABASE {db_name} TO {db_user};",
                 dbname=db_name, password=db_password)

        # --- 7. Script SQL ---
        print("\n[6/8] Esecuzione script SQL (schema, funzioni, feature)...")
        apply_sql_scripts(pg_bin, port, sql_dir, db_name, db_password,
                          database_nuovo=database_nuovo)

        # Bootstrap admin: passa admin_password come variabile psql.
        # CRITICO per fresh install: senza questo non si puo' accedere al primo avvio.
        admin_esistente = admin_esiste(pg_bin, port, db_name, db_password)
        bootstrap_file = sql_dir / BOOTSTRAP_ADMIN_SCRIPT
        if bootstrap_file.exists():
            log(f"→ {BOOTSTRAP_ADMIN_SCRIPT} (password admin dinamica)")
            run_psql_file(
                pg_bin, port, bootstrap_file,
                dbname=db_name, password=db_password,
                variables={
                    "admin_password": admin_password,
                    "admin_email": "admin@archivio.local",
                },
            )
        else:
            log(f"ATTENZIONE: {BOOTSTRAP_ADMIN_SCRIPT} non trovato — admin non creato!")

        # Grant permessi su tutte le tabelle create
        run_psql(pg_bin, port,
                 f"GRANT USAGE ON SCHEMA catasto TO {db_user}; "
                 f"GRANT USAGE ON SCHEMA public TO {db_user}; "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA catasto TO {db_user}; "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {db_user}; "
                 f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA catasto TO {db_user}; "
                 f"GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA catasto "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA catasto "
                 f"GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                 f"GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA catasto "
                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {db_user}; "
                 f"ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA catasto "
                 f"GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {db_user};",
                 dbname=db_name, password=db_password)

        # Le materialized view ereditano postgres come owner; il REFRESH
        # richiede l'ownership, quindi le trasferiamo all'utente applicativo.
        run_psql(pg_bin, port,
                 "DO $$ DECLARE r RECORD; BEGIN "
                 "FOR r IN (SELECT matviewname FROM pg_matviews WHERE schemaname = 'catasto') "
                 "LOOP EXECUTE 'ALTER MATERIALIZED VIEW catasto.' || quote_ident(r.matviewname) "
                 f"|| ' OWNER TO {db_user}'; END LOOP; END $$;",
                 dbname=db_name, password=db_password)

    except subprocess.CalledProcessError as e:
        # Senza questo ramo l'eccezione arrivava a main() come traceback su
        # una console che l'installer tiene nascosta, e nel log non restava
        # nulla dopo l'ultimo comando.
        log(f"ERRORE nella creazione del database: {e}")
        log("Il messaggio di PostgreSQL, se presente, e' riportato qui sopra.")
        return False

    finally:
        # Ferma il server temporaneo
        log("Arresto server temporaneo...")
        run_quiet([exe(pg_bin, "pg_ctl"), "stop",
                   "-D", str(pg_data), "-m", "fast"])
        time.sleep(2)

    # --- Registrazione e avvio servizio ---
    if not skip_service:
        print(f"\n[7/8] Registrazione servizio ({SYSTEM})...")
        service_ok = register_service(pg_bin, pg_data, port)

        if service_ok:
            log("Avvio servizio...")
            if not start_service():
                log("Avvio servizio fallito, provo avvio diretto...")
                avvia_postgres(pg_bin, pg_data, pg_log)
        else:
            log("Servizio non registrato. Avvio manuale con:")
            log(f"  {exe(pg_bin, 'pg_ctl')} start -D {pg_data}")
            # Avvia comunque per questa sessione
            avvia_postgres(pg_bin, pg_data, pg_log)
    else:
        log("Skip registrazione servizio (--skip-service).")

    # --- 8. Scrittura config.ini ---
    print("\n[8/8] Scrittura config.ini...")
    config = configparser.ConfigParser()
    config["database"] = {
        "host": "127.0.0.1",
        "port": str(port),
        "dbname": db_name,
        "user": db_user,
        "password": db_password,
    }
    config["service"] = {
        "name": SERVICE_NAME,
        "pg_bin": str(pg_bin),
        "pg_data": str(pg_data),
        "platform": SYSTEM,
    }

    with open(config_file, "w", encoding="utf-8") as f:
        f.write("# Foliarium — Configurazione database locale\n")
        f.write(f"# Generato da setup_database.py ({SYSTEM})\n")
        f.write("# NON modificare manualmente a meno che non si sappia cosa si fa.\n\n")
        config.write(f)

    log(f"config.ini scritto in: {config_file}")

    # --- Riepilogo ---
    print(f"\n{'='*60}")
    print(" Installazione completata!")
    print(f"{'='*60}")
    log(f"Piattaforma:  {SYSTEM}")
    log(f"Porta:        {port}")
    log(f"Database:     {db_name}")
    log(f"Utente DB:    {db_user}")
    log(f"Servizio:     {SERVICE_NAME}")
    log(f"Config:       {config_file}")
    print()
    log("Credenziali amministratore applicativo:")
    log("  Utente:   admin")
    if admin_esistente:
        log("  Password: invariata (l'utente admin esisteva già)")
    else:
        log(f"  Password: {admin_password}")
        log("  IMPORTANTE: cambiare la password al primo accesso!")
    if credentials_file is not None:
        write_credentials_file(credentials_file, admin_password, db_name, db_user, port,
                               admin_esistente=admin_esistente)
    print(f"{'='*60}\n")

    return True


# ============================================================================
# Disinstallazione
# ============================================================================

def uninstall(install_dir: Path, keep_data: bool = False) -> None:
    """
    Rimuove il servizio PostgreSQL e, se richiesto, i dati.

    Le due cose sono separate di proposito. Il servizio va rimosso sempre:
    lasciarlo registrato dopo la disinstallazione significa un servizio
    Windows che punta a eseguibili non piu' esistenti, che fallisce a ogni
    avvio della macchina. I dati invece sono l'archivio catastale del
    cliente: `keep_data=True` li lascia dove sono, e una reinstallazione li
    ritrova (setup() salta initdb se il cluster esiste gia').
    """
    pg_bin = install_dir / "pgsql" / "bin"
    # Stessa logica di setup(): su Windows pg_data e' in %ProgramData%
    if IS_WIN:
        data_root = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Foliarium"
        pg_data = data_root / "pg_data"
    else:
        data_root = None
        pg_data = install_dir / "pg_data"

    print(f"\n{'='*60}")
    print(f" Foliarium — Rimozione Database ({SYSTEM})")
    print(f"{'='*60}")

    log("Arresto e rimozione servizio...")
    unregister_service(pg_bin)

    if keep_data:
        log(f"Dati del database conservati in: {pg_data}")
        log("Per rimuoverli in seguito: eliminare quella cartella a mano.")
    else:
        if pg_data.exists():
            log(f"Rimozione dati database: {pg_data}")
            shutil.rmtree(pg_data, ignore_errors=True)

        # Rimuovi anche la cartella padre %ProgramData%\Foliarium se vuota
        if IS_WIN and data_root and data_root.exists():
            try:
                data_root.rmdir()  # fallisce se non vuota — e' ok
            except OSError:
                pass

    # config.ini contiene la password del ruolo PostgreSQL: va rimosso anche
    # conservando i dati, perche' l'eseguibile accanto a cui sta non c'e' piu'.
    config_file = install_dir / "config.ini"
    if config_file.exists():
        config_file.unlink()
        log("config.ini rimosso.")

    log("Pulizia completata.")
    print(f"{'='*60}\n")


# ============================================================================
# Entry point
# ============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Inizializzazione database PostgreSQL per Foliarium",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Esempi modalità sviluppo (PostgreSQL di sistema già installato):\n"
            "  python setup_database.py --pg-bin auto\n"
            "  python setup_database.py --pg-bin auto --admin-password MiaPass\n"
            r'  python setup_database.py --pg-bin "C:\Program Files\PostgreSQL\16\bin"'
            "\n  python setup_database.py --pg-bin auto --postgres-password postgres"
        ),
    )
    parser.add_argument("--install-dir", default=None,
                        help="Directory di installazione (default: auto-detect)")
    parser.add_argument("--db-password", default=None,
                        help="Password per il database (default: generata casualmente)")
    parser.add_argument("--admin-password", default=None,
                        help="Password per l'utente admin applicativo "
                             "(default: generata casualmente e stampata nel "
                             "riepilogo finale — CAMBIARLA al primo accesso)")
    parser.add_argument("--skip-service", action="store_true",
                        help="Non registrare come servizio di sistema")
    parser.add_argument("--uninstall", action="store_true",
                        help="Rimuovi servizio e dati database")
    parser.add_argument("--keep-data", action="store_true",
                        help=(
                            "Con --uninstall: rimuove il servizio ma conserva "
                            "il cluster PostgreSQL con i dati dell'archivio. "
                            "Una reinstallazione successiva li ritrova."
                        ))
    # Modalità sviluppo
    parser.add_argument(
        "--pg-bin", default=None, metavar="PATH|auto",
        help=(
            "Percorso alla cartella bin di PostgreSQL di sistema "
            "(es. C:\\Program Files\\PostgreSQL\\16\\bin) oppure 'auto' per "
            "ricerca automatica. Usa un PostgreSQL già in esecuzione: "
            "salta initdb, pg_ctl e registrazione servizio."
        ),
    )
    parser.add_argument(
        "--postgres-password", default="",
        help="Password del superuser postgres (default: stringa vuota = trust/peer)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT,
        help=f"Porta PostgreSQL (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--db-name", default=DB_NAME,
        help=f"Nome del database da creare (default: {DB_NAME})",
    )
    parser.add_argument(
        "--db-user", default=DB_USER,
        help=f"Ruolo PostgreSQL dell'applicazione (default: {DB_USER})",
    )
    parser.add_argument(
        "--config-file", default=None, metavar="FILE",
        help="Percorso del file di configurazione da scrivere (default: config.ini nella directory di installazione)",
    )
    parser.add_argument(
        "--log-file", default=None, metavar="FILE",
        help=(
            "File di log del setup (default: setup_database.log nella "
            "directory di installazione). L'installer esegue questo programma "
            "con la console nascosta, quindi il log e' l'unica diagnostica "
            "che resta."
        ),
    )
    parser.add_argument(
        "--credentials-out", default=None, metavar="FILE",
        help=(
            "Scrive la password generata dell'utente applicativo 'admin' in "
            "questo file di testo. L'installer lo usa per mostrarla a fine "
            "installazione: in DB resta solo l'hash, quindi senza questo file "
            "(o senza leggere il riepilogo a schermo) la password e' persa."
        ),
    )
    args = parser.parse_args()

    install_dir = Path(args.install_dir) if args.install_dir else detect_install_dir()
    install_dir = install_dir.resolve()

    configure_logfile(
        Path(args.log_file) if args.log_file else install_dir / "setup_database.log"
    )

    if args.uninstall:
        uninstall(install_dir, keep_data=args.keep_data)
        return

    # Modalità sviluppo: --pg-bin fornito
    if args.pg_bin is not None:
        if args.pg_bin.lower() == "auto":
            pg_bin = find_system_pgbin()
            if pg_bin is None:
                print("  ERRORE: PostgreSQL non trovato nel PATH né nelle posizioni standard.")
                print("  Specificare il percorso esatto con --pg-bin <cartella>")
                sys.exit(1)
            log(f"PostgreSQL trovato in: {pg_bin}")
        else:
            pg_bin = Path(args.pg_bin)

        _db_pwd = args.db_password or generate_password(16)
        _admin_pwd = args.admin_password or generate_password(16)
        ok = _setup_on_external_pg(
            install_dir=install_dir,
            pg_bin=pg_bin,
            db_password=_db_pwd,
            admin_password=_admin_pwd,
            postgres_password=args.postgres_password,
            port=args.port,
            db_name=args.db_name,
            db_user=args.db_user,
            config_file=Path(args.config_file) if args.config_file else None,
            credentials_file=Path(args.credentials_out) if args.credentials_out else None,
        )
        sys.exit(0 if ok else 1)

    # Modalità bundle: pgsql/ incluso nell'installer
    ok = setup(install_dir, args.db_password, args.skip_service,
               admin_password=args.admin_password,
               config_file=Path(args.config_file) if args.config_file else None,
               db_name=args.db_name, db_user=args.db_user,
               credentials_file=Path(args.credentials_out) if args.credentials_out else None)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
