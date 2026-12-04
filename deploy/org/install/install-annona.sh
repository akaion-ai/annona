#!/bin/zsh
# Installa Annona su un Mac di un'organizzazione (per utente, senza sudo).
#
#   ./install-annona.sh --org nome-org --email nome@example.com [--key <chiave>]
#   ./install-annona.sh --uninstall
#
# Fa: Annona (uv), Ollama e il modello locale adatto alla memoria, la chiave
# dell'organizzazione e la policy centrale da akaion.com, l'avvio al login
# (daemon + policy ogni 6 ore + report settimanale), il comando claude-annona.
# Si puo' rilanciare. `claude` resta diretto: e' la strada per tornare indietro.
set -euo pipefail

ORG=""
EMAIL=""
KEY=""
SERVER="https://api.website.prod.akaion.com/api/v1"
SPEC="annona[formats,anthropic,google]>=0.1.5"
MODEL=""
UNINSTALL=0
while [[ $# -gt 0 ]]; do
  case $1 in
    --email) EMAIL=$2; shift 2;;
    --org) ORG=$2; shift 2;;
    --key) KEY=$2; shift 2;;
    --server) SERVER=$2; shift 2;;
    --spec) SPEC=$2; shift 2;;
    --model) MODEL=$2; shift 2;;
    --uninstall) UNINSTALL=1; shift;;
    *) echo "opzione sconosciuta: $1"; exit 2;;
  esac
done

H="$HOME/.annona"; BIN="$H/bin"; LABEL=com.akaion.annona
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
step() { print -P "\n%F{cyan}== $1%f"; }

if (( UNINSTALL )); then
  step "Disinstallazione (registro e policy restano in $H)"
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST" "$BIN/claude-annona" "$BIN/annona-start"
  echo "Fatto. Claude Code si apre con: claude"; exit 0
fi

[[ -n $ORG ]] || { echo "Serve --org"; exit 2; }
[[ -n $EMAIL ]] || read "EMAIL?Email di chi usa questo Mac: "
[[ $EMAIL == *@*.* ]] || { echo "Email non valida: $EMAIL"; exit 1; }
mkdir -p "$H" "$BIN" "$H/logs"

step "Chiave dell'organizzazione ($ORG)"
[[ -n $KEY ]] || KEY=$(security find-generic-password -s annona-org -a "$USER" -w 2>/dev/null || true)
[[ -n $KEY ]] || { read -s "KEY?Chiave dell'organizzazione (la da' Akaion): "; echo; }
code=$(curl -s -o /dev/null -w '%{http_code}' -H "X-Annona-Key: $KEY" "$SERVER/annona/policy")
[[ $code == 200 ]] || { echo "akaion.com non accetta la chiave (HTTP $code)."; exit 1; }
security add-generic-password -U -s annona-org -a "$USER" -w "$KEY"
echo "  chiave accettata, nel Portachiavi (annona-org)"

step "Annona"
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install --python 3.11 --upgrade "$SPEC" >/dev/null
ANNONA=$(command -v annona); echo "  $($ANNONA version 2>/dev/null)"

step "Modello locale"
RAM=$(( $(sysctl -n hw.memsize) / 1073741824 ))
[[ -n $MODEL ]] || { (( RAM >= 15 )) && MODEL=qwen2.5:7b || MODEL=qwen2.5:3b; }
echo "  RAM ${RAM} GB -> $MODEL"
command -v ollama >/dev/null || { command -v brew >/dev/null && brew install ollama >/dev/null; }
command -v ollama >/dev/null || { echo "Installa Ollama da https://ollama.com/download e rilancia."; exit 1; }
# Ollama deve ripartire da solo al login: senza, dopo un riavvio tutto il
# riservato resta fermo (la policy non lo manda altrove).
if command -v brew >/dev/null && brew list --formula ollama >/dev/null 2>&1; then
  brew services start ollama >/dev/null
elif [[ -d /Applications/Ollama.app ]]; then
  open -ga Ollama   # l'app si aggiunge da sola agli elementi di login
