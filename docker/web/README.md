# Foliarium web — esporre lo stack in rete

Come far girare l'interfaccia **web** (FastAPI + React, `docker-compose.yml`
in radice) su un server e usarla dal browser di altre macchine, anche poco
potenti: il lavoro lo fa il server, al client basta un browser.

> La demo che mostra l'applicazione **desktop** dentro il browser è un'altra
> cosa e sta in [`docker/demo/`](../demo/README.md). L'interfaccia web non
> copre gestione utenti, backup, import di massa e report PDF.

## Cosa cambia rispetto al compose di sviluppo

`compose.pubblico.yml` si aggiunge a `docker-compose.yml`:

| | Sviluppo (`docker-compose.yml`) | In rete (`+ compose.pubblico.yml`) |
|---|---|---|
| Porte sull'host | DB `5433`, API `8765` su tutte le interfacce | solo il proxy: `80` e `443` |
| Password | default `postgres` / `admin123` | obbligatorie, nessun default |
| Chi entra | chiunque raggiunga la porta | solo gli indirizzi di `WEB_IP_AMMESSI` |
| HTTPS | no | automatico con un dominio, o certificato interno |
| Dati dimostrativi | no | facoltativi (`DEMO_PASSWORD`) |

Il proxy è Caddy (`caddy:2-alpine`), senza capability salvo quella per
aprire le porte 80/443.

## Avvio

Sul server servono Docker e **Docker Compose 2.24 o successivo**
(`docker compose version`). Dalla radice del repository:

```bash
# 1. Configurazione (il file e' ignorato da git: contiene password)
cp docker/web/pubblico.env.example docker/web/pubblico.env
nano docker/web/pubblico.env          # cambia DB_PASS e ADMIN_PASSWORD

# 2. Build e avvio (la prima volta ~5–10 minuti)
docker compose --env-file docker/web/pubblico.env \
    -f docker-compose.yml -f docker/web/compose.pubblico.yml \
    up -d --build --wait

# 3. Dal browser di un'altra macchina
#    http://<indirizzo-del-server>/     login: admin + ADMIN_PASSWORD
```

Per non ripetere i tre `-f`, conviene un alias:

```bash
alias foliarium-web='docker compose --env-file docker/web/pubblico.env -f docker-compose.yml -f docker/web/compose.pubblico.yml'
foliarium-web ps
foliarium-web logs -f proxy
foliarium-web down          # ferma, i dati restano
```

## Tre modi di esporlo

Si sceglie con `WEB_SITO` in `pubblico.env`.

**1. Rete locale, solo HTTP** (predefinito, `WEB_SITO=http://:80`). Il più
semplice: ufficio, laboratorio, rete di casa. Le password viaggiano in
chiaro sulla rete locale: va bene su una rete di cui ti fidi.

**2. Rete locale con HTTPS** (`WEB_SITO=https://192.168.1.50`, l'indirizzo
del server). Caddy usa un certificato proprio: il browser mostra un avviso
la prima volta, poi la connessione è cifrata.

**3. Dominio pubblico** (`WEB_SITO=demo.example.it`). Caddy ottiene e
rinnova da solo il certificato Let's Encrypt. Servono un record DNS che
punti al server e le porte 80 e 443 raggiungibili da Internet (anche se
`WEB_IP_AMMESSI` è ristretto: il rinnovo passa comunque).

Se le porte 80/443 sono già occupate (un altro web server), usa
`WEB_PORTA_HTTP=8080` e apri `http://<server>:8080/`, oppure fai inoltrare
dal web server esistente verso quella porta.

## Sicurezza minima

- **Filtro per indirizzo.** `WEB_IP_AMMESSI` vale `private_ranges` (tutta la
  rete locale). Su Internet elenca gli indirizzi dei clienti, separati da
  spazi: `WEB_IP_AMMESSI=203.0.113.10 198.51.100.0/24`. Gli altri ricevono
  403. Dopo una modifica: `foliarium-web up -d proxy`.
- **Perché non una password sul proxy (Basic Auth).** Il frontend manda
  `Authorization: Bearer <token>` a ogni chiamata dell'API, e quella
  intestazione prende il posto delle credenziali Basic: il proxy
  rifiuterebbe tutte le chiamate dopo il login.
- **Il login dell'app non ha limiti di tentativi** (il rate limit di
  `api/rate_limit.py` vale solo per le chiavi API). Per questo, su Internet,
  non lasciare `WEB_IP_AMMESSI` aperto a tutti: o elenchi gli indirizzi, o
  metti il server dietro una VPN (WireGuard, Tailscale) e lasci
  `private_ranges`.
- **Verifica che il filtro veda gli indirizzi veri.** Docker di solito
  conserva l'indirizzo del client; con alcune configurazioni (IPv6 senza
  `ip6tables`, `userland-proxy`) il proxy vede invece il gateway di Docker,
  che è un indirizzo privato e passerebbe sempre. Collegati da una
  macchina esterna e guarda `foliarium-web logs proxy`: il campo
  `remote_ip` deve essere il suo indirizzo, non un `172.x`.
- **Password.** `DB_PASS`, `ADMIN_PASSWORD` e `DEMO_PASSWORD` valgono solo
  alla **prima inizializzazione** del volume. Per cambiarle dopo: la
  password di `admin` dall'interfaccia; quelle di PostgreSQL con `ALTER
  USER` e aggiornando `pubblico.env`.
- **`DEMO_PASSWORD`** crea l'utente `demo` con ruolo admin e carica
  l'archivio dimostrativo. Lasciala vuota su un'installazione con dati veri.
- **Swagger** (`/api/v1/docs`) resta raggiungibile da chi passa il filtro:
  senza token non esegue nulla.

## Aggiornare

```bash
git pull
foliarium-web up -d --build --wait
```

I dati restano nel volume `foliarium_db_data`; i certificati in
`foliarium_caddy_dati`. Backup e ripristino come in
[`docker/README.md`](../README.md#persistenza), con `foliarium-web exec db …`.

## Prova

```bash
bash docker/web/prova-pubblico.sh
```

Avvia lo stack con il proxy su porte di prova (18080/18443) e verifica:
pagina e login attraverso il proxy, intestazioni del proxy, nessuna porta
pubblicata da database e API, 403 per un indirizzo fuori da
`WEB_IP_AMMESSI`. Poi toglie tutto, volumi compresi; si rifiuta di partire
se lo stack esiste già. Il workflow `web_docker.yml` la esegue a ogni pull
request, dopo `docker/prova-web.sh`.

## Problemi

**`required variable DB_PASS is missing a value`**: manca
`--env-file docker/web/pubblico.env`, o la variabile è vuota.

**`!reset` non riconosciuto**: Docker Compose è più vecchio della 2.24.

**403 "Accesso non consentito." dalla rete locale**: l'indirizzo del client
non è fra quelli ammessi (per esempio un indirizzo pubblico in IPv6).
Guarda `remote_ip` in `foliarium-web logs proxy` e aggiungilo a
`WEB_IP_AMMESSI`.

**Pagina lenta al primo accesso**: il proxy parte solo quando l'app è
sana; con `--wait` il comando torna quando tutto è pronto.
