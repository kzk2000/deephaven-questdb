"""The portal's chat page: talk to Claude about your Deephaven server, see its tools work, and open
the tables and figures it builds as live views right under the messages (Deephaven's embedded
widget pages, signed in by this page over postMessage with the server's pre-shared key)."""

import html
import json

CHAT_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Chat · Deephaven on QuestDB</title>
<style>
:root{--bg:#0f1115;--panel:#151821;--card:#1b1f2a;--line:#262b36;--fg:#e8eaf0;--mut:#8b93a7;--acc:#4fb3ff;--acc2:#2b6cb0;
--ok:#3ccf91;--warn:#f5b041;--bad:#ff6b6b;--code:#0b0d12;--user:#1e3a5f}
@media (prefers-color-scheme: light){:root{--bg:#f4f5f8;--panel:#eceef3;--card:#fff;--line:#dfe3ec;--fg:#141821;--mut:#5d6578;
--acc:#0a6fd6;--acc2:#0a6fd6;--ok:#13895b;--warn:#a86a00;--bad:#c62828;--code:#f3f5f9;--user:#dcebff}}
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;font:15px/1.55 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg);display:flex}
a{color:var(--acc)}button{font:inherit}
#side{width:260px;flex:none;background:var(--panel);border-right:1px solid var(--line);display:flex;flex-direction:column}
#side .top{padding:14px;display:flex;gap:8px;align-items:center}
#side h1{font-size:15px;margin:0;flex:1}
.btn{border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:8px;padding:7px 12px;cursor:pointer;text-decoration:none;
display:inline-flex;align-items:center;gap:6px;font-size:14px}
.btn.primary{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
.btn:disabled{opacity:.5;cursor:default}
#convs{flex:1;overflow:auto;padding:0 8px 8px}
.conv{display:flex;align-items:center;gap:6px;padding:8px 10px;border-radius:8px;cursor:pointer;color:var(--fg);font-size:14px}
.conv:hover{background:var(--card)}.conv.sel{background:var(--card);outline:1px solid var(--line)}
.conv span{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.conv .del{opacity:0;border:0;background:none;color:var(--mut);cursor:pointer;padding:0 4px}.conv:hover .del{opacity:1}
.conv .dot{width:7px;height:7px;border-radius:50%;background:var(--warn)}
#side .foot{padding:12px 14px;border-top:1px solid var(--line);font-size:12px;color:var(--mut)}
#main{flex:1;display:flex;flex-direction:column;min-width:0}
#bar{display:flex;align-items:center;gap:10px;padding:10px 18px;border-bottom:1px solid var(--line)}
#bar .title{flex:1;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--mut);border:1px solid var(--line);border-radius:999px;padding:3px 10px}
.pill i{width:8px;height:8px;border-radius:50%;background:var(--mut)}.pill.ready i{background:var(--ok)}.pill.starting i{background:var(--warn)}
#log{flex:1;overflow:auto;padding:18px 18px 8px}
.wrap{max-width:860px;margin:0 auto}
.msg{margin:0 0 14px}.msg.user{display:flex;justify-content:flex-end}
.msg.user .b{background:var(--user);border-radius:14px 14px 4px 14px;padding:9px 14px;max-width:80%;white-space:pre-wrap}
.msg.assistant .b{padding:2px 2px}
.b p{margin:.45em 0}.b pre{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:10px 12px;overflow:auto;font-size:13px}
.b code{font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}.b :not(pre)>code{background:var(--code);padding:1px 5px;border-radius:5px}
.b ul,.b ol{padding-left:22px;margin:.4em 0}.b h2,.b h3,.b h4{margin:.7em 0 .3em;font-size:1.05em}
.think{color:var(--mut);font-size:13px;border-left:2px solid var(--line);padding:2px 10px;margin:0 0 10px;white-space:pre-wrap;max-height:7.5em;overflow:hidden}
.tool{border:1px solid var(--line);background:var(--card);border-radius:10px;margin:0 0 10px;font-size:13px}
.tool summary{cursor:pointer;padding:7px 12px;display:flex;align-items:center;gap:8px;list-style:none}
.tool summary::-webkit-details-marker{display:none}
.tool .st{width:8px;height:8px;border-radius:50%;background:var(--warn)}.tool.ok .st{background:var(--ok)}.tool.err .st{background:var(--bad)}
.tool .nm{font-family:ui-monospace,Menlo,monospace}.tool .sub{color:var(--mut);flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tool pre{margin:0;padding:8px 12px;border-top:1px solid var(--line);white-space:pre-wrap;word-break:break-word;max-height:360px;overflow:auto;
font:12px ui-monospace,Menlo,monospace;background:var(--code)}
.views{display:flex;gap:6px;flex-wrap:wrap;margin:-4px 0 10px}
.view{border:1px solid var(--line);border-radius:10px;overflow:hidden;margin:0 0 12px;background:var(--card)}
.view .vh{display:flex;align-items:center;gap:8px;padding:6px 10px;font-size:13px;border-bottom:1px solid var(--line)}
.view .vh b{flex:1;font-family:ui-monospace,Menlo,monospace;font-weight:600}
.view iframe{width:100%;height:380px;border:0;display:block;background:#fff}
.err{color:var(--bad);font-size:14px;margin:0 0 12px}.notice{color:var(--mut);font-size:13px;margin:0 0 10px}
.empty{max-width:640px;margin:8vh auto 0;text-align:center}
.empty h2{font-size:22px;margin:0 0 6px}.empty p{color:var(--mut)}
.sugg{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:22px;text-align:left}
.sugg button{border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:10px;padding:12px;cursor:pointer;font-size:14px;text-align:left}
.sugg button:hover{border-color:var(--acc)}
#composer{border-top:1px solid var(--line);padding:12px 18px 16px}
#composer .row{max-width:860px;margin:0 auto;display:flex;gap:8px;align-items:flex-end}
#q{flex:1;resize:none;min-height:46px;max-height:220px;padding:12px 14px;border-radius:12px;border:1px solid var(--line);background:var(--card);
color:var(--fg);font:inherit;outline:none}#q:focus{border-color:var(--acc)}
select{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:6px 8px;font:inherit;font-size:13px}
.hint{max-width:860px;margin:6px auto 0;font-size:12px;color:var(--mut);display:flex;gap:12px;flex-wrap:wrap}
.cursor::after{content:"▍";animation:blink 1s steps(2) infinite;color:var(--mut)}@keyframes blink{50%{opacity:0}}
@media (max-width:760px){#side{display:none}.sugg{grid-template-columns:1fr}}
</style></head><body>
<aside id="side"><div class="top"><h1>Chats</h1><button class="btn" id="new" title="New chat">＋ New</button></div>
<div id="convs"></div><div class="foot"><a href="/">← Portal</a> · <span id="budget"></span></div></aside>
<main id="main">
<div id="bar"><div class="title" id="title">New chat</div>
<span class="pill" id="srv"><i></i><span>server</span></span>
<a class="btn" id="open" href="/open" target="_blank" rel="noopener">Open Deephaven ↗</a></div>
<div id="log"><div class="wrap" id="wrap"></div></div>
<div id="composer"><div class="row">
<textarea id="q" rows="1" placeholder="Ask about your data, or tell Claude what to build…" autofocus></textarea>
<button class="btn primary" id="send">Send</button><button class="btn" id="stop" hidden>Stop</button></div>
<div class="hint"><span>Enter to send · Shift+Enter for a new line</span><span>Model <select id="model"></select></span>
<span>Claude acts as you: your server, your notebooks, your QuestDB access.</span></div></div>
</main>
<script>
const CFG = __CFG__;
const $ = s => document.querySelector(s);
let conv = null, since = 0, es = null, running = false, live = null;

function esc(s){return String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function md(src){
  const blocks = []; src = String(src).replace(/```(\w*)\n?([\s\S]*?)```/g,(m,l,c)=>{blocks.push('<pre><code>'+esc(c.replace(/\n$/,''))+'</code></pre>');return '\u0000'+(blocks.length-1)+'\u0000'});
  const inline = t => esc(t).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>')
    .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>');
  const out = []; let list = null;
  for (const line of src.split('\n')) {
    const m = line.match(/^\u0000(\d+)\u0000$/); if (m) {if(list){out.push('</'+list+'>');list=null} out.push(blocks[+m[1]]); continue}
    const h = line.match(/^(#{1,4})\s+(.*)/); if (h){if(list){out.push('</'+list+'>');list=null} out.push('<h3>'+inline(h[2])+'</h3>');continue}
    const li = line.match(/^\s*([-*]|\d+\.)\s+(.*)/);
    if (li){const t = /\d/.test(li[1])?'ol':'ul'; if(list!==t){if(list)out.push('</'+list+'>');out.push('<'+t+'>');list=t} out.push('<li>'+inline(li[2])+'</li>');continue}
    if(list){out.push('</'+list+'>');list=null}
    if (line.trim()) out.push('<p>'+inline(line)+'</p>');
  }
  if(list) out.push('</'+list+'>');
  return out.join('').replace(/\u0000(\d+)\u0000/g,(m,i)=>blocks[+i]);
}
async function api(path, body){
  const r = await fetch(path, body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Qdb-Chat':'1'},body:JSON.stringify(body)});
  const j = await r.json().catch(()=>({error:'HTTP '+r.status}));
  if(!r.ok) throw new Error(j.error||('HTTP '+r.status)); return j;
}
// live views: Deephaven's embedded widget pages ask this page for credentials
window.addEventListener('message', e => {
  if (e.origin !== CFG.serverOrigin || !e.data || e.data.message !== 'io.deephaven.message.LoginOptions.request') return;
  e.source.postMessage({id: e.data.id, payload: {type: 'io.deephaven.authentication.psk.PskAuthenticationHandler', token: CFG.psk}}, e.origin);
});
function viewEl(name){
  const d = document.createElement('div'); d.className='view';
  d.innerHTML = '<div class="vh"><b>'+esc(name)+'</b><button class="btn" data-a="r">Reload</button><button class="btn" data-a="x">Close</button></div>'
    +'<iframe loading="lazy" src="'+esc(CFG.serverOrigin+'/iframe/widget/?name='+encodeURIComponent(name)+'&authProvider=parent')+'"></iframe>';
  d.querySelector('[data-a=x]').onclick=()=>d.remove();
  d.querySelector('[data-a=r]').onclick=()=>{const f=d.querySelector('iframe');f.src=f.src};
  return d;
}
function viewButtons(list, anchor){
  if(!list||!list.length) return;
  const row = document.createElement('div'); row.className='views';
  for (const v of list){
    const b = document.createElement('button'); b.className='btn';
    b.textContent = '▸ Show '+v.name+(v.rows!=null?' ('+Number(v.rows).toLocaleString()+' rows)':'');
    b.onclick = () => { const el = viewEl(v.name); row.after(el); el.scrollIntoView({behavior:'smooth',block:'nearest'}); };
    row.appendChild(b);
  }
  anchor.appendChild(row);
}
function brief(name, input){
  if(!input) return '';
  if(input.path) return input.path; if(input.name) return input.name;
  if(input.sql) return input.sql.replace(/\s+/g,' ');
  if(input.code) return input.code.split('\n').find(l=>l.trim())||'';
  if(input.action) return input.action; return '';
}
function toolEl(t){
  const d = document.createElement('details'); d.className='tool'+(t.result===undefined?'':(t.is_error?' err':' ok')); d.id='t-'+t.id;
  const inp = t.input&&t.input.code ? t.input.code : (t.input&&t.input.content ? t.input.content : JSON.stringify(t.input,null,1));
  d.innerHTML = '<summary><span class="st"></span><span class="nm">'+esc(t.name)+'</span><span class="sub">'+esc(brief(t.name,t.input))+'</span>'
    +'<span class="sub" style="flex:none">'+(t.seconds!=null?t.seconds+' s':'')+'</span></summary><pre>'+esc(inp)+'</pre>'
    +(t.result!==undefined?'<pre>'+esc(t.result)+'</pre>':'');
  return d;
}
function render(items){
  const w = $('#wrap'); w.innerHTML='';
  if(!items.length){
    w.innerHTML = '<div class="empty"><h2>What should we build?</h2><p>Claude works in your Deephaven server: it reads your QuestDB data, writes notebooks, runs them, and shows the live result here.</p><div class="sugg">'
      + CFG.suggestions.map(s=>'<button>'+esc(s)+'</button>').join('') + '</div></div>';
    w.querySelectorAll('.sugg button').forEach(b=>b.onclick=()=>{$('#q').value=b.textContent;send()});
    return;
  }
  for (const it of items) add(it);
}
function add(it){
  const w = $('#wrap');
  if(it.type==='user'){const d=document.createElement('div');d.className='msg user';d.innerHTML='<div class="b"></div>';d.firstChild.textContent=it.text;w.appendChild(d);return d}
  if(it.type==='assistant'){const d=document.createElement('div');d.className='msg assistant';d.innerHTML='<div class="b">'+md(it.text)+'</div>';w.appendChild(d);return d}
  if(it.type==='thinking'){const d=document.createElement('div');d.className='think';d.textContent=it.text;w.appendChild(d);return d}
  if(it.type==='tool'){const d=toolEl(it);w.appendChild(d);viewButtons(it.data&&it.data.display,w);return d}
  if(it.type==='error'){const d=document.createElement('div');d.className='err';d.textContent=it.text;w.appendChild(d);return d}
}
function scroll(){const l=$('#log'); if(l.scrollHeight-l.scrollTop-l.clientHeight<200) l.scrollTop=l.scrollHeight}
async function loadList(){
  const j = await api('/api/chat/list');
  $('#budget').textContent = j.budget_left==null?'':'today: '+Math.round(j.used/1000).toLocaleString()+'k tokens used';
  const c = $('#convs'); c.innerHTML='';
  for (const x of j.conversations){
    const d=document.createElement('div'); d.className='conv'+(conv===x.id?' sel':'');
    d.innerHTML=(x.running?'<i class="dot"></i>':'')+'<span>'+esc(x.title)+'</span><button class="del" title="Delete">✕</button>';
    d.onclick=()=>openConv(x.id);
    d.querySelector('.del').onclick=async ev=>{ev.stopPropagation(); if(!confirm('Delete this chat?'))return;
      try{await api('/api/chat/delete',{conv:x.id})}catch(e){alert(e.message);return} if(conv===x.id){conv=null;history.replaceState(null,'','/chat');render([])} loadList()};
    c.appendChild(d);
  }
}
async function openConv(id){
  if(es){es.close();es=null}
  conv=id; history.replaceState(null,'','/chat?c='+encodeURIComponent(id));
  const j = await api('/api/chat/conv?id='+encodeURIComponent(id));
  $('#title').textContent=j.title||'Chat'; if(j.model) $('#model').value=j.model;
  render([].concat(...j.display)); $('#log').scrollTop=1e9; loadList();
  if(j.running) follow(0);
  else setRunning(false);
}
function setRunning(r){running=r;$('#send').hidden=r;$('#stop').hidden=!r}
function follow(from){
  setRunning(true); since=from; live={blocks:{}, tools:{}};
  es = new EventSource('/api/chat/events?conv='+encodeURIComponent(conv)+'&since='+from);
  es.onmessage = m => { const e = JSON.parse(m.data); since=e.seq+1; onEvent(e); scroll(); };
  es.addEventListener('end', () => { es.close(); es=null; finishLive(); setRunning(false); loadList(); });
  es.onerror = () => { if(es){es.close();es=null} setTimeout(()=>{ if(running) follow(since) }, 1500) };
}
function finishLive(){document.querySelectorAll('.cursor').forEach(x=>x.classList.remove('cursor'))}
function onEvent(e){
  const w=$('#wrap'); if(w.querySelector('.empty')) w.innerHTML='';
  const L = live;
  if(e.type==='user'){ add({type:'user',text:e.text}); }
  else if(e.type==='text'||e.type==='thinking'){
    const k=e.type+e.index+':'+Object.keys(L.tools).length;
    if(!L.blocks[k]){finishLive(); L.blocks[k]={text:'',el:add({type:e.type==='text'?'assistant':'thinking',text:''})}}
    const b=L.blocks[k]; b.text+=e.text;
    if(e.type==='text'){const x=b.el.querySelector('.b'); x.innerHTML=md(b.text); x.classList.add('cursor')} else b.el.textContent=b.text;
  }
  else if(e.type==='tool_start'){ finishLive(); L.tools[e.id]={input:e.input, el:add({type:'tool',id:e.id,name:e.name,input:e.input})}; }
  else if(e.type==='tool_end'){ const o=L.tools[e.id];
    const n=toolEl({id:e.id,name:e.name,input:o?o.input:null,result:e.text,is_error:e.is_error,seconds:e.seconds});
    if(o) o.el.replaceWith(n); else w.appendChild(n); L.tools[e.id]={input:o&&o.input, el:n};
    viewButtons(e.data&&e.data.display, w); }
  else if(e.type==='error'){ finishLive(); add({type:'error',text:e.text}); }
  else if(e.type==='notice'){ const d=document.createElement('div');d.className='notice';d.textContent=e.text;w.appendChild(d); }
}
async function send(){
  const text=$('#q').value.trim(); if(!text||running) return;
  $('#q').value=''; autosize();
  try{
    const j = await api('/api/chat/send',{conv:conv,text:text,model:$('#model').value});
    if(conv!==j.conv){conv=j.conv;history.replaceState(null,'','/chat?c='+encodeURIComponent(conv));$('#title').textContent=text.slice(0,70);$('#wrap').innerHTML=''}
    follow(j.since||0); loadList();
  }catch(e){ add({type:'error',text:e.message}); $('#q').value=text; }
}
function autosize(){const q=$('#q');q.style.height='auto';q.style.height=Math.min(q.scrollHeight,220)+'px'}
async function status(){
  try{const s=await api('/api/server'); const p=$('#srv'); p.className='pill '+s.state; p.querySelector('span').textContent={ready:'server running',starting:'server starting',stopped:'server stopped',absent:'no server yet'}[s.state]||s.state}catch(e){}
}
$('#q').addEventListener('input',autosize);
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send()}});
$('#send').onclick=send;
$('#stop').onclick=()=>api('/api/chat/stop',{conv:conv}).catch(()=>{});
$('#new').onclick=()=>{if(es){es.close();es=null} setRunning(false); conv=null; history.replaceState(null,'','/chat'); $('#title').textContent='New chat'; render([]); loadList(); $('#q').focus()};
for (const m of CFG.models){const o=document.createElement('option');o.value=m;o.textContent=m;$('#model').appendChild(o)}
if(!CFG.enabled){$('#q').disabled=true;$('#send').disabled=true;$('#q').placeholder='Chat is not configured on this portal (PORTAL_ANTHROPIC_API_KEY).'}
status(); setInterval(status, 10000);
const start = new URLSearchParams(location.search).get('c');
loadList(); if(start) openConv(start); else render([]);
</script></body></html>"""

SUGGESTIONS = [
    "What QuestDB tables can I read, and what is in them?",
    "Build a live 1-minute VWAP and volume table for BTC-USD from trades, in a notebook.",
    "Show the bid/ask spread in bps per venue for BTC, live, as a chart.",
    "List my notebooks and summarize what each one does.",
]


def chat_page(cfg_json):
    return CHAT_PAGE.replace("__CFG__", json.dumps(cfg_json).replace("</", "<\\/")).encode()


def escape(s):
    return html.escape(s)
