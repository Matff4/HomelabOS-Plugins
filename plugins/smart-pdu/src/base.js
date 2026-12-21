const el = id => document.getElementById(id);
function applyTheme(theme) {
  document.documentElement.classList.toggle('light', theme === 'light');
}
applyTheme(new URLSearchParams(location.search).get('theme'));
addEventListener('message', e => {
  if (e.source === parent && e.data?.type === 'OS_THEME_UPDATE') applyTheme(e.data.theme);
});
async function api(path) {
  const res = await fetch('/api/plugins/smart-pdu/' + path,
    {cache: 'no-store', signal: AbortSignal.timeout(4500)});
  if (!res.ok) throw Error();
  return res.json();
}
