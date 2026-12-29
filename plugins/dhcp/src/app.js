'use strict';
const $ = id => document.getElementById(id);
const form = document.querySelector('form');
const dialog = document.querySelector('dialog');
let state, busy = false, dirty = false, approval;

function message(text,error=false) {
    $('message').textContent = text;
    $('message').classList.toggle('error',error);
}
async function request(path,data) {
    if (location.hostname !== '127.0.0.1') throw Error('Use the local kiosk or an SSH tunnel to the Pi.');
    const res = await fetch('/api/plugins/dhcp/'+path,{
        method:data ? 'POST' : 'GET',cache:'no-store',
        headers:{'X-HomelabOS':'console','Content-Type':'application/json'},
        body:typeof data === 'string' ? data : JSON.stringify(data),
        signal:AbortSignal.timeout(32000)
    });
    const body = await res.json();
    if (!res.ok) throw Error(typeof body.detail === 'string' ? body.detail : 'Unable to reach the DHCP service.');
    return body;
}
function buttons() {
    $('refresh').disabled = busy;
    form.querySelector('fieldset').disabled = busy || !state;
    $('save').disabled = busy || !state || !dirty;
    $('toggle').disabled = busy || !state || (!state.enabled && !state.running && (!state.config || dirty));
}
function capacity() {
    const addr = name => {
        const parts = form.elements[name].value.split('.');
        if (parts.length !== 4 || parts.some(p=>!/^\d{1,3}$/.test(p)||Number(p)>255)) return NaN;
        return parts.reduce((v,p)=>256*v+Number(p),0);
    };
    const n = addr('end')-addr('start')+1;
    $('capacity').textContent = n>0 ? n+(n===1?' address':' addresses') : '';
}
function show(data) {
    state = data;
    const {enabled,running,config,leases} = state;
    $('state').textContent = running ? 'Running' : enabled ? 'Start failed' : 'Stopped';
    $('state').classList.toggle('on',running);
    $('network').textContent = 'eth0 · '+state.network;
    $('summary').textContent = 'DHCPv4 only';
    $('toggle').textContent = running || enabled ? 'Stop DHCP' : 'Start DHCP';
    $('note').textContent = enabled || running ? 'Saving restarts DHCP.' : 'Saving keeps DHCP off.';
    $('save').textContent = enabled || running ? 'Apply changes' : 'Save pool';
    form.reset();
    for (const [k,v] of Object.entries(config || {minutes:60})) form.elements[k].value=v;
    dirty = false;
    capacity();
    $('count').textContent = leases.length.toString();
    const tbody = document.querySelector('tbody');
    tbody.replaceChildren();
    for (const lease of leases) {
        const row = tbody.insertRow();
        const label = row.insertCell();
        label.textContent = lease.host==='*'?'Unnamed device':lease.host;
        const mac = document.createElement('small');
        mac.textContent = lease.mac;
        label.append(mac);
        row.insertCell().textContent = lease.ip;
        row.insertCell().textContent = lease.expires ? Math.max(0,Math.ceil((lease.expires-Date.now()/1000)/60))+' min' : 'Unlimited';
    }
    $('blank').textContent = leases.length ? '' : running ? 'Waiting for the first lease.' :
        'No leases on this Pi. Clients served by another DHCP server are not listed.';
    message(enabled && !running ? 'Server failed to start. Check eth0 and UDP 67.' :
        running ? 'Stop DHCP here before switching to another server.' :
        'Turn off the previous DHCP server and check for conflicting leases before starting.',enabled && !running);
}
async function perform(path,data) {
    if (busy) return;
    busy = true;
    buttons();
    try {
        const result = await request(path,data);
        if (!result.token) {
            show(result);
            if (data?.action==='save') message('Saved on the Pi. DHCP remains off.');
            return;
        }
        approval = result.token;
        const cfg = data.config || state.config;
        const stop = data.action==='stop', start = data.action==='start';
        $('question').textContent = stop ? 'Stop DHCP?' : start ? 'Start DHCP on Ethernet?' : 'Apply changes and restart DHCP?';
        $('warning').textContent = stop ? 'Clients will be unable to renew or obtain a new address from this Pi. This also disables DHCP at boot.' :
            cfg.start+' – '+cfg.end+' · gateway '+cfg.gateway+' · DNS '+cfg.dns+' · '+cfg.minutes+' min. '+
            (start ? 'Confirm the other DHCP server is off and its existing leases do not overlap this pool. This enables DHCP at boot.' :
             'New settings apply on renewal. Clients with old leases may lose connectivity.');
        $('confirm').textContent = stop ? 'Stop DHCP' : start ? 'Enable DHCP' : 'Apply and restart';
        dialog.showModal();
    } catch (e) {
        if (path !== 'prepare') {
            state = null;
            $('state').textContent = 'Unknown';
            $('state').classList.remove('on');
        }
        message(e.message+(path==='confirm'?' Refresh to verify the server state.':''),true);
    } finally { busy = false; buttons(); }
}
function change(action,config) {
    if (state) perform('prepare',{action,config,previous:state.config,enabled:state.enabled});
}
form.oninput = () => { dirty=true; capacity(); buttons(); };
form.onsubmit = e => {
    e.preventDefault();
    const cfg = Object.fromEntries(new FormData(form));
    cfg.minutes = Number(cfg.minutes);
    change('save',cfg);
};
$('confirm').onclick = () => { dialog.close(); perform('confirm',approval); };
$('cancel').onclick = () => dialog.close();
$('toggle').onclick = () => change(state.enabled || state.running ? 'stop':'start');
$('refresh').onclick = () => {
    if (!dirty || confirm('Discard edits and refresh the pool and leases?')) perform('status');
};
perform('status');
