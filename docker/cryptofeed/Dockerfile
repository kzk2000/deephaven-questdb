# Base images are pinned as exact tag@sha256 digest (the digest is what is pulled; the tag is
# for humans). To bump: docker buildx imagetools inspect <tag>, update both.
FROM python:3.13.16-bookworm@sha256:073ffebb96ae4d0ed73ccad59f08c47bd84af8a79f5258130f8458ac50ad9ff4
ENV IS_DOCKER=True

# add default packages; versions come from constraints.txt (also applied to the build
# isolation of `pip install .` below via PIP_CONSTRAINT)
COPY requirements.txt constraints.txt /
ENV PIP_CONSTRAINT=/constraints.txt
RUN pip3 install --no-cache-dir -r /requirements.txt

# local hack to avoid auth requirements by using the public Coinbase Exchange feed
# (src/coinbase.py is ported to cryptofeed 3.0.1; refuse to override a different version)
ARG CRYPTOFEED_HACK_VERSION=3.0.1  # must equal the cryptofeed pin in constraints.txt
RUN python -c "import importlib.metadata as m, sys; v = m.version('cryptofeed'); sys.exit(0 if v == '${CRYPTOFEED_HACK_VERSION}' else 'src/coinbase.py targets cryptofeed ${CRYPTOFEED_HACK_VERSION} but ' + v + ' is installed')"
COPY src/coinbase.py /usr/local/lib/python3.13/site-packages/cryptofeed/exchanges/coinbase.py

# copy latest project changes
COPY setup.py /cryptofeed/setup.py
COPY src/ /cryptofeed/src

WORKDIR /cryptofeed
RUN pip3 install --no-cache-dir .

# What to subscribe to (mounted over by docker-compose so edits need no rebuild)
COPY feeds.yaml /cryptofeed/feeds.yaml
ENV FEEDS_CONFIG=/cryptofeed/feeds.yaml
# Store-and-forward spool of the QuestDB client: rows not yet acknowledged survive a QuestDB
# outage and a restart of the container (volume in docker-compose). Unset to keep it in memory.
ENV QUESTDB_SF_DIR=/var/spool/qdb
# Tables, then one supervised process per worker shard (+ legacy feeds): src/ingest/supervisor.py
CMD ["python", "-m", "src.ingest.supervisor"]
