'use strict';
const $=id=>document.getElementById(id);
const backup=document.body.dataset.mode==='backups';
const root=document.documentElement;
const dialog=document.querySelector('dialog');
root.classList.toggle('light',new URLSearchParams(location.search).get('theme')==='light');
window.addEventListener('message',e=>{
  if(e.source===parent && e.origin===location.origin && e.data?.type==='OS_THEME_UPDATE')
    root.classList.toggle('light',e.data.theme==='light');
});
let state,busy=false,ticket,epoch=0;
function message(s){$('notice').textContent=s;}
async function call(route,body){
  const res=await fetch('/api/plugins/pve/'+route,{method:body?'POST':'GET',cache:'no-store',
    headers:{'X-HomelabOS':'console','Content-Type':'application/json'},
    body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(42000)});
  const data=await res.json();
  if(!res.ok)throw Error(typeof data.detail==='string'?data.detail:'Check PVE tasks and refresh.');
  return data;
}
function choices(el,pairs){
  const old=el.value;
  el.replaceChildren(...pairs.map(([label,value])=>new Option(label,value)));
  if([...el.options].some(o=>o.value===old))el.value=old;
}
function describe(g){return (g.type==='lxc'?'LXC ':'VM ')+g.vmid+' · '+(g.name||'Unnamed');}
function updateGuests(){
  choices($('guest'),(state?.guests||[]).filter(g=>g.node===$('nodes').value)
    .map(g=>[describe(g),String(g.vmid)]));
  render();
}
async function render(){
  const stamp=++epoch;
  $('controls').replaceChildren();
  const g=state?.guests?.find(x=>x.vmid===Number($('guest').value) && x.node===$('nodes').value);
  if(!g){$('details').textContent='No visible guests on this node.';return;}
  $('details').textContent=describe(g)+' · '+g.status+' · '+g.node;
  const add=(action,label,storage)=>{
    const el=document.createElement('button'); el.textContent=label;
    el.onclick=()=>prepare(g,action,label,storage?.value);
    $('controls').append(el);
  };
  if(!['running','stopped'].includes(g.status))return;
  if(!backup){
    if(g.status==='running'){add('reboot','Reboot');add('shutdown','Shut down');}
    else add('start','Start');
    return;
  }
  try{
    const stores=await call('targets?node='+encodeURIComponent(g.node));
    if(stamp!==epoch)return;
    if(!stores.length){message('No active backup storage available on this node.');return;}
    const pick=document.createElement('select');pick.setAttribute('aria-label','Backup destination');
    choices(pick,stores.map(t=>[t.id+(t.free==null?'':' · '+(t.free/2**30).toFixed(1)+' GiB free'),t.id]));
    $('controls').append(pick);add('backup','Back up now',pick);
  }catch(e){if(stamp===epoch)message(e.message);}
}
async function prepare(g,action,label,storage){
  if(busy)return;
  busy=true;
  try{
    const {name,node,type,vmid}=g;
    ticket=(await call('prepare',{name,node,type,vmid,action,storage})).ticket;
    $('question').textContent=label+' · '+describe(g)+' on '+node+'?';
    $('warning').textContent=backup?'Snapshot backup to '+storage+'. LXC may pause briefly. No pruning requested.':
      action==='start'?'Start this guest and apply pending configuration.':'Services on this guest will be interrupted. Pending changes may apply.';
    $('confirm').textContent=label;
    dialog.showModal();$('cancel').focus();
  }catch(e){message(e.message);busy=false;}
}
$('cancel').onclick=()=>dialog.close();
dialog.onclose=()=>{if(ticket){ticket=null;busy=false;}};
$('confirm').onclick=async()=>{
  if(!ticket)return;
  const key=ticket;ticket=null;dialog.close();message('Checking guest and submitting…');
  try{await call('execute',{ticket:key});message('Task submitted. Check recent tasks for the result.');}
  catch(e){message(e.message+' Check Proxmox before retrying.');}
  finally{busy=false;await load(false);}
};
let last='';
async function load(force){
  if(busy)return;
  busy=true;
  if(force)message('');
  try{
    const data=await call('operations');
    const c=data.clusters[0];
    const key=JSON.stringify([data.manage,c?.error,c?.stale,c?.nodes?.map(n=>[n.node,n.status]),c?.guests?.map(g=>[g.name,g.vmid,g.node,g.status])]);
    $('jobs').replaceChildren(...(data.jobs.length?data.jobs:[null]).map(j=>{
      const p=document.createElement('p');
      p.textContent=j?new Date(j.started*1000).toLocaleTimeString()+' · '+describe(j)+' · '+j.action+' · '+j.result:'No tasks submitted since plugin startup.';
      return p;
    }));
    if(!force && key===last)return;
    last=key;state=c;++epoch;
    $('stats').textContent=c?.guests?c.guests.filter(g=>g.status==='running').length+' of '+c.guests.length+' guests running':'Proxmox VE';
    if(!data.manage || !c?.nodes || c.stale){
      $('details').textContent=c?.error||c?.stale||(!data.manage?'Enable touchscreen management in PVE settings.':'Waiting for PVE.');
      for(const id of ['controls','nodes','guest'])$(id).replaceChildren();
      return;
    }
    choices($('nodes'),c.nodes.filter(n=>n.status==='online').map(n=>[n.node,n.node]));
    updateGuests();
  }catch(e){last='';message(e.message);$('controls').replaceChildren();}
  finally{busy=false;}
}
$('nodes').onchange=updateGuests;$('guest').onchange=render;$('refresh').onclick=()=>load(true);
load(true);setInterval(()=>load(false),5000);