else
  echo "  attenzione: Ollama non partira' da solo al login"; (ollama serve >/dev/null 2>&1 &)
fi
for _ in {1..20}; do curl -s -o /dev/null --max-time 1 http://127.0.0.1:11434/api/version && break; sleep 1; done
ollama pull "$MODEL"
echo "local_model: $MODEL" > "$H/machine.yaml"

step "Policy di $ORG"
ANNONA_ORG_KEY="$KEY" "$ANNONA" policy pull "$SERVER/annona/policy" || { echo "Policy non scaricata o non valida: niente e' stato cambiato."; exit 1; }

step "Segreto del proxy"
security find-generic-password -s annona-proxy -a "$USER" -w >/dev/null 2>&1 ||
  security add-generic-password -s annona-proxy -a "$USER" -w "$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"
echo "  nel Portachiavi (annona-proxy)"

step "Avvio automatico"
MACHINE=$(scutil --get LocalHostName 2>/dev/null || hostname -s)
cat > "$BIN/annona-start" <<EOF
#!/bin/zsh
# Generato da install-annona.sh: lo lancia launchd al login.
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH"
export ANNONA_PROXY_SECRET=\$(security find-generic-password -s annona-proxy -a "$USER" -w)
export ANNONA_ORG_KEY=\$(security find-generic-password -s annona-org -a "$USER" -w)
export ANNONA_REPORT_KEY=\$ANNONA_ORG_KEY
(
  while true; do
    "$ANNONA" policy pull "$SERVER/annona/policy" >> "$H/logs/pull.log" 2>&1
    if [[ ! -f "$H/report.last" || -n \$(find "$H/report.last" -mtime +6) ]]; then
      "$ANNONA" report --days 7 --machine "$MACHINE" --push "$SERVER/annona/reports" >> "$H/logs/report.log" 2>&1 && date > "$H/report.last"
    fi
    sleep 21600
  done
) &
exec "$ANNONA" run --no-cloud
EOF
chmod +x "$BIN/annona-start"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$BIN/annona-start</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$H/logs/daemon.out.log</string>
  <key>StandardErrorPath</key><string>$H/logs/daemon.err.log</string>
</dict></plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout ritorna prima che il servizio sia sceso: un bootstrap subito dopo da' «5: Input/output error».
for _ in {1..20}; do launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break; sleep 0.5; done
launchctl bootstrap "gui/$(id -u)" "$PLIST"

step "Comando claude-annona"
cat > "$BIN/claude-annona" <<EOF
#!/bin/zsh
# Claude Code attraverso Annona, per UNA sessione. Non cambia nessuna
# configurazione: per tornare indietro chiudi e apri \`claude\`.
if ! curl -s -o /dev/null --max-time 2 http://127.0.0.1:7070/; then
  echo "Annona non risponde. Non apro una sessione diretta da solo."
  echo "Avviala: launchctl kickstart -k gui/\$(id -u)/$LABEL   oppure lavora senza: claude"
  exit 1
fi
SECRET=\$(security find-generic-password -s annona-proxy -a "\$USER" -w) || { echo "Segreto non trovato"; exit 1; }
export ANTHROPIC_BASE_URL=http://127.0.0.1:7070
export ANTHROPIC_CUSTOM_HEADERS="X-Forwarded-Email: $EMAIL
X-Annona-Proxy-Secret: \$SECRET"
echo "Claude Code attraverso Annona. Per uscire: chiudi e apri \\\`claude\\\`."
exec claude "\$@"
EOF
chmod +x "$BIN/claude-annona"
grep -q "$BIN" "$HOME/.zshrc" 2>/dev/null || echo "export PATH=\"$BIN:\$PATH\"" >> "$HOME/.zshrc"

step "Controllo"
sleep 6
if "$ANNONA" doctor; then
  print -P "\n%F{green}Pronto. $EMAIL su $MACHINE ($ORG, modello locale $MODEL).%f"
  echo "Apri un terminale nuovo e usa: claude-annona"
else
  echo "Installato, ma il controllo ha trovato un problema: vedi sopra."; exit 1
fi
