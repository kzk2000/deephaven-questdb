"""Legacy single-process spot order book feed (BTC-USD on Coinbase, Bitstamp, Kraken -> orderbooks).

Superseded by the sharded ingest (feeds.yaml `books:`, src/ingest/); runs only when listed under
`legacy:` in feeds.yaml as `orderbooks`.
"""

import os
import sys

# make src/ modules (cryptofeed_tools, questdb_writer) importable when run as a script
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import cryptofeed_tools as cft
from cryptofeed import FeedHandler
from cryptofeed.defines import L2_BOOK
from cryptofeed.exchanges import Bitstamp, Coinbase, Kraken
from questdb_writer import QuestDBWriter

# Initialize QuestDB writer (global for all callbacks)
questdb_host = os.environ.get("QUESTDB_HOST") or (
    "questdb" if os.environ.get("IS_DOCKER") else "127.0.0.1"
)
questdb_writer = QuestDBWriter(host=questdb_host)

# Orderbook depth configuration
# Limit to 20 levels to avoid huge data from exchanges like Coinbase
ORDERBOOK_DEPTH = 20  # Set to integer to limit, None for full depth


async def write_to_questdb_compact(book, receipt_timestamp):
    """
    Callback to write orderbook snapshots to QuestDB
    """
    try:
        questdb_writer.write_orderbook(book, receipt_timestamp, depth=ORDERBOOK_DEPTH)
    except Exception as e:
        print(f"Error in compact orderbook callback: {e}")


def main():
    callbacks = {L2_BOOK: [write_to_questdb_compact, *cft.debug_callbacks()]}

    # BTC-USD only: full books are large
    test_symbols = ["BTC-USD"]

    f = FeedHandler()
    # snapshots_only + snapshot_interval limit the data volume
    f.add_feed(
        Coinbase(
            max_depth=2000,
            channels=[L2_BOOK],
            symbols=test_symbols,
            callbacks=callbacks,
            snapshot_interval=100,
            snapshots_only=True,
        )
    )
    f.add_feed(
        Bitstamp(
            channels=[L2_BOOK],
            symbols=test_symbols,
            callbacks=callbacks,
            snapshot_interval=100,
            snapshots_only=True,
        )
    )
    f.add_feed(
        Kraken(
            channels=[L2_BOOK],
            symbols=test_symbols,
            callbacks=callbacks,
            snapshot_interval=100,
            snapshots_only=True,
        )
    )

    f.run()


if __name__ == "__main__":
    main()
