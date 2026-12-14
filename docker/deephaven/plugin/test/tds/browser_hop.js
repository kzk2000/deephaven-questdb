// Browser receipt hop. Open any page on the Deephaven origin (e.g. http://localhost:19100/jsapi/dh-core.js)
// and evaluate this in the console (or Playwright page.evaluate) while the feed runs. The table `tds` is the
// app's TDS table over test_tds_books (server-stamped `timestamp`, client `receipt_timestamp`); the page
// subscribes to its newest rows over the real jsapi / Barrage websocket and records Date.now() - row time.
async () => {
  const dh = (await import('/jsapi/dh-core.js')).default;
  const client = new dh.CoreClient(location.origin);
  await client.login({type: dh.CoreClient.LOGIN_TYPE_ANONYMOUS});
  const ide = await client.getAsIdeConnection();
  await ide.getConsoleTypes();
  const t = await ide.getObject({type: 'Table', name: 'tds'});
  const colTs = t.columns.find(c => c.name === 'timestamp'), colRx = t.columns.find(c => c.name === 'receipt_timestamp');
  const srv = [], cli = [];
  let last = -1, started = false;
  t.addEventListener(dh.Table.EVENT_UPDATED, (e) => {
    const now = Date.now(), d = e.detail;
    for (let i = 0; i < d.rows.length; i++) {
      if (d.offset + i <= last) continue;
      if (started) {
        srv.push(now - Number(d.rows[i].get(colTs).asNumber()) / 1e6);
        cli.push(now - Number(d.rows[i].get(colRx).asNumber()) / 1e6);
      }
      last = d.offset + i;
    }
    t.setViewport(Math.max(0, t.size - 60), Math.max(0, t.size - 1), [colTs, colRx]);
  });
  t.setViewport(0, 0, [colTs, colRx]);
  await new Promise(r => setTimeout(r, 2000));
  started = true;
  await new Promise(r => setTimeout(r, 25000));
  const pct = (a, p) => +[...a].sort((x, y) => x - y)[Math.floor(p * (a.length - 1))].toFixed(1);
  return {n: srv.length, srv_ms: [0.5, 0.9, 0.99].map(p => pct(srv, p)), cli_ms: [0.5, 0.9, 0.99].map(p => pct(cli, p))};
}
