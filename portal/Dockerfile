# Multi-tenant entry point (portal.py): standard library only, no pip install.
FROM python:3.13-slim
COPY portal.py /app/portal.py
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
# Needs the Docker socket (it creates the per-user Deephaven containers), so it runs as root.
CMD ["python3", "-u", "/app/portal.py"]
