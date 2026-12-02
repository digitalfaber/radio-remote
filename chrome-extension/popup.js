// Mini player nella toolbar: incorpora http://localhost:8765/mini se il servizio risponde.
const BASE = 'http://localhost:8765';
const $ = id => document.getElementById(id);

async function check() {
  $('wait').hidden = false; $('off').hidden = true; $('mini').hidden = true;
  try {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 2500);
    const r = await fetch(BASE + '/api/version', { signal: ctl.signal, cache: 'no-store' });
    clearTimeout(t);
    if (!r.ok) throw new Error(r.status);
    $('mini').addEventListener('load', () => $('mini').focus(), { once: true });   // i tasti arrivano subito al mini player
    $('mini').src = BASE + '/mini?ext=1';
    $('mini').hidden = false;
  } catch {
    $('off').hidden = false;
  } finally {
    $('wait').hidden = true;
  }
}
$('retry').addEventListener('click', check);
check();
