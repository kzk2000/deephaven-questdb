# coinbase fixture

`frames.jsonl`: the first 120 frames (one connection, `{"recv_ns", "text"}` per line) of a live recording of
wss://ws-feed.exchange.coinbase.com (BTC-USD, ETH-USD; matches, ticker, level2_batch, heartbeat), 2026-12-19.
The two `snapshot` frames are cut to 30 levels per side; everything else is as received.
`COINBASE_FULL_RECORDING=<file> cargo test --test coinbase -- --ignored` replays a complete recording.
