import { useEffect, useState } from 'react';
import { ArrowUpRight, CheckCircle2, FileCode2, LoaderCircle, Play, Upload, XCircle } from 'lucide-react';

type Context = { user: string; widget: string; notebook: string; notebooks: string[]; source_hash: string | null; source_matches_run: boolean; source_mismatch: boolean; name: string; title: string; viewers: string; version: number | null; include: string[] };
type Status = { state: string; error?: string; url: string; fields?: { name: string; kind: string }[] };
async function api<T>(url: string, body?: object): Promise<T> {
  const r = await fetch(url, { credentials: 'same-origin', method: body ? 'POST' : 'GET', headers: { 'Content-Type': 'application/json', 'X-Qdb-Publish': '1' }, body: body ? JSON.stringify(body) : undefined });
  if (r.redirected || !r.headers.get('content-type')?.includes('application/json')) throw Error('Please sign in to the portal in another tab, then reopen Publish.');
  const data = await r.json();
  if (!r.ok) throw Error(data.error || 'The publishing request failed.');
  return data;
}
export default function Publish() {
  const widget = new URLSearchParams(location.search).get('widget') || '';
  const [ctx, setCtx] = useState<Context | null>(null);
  const [form, setForm] = useState({ name: '', title: '', viewers: '', widget, include: '' });
  const [id, setId] = useState('');
  const [status, setStatus] = useState<Status | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [pollError, setPollError] = useState('');
  const [done, setDone] = useState<{ url: string; version: number } | null>(null);
  async function load(notebook = '') {
    setBusy(true); setError('');
    try {
      const c = await api<Context>(`/api/publish/context?widget=${encodeURIComponent(widget)}&notebook=${encodeURIComponent(notebook)}`);
      setCtx(c); setForm({ name: c.name, title: c.title, viewers: c.viewers, widget, include: c.include.join(', ') });
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  useEffect(() => { document.title = 'Publish app · Data Workspace'; void load(); }, []);
  useEffect(() => {
    if (!id || done) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try { const s = await api<Status>(`/api/publish/status?id=${encodeURIComponent(id)}`); if (active) { setStatus(s); setPollError(''); } }
      catch (e) { if (active) { setStatus(null); setPollError((e as Error).message); } }
      if (active) timer = setTimeout(poll, 2500);
    }
    void poll();
    return () => { active = false; clearTimeout(timer); };
  }, [id, done]);
  async function prepare() {
    setBusy(true); setError('');
    try {
      const r = await api<{ id: string }>('/api/publish/prepare', { ...form, notebook: ctx?.notebook, source_hash: ctx?.source_hash, include: form.include.split(',').map(x => x.trim()).filter(Boolean) });
      setId(r.id); setStatus(null);
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  async function discard() {
    setBusy(true); setError('');
    try { await api('/api/publish/discard', { id }); setId(''); setStatus(null); setPollError(''); await load(ctx?.notebook); }
    catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  async function promote() {
    setBusy(true); setError('');
    try { setDone(await api('/api/publish/promote', { id })); }
    catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  if (done) return <div className="publish-page publish-success"><CheckCircle2 size={42}/><h1>Version {done.version} published</h1><p>Your saved app is now deploying to its published URL.</p><a className="button primary" href={done.url} target="_blank" rel="noopener noreferrer">Open published app <ArrowUpRight size={16}/></a><p>You can close this dialog and keep working in Deephaven.</p></div>;
  return <div className="publish-page">
    <div className="publish-heading"><span className="tile-icon"><Upload size={21}/></span><div><h1>{ctx?.version ? 'Publish an update' : 'Publish to Data Workspace'}</h1><p>Preview your saved notebook in a fresh app server, then publish the version.</p></div></div>
    <div className="publish-steps"><span className={!id ? 'current' : ''}>1 · App details</span><span className={id && status?.state !== 'running' ? 'current' : ''}>2 · Fresh-run preview</span><span className={status?.state === 'running' ? 'current' : ''}>3 · Publish version</span></div>
    {(error || pollError) && <div className="error-banner" role="alert">{error || pollError}</div>}
    {!ctx && busy && <p role="status">Loading notebook details…</p>}
    {ctx && <>
      {!id && <form onSubmit={e => { e.preventDefault(); void prepare(); }}>
        <label className="publish-field">Source notebook<select aria-label="Source notebook" value={ctx.notebook} disabled={busy} onChange={e => void load(e.target.value)}><option value="">Choose the notebook that creates this app</option>{ctx.notebooks.map(n => <option key={n} value={n}>{n}</option>)}</select></label>
        <p className={`source-note ${ctx.source_mismatch ? 'source-error' : ''}`}><FileCode2 size={14}/>{ctx.source_mismatch ? 'The saved notebook differs from the code you ran. Save and run the whole notebook again, then reopen Publish.' : ctx.source_matches_run ? 'Source attached automatically. The saved notebook matches your last full run.' : 'Select the saved source that creates this dashboard. The preview will verify it from scratch.'}</p>
        <div className="publish-fields">{[['name', 'App name'], ['title', 'Display title'], ['widget', 'Dashboard variable'], ['viewers', 'Viewers']] .map(([key, label]) => <label key={key} className="publish-field">{label}<input aria-label={label} required={key !== 'viewers'} value={form[key as keyof typeof form]} onChange={e => setForm({ ...form, [key]: e.target.value })} placeholder={key === 'viewers' ? 'Private, or group:quant / user:bob / all' : undefined}/></label>)}</div>
        <details className="publish-helpers"><summary>Include helper files</summary><label className="publish-field">Additional files from your notebooks folder<input aria-label="Helper files" value={form.include} onChange={e => setForm({ ...form, include: e.target.value })} placeholder="helpers.py, models/signals.py"/></label></details>
        <p className="publish-access">{form.viewers ? `Shared with: ${form.viewers}.` : 'Private to you and administrators.'} The app reads data with your access. {ctx.version ? `Current published version: ${ctx.version}.` : ''}</p>
        <div className="publish-actions"><button className="button primary" disabled={busy || !ctx.source_hash || ctx.source_mismatch}>{busy ? <LoaderCircle className="spin" size={16}/> : <Play size={16}/>}Run preview</button><span>The current published app stays available during preview.</span></div>
      </form>}
      {id && <div>
        <div className="publish-preview-status" role="status">{status?.state === 'running' ? <CheckCircle2 size={22}/> : status?.state === 'error' ? <XCircle size={22}/> : <LoaderCircle className="spin" size={22}/>}<div><strong>{status?.state === 'running' ? 'Preview passed' : status?.state === 'error' ? 'Preview failed' : 'Starting a fresh app server…'}</strong><p>{status?.state === 'running' ? 'Review the app below. Publishing uses this exact source snapshot.' : 'Your currently published version has not been changed.'}</p></div></div>
        {status?.error && <pre className="publish-trace" role="alert">{status.error}</pre>}
        {status?.state === 'running' && <><div className="publish-preview-label"><span>{form.title} · {ctx.notebook}</span><a href={status.url} target="_blank" rel="noopener noreferrer">Open larger preview ↗</a></div><iframe className="publish-app-preview" title="Fresh app preview" src={status.url}/></>}
        <div className="publish-actions"><button className="button primary" onClick={promote} disabled={busy || !!error || !!pollError || status?.state !== 'running'}>{busy ? <LoaderCircle className="spin" size={16}/> : <Upload size={16}/>}Publish version</button><button className="button" disabled={busy} onClick={discard}>Discard preview</button></div>
        <p className="source-note">Publishing updates the app at its existing URL and briefly restarts its server. Unpublished previews expire after 30 minutes.</p>
      </div>}
    </>}
  </div>;
}
