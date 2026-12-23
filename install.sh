#!/bin/sh
# etng2html -- install converter and web front end on a Debian/Ubuntu host.
#
#   sudo ./install.sh                 asks before installing missing packages
#   sudo ./install.sh --yes           installs missing packages without asking
#   sudo ./install.sh --no-packages   never touches apt
#
# Idempotent: run it again to update. Data and configuration are kept.
set -eu

WEB_PREFIX=/opt/etng2html-web
CONFIG_DIR=/etc/etng2html-web
CONFIG="$CONFIG_DIR/config.ini"
UNIT=/etc/systemd/system/etng2html-web.service
RUN_USER=etng2html
SRC=$(cd "$(dirname "$0")" && pwd)
WEB_SRC="$SRC/web"

ASSUME_YES=0
NO_PACKAGES=0
for arg in "$@"; do
    case "$arg" in
        -y|--yes)       ASSUME_YES=1 ;;
        --no-packages)  NO_PACKAGES=1 ;;
        -h|--help)      sed -n '2,9p' "$0"; exit 0 ;;
        *)              echo "unknown option: $arg" >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run this as root (sudo ./install.sh)"
[ -f "$SRC/etng2html.py" ] || die "converter not found next to this script: $SRC/etng2html.py"
[ -f "$WEB_SRC/server.py" ] || die "web front end not found: $WEB_SRC/server.py"

# --- packages -------------------------------------------------------------
# Only what is missing, and only after asking: this is a school server, not
# a place where an installer should quietly add packages.
missing=""
[ -x /usr/bin/python3 ] || missing="$missing python3"
if [ -x /usr/bin/python3 ]; then
    # the converter needs these two; without numpy the pixel effects and the
    # colour key fall silent, and the built file is wrong without a word
    /usr/bin/python3 -c 'import PIL'   2>/dev/null || missing="$missing python3-pil"
    /usr/bin/python3 -c 'import numpy' 2>/dev/null || missing="$missing python3-numpy"
fi
command -v qrencode >/dev/null 2>&1 || missing="$missing qrencode"

if [ -n "$missing" ] && [ "$NO_PACKAGES" -eq 1 ]; then
    say "WARNING: missing packages:$missing (--no-packages given)"
    say "         needed: python3, python3-pil, python3-numpy (converter) and qrencode (QR codes)"
elif [ -n "$missing" ]; then
    if [ "$ASSUME_YES" -eq 0 ]; then
        [ -r /dev/tty ] || die "no terminal for the question -- use --yes or --no-packages"
        printf 'Install%s with apt now? [Y/n] ' "$missing"
        read -r answer < /dev/tty || answer=y
        case "$answer" in
            n|N|no|nein) die "missing packages:$missing -- install them and run again" ;;
        esac
    fi
    say "installing:$missing"
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    # shellcheck disable=SC2086
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends $missing
fi

[ -x /usr/bin/python3 ] || die "python3 is still missing (apt install python3)"
/usr/bin/python3 -c 'import PIL, numpy' 2>/dev/null || \
    say "WARNING: Pillow or numpy missing -- pixel effects and colour key stay unused"

# --- configuration --------------------------------------------------------
if [ ! -f "$CONFIG" ]; then
    mkdir -p "$CONFIG_DIR"
    install -m 0644 "$WEB_SRC/config.example.ini" "$CONFIG"
    say "created $CONFIG"
fi

read_config() {
    /usr/bin/python3 - "$CONFIG" "$1" "$2" "$3" <<'EOF'
import configparser, sys
path, section, key, fallback = sys.argv[1:5]
cp = configparser.ConfigParser()
cp.read(path, encoding='utf-8')
print(cp.get(section, key, fallback=fallback))
EOF
}

CONVERTER=$(read_config paths converter /opt/etng2html/etng2html.py)
DATA_DIR=$(read_config paths data_dir /var/lib/etng2html-web)
PORT=$(read_config server port 8090)

# --- converter ------------------------------------------------------------
# The converter is part of this project, so it is installed here. When the
# repository itself sits at the target path, there is nothing to copy.
if [ "$(readlink -f "$SRC/etng2html.py")" = "$(readlink -f "$CONVERTER" 2>/dev/null || echo -)" ]; then
    say "converter already in place: $CONVERTER"
else
    install -d "$(dirname "$CONVERTER")"
    install -m 0644 "$SRC/etng2html.py" "$CONVERTER"
    say "installed converter: $CONVERTER"
fi
[ -f "$CONVERTER" ] || die "converter missing at $CONVERTER (see paths.converter in $CONFIG)"

VERSION=$(sed -n 's/^VERSION *= *//p' "$CONVERTER" | head -1 | tr -d "'\"")
say "converter version: ${VERSION:-unknown}"

# --- service user and directories ----------------------------------------
if ! id "$RUN_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$RUN_USER"
    say "created system user $RUN_USER"
fi

install -d -o root -g root -m 0755 "$WEB_PREFIX"
install -d -o "$RUN_USER" -g "$RUN_USER" -m 0750 "$DATA_DIR"

# --- web front end --------------------------------------------------------
install -m 0644 "$WEB_SRC/server.py"    "$WEB_PREFIX/server.py"
install -m 0644 "$WEB_SRC/worker.py"    "$WEB_PREFIX/worker.py"
install -m 0644 "$WEB_SRC/strings.json" "$WEB_PREFIX/strings.json"
install -d -o root -g root -m 0755 "$WEB_PREFIX/static"
install -m 0644 "$WEB_SRC/static/style.css" "$WEB_PREFIX/static/style.css"
say "installed web front end in $WEB_PREFIX"

# --- systemd unit ---------------------------------------------------------
cat > "$UNIT" <<EOF
[Unit]
Description=etng2html web front end
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$WEB_PREFIX
ExecStart=/usr/bin/python3 $WEB_PREFIX/server.py --config $CONFIG
Restart=on-failure
RestartSec=3

# hardening: the service writes nothing outside its data directory
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectClock=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF
say "wrote $UNIT"

systemctl daemon-reload
systemctl enable etng2html-web.service >/dev/null
systemctl restart etng2html-web.service

sleep 1
if systemctl is-active --quiet etng2html-web.service; then
    ADDR=$(hostname -I 2>/dev/null | awk '{print $1}')
    say ""
    say "etng2html is running."
    say "  http://${ADDR:-<server-address>}:$PORT/"
    say "  config: $CONFIG"
    say "  data:   $DATA_DIR"
    say "  log:    journalctl -u etng2html-web -f"
else
    die "service did not start -- see: journalctl -u etng2html-web -n 50"
fi
