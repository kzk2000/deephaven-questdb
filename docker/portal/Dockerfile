# Multi-tenant entry point (portal.py + the Claude modules). pydeephaven runs Claude's code in a
# user's Deephaven session; it must match the server version (deephaven-qdb:43.1).
FROM node:26.15.0-alpine@sha256:86e5f875d14818ce8131f24a3e8936c20694140045b8f03b645e60534852424e AS frontend
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM node:26.15.0-alpine@sha256:86e5f875d14818ce8131f24a3e8936c20694140045b8f03b645e60534852424e AS ide
RUN apk add --no-cache git
WORKDIR /ide
# Match the frontend bundled with deephaven-qdb:43.1 exactly.
RUN git init && git remote add origin https://github.com/deephaven/web-client-ui.git \
    && git fetch --depth 1 origin a4f165ab5a7128f841aa56cc795289a1556992ca \
    && git checkout --detach FETCH_HEAD
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY ide-patch/publish.patch /patch/publish.patch
RUN git apply /patch/publish.patch && npm run build:necessary \
    && npm run build:packages && npm run build:app

FROM python:3.13.18-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG PYDEEPHAVEN_VERSION=43.1.0
# (pydeephaven up to 42.7 needed bitstring==4.3.1; 43.x no longer depends on it.)
RUN pip install --no-cache-dir "pydeephaven==${PYDEEPHAVEN_VERSION}"
COPY *.py /app/
COPY --from=frontend /frontend/dist /app/frontend/dist
COPY --from=ide /ide/packages/code-studio/build /app/ide_dist
EXPOSE 8080 8081
HEALTHCHECK --interval=15s --timeout=3s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
# Needs the Docker socket (it creates the per-user Deephaven containers), so it runs as root.
CMD ["python3", "-u", "/app/portal.py"]
