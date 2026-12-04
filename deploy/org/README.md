# Annona per un'organizzazione

Una policy per organizzazione, la stessa su tutti i computer, cambiata in un posto solo.

```
policy dell'organizzazione, in git (si cambia con una revisione)
        │  deploy
        ▼
server   GET /api/v1/annona/policy   (X-Annona-Key = chiave dell'organizzazione)
        │  ogni 6 ore, da ogni computer: annona policy pull
        ▼
computer → ~/.annona/policy.yaml   (validata prima di sostituire; se non è valida resta la precedente)
computer → POST /api/v1/annona/reports ogni settimana (solo conteggi, nessun contenuto)
```

Su ogni computer cambia una cosa sola, il modello locale, scelto in base alla memoria: sta in `~/.annona/machine.yaml` (`local_model: ...`) e `annona policy pull` lo applica alla policy scaricata.

## Dove stanno i documenti riservati

Tre modi, dal più generale al più puntuale. Vince sempre la classe più alta.

| Modo | Chi lo decide | Esempio |
|---|---|---|
| **Percorsi** nella policy | chi scrive la policy, con il titolare | `/**/Paghe/**`, `//fileserver/commesse/**`, `C:/Users/*/Documents/Riservato/**` |
| **Segnaposto** in una cartella | chiunque, o l'IT su un disco di rete | un file vuoto `.riservato` (o `.interno`): vale per la cartella e per tutto quello che contiene |
| **Forma del testo** nella policy | chi scrive la policy | codice fiscale, IBAN, chiavi |

```yaml
classes:
  restricted:
    markers: [.riservato]
  internal:
    markers: [.interno]
```

Su Windows un segnaposto si crea così: `New-Item "P:\Commesse\Cliente X\.riservato" -ItemType File`. Annona lo nota entro un minuto.

I percorsi Windows (`C:\…`, `\\server\share\…`) sono riconosciuti negli argomenti degli strumenti e nel testo; il confronto con la policy ignora maiuscole e barre. Un percorso con spazi scritto nel testo libero viene letto fino al primo spazio.

Un punto di partenza: [`policies/example-org.yaml`](policies/example-org.yaml).

## Installare

**Windows** (per utente, senza diritti di amministratore; Windows 10/11, 8 GB bastano):

```powershell
powershell -ExecutionPolicy Bypass -File install-annona.ps1 -Org nome-org -Email mario.rossi@example.com
```

**macOS**:

```zsh
./install-annona.sh --org nome-org --email nome@example.com
```

La chiave dell'organizzazione viene chiesta a video (su Windows può stare anche in `org.key` accanto allo script). Gli script si possono rilanciare. Installano Annona, Ollama con il modello adatto alla memoria, la policy, l'avvio al login (daemon, policy ogni 6 ore, report settimanale) e il comando `claude-annona`.

## Accendere e tornare indietro

- `claude-annona` apre **una** sessione di Claude Code attraverso Annona: indirizzo e segreto valgono solo per quel processo, nessuna configurazione cambia.
- `claude` resta diretto. Per tornare indietro si chiude la sessione e si apre `claude`.
- Se Annona non risponde, `claude-annona` si ferma e lo dice: non apre una sessione diretta da solo.
- Una sessione finita sul modello locale (ha toccato materiale riservato) non si forza: se ne apre una nuova. Il motivo: `annona why <passo>`.
- Per togliere tutto: `install-annona.ps1 -Uninstall` / `install-annona.sh --uninstall`. Registro e policy restano per l'audit.

## Tutto dentro la rete dell'azienda

Due pezzi, indipendenti: si può usarne uno solo.

### Un gateway solo per tutti i PC

Invece di un daemon per computer, un server in sede a cui puntano tutti i Claude Code (`ANTHROPIC_BASE_URL=https://annona.azienda.lan`).

```zsh
annona gateway serve --host 127.0.0.1 --port 7071                       # dietro un proxy sulla stessa macchina
annona gateway serve --host 0.0.0.0 --port 7071 --behind-tls-proxy       # proxy su un'altra macchina
```

- Serve **solo** il gateway (`/v1/…`) e `/health`. La finestra, gli strumenti che leggono file e il resto dell'API locale non ci sono: rispondono 404.
- **Non parte** se la policy non ha `identity.required: true` con almeno un fornitore che dalla rete non si può falsificare: `jwt`, oppure `proxy` con il suo segreto davvero impostato nell'ambiente (`secret_env`). Se dopo l'avvio arriva una policy senza identità, il gateway risponde 503 finché non torna.
- **Niente TLS dentro Annona**: davanti ci va un reverse proxy (nginx, Caddy, Traefik, oauth2-proxy) che termina TLS e, con `kind: proxy`, autentica la persona e aggiunge `X-Forwarded-Email` e `X-Annona-Proxy-Secret`. Fuori da loopback senza `--behind-tls-proxy` non parte: token e segreti non devono girare in chiaro nella LAN.
- Ognuno ha il suo insieme di lavoro: una sessione è legata alla persona, quindi la sessione riservata di uno non sposta quella di un altro, anche con lo stesso id.
- La policy del gateway si aggiorna come sui PC: `annona policy pull`.

Il daemon normale (`annona run`) resta su loopback. Con `ANNONA_BIND` fuori da loopback si rifiuta di partire, a meno di `ANNONA_BIND_CONTAINER=1`: lo mette l'immagine Docker, che pubblica la porta solo sul loopback dell'host.

### La policy e i report sul proprio server

Al posto di akaion.com, un server dell'azienda che parla agli stessi comandi (`annona policy pull`, `annona report --push`) senza cambiare niente sui PC:

```
/srv/annona-org/
├── keys.yaml               nome-org: chiave   (almeno 16 caratteri, una diversa per org)
├── policies/nome-org.yaml  la policy che i PC scaricano
└── reports/nome-org/<pc>.json   l'ultimo report di ogni computer (lo scrive il server)
```

```zsh
ANNONA_ORG_ADMIN_KEY=... annona org serve /srv/annona-org --port 8443 --behind-tls-proxy --host 0.0.0.0
```

- `GET /api/v1/annona/policy` con `X-Annona-Key`: la policy con `ETag`, 304 se non è cambiata, 403 con una chiave sbagliata, 404 se l'org non ha policy.
- `POST /api/v1/annona/reports`: il report di `annona report --push`, salvato per org e computer. Un'org non vede quelli delle altre.
- `GET /api/v1/annona/reports?org=nome-org` con `X-Annona-Admin-Key`: il quadro dell'org, computer per computer e sommato.
- Una policy non valida non si serve mai: all'avvio il server non parte, e se il file cambia dopo risponde 503 finché non torna valido.
- Anche qui TLS lo fa il proxy davanti. `annona policy pull` accetta solo `https://` (o `http` su loopback).

Sui PC cambia solo l'indirizzo: `annona policy pull https://annona.azienda.lan/api/v1/annona/policy` e `annona report --push https://annona.azienda.lan/api/v1/annona/reports`.

## Limiti

- Annona vede solo ciò che passa da `claude-annona`. Una chat nel browser non è coperta: in azienda si chiude con un blocco di rete verso i fornitori non ammessi.
- Su un PC senza GPU il modello locale è lento: il lavoro sul riservato si fa, ma con pazienza.
- Il server dell'organizzazione somma solo i totali (richieste, fuori, dentro, trattenute): il quadro per persona di akaion.com non c'è ancora.
- Il segnaposto vale per i percorsi che Annona vede. Un testo copiato da un documento riservato e incollato nella domanda si riconosce solo per forma.
