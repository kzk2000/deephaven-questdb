# Multi-tenant entry point (portal.py + the Claude modules). pydeephaven runs Claude's code in a
# user's Deephaven session; it must match the server version (deephaven-qdb:42.7).
FROM python:3.13-slim
ARG PYDEEPHAVEN_VERSION=42.7.0
# pydeephaven 42.7 uses BitArray(int); bitstring 5 removed that constructor.
RUN pip install --no-cache-dir "pydeephaven==${PYDEEPHAVEN_VERSION}" "bitstring==4.3.1"
COPY *.py /app/
EXPOSE 8080 8081
HEALTHCHECK --interval=15s --timeout=3s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
# Needs the Docker socket (it creates the per-user Deephaven containers), so it runs as root.
CMD ["python3", "-u", "/app/portal.py"]
