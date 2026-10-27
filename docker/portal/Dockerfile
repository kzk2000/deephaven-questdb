# Multi-tenant entry point (portal.py + the Claude modules). pydeephaven runs Claude's code in a
# user's Deephaven session; it must match the server version (deephaven-qdb:42.7).
FROM node:24-alpine AS frontend
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM node:24-alpine AS ide
RUN apk add --no-cache git
WORKDIR /ide
# Match the frontend bundled with deephaven-qdb:42.7 exactly.
RUN git init && git remote add origin https://github.com/deephaven/web-client-ui.git \
    && git fetch --depth 1 origin b6149759cfa8eb489a86bc680e2b26ed3bea36bf \
    && git checkout --detach FETCH_HEAD
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY ide-patch/publish.patch /patch/publish.patch
RUN git apply /patch/publish.patch && npm run build:necessary \
    && npm run build:packages && npm run build:app

FROM python:3.13-slim
ARG PYDEEPHAVEN_VERSION=42.7.0
# pydeephaven 42.7 uses BitArray(int); bitstring 5 removed that constructor.
RUN pip install --no-cache-dir "pydeephaven==${PYDEEPHAVEN_VERSION}" "bitstring==4.3.1"
COPY *.py /app/
COPY --from=frontend /frontend/dist /app/frontend/dist
COPY --from=ide /ide/packages/code-studio/build /app/ide_dist
EXPOSE 8080 8081
HEALTHCHECK --interval=15s --timeout=3s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
# Needs the Docker socket (it creates the per-user Deephaven containers), so it runs as root.
CMD ["python3", "-u", "/app/portal.py"]
