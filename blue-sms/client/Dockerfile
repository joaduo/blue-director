# Blue SMS Client — dedicated container publishing only its listening
# port, bound to 127.0.0.1 (the phone reaches it via `adb reverse`,
# never the LAN). Managed by `bsec smsclient up|down|status` (build,
# keeper port, config bind-mount, compose); manual equivalent:
#
#   docker build -t blue-sms-client blue-sms/client
#   docker run -d -p 8791:8791 \
#     -v /path/to/config.yaml:/etc/blue-sms/config.yaml:ro \
#     blue-sms-client

FROM python:3.13-slim-bookworm

RUN pip install --no-cache-dir pyyaml websocket-client

COPY client.py /app/client.py

# /etc/blue-sms/config.yaml is expected to be a bind-mounted config file
# (see config.example.yaml). It is polled for changes and hot-reloaded.
EXPOSE 8791

CMD ["python", "/app/client.py"]
