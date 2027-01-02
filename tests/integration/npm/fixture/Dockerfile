FROM python:3.10-alpine

RUN apk add --no-cache openssl

COPY entrypoint.sh /entrypoint.sh
COPY server.py /server.py

RUN chmod 0755 /entrypoint.sh

EXPOSE 443

HEALTHCHECK --interval=2s --timeout=2s --retries=20 --start-period=2s \
    CMD python -c "import socket; socket.create_connection(('127.0.0.1', 443), 1).close()"

ENTRYPOINT ["/entrypoint.sh"]
