"""StudioDesk Console — single-file operator UI served by the gateway.

One dependency-free HTML page (no CDN, air-gap friendly) mounted at
``GET /console``. The page itself is public; every data call uses the
platform's session cookie (``/api/v1/auth/*``) with the CSRF double-submit
header, so authorization is exactly the gateway's own — orgs/RBAC/usage
enforced by ``@require_permission`` + repository role checks.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["studiodesk-console"])

_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>StudioDesk Console</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--border:#30363d;--text:#e6edf3;--muted:#8b949e;--accent:#2f81f7;--ok:#3fb950;--warn:#d29922;--bad:#f85149}
*{box-sizing:border-box;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:24px;max-width:1180px;margin:0 auto}
h1{font-size:20px;display:flex;align-items:center;gap:10px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);margin-bottom:8px}
.muted{color:var(--muted)}.ok{color:var(--ok)}.bad{color:var(--bad)}.warn{color:var(--warn)}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:20px}
.badge{font-size:11px;padding:2px 8px;border:1px solid var(--border);border-radius:999px;color:var(--muted)}
button{background:var(--accent);border:0;color:#fff;padding:6px 12px;border-radius:6px;font-size:13px;cursor:pointer}
button.ghost{background:transparent;border:1px solid var(--border);color:var(--text)}
button.small{padding:3px 8px;font-size:12px}
button:disabled{opacity:.45;cursor:not-allowed}
input,select{background:var(--bg);border:1px solid var(--border);color:var(--text);padding:6px 9px;border-radius:6px;font-size:13px}
input{width:100%}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:16px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.row{display:flex;gap:8px;align-items:center}
.field{display:flex;flex-direction:column;gap:4px;margin-bottom:8px}
label{font-size:12px;color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:13px}
th{color:var(--muted);text-align:left;font-weight:500;padding:6px 8px;border-bottom:1px solid var(--border);font-size:12px}
td{padding:7px 8px;border-bottom:1px solid var(--border);vertical-align:top}
tr:last-child td{border-bottom:0}
#toast{position:fixed;bottom:20px;right:20px;padding:10px 16px;border-radius:8px;background:var(--panel);border:1px solid var(--border);display:none;max-width:420px}
#toast.err{border-color:var(--bad)} #toast.good{border-color:var(--ok)}
.authbox{max-width:380px;margin:8vh auto}
.kv{display:flex;gap:18px;font-size:13px}
.kv b{font-size:18px}
.url{color:var(--accent)}
a{color:var(--accent)}
</style>
</head>
<body>
<div id="toast"></div>
<div id="briefModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:50" onclick="if(event.target===this)this.style.display='none'">
  <div style="background:var(--panel);border:1px solid var(--border);border-radius:10px;max-width:760px;margin:6vh auto;padding:20px;max-height:80vh;overflow:auto">
    <div class="row" style="justify-content:space-between;margin-bottom:10px"><b id="briefTitle"></b><button class="ghost small" onclick="document.getElementById('briefModal').style.display='none'">Close</button></div>
    <div id="briefBody" style="white-space:pre-wrap;font-size:13px;line-height:1.55"></div>
    <p class="muted" style="margin-top:10px;font-size:12px" id="briefMeta"></p>
  </div>
</div>

<div id="auth" class="authbox panel" style="display:none">
  <h1>🐻‍❄️ StudioDesk Console</h1>
  <p class="muted" style="margin:8px 0 16px">Enterprise competitive intelligence, powered by deer-flow 2.0.</p>
  <div id="initFields">
    <div class="field"><label>Admin email (first boot)</label><input id="initEmail" type="email" placeholder="admin@acme.com"></div>
    <div class="field"><label>Password (min 8 chars)</label><input id="initPassword" type="password" placeholder="••••••••"></div>
    <button id="initBtn" onclick="initAdmin()">Create admin &amp; sign in</button>
    <p class="muted" style="margin-top:10px;font-size:12px">First boot: create the admin account. Next visits: sign in.</p>
  </div>
  <div id="loginFields" style="display:none">
    <div class="field"><label>Email</label><input id="email" type="email"></div>
    <div class="field"><label>Password</label><input id="password" type="password"></div>
    <button onclick="login()">Sign in</button>
  </div>
  <p id="authErr" class="bad" style="margin-top:10px"></p>
</div>

<div id="app" style="display:none">
<header>
  <h1>🐻‍❄️ StudioDesk Console <span class="badge" id="orgBadge">no org</span></h1>
  <div class="row"><span class="muted" id="whoami"></span><button class="ghost small" onclick="logout()">Sign out</button></div>
</header>

<div class="panel" id="orgPanel">
  <h2>Organization</h2>
  <div class="row" style="flex-wrap:wrap">
    <select id="orgSelect" style="min-width:220px" onchange="selectOrg()"></select>
    <button class="ghost small" onclick="showCreateOrg()">New organization</button>
  </div>
  <div id="createOrg" style="display:none;margin-top:12px" class="row">
    <input id="orgName" placeholder="Name — Acme Intelligence" style="max-width:220px">
    <input id="orgSlug" placeholder="slug — acme" style="max-width:120px">
    <input id="orgPool" type="number" value="50" style="max-width:90px" title="deep-dive run pool">
    <button onclick="createOrg()">Create</button>
  </div>
  <div class="kv" style="margin-top:12px">
    <span><b id="poolSize">–</b><br><span class="muted">run pool</span></span>
    <span><b id="poolUsed">–</b><br><span class="muted">used</span></span>
    <span><b id="poolLeft" class="ok">–</b><br><span class="muted">remaining</span></span>
    <span style="margin-left:auto"><button class="ghost small" onclick="usage()">Refresh usage</button></span>
  </div>
</div>

<div class="grid">
  <div class="panel">
    <h2>Watchlists</h2>
    <div class="row" style="flex-wrap:wrap;margin-bottom:10px">
      <input id="wlName" placeholder="Name" style="max-width:130px">
      <input id="wlTopic" placeholder="Topic to monitor" style="max-width:210px">
      <input id="wlKeys" placeholder="keywords, comma" style="max-width:150px">
      <select id="wlCadence" style="max-width:110px"><option value="60">every hour</option><option value="360">every 6h</option><option value="1440" selected>daily</option></select>
      <button onclick="createWatchlist()">Add</button>
    </div>
    <table id="wlTable"><thead><tr><th>Name</th><th>Topic</th><th>Cadence</th><th></th></tr></thead><tbody></tbody></table>
  </div>
  <div class="panel">
    <h2>Signals</h2>
    <div class="row" style="margin-bottom:10px">
      <select id="sigFilter" onchange="loadSignals()" style="max-width:150px"><option value="">all statuses</option><option value="new">new</option><option value="escalated">escalated</option><option value="dismissed">dismissed</option></select>
      <span class="muted" style="font-size:12px">escalate = debit 1 run from the pool (402 when exhausted)</span>
    </div>
    <table id="sigTable"><thead><tr><th>Signal</th><th>Status</th><th></th></tr></thead><tbody></tbody></table>
    <p class="muted" style="font-size:12px;margin-top:8px">Deep dive = debit 1 run, then an agent researches the signal and writes a cited brief (needs the LLM endpoint up; failures are recorded on the signal).</p>
  </div>
</div>

<div class="panel">
  <h2>Daily digest</h2>
  <div class="row" style="margin-bottom:10px">
    <select id="digestHours" style="max-width:130px"><option value="24" selected>last 24 hours</option><option value="48">last 48 hours</option><option value="168">last 7 days</option></select>
    <button onclick="loadDigest()">Build digest</button>
    <span class="muted" style="font-size:12px">groups new signals by watchlist — the email/RSS delivery uses this shape</span>
  </div>
  <div id="digestOut" class="muted">Not built yet.</div>
</div>

<div class="panel">
  <h2>Audit log (append-only)</h2>
  <table id="auditTable"><thead><tr><th>When</th><th>User</th><th>Action</th><th>Resource</th><th>Detail</th></tr></thead><tbody></tbody></table>
</div>
<p class="muted" style="font-size:12px">Backend: <span class="url" id="backendUrl">this gateway</span> · deer-flow 2.0 · database: sqlite · LLM: your ToshLLM endpoint (only needed for deep-dive research, not for this console)</p>
</div>

<script>
const API = '';
function toast(msg, cls){const t=document.getElementById('toast');t.textContent=msg;t.className=cls||'';t.style.display='block';setTimeout(()=>t.style.display='none',4000)}
function csrf(){const m=document.cookie.match(/csrf_token=([^;]+)/);return m?decodeURIComponent(m[1]):''}
async function api(path, opts={}){
  const o = {credentials:'include', headers:{}, ...opts};
  if(o.method && o.method!=='GET'){o.headers['X-CSRF-Token']=csrf(); o.headers['Content-Type']= o.body instanceof URLSearchParams ? 'application/x-www-form-urlencoded':'application/json';}
  const r = await fetch(API+path, o);
  if(r.status===401){showAuth(); throw new Error('Signed out')}
  if(!r.ok){
    let d = r.statusText;
    try{const j = await r.json(); d = Array.isArray(j.detail) ? j.detail.map(e=>e.msg||JSON.stringify(e)).join('; ') : (typeof j.detail==='string'? j.detail : JSON.stringify(j.detail||j));}catch(e){}
    const err=new Error((r.status)+' — '+d); err.status=r.status; throw err}
  return r.status===204?null:r.json();
}
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}

async function boot(){
  try{const s = await api('/api/v1/auth/setup-status');
    document.getElementById('auth').style.display='block';
    if(s && (s.initialized===false || s.needs_setup===true)){document.getElementById('initFields').style.display='block';document.getElementById('loginFields').style.display='none'}
    else{document.getElementById('loginFields').style.display='block';document.getElementById('initFields').style.display='none'}
  }catch(e){document.getElementById('auth').style.display='block';document.getElementById('loginFields').style.display='block'}
}
function showAuth(){document.getElementById('app').style.display='none';document.getElementById('auth').style.display='block';boot()}
async function authed(){document.getElementById('auth').style.display='none';document.getElementById('app').style.display='block';
  try{const me=await api('/api/v1/auth/me');document.getElementById('whoami').textContent=me.email||me.id}catch(e){}
  await loadOrgs()}
async function initAdmin(){const email=document.getElementById('initEmail').value,password=document.getElementById('initPassword').value;
  try{await api('/api/v1/auth/initialize',{method:'POST',body:JSON.stringify({email,password})});await authed()}
  catch(e){document.getElementById('authErr').textContent=e.message}}
async function login(){
  const email=document.getElementById('email').value, password=document.getElementById('password').value;
  if(!email||!password){document.getElementById('authErr').textContent='Enter email and password';return}
  const f=new URLSearchParams({username:email,password:password,remember_me:'true'});
  try{await api('/api/v1/auth/login/local',{method:'POST',body:f});await authed()}
  catch(e){document.getElementById('authErr').textContent=e.message}}
async function logout(){try{await api('/api/v1/auth/logout',{method:'POST'})}catch(e){};showAuth()}

let orgs=[], orgId=null;
async function loadOrgs(){orgs=await api('/api/studiodesk/orgs');const s=document.getElementById('orgSelect');
  s.innerHTML = orgs.length? orgs.map(o=>`<option value="${o.id}">${esc(o.name)} (${esc(o.plan)})</option>`).join('') : '<option value="">— create an organization —</option>';
  orgId = orgs[0]?.id||null; selectOrg()}
function selectOrg(){orgId=document.getElementById('orgSelect').value||null;
  document.getElementById('orgBadge').textContent = orgs.find(o=>o.id===orgId)?.name || 'no org';
  orgId?usage():renderEmpty()}
function showCreateOrg(){document.getElementById('createOrg').style.display='flex'}
async function createOrg(){try{const o=await api('/api/studiodesk/orgs',{method:'POST',body:JSON.stringify({name:document.getElementById('orgName').value,slug:document.getElementById('orgSlug').value,run_pool_size:+document.getElementById('orgPool').value})});toast('Org created','good');document.getElementById('createOrg').style.display='none';await loadOrgs();document.getElementById('orgSelect').value=o.id;selectOrg()}catch(e){toast(e.message,'err')}}
async function usage(){if(!orgId)return;try{const u=await api(`/api/studiodesk/orgs/${orgId}/usage`);
  document.getElementById('poolSize').textContent=u.run_pool_size;document.getElementById('poolUsed').textContent=u.runs_used;
  const left=document.getElementById('poolLeft');left.textContent=u.runs_remaining;left.className=u.runs_remaining>0?'ok':'bad';
  loadWatchlists();loadSignals();loadAudit();loadDigest()}catch(e){toast(e.message,'err')}}

async function createWatchlist(){if(!orgId)return toast('Create/select an org first','err');
  try{await api(`/api/studiodesk/orgs/${orgId}/watchlists`,{method:'POST',body:JSON.stringify({
    name:document.getElementById('wlName').value,topic:document.getElementById('wlTopic').value,
    keywords:document.getElementById('wlKeys').value.split(',').map(s=>s.trim()).filter(Boolean),
    cadence_minutes:+document.getElementById('wlCadence').value})});
  ['wlName','wlTopic','wlKeys'].forEach(id=>document.getElementById(id).value='');toast('Watchlist added','good');loadWatchlists()}catch(e){toast(e.message,'err')}}
async function loadWatchlists(){if(!orgId)return;const wls=await api(`/api/studiodesk/orgs/${orgId}/watchlists`);
  document.querySelector('#wlTable tbody').innerHTML = wls.length? wls.map(w=>`<tr><td><b>${esc(w.name)}</b><br><span class="muted" style="font-size:11px">${w.status}</span></td><td>${esc(w.topic)}<br><span class="muted" style="font-size:11px">${esc((w.keywords||[]).join(', '))}</span></td><td>${w.cadence_minutes}m</td><td class="row"><button class="small" onclick="sweep('${w.id}')">Sweep now</button> <button class="ghost small" onclick="delWl('${w.id}')">Delete</button></td></tr>`).join('') : '<tr><td colspan="4" class="muted">No watchlists yet — add one above, then “Sweep now” runs a real web search + diff.</td></tr>'}
async function delWl(id){if(!confirm('Delete watchlist?'))return;try{await api(`/api/studiodesk/orgs/${orgId}/watchlists/${id}`,{method:'DELETE'});loadWatchlists()}catch(e){toast(e.message,'err')}}
async function sweep(id){toast('Sweeping (real web search)…');
  try{const r=await api(`/api/studiodesk/orgs/${orgId}/watchlists/${id}/sweep`,{method:'POST'});
    toast(`Sweep ${r.status}: ${r.result_count} results, ${r.new_signal_count} new signal(s)`,'good');loadSignals();loadWatchlists()}catch(e){toast(e.message,'err')}}

async function loadSignals(){if(!orgId)return;const f=document.getElementById('sigFilter').value;
  const sigs=await api(`/api/studiodesk/orgs/${orgId}/signals${f?'?status='+f:''}`);
  signalsCache = {}; sigs.forEach(s=>signalsCache[s.id]=s);
  document.querySelector('#sigTable tbody').innerHTML = sigs.length? sigs.map(s=>`<tr><td><b>${esc(s.title)}</b>${s.url?`<br><a href="${esc(s.url)}" target="_blank" style="font-size:11px">${esc(s.url.slice(0,70))}</a>`:''}<br><span class="muted" style="font-size:11px">${esc((s.summary||'').slice(0,110))}</span></td><td><span class="${s.status==='new'?'warn':s.status==='escalated'?'ok':'muted'}">${s.status}</span>${s.relevance!=null?`<br><span class="muted" style="font-size:11px">rel ${s.relevance.toFixed(2)}</span>`:''}</td><td class="row">${s.status==='new'?`<button class="small" onclick="escalate('${s.id}')">Deep dive</button> <button class="ghost small" onclick="dismiss('${s.id}')">Dismiss</button>`:''}${s.brief?` <button class="ghost small" onclick="viewBrief('${s.id}')">View brief</button>`:''}</td></tr>`).join('') : '<tr><td colspan="3" class="muted">No signals yet — sweep a watchlist.</td></tr>'}
let signalsCache = {};
function viewBrief(id){const s=signalsCache[id];if(!s||!s.brief)return;
  document.getElementById('briefTitle').textContent=s.title;
  document.getElementById('briefBody').textContent=s.brief;
  document.getElementById('briefMeta').textContent=s.brief_thread_id?`research thread: ${s.brief_thread_id.slice(0,12)}…`:'';
  document.getElementById('briefModal').style.display='block'}
async function escalate(id){try{const r=await api(`/api/studiodesk/orgs/${orgId}/signals/${id}/escalate`,{method:'POST'});
  toast(`Escalated — ${r.runs_remaining} run(s) left in pool`,'good');loadSignals();usage()}catch(e){toast(e.status===402?'Usage pool exhausted — overage priced at renewal (402)':e.message,'err')}}
async function dismiss(id){try{await api(`/api/studiodesk/orgs/${orgId}/signals/${id}`,{method:'PATCH',body:JSON.stringify({status:'dismissed'})});loadSignals()}catch(e){toast(e.message,'err')}}

async function loadDigest(){if(!orgId)return;const h=document.getElementById('digestHours').value;
  try{const d=await api(`/api/studiodesk/orgs/${orgId}/digest?hours=${h}`);
    document.getElementById('digestOut').innerHTML = d.total? d.groups.map(g=>`<div style="margin-bottom:10px"><b>${esc(g.watchlist_name)}</b> <span class="muted" style="font-size:12px">(${g.signals.length} signal${g.signals.length>1?'s':''})</span><ul style="margin:4px 0 0 18px">${g.signals.map(s=>`<li style="margin-bottom:3px">${esc(s.title)}${s.brief?' <span class="ok" style="font-size:11px">[briefed]</span>':''}</li>`).join('')}</ul></div>`).join('') : `No signals in the last ${h}h.`;
  }catch(e){toast(e.message,'err')}}
async function loadAudit(){if(!orgId)return;try{const rows=await api(`/api/studiodesk/orgs/${orgId}/audit?limit=30`);
  document.querySelector('#auditTable tbody').innerHTML = rows.length? rows.map(a=>`<tr><td class="muted" style="font-size:12px">${esc((a.created_at||'').replace('T',' ').slice(0,19))}</td><td class="muted" style="font-size:12px">${esc(a.user_id.slice(0,10))}…</td><td><b>${esc(a.action)}</b></td><td>${esc(a.resource_type)}</td><td class="muted" style="font-size:12px">${esc(JSON.stringify(a.detail).slice(0,80))}</td></tr>`).join('') : '<tr><td colspan="5" class="muted">Nothing yet.</td></tr>'}catch(e){}}
function renderEmpty(){document.getElementById('poolSize').textContent='–';document.getElementById('poolUsed').textContent='–';document.getElementById('poolLeft').textContent='–';
  document.querySelector('#wlTable tbody').innerHTML='<tr><td colspan="4" class="muted">Create an organization first.</td></tr>';
  document.querySelector('#sigTable tbody').innerHTML='<tr><td colspan="3" class="muted">—</td></tr>';
  document.querySelector('#auditTable tbody').innerHTML='<tr><td colspan="5" class="muted">—</td></tr>'}
boot();
</script>
</body>
</html>"""


@router.get("/console", response_class=HTMLResponse, include_in_schema=False)
async def studiodesk_console() -> HTMLResponse:
    return HTMLResponse(_HTML)
