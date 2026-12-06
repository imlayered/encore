#!/bin/sh
# Installs the encore coding agent and pairs it with your dashboard.
#
#   curl -fsSL https://YOUR-ENCORE/agent/install.sh | sh -s -- --server https://YOUR-ENCORE --code ABCD-EFGH
#
# Options (all optional except --server and --code):
#   --name NAME       name shown in the dashboard (default: hostname)
#   --root DIR        folder the agent may work in; repeat for more (default: your home folder)
#   --read-only       never write files or run commands
#   --no-service      don't start it at login; run it yourself with: python3 <dir>/encore_agent.py run
#   --insecure        accept a self-signed TLS certificate
# Installs into $ENCORE_AGENT_DIR (default ~/.local/share/encore-agent). Needs Python 3.8+ and curl or wget.
set -eu

SERVER=""
SERVICE=1
DIR="${ENCORE_AGENT_DIR:-$HOME/.local/share/encore-agent}"
INSECURE=""

# Pull out the installer's own options; everything else goes to `encore_agent.py pair`.
prev=""
for a do
  shift
  case "$a" in
    --no-service) SERVICE=0 ;;
    *)
      [ "$prev" = "--server" ] && SERVER="$a"
      [ "$a" = "--insecure" ] && INSECURE=1
      set -- "$@" "$a" ;;
  esac
  prev="$a"
done

say() { printf '%s\n' "$*"; }
die() { printf 'encore agent: %s\n' "$*" >&2; exit 1; }

[ -n "$SERVER" ] || die "missing --server (the address of your encore dashboard)"

PY=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
    PY="$(command -v "$cand")"; break
  fi
done
if [ -z "$PY" ]; then
  say "Python 3.8 or newer is required. Install it, then run this command again:"
  if command -v apt-get >/dev/null 2>&1; then say "  sudo apt-get install -y python3"
  elif command -v dnf >/dev/null 2>&1; then say "  sudo dnf install -y python3"
  elif command -v pacman >/dev/null 2>&1; then say "  sudo pacman -S python"
  elif command -v apk >/dev/null 2>&1; then say "  sudo apk add python3"
  elif command -v pkg >/dev/null 2>&1; then say "  pkg install python"
  elif command -v brew >/dev/null 2>&1; then say "  brew install python"
  else say "  https://www.python.org/downloads/"; fi
  exit 1
fi

mkdir -p "$DIR"
URL="${SERVER%/}/agent/encore_agent.py"
TMP="$DIR/encore_agent.py.download"
say "Downloading the agent from $URL"
if command -v curl >/dev/null 2>&1; then
  if [ -n "$INSECURE" ]; then curl -fsSLk "$URL" -o "$TMP"; else curl -fsSL "$URL" -o "$TMP"; fi
elif command -v wget >/dev/null 2>&1; then
  if [ -n "$INSECURE" ]; then wget -q --no-check-certificate -O "$TMP" "$URL"; else wget -q -O "$TMP" "$URL"; fi
else
  die "curl or wget is required"
fi
"$PY" -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$TMP" || die "the download from $URL isn't the agent script; check --server"
mv "$TMP" "$DIR/encore_agent.py"
chmod 755 "$DIR/encore_agent.py"

"$PY" "$DIR/encore_agent.py" pair "$@"

if [ "$SERVICE" = 1 ]; then
  "$PY" "$DIR/encore_agent.py" install-service
else
  say "Start it with: $PY $DIR/encore_agent.py run"
fi
say "Done. The device now shows up under Coding agents in your dashboard."
