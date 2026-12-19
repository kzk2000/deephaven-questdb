# Book, derive, decimal and events

Modules `decimal`, `events`, `book`, `derive` of the ingest crate. Dependencies point one way:
`venues -> events -> book / derive -> rows`. Nothing in them names an exchange (a test checks the string
literals); what differs per venue is a parameter the adapter supplies.

## What an adapter supplies

| Per venue / instrument | Where |
|---|---|
| integrity rule | the `Integrity` type given to `Pipeline::new` (`book::rules`) |
| crossed book allowed, subscribed depth, buffer before a REST snapshot | `book::Config` |
| orderbook depth and conflation, bbo conflation, liquidity interval | `derive::pipeline::PipelineConfig` |
| size units | `derive::convert::SizeSpec::of(&Instrument)` |
| aggregated books (Hyperliquid `nSigFigs`) | `Pipeline::aggregated` |

```rust
let mut pipe = Pipeline::new(id, SizeSpec::of(instrument), PrevEqualsLast::default(), &config);
// on a snapshot frame (levels parsed into a reused Vec<Level>):
if let Some(reason) = pipe.snapshot(&BookSnapshot { instrument: id, stamp, bids: &bids, asks: &asks, marks }, &mut rows) {
    resubscribe(symbol, reason); // book invalid, nothing published
}
// on a delta frame: pipe.delta(&BookDelta { .. }, &mut rows); on a quote: pipe.quote(&q, &mut rows);
// event loop: sleep until pipe.next_due() (or a DueQueue over all pipelines), then pipe.poll(now, &mut rows);
// on reconnect: pipe.reset().
```

## Book structure: sorted `Vec`, best level last

`benches/book.rs`, criterion, 12-core host, one run, 1.5 s per point. Updates: 90% within 30 ticks of the best
price, 10% anywhere; mix of size changes, deletes and inserts. Times are medians.

| Levels per side | apply delta (2 levels): Vec / BTreeMap | top 20 per side as f64: Vec / BTreeMap | snapshot, best-first input: Vec / BTreeMap | liquidity row (whole book): view / compute only |
|---|---|---|---|---|
| 20 | 78 / 86 ns | 203 / 333 ns | 641 / 450 ns | 748 ns / 368 ns |
| 400 | 93 / 111 ns | 200 / 341 ns | 6.7 / 11.4 us | 7.1 / 1.8 us |
| 1,000 | 99 / 119 ns | 215 / 343 ns | 21.8 / 33.8 us | 16.9 / 3.9 us |
| 20,000 | 130 / 151 ns | 198 / 331 ns | 458 / 534 us | 347 / 66 us |

The Vec wins deltas and top-N at every size, and snapshots from 400 levels; a 20-level snapshot is 190 ns slower
(sort and dedupe of a short list). A delta allocates nothing once the vectors have grown (`tests/alloc.rs`,
counting allocator, 100,000 deltas, 0 allocations).

Decimal: parse 13 ns a text (8 texts in 107 ns), parse + `to_f64` 17 ns, `str::parse::<f64>` 14 ns; compare 2.2 ns
(same scale), 4.4 ns (mixed scale); text rebuild 21 ns a value.

## Memory per instrument

Level is 32 bytes (two `Decimal` of 16). A book is 64 bytes per level pair plus up to 2x slack from `Vec` growth, plus
0.7 KB fixed state (`Pipeline` is 672 bytes): 20 levels about 1.3-2.6 KB, 400 levels 26-51 KB, 1,000 levels 64-128 KB. Enabled liquidity
keeps scratch of 16 bytes a level and side (2x for 1,000 levels: 32 KB). A few hundred instruments at 400 levels
are 10-20 MB.

## Integrity rules (verified in the venues' public docs on 2026-12-19)

| Venue | Rule | Docs |
|---|---|---|
| OKX `books` | `PrevEqualsLast` on `prevSeqId` / `seqId`; snapshot has `prevSeqId` -1; empty heartbeat has `prev == seq == last`; after maintenance `seqId < prevSeqId` is normal. The `checksum` field is deprecated (always 0). | https://www.okx.com/docs-v5/en/ (order book channel) |
| Deribit `book.<instrument>.<interval>` | `PrevEqualsLast` on `prev_change_id` / `change_id`; mismatch: resubscribe. The grouped `book.<i>.<group>.<depth>.<interval>` channels carry no `prev_change_id`: snapshots, `NoCheck`. | https://docs.deribit.com/subscriptions/orderbook/bookinstrument_nameinterval.md |
| Bybit `orderbook.<depth>.<symbol>` | `IncreasingSeq` on `u` (`consecutive()` adds: a jump is a gap). Documented: snapshot or `u == 1` resets the book; no gap rule, no checksum. | https://bybit-exchange.github.io/docs/v5/websocket/public/orderbook |
| Kraken `book` | `ChecksumRule` + `kraken_checksum`: CRC32 of the top 10 asks then top 10 bids, each price then qty with point and leading zeros removed, text as sent; truncate to the subscribed depth after every update. | https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2.md |
| Coinbase `level2*` | none documented (`NoCheck`); size is the new absolute size, 0 deletes | https://docs.cdp.coinbase.com/exchange/websocket-feed/channels |
| Binance `depth20`, Hyperliquid `l2Book`, Bitstamp full book | snapshots, `NoCheck` (Bitstamp page not readable; unverified) | |

`kraken_checksum` is venue protocol living in `book::rules`; it only needs `BookView` and `Decimal::digits`, so it
moves to `venues/kraken` unchanged.

Crossed books: only OKX documents one ("Best ask price may be lower than the best bid price during the pre-open
period"), so OKX needs `allow_crossed`. No other venue documents a crossed state. The recorded Coinbase book was crossed
from its first snapshot on (see the report), so Coinbase needs `allow_crossed` too until that is explained.

## Differences from the Python code

* An invalid book publishes nothing and asks for a resubscribe of that symbol (Python kept publishing).
* A delta that changes nothing (heartbeat) publishes no orderbook row; Python wrote a row per message.
* After a reconnect, the first book is published only if its top levels differ from the last published (hash of
  the converted levels); a held conflated state of a book that is no longer live is dropped, Python wrote the stale object.
  The same applies to liquidity (via the book's own change test). The first book after start is always published.
* bbo: skip-unchanged is applied to every venue (Python's Hyperliquid bbo callback only throttled); sizes of an
  inverse venue are converted before the comparison.
* Conflation reports `due()` instead of being polled by a timer.
