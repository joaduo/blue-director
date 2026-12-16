# Blue Telegram Client — dedicated container talking outbound to the
# Telegram Bot API only (long polling: nothing to publish). Managed by
# `bsec telegram up|down|status` (build, keeper secret, config +
# state bind-mounts, compose); manual equivalent:
#
#   docker build -t blue-telegram-client blue-telegram/client
#   docker run -d -e TELEGRAM_BOT_TOKEN=… \
#     -v /path/to/config.yaml:/etc/blue-telegram/config.yaml:ro \
#     -v /path/to/state:/var/lib/blue-telegram \
#     blue-telegram-client

FROM python:3.13-slim-bookworm

RUN pip install --no-cache-dir \
    pyyaml \
    websocket-client \
    "python-telegram-bot>=21.6,<23"

COPY client.py /app/client.py

# /etc/blue-telegram/config.yaml is expected to be a bind-mounted config
# file (see config.example.yaml). It is polled for changes and
# hot-reloaded. /var/lib/blue-telegram holds the optional state file.
# The bot token arrives as TELEGRAM_BOT_TOKEN (compose .env).
CMD ["python", "/app/client.py"]
