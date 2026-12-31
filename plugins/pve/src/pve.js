'use strict';
const view = document.body.dataset.view;
const main = document.querySelector('main');
const root = document.documentElement;
const query = new URLSearchParams(location.search);
root.classList.toggle('light', query.get('theme') === 'light');
let config = {}, sources = [], tab = 'Nodes', filter = '', last = '';
const text = s => String(s ?? '—').replace(/[<>&"']/g, c =>
  ({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;',"'":'&#39;'})[c]);
const pct = value => value == null ? '—' : Math.round(value * 100) + '%';
const ratio = (used,total) => used != null && total ? used / total : null;
const size = value => value == null ? '—' : value >= 2**40
  ? (value/2**40).toFixed(2)+' TiB' : (value/2**30).toFixed(1)+' GiB';
const capacity = (used,total) => used == null || !total ? '—' :
  (used / 2**30).toFixed(1)+' / '+(total / 2**30).toFixed(1)+' GiB';
const age = sec => sec == null ? '—' : sec >= 86400
  ? Math.floor(sec/86400)+'d '+Math.floor(sec%86400/3600)+'h' : Math.floor(sec/3600)+'h '+Math.floor(sec%3600/60)+'m';
const count = (rows, status) => rows.filter(row => row.status === status).length;
const options = (pairs, selected) => pairs.map(([key,label]) =>
  `<option value="${text(key)}" ${selected===key?'selected':''}>${text(label)}</option>`).join('');
// A 260° sweep leaves a gap beneath the value for the metric label.
function dial(label, value, display = pct(value)) {
  const arc = 'M 17.83 75 A 42 42 0 1 1 82.17 75';
  const fill = Math.min(1, Math.max(0, value)) * 100;
  const ticks = Array.from({length: 11}, (_,i) =>
    `<path d="M50 12v4" transform="rotate(${i*26-130} 50 48)"/>`).join('');
  return `<svg viewBox="0 0 100 94" role="img" aria-label="${label} ${display}">
    <path d="${arc}" class="ring"/>
    ${fill > 0 ? `<path d="${arc}" pathLength="100" stroke-dasharray="${fill} 100" class="ring fill"/>` : ''}
    <g class="ticks">${ticks}</g>
    <text x="50" y="55" font-size="${Math.min(23,90/display.length)}">${display}</text>
    <text x="50" y="85" class="caption">${label}</text>
  </svg>`;
}
const status = s => `<span class="${['available','running','online'].includes(s)?'good':'warn'}">${text(s)}</span>`;
const gauges = (...dials) => `<div class="gauges">${dials.join('')}</div>`;
const fraction = (label,up,total) => dial(label,ratio(up,total),up+'/'+total);
const footer = (left,right) => `<footer><small>${left}</small><small>${right}</small></footer>`;

function widget(c) {
  const online = count(c.nodes,'online'), running = count(c.guests,'running');
  const label = `<header><strong>${text(c.name)}</strong>
    <small class="${online===c.nodes.length?'good':'partial'}">${online}/${c.nodes.length} online</small></header>`;
  if (view === 'cluster') {
    return label + gauges(dial('CPU',c.cpu),dial('RAM',c.memory),fraction('Guests',running,c.guests.length)) +
      footer(running+' guests running',count(c.storage,'available')+'/'+c.storage.length+' stores available');
  }
  if (view === 'guests') {
    const groups = [['VMs up','qemu'],['LXCs up','lxc']].map(([label,kind]) => {
      const rows = c.guests.filter(g => g.type === kind);
      return fraction(label,count(rows,'running'),rows.length);
    });
    const stopped = count(c.guests,'stopped');
    return label + gauges(...groups,fraction('All up',running,c.guests.length)) +
      footer(stopped+' stopped', (c.guests.length-running-stopped)+' other states');
  }
  if (view === 'storage') {
    const active=c.storage.filter(s=>s.status==='available');
    const measured=active.filter(s=>s.maxdisk && s.disk!=null)
      .sort((a,b)=>b.disk/b.maxdisk-a.disk/a.maxdisk);
    const fullest=measured[0];
    return label + gauges(fraction('Available',active.length,c.storage.length),
      dial('Fullest',fullest?fullest.disk/fullest.maxdisk:null),
      fraction('≥ 85% full',measured.filter(s=>s.disk/s.maxdisk>=.85).length,measured.length))+
      (fullest?footer(text(fullest.storage)+' · '+(fullest.shared?'Shared':text(fullest.node)),
        size(fullest.maxdisk-fullest.disk)+' free'):footer('No capacity readings',''));
  }
  if (view === 'tasks') {
    const rows=c.jobs;
    const completed=rows.filter(j=>j.result==='Completed').length;
    const running=rows.filter(j=>!j.done).length;
    return '<header><strong>Recent tasks</strong><small>From this Pi</small></header>'+
      gauges(fraction('Active',running,rows.length),fraction('Complete',completed,rows.length),
        fraction('Review',rows.length-completed-running,rows.length))+
      (rows.length?footer(text(rows[0].action)+' · '+text(rows[0].vmid),text(rows[0].result)):
        footer('No tasks since startup',''));
  }
  const pinned = String(config.node || '').trim();
  const target = pinned || config.selectedNode;
  const n = target ? c.nodes.find(n=>n.node===target) : c.nodes[0];
  const title = pinned ? `<strong>${text(pinned)}</strong>` :
    `<select aria-label="Node" id="node">${!n?'<option value="">Select node</option>':''}${options(c.nodes.map(x=>[x.node,x.node]),n?.node)}</select>`;
  if (!n) return `<header>${title}</header><small>Node unavailable. Check widget settings.</small>`;
  const up = n.status==='online';
  return `<header>${title}${status(n.status)}<small>${age(n.uptime)}</small></header>` +
    gauges(dial('CPU',up?n.cpu:null),dial('RAM',up?ratio(n.mem,n.maxmem):null),
           dial('Root',up?ratio(n.disk,n.maxdisk):null)) +
    (up ? footer('RAM '+capacity(n.mem,n.maxmem),'Root '+capacity(n.disk,n.maxdisk)) : footer('No live readings',''));
}

function inventory(c) {
  const tabs = ['Nodes','Guests','Storage'];
  const header = `<nav>${tabs.map(t=>`<button data-tab="${t}" aria-pressed="${tab===t}">${t}</button>`).join('')}
    <strong>${text(c.name)}</strong>`;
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
  const c = sources[0];
  const scroll = main.querySelector('section')?.scrollTop || 0;
  if (!c) main.textContent = 'Connect in Dashboard Settings → Proxmox VE.';
  else if (view==='inventory') main.innerHTML = inventory(c);
  else if (c.error) main.textContent = c.name+' · '+c.error;
  else main.innerHTML = widget(c);
  const section = main.querySelector('section');
  if (section) section.scrollTop = scroll;
}
main.onclick = e => { if(e.target.dataset.tab){tab=e.target.dataset.tab; render();} };
main.onchange = e => {
  if(e.target.id==='node') {
    config = {...config,selectedNode:e.target.value};
    parent.postMessage({type:'SAVE_WIDGET_CONFIG',instanceId:query.get('instance'),config},location.origin);
  }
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
const notice = document.createElement('small');
notice.setAttribute('role','status');
notice.className='connection-notice';
notice.hidden=true;
document.body.appendChild(notice);
let failures=0;
async function refresh(){
  let data;
  try {
    const res=await fetch('/api/plugins/pve/'+(view==='tasks'?'operations':'status'),{headers:{'X-HomelabOS':'console'},signal:AbortSignal.timeout(4500)});
    if (res.status===403 || res.status===401) {
      sources=[]; last=''; failures=0; notice.hidden=true;
      main.textContent='View on kiosk or via local SSH tunnel.';
      return;
    }
    if (!res.ok) throw new Error(String(res.status));
    data=await res.text();
    const response=JSON.parse(data);
    const next=view==='tasks'?response.clusters.map(c=>({...c,jobs:response.jobs})):response;
    if (!Array.isArray(next)) throw new Error('Invalid snapshot');
    sources=next;
  } catch {
    failures++;
    if (failures>=2) {
      if (!last) main.textContent='Unable to reach core';
      else {
        notice.textContent='Stale data · reconnecting…';
        notice.hidden=false;
      }
    }
    return;
  } finally {setTimeout(refresh,failures===1 ? 1000 : 5000);}
  failures=0;
  notice.hidden=!sources[0]?.stale;
  if (!notice.hidden) notice.textContent='Stale data · '+sources[0].stale;
  if (data!==last) { last=data; render(); }
}
refresh();
