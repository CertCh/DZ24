#!/usr/bin/env bash
# Установка телеграм-бота очистки хранилища ChatGPT на сервер (systemd).
# Запускать на сервере от root:
#
#   BOT_TOKEN=123:ABC BOT_ALLOWED_USERS=111111111 bash deploy/install.sh
#
# Если переменные не заданы, скрипт спросит их интерактивно.
# Повторный запуск обновляет код и перезапускает сервис.
set -euo pipefail

APP_DIR=/opt/chatgpt-cleanup-bot
ENV_FILE=/etc/chatgpt-cleanup-bot.env
SERVICE=chatgpt-cleanup-bot
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

die() { echo "ОШИБКА: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "нужен root (sudo bash deploy/install.sh)"
command -v python3 >/dev/null || die "не найден python3 (apt install -y python3)"
command -v systemctl >/dev/null || die "не найден systemd"

python3 - <<'PY' || die "нужен Python 3.9 или новее"
import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)
PY

for f in bot/chatgpt_cleanup_bot.py scripts/chatgpt_storage_cleanup.py deploy/${SERVICE}.service; do
    [ -f "$SRC_DIR/$f" ] || die "не найден $SRC_DIR/$f — запускайте скрипт из склонированного репозитория"
done

echo "==> Пользователь и каталог"
id -u cleanupbot >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cleanupbot
install -d -o cleanupbot -g cleanupbot -m 750 "$APP_DIR"
install -o cleanupbot -g cleanupbot -m 640 "$SRC_DIR/bot/chatgpt_cleanup_bot.py" "$APP_DIR/"
install -o cleanupbot -g cleanupbot -m 640 "$SRC_DIR/scripts/chatgpt_storage_cleanup.py" "$APP_DIR/"

echo "==> Конфигурация ($ENV_FILE)"
if [ -z "${BOT_TOKEN:-}" ] && [ -f "$ENV_FILE" ]; then
    BOT_TOKEN="$(grep -oP '^BOT_TOKEN=\K.*' "$ENV_FILE" || true)"
fi
if [ -z "${BOT_ALLOWED_USERS:-}" ] && [ -f "$ENV_FILE" ]; then
    BOT_ALLOWED_USERS="$(grep -oP '^BOT_ALLOWED_USERS=\K.*' "$ENV_FILE" || true)"
fi
if [ -z "${BOT_TOKEN:-}" ]; then
    read -r -p "Токен бота от @BotFather: " BOT_TOKEN
fi
[ -n "${BOT_TOKEN:-}" ] || die "пустой BOT_TOKEN"
if [ -z "${BOT_ALLOWED_USERS:-}" ]; then
    echo "Свой Telegram ID можно узнать у @userinfobot (или напишите боту /start после запуска)."
    read -r -p "Разрешённые Telegram ID через запятую (можно оставить пустым): " BOT_ALLOWED_USERS
fi

umask 077
cat > "$ENV_FILE" <<EOF
# Секреты. Права 600, в git не попадает.
BOT_TOKEN=$BOT_TOKEN
BOT_ALLOWED_USERS=${BOT_ALLOWED_USERS:-}
LOG_LEVEL=INFO
EOF
chown root:cleanupbot "$ENV_FILE"
chmod 640 "$ENV_FILE"

echo "==> systemd"
install -m 644 "$SRC_DIR/deploy/${SERVICE}.service" "/etc/systemd/system/${SERVICE}.service"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
systemctl restart "$SERVICE"
sleep 2

echo
systemctl --no-pager --lines=15 status "$SERVICE" || true
echo
if [ -z "${BOT_ALLOWED_USERS:-}" ]; then
    echo "ВНИМАНИЕ: список разрешённых ID пуст — бот никого не пустит."
    echo "Напишите боту /start, он ответит вашим ID, затем:"
    echo "  sed -i 's/^BOT_ALLOWED_USERS=.*/BOT_ALLOWED_USERS=ВАШ_ID/' $ENV_FILE && systemctl restart $SERVICE"
fi
echo "Логи:      journalctl -u $SERVICE -f"
echo "Рестарт:   systemctl restart $SERVICE"
echo "Остановка: systemctl stop $SERVICE"
