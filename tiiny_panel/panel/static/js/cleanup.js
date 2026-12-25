/* System → Disk clean-up: what's left over on your Tiiny's disk, and removing it (tiinyui/cleanup.py). */
'use strict';

const CLEANUP_KINDS = {   // the Tiiny's own four kinds → what they're called here, and what they are
  invalid_downloads: ['Broken downloads', 'Model downloads that failed or broke off.'],
  model_installation_files: ['Installation files', 'Left behind when a model was installed. The model doesn’t need them.'],
  unused_agent_images: ['Unused agent files', 'Agents’ program files that nothing uses any more.'],
  unused_update_files: ['Old update files', 'From TiinyOS updates that are finished.'],
};
const cleanupKind = k => CLEANUP_KINDS[k] || [humanize(k), ''];

function cleanupCard(ctx) {
  const body = h('div', {class: 'stack', 'aria-live': 'polite'}, loadingBlock('Asking your Tiiny…'));
  let st = null, loading = false, shown = '', starting = false;
  const picked = new Map();   // kind → ticked, for the list on show
  let pickedFor = '';

  async function load() {
    if (loading) return;
    loading = true;
    try { st = await api('/api/cleanup'); }
    catch (e) { st = {reachable: false, error: e.message}; }
    finally { loading = false; }
    if (ctx.alive()) render();
  }
  const items = n => `${fmtFull(n)} ${n === 1 ? 'item' : 'items'}`;

  async function look() {
    starting = true; render();
    try { await api('/api/cleanup/scan', {method: 'POST', body: {}}); }
    finally { starting = false; await load(); }
  }
  async function remove(scan, kinds) {
    const bytes = kinds.reduce((a, k) => a + k.bytes, 0);
    const ok = await confirmDialog({title: `Remove ${fmtBytes(bytes)} from your Tiiny?`, danger: true, confirmLabel: 'Remove', message: h('div', {class: 'stack-sm'},
      h('ul', {class: 'cl-list'}, kinds.map(k => h('li', {}, `${cleanupKind(k.kind)[0]}: ${items(k.count)}, ${fmtBytes(k.bytes)}`))),
      h('p', {}, 'This can’t be undone. Installed models, agents and your own data stay.'))});
    if (!ok) return;
    starting = true; render();
    try { await api('/api/cleanup/start', {method: 'POST', body: {scan: scan.id, kinds: kinds.map(k => k.kind)}}); }
    finally { starting = false; await load(); }
  }

  const again = (label = 'Look again') => btn(label, look, {icon: 'search', kind: label === 'Look again' ? 'ghost' : 'primary', disabled: starting});
  function listed(scan) {
    if (pickedFor !== scan.id) { pickedFor = scan.id; picked.clear(); for (const k of scan.kinds) picked.set(k.kind, !k.missing && k.count > 0); }
    const total = h('span', {class: 'small muted'});
    const go = btn('Remove…', () => remove(scan, chosen()), {kind: 'danger', icon: 'trash'});
    const chosen = () => scan.kinds.filter(k => picked.get(k.kind));
    const sum = () => { const c = chosen(); go.disabled = !c.length || starting;
      total.textContent = c.length ? `${items(c.reduce((a, k) => a + k.count, 0))} · ${fmtBytes(c.reduce((a, k) => a + k.bytes, 0))} selected` : 'Nothing selected'; };
    const rows = scan.kinds.map(k => {
      const [name, what] = cleanupKind(k.kind), empty = k.missing || !k.count;
      const box = h('input', {type: 'checkbox', checked: !!picked.get(k.kind), disabled: empty, onchange: () => { picked.set(k.kind, box.checked); sum(); }});
      return h('div', {class: `cl-row ${empty ? 'none' : ''}`.trim()}, h('label', {class: 'check'}, box, h('span', {}, name, what ? h('small', {class: 'muted'}, what) : null)),
        h('span', {class: 'cl-size'}, k.missing ? 'couldn’t be checked' : k.count ? [h('strong', {}, fmtBytes(k.bytes)), h('small', {class: 'muted'}, items(k.count))] : 'nothing'));
    });
    sum();
    return [h('div', {class: 'cl-rows'}, rows), scan.state === 'partial' ? h('p', {class: 'small muted'}, 'Your Tiiny couldn’t check everything this time.') : null,
      h('div', {class: 'row wrap'}, go, again(), h('span', {class: 'spacer'}), total)];
  }
  function done(job) {
    const freed = job.freed == null ? '' : fmtBytes(job.freed), all = job.state === 'succeeded';
    const parts = [`${items(job.removed)} removed`, job.skipped ? `${fmtFull(job.skipped)} skipped because something still uses them` : '', job.failed ? `${fmtFull(job.failed)} couldn’t be removed` : ''].filter(Boolean);
    return [h('div', {class: `banner ${all ? 'ok' : job.state === 'failed' ? 'err' : 'warn'}`}, icon(all ? 'check' : 'alert'), h('div', {class: 'text'},
      h('strong', {}, job.state === 'failed' ? 'The clean-up failed' : freed ? `${freed} freed` : 'Cleaned up'), h('span', {class: 'small'}, `${parts.join(', ')}.${job.reasons.length ? ` Your Tiiny’s reason: ${job.reasons.map(humanize).join(', ')}.` : ''}`))),
    h('div', {}, again())];
  }

  function render() {
    if (!st) return;
    const now = JSON.stringify([st, starting, S.state]);
    if (now === shown) return;   // nothing new: keep the focus
    shown = now;
    clear(body);
    const scan = st.scan, job = st.job;
    if (!st.reachable) append(body, [stateNote() || errorBlock(st.error || 'No answer from your Tiiny.', {title: 'Couldn’t ask your Tiiny', retry: load})]);
    else if (!st.supported) append(body, [h('p', {class: 'muted'}, `Your Tiiny can clean up its disk from TiinyOS service ${st.needs} on${st.version ? `; it runs ${st.version} now` : ''}. Updates are in the Firmware card.`)]);
    else if (!st.enabled) append(body, [h('p', {class: 'muted'}, st.why)]);
    else if (job && !job.done) append(body, [h('strong', {}, 'Removing…'), progressBar(job.percent, {label: 'Clean-up'}), h('p', {class: 'small muted'}, `${job.total ? `${fmtFull(job.handled)} of ${fmtFull(job.total)}. ` : ''}You can leave this page.`)]);
    else if (starting || (scan && !scan.done)) append(body, [h('strong', {}, 'Looking for things to clean up…'), progressBar(scan?.percent || 0, {indeterminate: !scan?.percent, label: 'Looking'}), h('p', {class: 'small muted'}, 'Nothing is removed yet.')]);
    else if (job) append(body, done(job));
    else if (scan?.state === 'failed') append(body, [errorBlock('Your Tiiny couldn’t look through its disk.', {retry: look})]);
    else if (scan && !scan.kinds.some(k => k.count)) append(body, [h('div', {class: 'row'}, badge('Nothing to clean up', 'ok', 'check')), h('div', {}, again())]);
    else if (scan) append(body, listed(scan));
    else append(body, [h('p', {class: 'muted small'}, 'Finds what your Tiiny no longer needs: broken downloads, and leftovers from models, agents and updates. You see the list before anything is removed. Installed models, agents and your own data stay.'), h('div', {}, again('Look for leftovers'))]);
  }

  load();
  let last = Date.now();
  ctx.every(1500, () => {
    const busy = (st?.scan && !st.scan.done) || (st?.job && !st.job.done);
    if (busy || Date.now() - last > 30_000) { last = Date.now(); return load(); }
  });
  ctx.on('overview', render);
  const c = card({title: 'Disk clean-up', sub: 'Free space on your Tiiny'}, body);
  c.id = 'cleanup-card';
  return c;
}
