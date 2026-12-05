"""Per-message work, kept small: this runs for every websocket message.

TradeHandler, QuoteHandler and BookConflator take cryptofeed objects (Trade, Ticker / L1Book,
OrderBook) and write rows through a QuestDBWriter; Stats counts what happened.
"""

import time

# raw ticker payload key pairs holding bid/ask sizes, by venue: Binance bookTicker, Coinbase
# ticker, Kraken v2 ticker, OKX tickers, Bybit tickers
_SIZE_KEYS = (
    ("B", "A"),
    ("best_bid_size", "best_ask_size"),
    ("bid_qty", "ask_qty"),
    ("bidSz", "askSz"),
    ("bid1Size", "ask1Size"),
)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def ticker_sizes(raw, cache, exchange):
    """(bid_size, ask_size) from a ticker's raw payload, or (None, None). The key pair that
    worked is remembered per exchange."""
    if not isinstance(raw, dict):
        return None, None
    pair = cache.get(exchange)
    if pair is not None:
        b, a = pair
        if b in raw and a in raw:
            return _f(raw[b]), _f(raw[a])
    for b, a in _SIZE_KEYS:
        if b in raw and a in raw:
            cache[exchange] = (b, a)
            return _f(raw[b]), _f(raw[a])
    return None, None


class TradeHandler:
    def __init__(self, writer, stats):
        self.writer, self.stats = writer, stats.channel("trades")

    async def __call__(self, t, receipt):
        st = self.stats
        st.msgs += 1
        ts = t.timestamp
        if ts:
            st.delay(receipt - ts)
        if self.writer.write_trade_fields(
            t.exchange, t.symbol, t.side, float(t.price), float(t.amount), t.id, ts, receipt
        ):
            st.rows += 1
        else:
            st.skipped += 1


class QuoteHandler:
    """Ticker or L1Book -> top-of-book rows (writer.write_quote -> the bbo table). Unchanged
    quotes are skipped; conflate_ms > 0 writes at most one row per symbol per interval (the
    latest state; flushed by tick())."""

    def __init__(self, writer, stats, conflate_ms=0):
        self.writer, self.stats = writer, stats.channel("quotes")
        self.interval = max(0.0, float(conflate_ms) / 1000.0)
        self._last = {}  # (exchange, symbol) -> (bid, bsz, ask, asz)
        self._last_write = {}
        self._pending = {}
        self._size_keys = {}

    async def __call__(self, q, receipt):
        st = self.stats
        st.msgs += 1
        if hasattr(q, "bid_price"):  # L1Book
            bid, ask = float(q.bid_price), float(q.ask_price)
            bsz, asz = float(q.bid_size), float(q.ask_size)
        else:  # Ticker: sizes only in the raw payload
            bid, ask = float(q.bid), float(q.ask)
            bsz, asz = ticker_sizes(q.raw, self._size_keys, q.exchange)
        ts = q.timestamp
        if ts:
            st.delay(receipt - ts)
        key = (q.exchange, q.symbol)
        state = (bid, bsz, ask, asz)
        if self._last.get(key) == state or (bid == 0 and ask == 0):
            st.skipped += 1
            return
        self._last[key] = state
        if self.interval:
            if receipt - self._last_write.get(key, float("-inf")) < self.interval:
                if key in self._pending:
                    st.skipped += 1  # replaced by a newer quote before it was written
                self._pending[key] = (state, ts, receipt)
                return
            self._pending.pop(key, None)
            self._last_write[key] = receipt
        self.writer.write_quote(key[0], key[1], bid, bsz, ask, asz, ts, receipt)
        st.rows += 1

    def tick(self, now=None):
        """Write conflated quotes whose interval has passed."""
        if not self._pending:
            return
        now = now or time.time()
        due = [
            k
            for k, (_, _, r) in self._pending.items()
            if now - self._last_write.get(k, float("-inf")) >= self.interval
        ]
        for k in due:
            (bid, bsz, ask, asz), ts, receipt = self._pending.pop(k)
            self._last_write[k] = now
            self.writer.write_quote(k[0], k[1], bid, bsz, ask, asz, ts, receipt)
            self.stats.rows += 1


class BookConflator:
    """Order book snapshots, at most one per symbol per interval: the first update after a
    quiet interval is written at once, later ones mark the symbol dirty and tick() writes the
    latest state when its interval has passed (so the last state is never lost)."""

    def __init__(self, writer, stats, depth=20, interval_ms=250):
        self.writer, self.stats = writer, stats.channel("books")
        self.depth = int(depth)
        self.interval = max(0.0, float(interval_ms) / 1000.0)
        self._last_write = {}
        self._dirty = {}  # key -> (book, receipt)

    async def __call__(self, book, receipt):
        st = self.stats
        st.msgs += 1
        ts = book.timestamp
        if ts:
            st.delay(receipt - ts)
        key = (book.exchange, book.symbol)
        if receipt - self._last_write.get(key, float("-inf")) >= self.interval:
            self._dirty.pop(key, None)
            self._write(key, book, receipt)
        else:
            if key in self._dirty:
                st.skipped += 1
            self._dirty[key] = (book, receipt)

    def _write(self, key, book, receipt):
        self._last_write[key] = receipt
        if self.writer.write_orderbook(book, receipt, depth=self.depth):
            self.stats.rows += 1
        else:
            self.stats.skipped += 1

    def tick(self, now=None):
        if not self._dirty:
            return
        now = now or time.time()
        due = [
            k for k in self._dirty if now - self._last_write.get(k, float("-inf")) >= self.interval
        ]
        for k in due:
            book, receipt = self._dirty.pop(k)
            self._write(k, book, receipt)
            self._last_write[k] = now
