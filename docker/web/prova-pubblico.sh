#!/usr/bin/env bash
# prova-pubblico.sh — prova dello stack web esposto tramite proxy
# (docker/web/compose.pubblico.yml).
#
# Avvia lo stack con il proxy, verifica che la pagina e il login passino dal
# proxy, che database e API non pubblichino porte sull'host e che un
# indirizzo fuori da WEB_IP_AMMESSI riceva 403. Poi toglie tutto, volumi
# compresi. Dalla radice del repository:
#
#   bash docker/web/prova-pubblico.sh
#
# Come docker/prova-web.sh, non parte se lo stack esiste gia': la pulizia
# finale cancellerebbe il database in uso. La CI la esegue a ogni pull
# request (.github/workflows/web_docker.yml).

set -uo pipefail
export LC_ALL=C

RADICE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$RADICE" || exit 1

ATTESA="${PROVA_WEB_ATTESA:-600}"
COMPOSE=(docker compose -f docker-compose.yml -f docker/web/compose.pubblico.yml)

DB_PASS="prova-db-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
ADMIN_PASSWORD="prova-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
WEB_SITO="http://:80"
WEB_PORTA_HTTP="${PROVA_PORTA_HTTP:-18080}"
WEB_PORTA_HTTPS="${PROVA_PORTA_HTTPS:-18443}"
WEB_IP_AMMESSI="private_ranges"
export DB_PASS ADMIN_PASSWORD WEB_SITO WEB_PORTA_HTTP WEB_PORTA_HTTPS WEB_IP_AMMESSI

BASE="http://127.0.0.1:$WEB_PORTA_HTTP"
superate=0
fallite=0
avviato=0

esito() {  # esito <OK|FALLITO> <descrizione> [dettaglio]
    printf '%-8s %s%s\n' "$1" "$2" "${3:+ — $3}"
    if [ "$1" = OK ]; then
        superate=$((superate + 1))
    else
        fallite=$((fallite + 1))
    fi
}

verifica() {
    local descrizione="$1"
    shift
    dettaglio=""
    if "$@"; then
        esito OK "$descrizione" "$dettaglio"
    else
        esito FALLITO "$descrizione" "$dettaglio"
    fi
}

# Mai `comando | grep -q` con pipefail: vedi docker/prova-web.sh.
contiene() {
    case "$1" in
        *"$2"*) return 0 ;;
    esac
    return 1
}

richiesta() {  # richiesta <file corpo> <curl args...>: stampa il codice HTTP
    local corpo="$1"
    shift
    curl -s -o "$corpo" -w '%{http_code}' --noproxy '*' --max-time 15 "$@"
}

chiudi() {
    local codice=$?
    if [ "$avviato" = 1 ]; then
        if [ "$fallite" -gt 0 ] || [ "$codice" -ne 0 ]; then
            echo
            echo "=== Registri dei container ==="
            "${COMPOSE[@]}" logs --no-color --tail 200
        fi
        "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1
    fi
    [ -n "${LAVORO:-}" ] && rm -rf -- "$LAVORO"
}

LAVORO="$(mktemp -d)"
trap chiudi EXIT

if ! docker info >/dev/null 2>&1; then
    echo "ERRORE: Docker non risponde." >&2
    exit 2
fi
for nome in foliarium-db foliarium-app foliarium-proxy; do
    if docker container inspect "$nome" >/dev/null 2>&1; then
        echo "ERRORE: il container $nome esiste gia'; la prova lo cancellerebbe." >&2
        exit 2
    fi
done
if docker volume inspect foliarium_db_data >/dev/null 2>&1; then
    echo "ERRORE: il volume foliarium_db_data esiste gia'; la prova lo cancellerebbe." >&2
    exit 2
fi

echo "Build e avvio dello stack con il proxy (fino a ${ATTESA}s)..."
avviato=1
if "${COMPOSE[@]}" up -d --build --wait --wait-timeout "$ATTESA"; then
    esito OK "stack avviato con il proxy"
else
    esito FALLITO "build o avvio dello stack"
    exit 1
fi

pagina_dal_proxy() {
    local codice
    codice="$(richiesta "$LAVORO/index.html" "$BASE/")"
    dettaglio="GET / -> $codice"
    [ "$codice" = 200 ] && contiene "$(cat "$LAVORO/index.html")" '<div id="root">'
}

login_dal_proxy() {
    local codice
    codice="$(richiesta "$LAVORO/login.json" -X POST "$BASE/api/v1/auth/login" \
        -H 'Content-Type: application/json' \
        -d "{\"username\":\"admin\",\"password\":\"$ADMIN_PASSWORD\"}")"
    dettaglio="HTTP $codice"
    [ "$codice" = 200 ] && contiene "$(cat "$LAVORO/login.json")" '"token":"'
}

intestazioni_di_sicurezza() {
    local intestazioni
    intestazioni="$(curl -s -D - -o /dev/null --noproxy '*' --max-time 15 "$BASE/")"
    dettaglio=""
    contiene "$intestazioni" 'X-Robots-Tag: noindex' \
        && contiene "$intestazioni" 'X-Frame-Options: DENY'
}

senza_porta() {  # senza_porta <container>
    # `docker port` elenca solo le porte pubblicate sull'host. Non
    # `docker compose port`: su una porta non pubblicata stampa
    # «invalid IP:0» invece di niente.
    local uscita
    uscita="$(docker port "$1" 2>&1)"
    dettaglio="${uscita:-nessuna porta pubblicata}"
    [ -z "$uscita" ]
}

verifica "pagina servita dal proxy" pagina_dal_proxy
verifica "login di admin attraverso il proxy" login_dal_proxy
verifica "intestazioni del proxy presenti" intestazioni_di_sicurezza
verifica "database senza porte sull'host" senza_porta foliarium-db
verifica "API senza porte sull'host" senza_porta foliarium-app

# Un solo indirizzo ammesso, che non e' quello della prova: deve essere 403.
indirizzo_non_ammesso_rifiutato() {
    local codice
    if ! WEB_IP_AMMESSI="203.0.113.10" "${COMPOSE[@]}" up -d --wait \
            --wait-timeout 120 proxy >/dev/null 2>&1; then
        dettaglio="riavvio del proxy fallito"
        return 1
    fi
    codice="$(richiesta "$LAVORO/vietata.txt" "$BASE/")"
    dettaglio="GET / -> $codice"
    [ "$codice" = 403 ]
}
verifica "indirizzo fuori da WEB_IP_AMMESSI rifiutato" indirizzo_non_ammesso_rifiutato

echo
echo "Superate: $superate   Fallite: $fallite"
[ "$fallite" -eq 0 ]
