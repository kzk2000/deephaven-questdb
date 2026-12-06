import { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { ArrowRight, ArrowUpRight, Blocks, Check, ChevronRight, Clock3, ExternalLink, Grid2X2, LayoutDashboard, List, LoaderCircle, LogOut, Menu, MessageSquare, Moon, Plug, Search, ShieldCheck, Sparkles, Star, Sun, Terminal, X } from 'lucide-react';
import './style.css';
import Publish from './Publish';

type AppEntry = { name: string; title: string; description: string; owner: string; state: string; version: number | null; can_manage: boolean };
type Overview = { user: { name: string; is_admin: boolean }; workspace: { state: string }; apps: AppEntry[]; features: { apps: boolean; assistant: boolean; connections: boolean }; logout_url: string | null };
type Preferences = { favorites: string[]; recent: string[] };
const labels: Record<string, string> = { ready: 'Ready', running: 'Live', starting: 'Starting', stopped: 'Stopped', absent: 'Not started', error: 'Needs attention' };
function read(key: string) { try { return localStorage.getItem(key); } catch { return null; } }
function write(key: string, value: string) { try { localStorage.setItem(key, value); return true; } catch { return false; } }
function preferences(user: string): Preferences {
  try {
    const p = JSON.parse(read(`dw:${user}:apps`) || '{}');
    const names = (v: unknown): string[] => Array.isArray(v) ? v.filter((s): s is string => typeof s === 'string').slice(0, 100) : [];
    return { favorites: names(p.favorites), recent: names(p.recent) };
  } catch { return { favorites: [], recent: [] }; }
}
async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const r = await fetch(url, { ...options, credentials: 'same-origin', headers: { 'X-Qdb-Preview': '1', ...options?.headers } });
  if (r.status === 401 || r.status === 403 || r.redirected) throw new Error('Your session has ended or access changed. Sign in again to continue.');
  if (!r.headers.get('content-type')?.includes('application/json')) throw new Error('Unable to reach the portal. Please sign in again.');
  const body = await r.json();
  if (!r.ok) throw new Error(body.error || 'Unable to load your workspace.');
  return body;
}
function Status({ state }: { state: string }) { return <span className={`status status-${state}`}><i />{labels[state] || state}</span>; }
function Application() {
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [starting, setStarting] = useState(false);
  const [theme, setTheme] = useState(read('dw:theme') === 'dark' ? 'dark' : 'light');
  const [mobileNav, setMobileNav] = useState(false);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState('all');
  const [view, setView] = useState(read('dw:view') === 'list' ? 'list' : 'grid');
  const [prefs, setPrefs] = useState<Preferences>({ favorites: [], recent: [] });
  const [storageError, setStorageError] = useState(false);
  const search = useRef<HTMLInputElement>(null);
  const pending = useRef(false);
  const refresh = useCallback(async () => {
    if (pending.current) return;
    pending.current = true;
    try { setData(await request<Overview>('/api/preview/overview')); setError(''); }
    catch (e) { setError((e as Error).message); }
    finally { setLoading(false); pending.current = false; }
  }, []);
  useEffect(() => { void refresh(); const timer = setInterval(() => { if (!document.hidden) void refresh(); }, 15000); return () => clearInterval(timer); }, [refresh]);
  useEffect(() => { if (data) setPrefs(preferences(data.user.name)); }, [data?.user.name]);
  useEffect(() => { document.documentElement.dataset.theme = theme; write('dw:theme', theme); }, [theme]);
  useEffect(() => {
    function key(e: KeyboardEvent) { if ((e.metaKey || e.ctrlKey) && e.key === 'k') { e.preventDefault(); search.current?.focus(); } if (e.key === 'Escape') setMobileNav(false); }
    document.addEventListener('keydown', key); return () => document.removeEventListener('keydown', key);
  }, []);
  function save(next: Preferences) { setPrefs(next); if (data) setStorageError(!write(`dw:${data.user.name}:apps`, JSON.stringify(next))); }
  function favorite(name: string) { save({ ...prefs, favorites: prefs.favorites.includes(name) ? prefs.favorites.filter(n => n !== name) : [...prefs.favorites, name] }); }
  function visit(name: string) { save({ ...prefs, recent: [name, ...prefs.recent.filter(n => n !== name)].slice(0, 20) }); }
  async function start() {
    setStarting(true); setError('');
    try { await request('/api/preview/server/start', { method: 'POST' }); await refresh(); }
    catch (e) { setError((e as Error).message); } finally { setStarting(false); }
  }
  const apps = data?.apps || [];
  const recent = prefs.recent.map(n => apps.find(a => a.name === n)).filter((a): a is AppEntry => !!a).slice(0, 3);
  const favorites = apps.filter(a => prefs.favorites.includes(a.name));
  const filtered = apps.filter(a => (filter === 'all' || (filter === 'favorites' ? prefs.favorites.includes(a.name) : filter === 'mine' ? a.owner === data?.user.name : a.owner !== data?.user.name)) && `${a.title} ${a.name} ${a.owner} ${a.description}`.toLowerCase().includes(query.toLowerCase()));
  const ready = data?.workspace.state === 'ready';
  const busy = starting || data?.workspace.state === 'starting';
  function workspaceButton(className = 'button primary') {
    return ready ? <a className={className} href="/open" target="_blank" rel="noopener noreferrer">Open workspace <ArrowUpRight size={16}/></a> : <button className={className} disabled={!data || busy || !!error} onClick={start}>{busy ? <><LoaderCircle size={15} className="spin"/> Starting workspace</> : <>Start workspace <ArrowRight size={16}/></>}</button>;
  }
  return <div className="shell">
    <a className="skip-link" href="#main">Skip to content</a>
    {mobileNav && <button className="nav-scrim" aria-label="Close navigation" onClick={() => setMobileNav(false)}/>}
    <aside className={`sidebar ${mobileNav ? 'mobile-open' : ''}`} aria-label="Main navigation">
      <a className="brand" href="/preview/"><span className="brand-mark"><Blocks size={21}/></span><span>Data Workspace<small>RESEARCH & ANALYTICS</small></span></a>
      <div className="nav-section-label">WORKSPACE</div>
      <nav>
        <a className="nav-item active" href="/preview/" aria-current="page"><LayoutDashboard size={18}/>Overview</a>
        <a className="nav-item" href={ready ? '/open' : '#workspace'} target={ready ? '_blank' : undefined} rel="noopener noreferrer"><Terminal size={18}/>Workspace<ArrowUpRight size={13} className="nav-end"/></a>
        <a className="nav-item" href="#apps" onClick={() => setMobileNav(false)}><Grid2X2 size={18}/>Apps{data && <span className="nav-count">{apps.length}</span>}</a>
        {data?.features.assistant && <a className="nav-item" href="/chat"><MessageSquare size={18}/>Assistant</a>}
        {data?.features.connections && <a className="nav-item" href="/connect"><Plug size={18}/>Connections</a>}
      </nav>
      <div className="nav-section-label favorite-label">FAVORITES <Star size={12}/></div>
      <div className="nav-favorites">{favorites.length ? favorites.slice(0, 6).map(a => <a key={a.name} className="nav-item" href={`/apps/${encodeURIComponent(a.name)}`} onClick={() => visit(a.name)}><span className="tiny-dot"/><span className="truncate">{a.title}</span></a>) : <p>Star an app to keep it<br/>close at hand.</p>}</div>
      <div className="sidebar-bottom">
        {data?.user.is_admin && <a className="nav-item" href="/"><ShieldCheck size={18}/>Administration<ArrowUpRight size={13} className="nav-end"/></a>}
        <div className="preview-note"><span className="preview-dot"/>A fresh workspace, in preview<a href="/">Return to current portal <ArrowUpRight size={12}/></a></div>
        <div className="profile"><span className="avatar">{data?.user.name.slice(0, 2).toUpperCase() || '—'}</span><span className="profile-name">{data?.user.name || 'Your account'}<small>{data?.user.is_admin ? 'Administrator' : 'Personal workspace'}</small></span>{data && (data.logout_url ? <a className="icon-button" href={data.logout_url} aria-label="Sign out"><LogOut size={16}/></a> : <form action="/logout" method="post"><button className="icon-button" aria-label="Sign out"><LogOut size={16}/></button></form>)}</div>
      </div>
    </aside>
    <div className="page">
      <header className="topbar"><div className="breadcrumb"><button className="icon-button mobile-menu" onClick={() => setMobileNav(!mobileNav)} aria-label="Toggle navigation" aria-expanded={mobileNav}><Menu size={20}/></button><span>Workspace</span><ChevronRight size={13}/><strong>Overview</strong><span className="preview-badge">Preview</span></div><div className="topbar-actions"><button className="icon-button" onClick={() => setTheme(theme === 'light' ? 'dark' : 'light')} aria-label={`Switch to ${theme === 'light' ? 'dark' : 'light'} theme`}>{theme === 'light' ? <Moon size={18}/> : <Sun size={18}/>}</button><span className="top-divider"/><span className="avatar small">{data?.user.name.slice(0, 2).toUpperCase() || '—'}</span></div></header>
      <main id="main">
        <div className="page-heading"><div><div className="eyebrow">YOUR WORKSPACE, AT A GLANCE</div><h1>A place for your next discovery.</h1><p>Pick up where you left off, explore your apps, or start something new.</p></div><button className="button subtle refresh" onClick={() => { setLoading(true); void refresh(); }} disabled={loading}>{loading ? <LoaderCircle size={14} className="spin"/> : <Check size={14}/>} {loading ? 'Updating' : 'Refresh status'}</button></div>
        {error && <div className="error-banner" role="alert"><span>{error}{data && ' Showing the last available information.'}</span><a href="/preview/">Sign in / reload</a></div>}
        {storageError && <div className="error-banner" role="status">Your browser could not save preferences. Favorites and recent apps will last for this visit only.</div>}
        <section className="launchpad" aria-label="Quick actions">
          <article id="workspace" className="launch-card"><div className="card-top"><span className="tile-icon"><Terminal size={21}/></span>{data && !error ? <Status state={data.workspace.state}/> : <span className="muted">{error ? 'Status unavailable' : 'Checking status…'}</span>}</div><h2>Your workspace</h2><p>Your personal Deephaven environment.<br/>Explore data, write code, and build.</p><div className="card-action">{workspaceButton()}</div></article>
          <article className="launch-card"><div className="card-top"><span className="tile-icon sage"><Grid2X2 size={21}/></span><span className="card-kicker">{data ? `${apps.length} available` : 'Published content'}</span></div><h2>Apps for your work</h2><p>Live dashboards and tools, published<br className="wide-only"/> by you and your team.</p><div className="card-action"><a className="button" href="#apps">Explore apps <ArrowRight size={16}/></a></div></article>
          <article className="launch-card"><div className="card-top"><span className="tile-icon mauve"><Sparkles size={21}/></span><span className="card-kicker">AI ASSISTANT</span></div><h2>A little help, a lot of possibility.</h2><p>{data && !data.features.assistant ? 'The assistant isn’t enabled for this portal yet.' : 'Ask a question. Explore an idea. Turn your data into something useful.'}</p><div className="card-action">{data?.features.assistant ? <a className="button" href="/chat">Ask the assistant <ArrowRight size={16}/></a> : <span className="unavailable">{data ? 'Not configured' : 'Checking availability…'}</span>}</div></article>
        </section>
        <section className="recent-section" aria-labelledby="recent-title"><div className="section-heading"><h2 id="recent-title"><Clock3 size={17}/>Pick up where you left off</h2><span className="section-meta">Recently opened here</span></div>{recent.length ? <div className="recent-grid">{recent.map(a => <a className="recent-item" key={a.name} href={`/apps/${encodeURIComponent(a.name)}`} onClick={() => visit(a.name)}><span className="app-symbol"><Blocks size={19}/></span><div><strong>{a.title}</strong><small>App · {a.owner}</small></div><ArrowUpRight size={16}/></a>)}</div> : <div className="recent-empty"><Clock3 size={19}/><span>Your recently opened apps will appear here.</span><a href="#apps">Find an app <ArrowRight size={14}/></a></div>}</section>
        <section id="apps" className="apps-section" aria-labelledby="apps-title"><div className="section-heading apps-heading"><div><h2 id="apps-title">Your apps</h2><p>Shared insights. Live data. Everything in one place.</p></div>{data?.features.apps && <a className="text-link" href="/apps">Manage apps <ArrowUpRight size={14}/></a>}</div>
          <div className="apps-toolbar"><div className="tabs" aria-label="Filter apps">{[['all', 'All apps'], ['favorites', 'Favorites'], ['mine', 'Mine'], ['shared', 'Shared with me']].map(([id, text]) => <button key={id} aria-pressed={filter === id} className={filter === id ? 'selected' : ''} onClick={() => setFilter(id)}>{text}{id === 'all' && <span>{apps.length}</span>}</button>)}</div><div className="app-tools"><label className="search"><Search size={16}/><input ref={search} value={query} onChange={e => setQuery(e.target.value)} placeholder="Find an app…" aria-label="Search apps"/>{query ? <button className="icon-button" onClick={() => setQuery('')} aria-label="Clear search"><X size={13}/></button> : <kbd>⌘ K</kbd>}</label><div className="view-switch">{(['grid', 'list'] as const).map(v => <button key={v} className={`icon-button ${view === v ? 'selected' : ''}`} aria-label={`${v === 'grid' ? 'Grid' : 'List'} view`} aria-pressed={view === v} onClick={() => { setView(v); write('dw:view', v); }}>{v === 'grid' ? <Grid2X2 size={16}/> : <List size={17}/>}</button>)}</div></div></div>
          {loading && !data ? <div className="loading-state" role="status"><LoaderCircle className="spin" size={23}/><p>Loading your workspace…</p></div> : filtered.length ? <div className={`app-collection ${view}`}>{view === 'list' && <div className="list-heading"><span>APP NAME</span><span>OWNER</span><span>STATUS</span><span/></div>}{filtered.map(a => <article className="app-card" key={a.name}><div className="app-identity"><span className="app-symbol"><Blocks size={20}/></span><div><a className="app-title" href={`/apps/${encodeURIComponent(a.name)}`} onClick={() => visit(a.name)}>{a.title}</a><span className="app-subtitle">{a.name}</span></div></div><button className={`icon-button star ${prefs.favorites.includes(a.name) ? 'is-favorite' : ''}`} aria-label={`${prefs.favorites.includes(a.name) ? 'Unfavorite' : 'Favorite'} ${a.title}`} aria-pressed={prefs.favorites.includes(a.name)} onClick={() => favorite(a.name)}><Star size={17} fill={prefs.favorites.includes(a.name) ? 'currentColor' : 'none'}/></button><p className="app-description">{a.description || 'Published workspace app'}</p><div className="app-owner">{a.owner === data?.user.name ? 'You' : a.owner}{a.version && <span> · v{a.version}</span>}</div><div className="app-status"><Status state={a.state}/></div><a className="app-open" href={`/apps/${encodeURIComponent(a.name)}`} aria-label={`Open ${a.title}`} onClick={() => visit(a.name)}><ArrowUpRight size={17}/></a></article>)}</div> : <div className="empty-state"><span className="empty-icon">{filter === 'favorites' ? <Star size={25}/> : <Grid2X2 size={25}/>}</span><h3>{error && !data ? 'Your apps couldn’t be loaded' : !data?.features.apps && data ? 'Apps are not enabled' : query ? 'No matching apps' : filter === 'favorites' ? 'Your favorites belong here' : 'Room for your next idea'}</h3><p>{error && !data ? 'Reload the page to reconnect to the portal.' : !data?.features.apps && data ? 'An administrator can enable published apps for this portal.' : query ? 'Try another name, owner, or description.' : filter === 'favorites' ? 'Select the star on an app to add it to your favorites.' : filter !== 'all' ? 'No apps in this view yet. Explore all apps to get started.' : 'Apps published by you or shared with you will appear here.'}</p>{filter !== 'all' || query ? <button className="button" onClick={() => { setQuery(''); setFilter('all'); }}>Show all apps <ArrowRight size={14}/></button> : data?.features.apps && <a className="button" href="/apps">Go to app catalog <ArrowUpRight size={14}/></a>}</div>}
        </section>
        <footer><span><span className="footer-mark"><Blocks size={13}/></span>Data Workspace</span><span>Favorites and recents are saved in this browser.</span><a href="/">Current portal <ExternalLink size={12}/></a></footer>
      </main>
    </div>
  </div>;
}

createRoot(document.getElementById('root')!).render(location.pathname === '/publish' ? <Publish/> : <Application/>);
