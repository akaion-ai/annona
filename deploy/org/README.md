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

## Limiti

- Annona vede solo ciò che passa da `claude-annona`. Una chat nel browser non è coperta: in azienda si chiude con un blocco di rete verso i fornitori non ammessi.
- Su un PC senza GPU il modello locale è lento: il lavoro sul riservato si fa, ma con pazienza.
- Il segnaposto vale per i percorsi che Annona vede. Un testo copiato da un documento riservato e incollato nella domanda si riconosce solo per forma.
