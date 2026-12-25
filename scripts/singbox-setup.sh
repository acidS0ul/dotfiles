#!/bin/bash
# Установка systemd-сервиса для sing-box.
#
# Использование:
#   ./singbox-setup.sh [путь_к_конфигу]
#
# Аргументы:
#   путь_к_конфигу  — JSON-конфиг sing-box (по умолчанию ~/config.json)
#
# Что делает:
#   - ставит /etc/systemd/system/sing-box.service
#   - включает автозапуск и перезапускает сервис
#
# Удаление сервиса:
#   sudo systemctl disable --now sing-box
#   sudo rm /etc/systemd/system/sing-box.service && sudo systemctl daemon-reload

set -euo pipefail

CONFIG="${1:-$HOME/config.json}"
SERVICE_NAME="sing-box"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
SINGBOX_BIN="$(command -v sing-box || true)"

if [ -z "$SINGBOX_BIN" ]; then
    echo "ошибка: sing-box не найден в PATH" >&2
    exit 1
fi

if [ ! -f "$CONFIG" ]; then
    echo "ошибка: конфиг не найден: $CONFIG" >&2
    exit 1
fi

# проверяем конфиг перед установкой
if ! "$SINGBOX_BIN" check -c "$CONFIG"; then
    echo "ошибка: конфиг не проходит проверку: $CONFIG" >&2
    exit 1
fi

echo "sing-box:  $SINGBOX_BIN"
echo "конфиг:    $CONFIG"

sudo tee "$SERVICE_FILE" > /dev/null <<EOF
[Unit]
Description=sing-box service
Documentation=https://sing-box.sagernet.org
After=network-online.target nss-lookup.target
Wants=network-online.target

[Service]
Type=simple
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_BIND_SERVICE CAP_NET_RAW CAP_DAC_OVERRIDE
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_BIND_SERVICE CAP_NET_RAW CAP_DAC_OVERRIDE
DeviceAllow=/dev/net/tun rwm
Restart=on-failure
RestartSec=5
ExecStart=$SINGBOX_BIN run -c $CONFIG
ExecReload=/bin/kill -HUP \$MAINPID
NoNewPrivileges=false
ProtectSystem=false
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"

sleep 1
if systemctl is-active --quiet "$SERVICE_NAME"; then
    echo "сервис $SERVICE_NAME запущен и включён в автозагрузку"
    systemctl status "$SERVICE_NAME" --no-pager | head -5
else
    echo "сервис не запустился, смотрите журнал:" >&2
    echo "  journalctl -u $SERVICE_NAME -e" >&2
    exit 1
fi