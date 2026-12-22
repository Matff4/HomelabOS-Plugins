'use strict';
const view = document.body.dataset.view;
const main = document.querySelector('main');
const root = document.documentElement;
const query = new URLSearchParams(location.search);
root.classList.toggle('light', query.get('theme') === 'light');
let config = {}, sources = [], source = '', node = '', tab = 'Nodes', filter = '', last = '';
const text = s => String(s ?? '—').replace(/[<>&"']/g, c =>
  ({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;',"'":'&#39;'})[c]);
const pct = value => value == null ? '—' : Math.round(value * 100) + '%';
const ratio = (used,total) => used != null && total ? used / total : null;
const size = value => value == null ? '—' : value >= 2**40
  ? (value/2**40).toFixed(2)+' TiB' : (value/2**30).toFixed(1)+' GiB';
const age = sec => sec == null ? '—' : sec >= 86400
  ? Math.floor(sec/86400)+'d '+Math.floor(sec%86400/3600)+'h' : Math.floor(sec/3600)+'h '+Math.floor(sec%3600/60)+'m';
const count = (rows, status) => rows.filter(row => row.status === status).length;
const options = (pairs, selected) => pairs.map(([key,label]) =>
  `<option value="${text(key)}" ${selected===key?'selected':''}>${text(label)}</option>`).join('');
const bar = (label,value) => `<div class="line"><span>${label}</span>
  <div class="track"><i style="width:${Math.min(100,Math.max(0,value*100))}%"></i></div><b>${pct(value)}</b></div>`;
const status = s => `<span class="${['available','running','online'].includes(s)?'good':'warn'}">${text(s)}</span>`;

function widget(c) {
  const online = count(c.nodes,'online'), running = count(c.guests,'running');
  const label = `<header><strong>${text(c.name)}</strong><small>${online}/${c.nodes.length} online</small></header>`;
  if (view === 'cluster') return label + bar('CPU',c.cpu) + bar('RAM',c.memory) +
    `<header><small>${running}/${c.guests.length} guests running</small><small>${count(c.storage,'available')}/${c.storage.length} stores</small></header>`;
  if (view === 'guests') {
    const groups = [['VMs','qemu'],['LXCs','lxc']].map(([label,kind]) => {
      const rows = c.guests.filter(g => g.type === kind);
      return `<div><small>${label} up</small><b>${count(rows,'running')}/${rows.length}</b></div>`;
    });
    return label + `<div class="tiles">${groups.join('')}<div><small>Stopped</small><b>${count(c.guests,'stopped')}</b></div></div>
      <small>${c.guests.length - running - count(c.guests,'stopped')} other states · Templates excluded</small>`;
  }
  const n = c.nodes.find(n=>n.node===(config.node || node)) || (!config.node && c.nodes[0]);
  if (!n) return 'Node unavailable. Check widget settings.';
  const title = config.node || c.nodes.length === 1 ? `<strong>${text(n.node)}</strong>` :
    `<select aria-label="Node" id="node">${options(c.nodes.map(x=>[x.node,x.node]),n.node)}</select>`;
  return `<header>${title}${status(n.status)}<small>${age(n.uptime)}</small></header>` +
    bar('CPU', n.cpu) + bar('RAM', ratio(n.mem,n.maxmem)) + bar('Root',ratio(n.disk,n.maxdisk));
}

function inventory(c) {
  const tabs = ['Nodes','Guests','Storage'];
  const header = `<nav>${tabs.map(t=>`<button data-tab="${t}" aria-pressed="${tab===t}">${t}</button>`).join('')}
    <select aria-label="Agent" id="source">${options(sources.map(x=>[x.id,x.name]),c.id)}</select>`;
  if (c.error) return header + '</nav><strong>'+text(c.error)+'</strong>';
  const labels = tab==='Nodes' ? ['Node','State','CPU','RAM','Root disk','Guests up','Uptime'] :
    tab==='Guests' ? ['Guest','ID','Type','Node','State','CPU','RAM','Uptime'] :
    ['Storage','Scope','State','Used','Capacity','Usage'];
  const rows = [];
  if (tab==='Nodes') for(const n of c.nodes) {
    const guests = c.guests.filter(g=>g.node===n.node);
    rows.push([text(n.node),status(n.status),pct(n.cpu),size(n.mem)+' / '+size(n.maxmem),
      size(n.disk)+' / '+size(n.maxdisk),count(guests,'running')+' / '+guests.length,age(n.uptime)]);
  }
  if (tab==='Guests') for (const g of c.guests) {
    if (filter && g.node!==filter) continue;
    rows.push([text(g.name || g.vmid),text(g.vmid),g.type==='lxc'?'LXC':'VM',text(g.node),
      status(g.status),pct(g.cpu),size(g.mem)+' / '+size(g.maxmem),age(g.uptime)]);
  }
  if (tab==='Storage') for (const s of c.storage) {
    rows.push([text(s.storage),s.shared?'Shared':text(s.node),status(s.status),
      size(s.disk),size(s.maxdisk),pct(ratio(s.disk,s.maxdisk))]);
  }
  const pick = tab==='Guests' ? `<select aria-label="Filter guests" id="filter">${options([['','All nodes'],...c.nodes.map(n=>[n.node,n.node])],filter)}</select>` : '';
  return header + pick + `<small>${rows.length} ${tab.toLowerCase()} · ${new Date(c.last_seen*1000).toLocaleTimeString()}</small></nav>
    <section><table><thead><tr>${labels.map(l=>'<th>'+l+'</th>').join('')}</tr></thead>
    <tbody>${rows.map(r=>'<tr>'+r.map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('')}</tbody></table>
    ${rows.length?'':'<p>No visible resources</p>'}</section>`;
}

function render() {
  const matches = sources.filter(c => !config.agent || c.id.startsWith(config.agent));
  const c = matches.find(c=>c.id===source) || matches[0];
  const scroll = main.querySelector('section')?.scrollTop || 0;
  if (!sources.length) main.textContent = 'Pair an agent with PVE enabled in Dashboard Settings → Agents.';
  else if (!c || (matches.length>1 && view!=='inventory')) main.textContent = 'Select one agent ID in widget settings.';
  else if (view==='inventory') main.innerHTML = inventory(c);
  else if (c.error) main.textContent = c.name+' · '+c.error;
  else main.innerHTML = widget(c);
  const section = main.querySelector('section');
  if (section) section.scrollTop = scroll;
}
main.onclick = e => { if(e.target.dataset.tab){tab=e.target.dataset.tab; render();} };
main.onchange = e => {
  if(e.target.id==='source'){source=e.target.value;filter='';}
  if(e.target.id==='node') node=e.target.value;
  if(e.target.id==='filter') filter=e.target.value;
  render();
};
window.addEventListener('message', e => {
  if (e.source!==parent || e.origin!==location.origin) return;
  if (e.data?.type==='OS_THEME_UPDATE') root.classList.toggle('light',e.data.theme==='light');
  if (['WIDGET_CONFIG','WIDGET_CONFIG_UPDATE'].includes(e.data?.type)) {
    config=e.data.config || {}; render();
  }
});
async function refresh(){
  try {
    const res=await fetch('/api/plugins/pve/status',{headers:{'X-HomelabOS':'console'},signal:AbortSignal.timeout(4500)});
    if (!res.ok) throw new Error(String(res.status));
    const data=await res.text();
    if (data!==last) { sources=JSON.parse(data); last=data; render(); }
  } catch(e) {
    sources=[];last='';
    main.textContent=e.message==='403'?'View on kiosk or via local SSH tunnel.':'Unable to reach core';
  } finally {setTimeout(refresh,5000);}
}
refresh();
