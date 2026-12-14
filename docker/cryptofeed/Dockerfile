# Base images are pinned as exact tag@sha256 digest (the digest is what is pulled; the tag is
# for humans). To bump: docker buildx imagetools inspect <tag>, update both.
FROM python:3.13.18-bookworm@sha256:24350ce1cdf71fde4eb3d42047cb2e822b461d9ec32308138e0fec7d450c4135
ENV IS_DOCKER=True

# add default packages; versions come from constraints.txt
COPY requirements.txt constraints.txt /
ENV PIP_CONSTRAINT=/constraints.txt
RUN pip3 install --no-cache-dir -r /requirements.txt

# local hack to avoid auth requirements by using the public Coinbase Exchange feed
# (src/coinbase.py is ported to cryptofeed 3.0.1; refuse to override a different version)
# CRYPTOFEED_HACK_VERSION must equal the cryptofeed pin in constraints.txt
ARG CRYPTOFEED_HACK_VERSION=3.0.1
RUN python -c "import importlib.metadata as m, sys; v = m.version('cryptofeed'); sys.exit(0 if v == '${CRYPTOFEED_HACK_VERSION}' else 'src/coinbase.py targets cryptofeed ${CRYPTOFEED_HACK_VERSION} but ' + v + ' is installed')"
COPY src/coinbase.py /usr/local/lib/python3.13/site-packages/cryptofeed/exchanges/coinbase.py

# Project code: run from /cryptofeed as the package `src` (not pip-installed, no build backend)
COPY src/ /cryptofeed/src
ENV PYTHONPATH=/cryptofeed
WORKDIR /cryptofeed

# What to subscribe to (mounted over by docker-compose so edits need no rebuild)
COPY feeds.yaml /cryptofeed/feeds.yaml
ENV FEEDS_CONFIG=/cryptofeed/feeds.yaml
# Store-and-forward spool of the QuestDB client: rows not yet acknowledged survive a QuestDB
# outage and a restart of the container (volume in docker-compose). Unset to keep it in memory.
ENV QUESTDB_SF_DIR=/var/spool/qdb
# Tables, then one supervised process per worker shard (+ the perps process): src/ingest/supervisor.py
CMD ["python", "-m", "src.ingest.supervisor"]
