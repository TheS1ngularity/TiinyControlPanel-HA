/* Models → Convert a model: from a link or a few words to a model on your Tiiny, the easiest way there is for it
   (tiinyui/convert/). Tiiny's store, the Tiiny's own import, or Tiiny's converter on this computer. */
'use strict';

const KIND_WORDS = {chat: ['chat', 'Chat model'], sees: ['eye', 'Sees pictures'], speech: ['mic', 'Speech to text']};
const MARKS = {have: ['On your Tiiny', 'ok', 'check'], store: ['In Tiiny’s store', 'ok', 'box'], works: ['Works', 'ok', 'check'], untried: ['Not tried at this size', 'accent', 'spark'],
  locked: ['Locked', 'warn', 'key'], no: ['Doesn’t work', '', 'x']};
const plural = (n, one, many = one + 's') => `${fmtFull(n)} ${n === 1 ? one : many}`;
const aboutTime = s => (s < 60 ? 'less than a minute' : s < 5400 ? `about ${plural(Math.round(s / 60), 'minute')}` : `about ${plural(Math.round(s / 3600), 'hour')}`);
const tiinyMemory = mb => (mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${mb} MB`);   // counted as on the dashboard
const gigabytes = n => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(n / 1e6))} MB`);
const outLink = (href, label) => h('a', {href, target: '_blank', rel: 'noopener noreferrer'}, label);

/* The conversion that's running, wherever you are in the panel: it's followed from any page, and you're told when it ends. */
const Converting = {
  job: null, last: null, stop: null,
  follow(job) {   // the job, or only its number
    const id = job.id || job;
    if (this.job?.id === id && this.stop) return;
    this.stop?.abort();
    const ctl = this.stop = new AbortController();
    this.job = job.id ? job : {id, status: 'running'};
    followJob(id, j => { this.job = j; emit('converting'); }, {signal: ctl.signal}).then(j => {
      if (this.stop !== ctl || !j) return;
      this.stop = null;
      this.job = null;
      this.last = j;
      const name = j.meta?.title || 'The model', seen = !!document.querySelector('#cv-what')?.offsetParent;   // looking at it right now: the page itself says so
      if (j.status === 'done' && !j.meta?.kit) {
        const there = !!j.result?.model;
        if (!seen) toast(there ? `${name} is on your Tiiny` : `${name} is converted`, 'ok', {detail: there ? 'Load it on the Models page to use it.' : 'The finished file is under Model files.'});
        notify(there ? `${name} is on your Tiiny` : `${name} is converted`, there ? 'Load it to use it.' : '');
      } else if (j.status === 'failed') {
        if (!seen || j.meta?.kit) toast(`${name}: ${j.meta?.kit ? 'the set-up stopped' : 'it stopped'}`, 'err', {detail: j.error});
        notify(`${name} stopped`, j.error || '');
      }
      refreshModels();
      emit('converting');
    });
    emit('converting');
  },
};

function viewConvert(root, ctx) {
  const limited = !!S.health?.remote;
  let st = null, stError = '', busy = false, turn = 0;
  let found = null;        // the answer to the last look: {card} or {search, results}
  let showNo = false;
  const gone = new AbortController();
  ctx.onCleanup(() => gone.abort());
  const say = h('p', {class: 'only-read', role: 'status', 'aria-live': 'polite'});   // for screen readers: what just happened, in a sentence
  const tell = text => { say.textContent = ''; setTimeout(() => { say.textContent = text; }, 60); };

  // ---- the field
  const input = h('input', {class: 'input', type: 'search', id: 'cv-what', placeholder: 'A link, a name, or “norwegian speech”', autocomplete: 'off', spellcheck: 'false', enterkeyhint: 'search', maxlength: 500});
  const go_ = btn('Look it up', null, {kind: 'primary', icon: 'search', type: 'submit'});
  const form = h('form', {class: 'cv-form', role: 'search'}, h('label', {for: 'cv-what'}, 'A link from Hugging Face, or what you’re looking for'), h('div', {class: 'row'}, input, go_));
  form.addEventListener('submit', e => { e.preventDefault(); look(input.value); });
  const answer = h('div', {class: 'stack'});
  const progress = h('div', {class: 'stack', hidden: true});
  const rest = h('div', {class: 'stack'});
  root.append(say, progress, card({title: 'Which model?', icon: 'download', sub: 'The panel finds the easiest way to get it onto your Tiiny. Nothing is downloaded before you say so.'}, h('div', {class: 'stack'}, form, answer)), rest);

  async function look(text, {focus = true} = {}) {
    text = String(text || '').trim();
    if (!text) { input.focus(); return; }
    const mine = ++turn;     // asked again before the answer came: only the newest one counts
    busy = true;
    input.value = text;
    clear(answer).append(loadingBlock(/[/]/.test(text) ? 'Looking at this model…' : 'Searching…'));
    tell('Looking it up');
    let got;
    try { got = await api('/api/import/check', {method: 'POST', body: {text}}); }
    catch (e) { got = {error: e.message}; }
    if (mine !== turn || !ctx.alive()) return;
    busy = false;
    found = got;
    showNo = false;
    renderAnswer();
    if (focus) answer.querySelector('[tabindex="-1"]')?.focus({preventScroll: false});
  }

  function renderAnswer() {
    clear(answer);
    if (!found) { append(answer, starters() || []); return; }
    if (found.error) {
      append(answer, [h('div', {class: 'banner warn', tabindex: '-1'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'That didn’t work'), h('span', {class: 'small'}, found.error))), h('div', {}, back())]);
      tell(found.error);
      return;
    }
    if (found.results) { append(answer, results(found)); return; }
    const box = modelBox(found.card);
    append(answer, [box]);
    (box.querySelector('.cv-go') || answer.appendChild(h('div'))).append(back());
  }
  const back = () => btn('Start over', () => { turn++; busy = false; found = null; input.value = ''; renderAnswer(); input.focus(); }, {kind: 'ghost', icon: 'rotate'});

  function starters() {
    const list = st?.starters || [];
    if (!list.length) return null;
    return [h('h3', {class: 'cv-h'}, 'Good ones to start with'), h('p', {class: 'muted small'}, 'Each of these was converted and tried on a real Tiiny.'),
      h('ul', {class: 'cv-grid'}, list.map(m => h('li', {class: 'cv-pick'}, h('div', {class: 'row'}, icon(KIND_WORDS[m.kind]?.[0] || 'box'), h('strong', {}, m.title)),
        h('p', {class: 'small muted'}, m.text), btn('Choose', () => look(m.repo), {small: true, title: `Choose ${m.title}`}))))];
  }

  function results(r) {
    const good = r.results.filter(x => x.mark !== 'no'), bad = r.results.filter(x => x.mark === 'no');
    const row = m => h('li', {class: 'cv-hit'}, h('div', {class: 'cv-hit-main'}, h('div', {class: 'row wrap gap-sm'}, h('strong', {}, m.title), badge(MARKS[m.mark][0], MARKS[m.mark][1], MARKS[m.mark][2]), m.mark !== 'no' && KIND_WORDS[m.kind] ? badge(KIND_WORDS[m.kind][1], '', KIND_WORDS[m.kind][0]) : null, m.params ? badge(m.params) : null),
      h('div', {class: 'small muted'}, [m.repo, m.downloads ? `${fmtCount(m.downloads)} downloads` : '', m.mark === 'no' || m.mark === 'locked' || m.mark === 'store' ? m.why : ''].filter(Boolean).join(' · '))),
    btn(m.mark === 'no' ? 'Why?' : 'Choose', () => look(m.repo), {small: true, kind: m.mark === 'no' ? 'ghost' : '', title: `${m.mark === 'no' ? 'Why not' : 'Choose'} ${m.repo}`}));
    const head = good.length ? `${plural(good.length, 'model')} you can use` : r.results.length ? `Nothing for “${r.search}” that can be used` : `Nothing found for “${r.search}”`;
    tell(head);
    return [h('h3', {class: 'cv-h', tabindex: '-1'}, head),
      !r.results.length ? h('p', {class: 'muted small'}, 'Try fewer or other words, or paste the link of the model’s page.') : r.also ? h('p', {class: 'muted small'}, `This includes ${r.also}.`) : null,
      good.some(m => m.mark !== 'have' && m.mark !== 'store') ? h('p', {class: 'muted small'}, 'Anybody can publish on Hugging Face. Prefer makers you know, or models that many people use.') : null,
      good.length ? h('ul', {class: 'cv-hits'}, good.map(row)) : r.results.length ? h('p', {class: 'muted small'}, `Converting works for ${st?.works || 'some kinds of'} models so far, in their original form.`) : null,
      bad.length ? h('details', {class: 'fold', open: !good.length || showNo, ontoggle: e => { showNo = e.target.open; }}, h('summary', {}, icon('chevron', 'chev'), h('span', {}, `${plural(bad.length, 'model')} that can’t be used`)), h('div', {class: 'fold-body'}, h('ul', {class: 'cv-hits'}, bad.map(row)))) : null,
      h('div', {}, back())];
  }

  // ---- one model: what it is, and the way that's the easiest for it
  function modelBox(c) {
    const kind = KIND_WORDS[c.here?.kind];
    const box = h('div', {class: 'cv-model stack'});
    append(box, [h('div', {class: 'stack-sm'},
      h('h3', {class: 'cv-name', tabindex: '-1'}, c.title), h('div', {class: 'row wrap gap-sm'}, kind ? badge(kind[1], '', kind[0]) : null, c.params ? badge(c.params) : null,
        c.url ? h('span', {class: 'small muted'}, outLink(c.url, c.repo), c.downloads ? ` · ${fmtCount(c.downloads)} downloads` : '', c.updated ? ` · changed ${fmtAgo(c.updated)}` : '') : h('span', {class: 'small muted mono'}, c.folder || ''))),
    ways(c)]);
    return box;
  }
  const verdict = (cls, ic, title, text, ...more) => { tell(`${title} ${text || ''}`); return h('div', {class: `banner ${cls}`}, icon(ic), h('div', {class: 'text'}, h('strong', {}, title), text ? h('span', {class: 'small'}, text) : null, more)); };
  const inStead = i => (i?.repo ? h('div', {class: 'row wrap'}, btn(`Look at ${i.repo}`, () => look(i.repo), {icon: 'search'}), h('span', {class: 'small muted'}, i.why || '')) : null);

  // "Can't the Tiiny do it, then?" The panel asked it: say so, when it's a clear no.
  const norTiiny = c => (/UNSUPPORTED/.test(c.tiiny?.code || '') ? ' Your Tiiny can’t convert it by itself either.' : '');

  function ways(c) {
    const here = c.here, other = here?.ok && !here.why && !limited ? h('details', {class: 'fold'}, h('summary', {}, icon('chevron', 'chev'), h('span', {}, `Convert it on ${hereName()} instead`)), h('div', {class: 'fold-body'}, hereForm(c))) : null;
    if (c.way === 'have') {
      return [verdict('ok', 'check', 'You have this one already.', `It’s on your Tiiny as ${c.have}.`), h('div', {class: 'row wrap'}, useIt(c.have)), other];
    }
    if (c.way === 'store') {
      return [verdict('ok', 'box', 'Tiiny’s store has it ready-made.', 'That’s the easiest way: your Tiiny downloads it by itself.'),
        h('div', {class: 'row wrap'}, btn('Get it from the store', async () => { if (!S.storeById.has(c.store.id)) await refreshStore(); await downloadModel(c.store.id); }, {kind: 'primary', icon: 'download'})), other];
    }
    if (c.way === 'tiiny') {
      return [verdict('ok', 'check', 'Your Tiiny can convert this one by itself.', 'It downloads the model and converts it. This computer has nothing to do, and you can close this page.', c.tiiny.room ? null : h('span', {class: 'small'}, ' There isn’t enough free space on your Tiiny for it, though.')),
        h('div', {class: 'row wrap'}, btn('Let my Tiiny do it', () => importOnTiiny(c), {kind: 'primary', icon: 'download', disabled: !c.tiiny.room})), other];
    }
    if (c.way === 'base') {
      const b = c.tiiny.needs;
      return [verdict('info', 'info', 'Your Tiiny can convert it, once it has the model it’s based on.', `It needs ${b.name} from the store first. Get that one, then look this one up again.`),
        h('div', {class: 'row wrap'}, btn(`Get ${b.name}`, async () => { if (!S.storeById.has(b.id)) await refreshStore(); await downloadModel(b.id); }, {kind: 'primary', icon: 'download'}))];
    }
    if (c.way === 'here') return hereForm(c, true);
    if (c.way === 'locked') return limited ? [verdict('warn', 'key', 'This model is locked.', 'Its makers want you to agree to their terms first. Do that on the computer running the panel.')] : lockedForm(c);
    if (c.way === 'problem') return [verdict('warn', 'alert', c.kind === 'missing' ? 'This model can’t be found.' : c.kind === 'locked' ? 'This model stays locked.' : 'Hugging Face couldn’t be asked.', c.problem),
      c.kind === 'token' || c.kind === 'locked' ? (limited ? null : tokenForm(c)) : c.kind === 'missing' ? null : h('div', {}, btn('Try again', () => look(c.repo), {icon: 'refresh'}))];
    return [verdict('warn', 'x', 'This one can’t be converted.', (here?.why || '') + (here?.instead ? '' : norTiiny(c))), here?.instead ? inStead(here.instead) : null, similar(c)];
  }

  // others that do the same, when this one can't be used
  function similar(c) {
    if (!c.similar?.length) return null;
    return h('div', {class: 'stack-sm'}, h('h4', {class: 'cv-h'}, 'These do the same kind of work'),
      h('ul', {class: 'cv-hits'}, c.similar.map(m => h('li', {class: 'cv-hit'}, h('div', {class: 'cv-hit-main'}, h('div', {class: 'row wrap gap-sm'}, h('strong', {}, m.title), badge(MARKS[m.mark][0], MARKS[m.mark][1], MARKS[m.mark][2]), m.params ? badge(m.params) : null),
        h('div', {class: 'small muted'}, [m.repo, m.npu ? `${m.npu}% of your Tiiny’s memory` : ''].filter(Boolean).join(' · '))),
      btn('Choose', () => look(m.repo), {small: true, title: `Choose ${m.repo}`})))));
  }

  function useIt(id) {
    const m = S.modelsById.get(id), out = [];
    if (S.running.has(id)) {
      if (m && TYPES.chat(m)) out.push(btn('Open a chat', () => { ChatUI.preset = id; go('chat'); }, {kind: 'primary', icon: 'chat'}));
    } else out.push(btn('Load it now', async () => { if (!S.modelsById.has(id)) await refreshModels(); await loadModel(id); }, {kind: 'primary', icon: 'play'}));
    if (m && TYPES.asr?.(m)) out.push(btn('Try it with a recording', () => { sessionStorage.setItem('tiiny.pgTab', 'asr'); go('playground'); }, {icon: 'mic', kind: S.running.has(id) ? 'primary' : ''}));
    return out;
  }

  // ---- converting on this computer
  function hereForm(c, main = false) {
    const j = c.here;
    if (!j.ok) return [verdict('warn', 'x', 'This one can’t be converted.', j.why), inStead(j.instead)];
    if (j.why) return [verdict('warn', 'monitor', `It can be converted, but not on ${hereName()}.`, `${j.why}${norTiiny(c)} Somebody else can convert it and give you the file: add it under Model files below.`), similar(c)];
    if (limited) return [verdict('info', 'monitor', 'This one is converted on the computer running the panel.', 'Do it there, or on a device with full access: it needs that computer’s disk and memory.')];
    let pick = j.options.find(o => o.bits === j.best) || j.options[0];
    const facts = h('div'), start = btn('Convert it', () => begin(), {kind: 'primary', icon: 'play'}), note = h('p', {class: 'small muted'});
    const name = h('input', {class: 'input mono', id: 'cv-name', value: j.name, maxlength: 200, spellcheck: 'false'});
    const title = h('input', {class: 'input', id: 'cv-title', value: c.title, maxlength: 80});
    const version = h('input', {class: 'input', id: 'cv-version', type: 'date', value: new Date().toLocaleDateString('sv')});
    const save = h('input', {type: 'checkbox', id: 'cv-save'}), keep = h('input', {type: 'checkbox', id: 'cv-keep'}), only = h('input', {type: 'checkbox', id: 'cv-only', onchange: () => { save.checked = save.checked || only.checked; save.disabled = only.checked; draw(); }});
    const kit = st?.kit || {}, stuck = h('div', {class: 'banner warn', hidden: true}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'It can’t be sent to your Tiiny yet.'), h('span', {class: 'small'}, `${j.cant_send} Or choose “Only make the file” under More options.`)));
    function draw() {
      const t = pick.seconds, room = pick.room, all = Object.entries(t).filter(([k]) => k !== 'send' || !only.checked).reduce((a, [, s]) => a + s, 0);
      const mins = n => (n < 60 ? 'under 1 min' : n < 5400 ? `${Math.round(n / 60)} min` : `${(n / 3600).toFixed(1)} h`);
      const part = [t.kit && ['set-up', t.kit], t.download && ['download', t.download], ['converting', t.convert], !only.checked && ['sending', t.send]].filter(Boolean).map(([what, n]) => `${what} ${mins(n)}`).join(', ');
      const enough = room.memory_ok && room.disk_ok;
      const memory = room.memory_ok ? '' : !room.memory_ever ? `This needs about ${gigabytes(room.memory)} of memory, more than ${hereName()} has (${gigabytes(room.memory_total)}). It will probably be stopped.` : `This needs about ${gigabytes(room.memory)} of memory, and ${gigabytes(room.memory_free)} are free right now. Close other programs first.`;
      const disk = room.disk_ok ? '' : `This needs ${gigabytes(room.disk)} of disk space for a while, and ${gigabytes(room.disk_free)} are free.`;
      clear(facts).append(kvList([
        ['On your Tiiny', `${tiinyMemory(pick.npu_mb)} of its memory while it’s loaded (${pick.npu}%)`],
        ['Takes', h('span', {}, `${j.guessed ? 'Roughly ' : ''}${j.guessed ? aboutTime(all).replace('about ', '') : aboutTime(all)}`, h('small', {class: 'muted'}, ` (${part})`), !only.checked && pick.cable && t.send > 300 ? h('div', {class: 'small'}, `Sending is the slow part here. With your Tiiny on the USB cable it takes ${aboutTime(pick.cable)}.`) : null)],
        ['This computer', enough ? h('span', {}, 'Enough memory and disk space', h('small', {class: 'muted'}, ` (about ${gigabytes(room.memory)} of memory, ${gigabytes(room.disk)} on the disk for a while)`)) : h('span', {class: 'cv-warn'}, icon('alert'), ' ', [memory, disk].filter(Boolean).join(' '))],
        ['Good to know', j.notes?.length ? h('span', {}, j.notes.join(' ')) : null],
        ['Licence', c.license?.id || c.license?.name ? (c.license.link ? outLink(c.license.link, c.license.name || c.license.id) : c.license.name || c.license.id) : null],
      ]));
      start.lastChild.textContent = kit.ready ? 'Convert it' : 'Set up the converter and convert it';
      start.disabled = !room.disk_ok || !!Converting.job || (!!j.cant_send && !only.checked);
      stuck.hidden = !j.cant_send || only.checked;
      note.textContent = Converting.job ? 'Another one is being converted right now. One at a time: it takes much of this computer.'
        : kit.ready ? 'It goes on when you close this page.' : `The first time, the panel also sets up Tiiny’s own converter: ${gigabytes(kit.download || 0)} to download, ${gigabytes(kit.disk || 0)} on the disk. It goes into the panel’s own folder, nothing is installed in the system, and you can remove it again below.`;
    }
    async function begin() {
      const body = {repo: c.repo, sha: c.sha, folder: c.folder, bits: pick.bits, name: name.value.trim(), title: title.value.trim(), version: version.value.replaceAll('-', ''), save: save.checked, keep: keep.checked, send: !only.checked};
      const job = await api('/api/convert/start', {method: 'POST', body});
      Converting.last = null;
      found = null; input.value = '';
      Converting.follow(job);
      renderAnswer();
      await load();
      progress.querySelector('[tabindex="-1"]')?.focus();
    }
    const quality = j.options.length > 1 ? h('fieldset', {class: 'cv-set'}, h('legend', {}, 'Quality'), j.options.map(o => h('label', {class: 'check'},
      h('input', {type: 'radio', name: 'cv-bits', value: o.bits, checked: o === pick, onchange: () => { pick = o; draw(); }}),
      h('span', {}, o.bits === 8 ? '8 bits: closest to the original' : '4 bits: smaller and faster, but it makes more mistakes', o.bits === j.best ? h('small', {class: 'muted'}, 'Recommended for this model') : null)))) : null;
    const field = (el, label, hint) => h('div', {class: 'field'}, h('label', {for: el.id}, label), el, hint ? h('small', {class: 'hint'}, hint) : null);
    const check = (el, label, hint) => h('label', {class: 'check', for: el.id}, el, h('span', {}, label, hint ? h('small', {class: 'muted'}, hint) : null));
    draw();
    const sure = j.tried === 'size' ? 'This kind and size was tried on a real Tiiny.' : `${j.family} models were tried on a real Tiiny, this size not yet. It should work; if it doesn’t, nothing on your Tiiny is changed by it.`;
    return [verdict('ok', 'check', `${main && onServer() ? 'The server' : main ? 'This computer' : hereName()[0].toUpperCase() + hereName().slice(1)} can convert it.`, sure), facts,
      h('details', {class: 'fold'}, h('summary', {}, icon('chevron', 'chev'), h('span', {}, 'More options')), h('div', {class: 'fold-body stack'}, quality,
        field(title, 'Name in the list'), field(name, 'ID', 'What apps call it by: an owner and a name, with a slash between them.'), field(version, 'Version'),
        check(save, 'Keep the finished file', 'So you can add it to another Tiiny, or again later.'), check(keep, 'Keep the downloaded model', 'For converting it again with another quality.'), check(only, 'Only make the file', 'It isn’t sent to your Tiiny.'))),
      stuck, h('div', {class: 'row wrap cv-go'}, start), note];
  }

  function lockedForm(c) {
    return [verdict('warn', 'key', 'This model is locked.', 'Its makers want you to agree to their terms before you download it. That takes two steps, once:'), tokenForm(c)];
  }
  function tokenForm(c) {
    const key = h('input', {class: 'input', type: 'password', id: 'cv-token', placeholder: 'hf_…', autocomplete: 'off', spellcheck: 'false'});
    const f = h('form', {class: 'row wrap'}, key, btn('Save and look again', null, {kind: 'primary', type: 'submit'}));
    f.addEventListener('submit', async e => {
      e.preventDefault();
      if (!key.value.trim()) { key.focus(); return; }
      try { await api('/api/convert/token', {method: 'POST', body: {token: key.value.trim()}}); key.value = ''; await load(); await look(c.repo); }
      catch (err) { toast(err.message, 'err'); }
    });
    return h('ol', {class: 'cv-list'}, h('li', {}, 'Sign in to Hugging Face, open ', outLink(c.url, 'the model’s page'), ' and agree to the terms there.'),
      h('li', {}, 'Make a token of the kind “Read” on ', outLink('https://huggingface.co/settings/tokens', 'your tokens page'), ' and paste it here:', h('div', {class: 'field'}, h('label', {for: 'cv-token', class: 'only-read'}, 'Hugging Face token'), f,
        h('small', {class: 'hint'}, 'It’s kept on this computer, only ever sent to huggingface.co, and not shown again.'))));
  }

  // ---- the Tiiny's own import
  async function importOnTiiny(c) {
    const job = await api('/api/import/start', {method: 'POST', body: {repo: c.repo}});
    const status = h('p', {class: 'small muted', role: 'status'}, 'Your Tiiny is starting…'), bar = progressBar(0, {indeterminate: true, label: `Importing ${c.title}`});
    clear(answer).append(h('div', {class: 'stack'}, h('h3', {class: 'cv-h', tabindex: '-1'}, `Your Tiiny is converting ${c.title}`), bar, status, h('p', {class: 'small muted'}, 'You can close this page: your Tiiny goes on by itself.')));
    answer.querySelector('[tabindex="-1"]').focus();
    const j = await followJob(job.id, x => { if (x.progress !== null) setProgress(bar, x.progress * 100); if (x.message) status.textContent = x.message; }, {signal: gone.signal});
    if (!j) return;
    if (j.status === 'done') { await refreshModels(); toast(`${c.title} is on your Tiiny`, 'ok'); notify(`${c.title} is on your Tiiny`); }
    if (!ctx.alive()) return;
    append(clear(answer), [j.status === 'done' ? verdict('ok', 'check', `${c.title} is on your Tiiny.`, 'Load it to use it.') : verdict('err', 'alert', 'Your Tiiny stopped.', j.error || 'It didn’t say why.'),
      h('div', {class: 'row wrap'}, j.status === 'done' ? useIt(j.result?.model || c.repo) : null, back())]);
  }

  // ---- what's running, and what was stopped
  const runBox = h('div'), doneBox = h('div'), leftBox = h('div', {class: 'stack'});
  let shownRun = null;     // the card of the conversion that runs: made once, then its rows are kept up to date in place
  progress.append(runBox, doneBox, leftBox);
  function renderProgress() {
    const job = Converting.job, last = Converting.last;
    if (!job) { shownRun = null; keepFocus(runBox, () => clear(runBox)); }
    else {
      if (shownRun?.id !== job.id || shownRun.title !== job.title) { shownRun = runCard(job); clear(runBox).append(shownRun.el); }
      shownRun.update(job);
    }
    redraw(doneBox, el => append(el, [!job && last?.status === 'done' ? finished(last) : null]));
    redraw(leftBox, el => append(el, (st?.runs || []).filter(r => !job || r.job !== job.id).map(unfinished)));
    for (const x of [runBox, doneBox, leftBox]) x.hidden = !x.childNodes.length;
    progress.hidden = runBox.hidden && doneBox.hidden && leftBox.hidden;
  }
  function finished(job) {
    const model = job.result?.model, name = job.meta?.title;
    return h('div', {class: 'banner ok', tabindex: '-1'}, icon('check'), h('div', {class: 'text'}, h('strong', {}, job.meta?.kit ? 'The converter is ready.' : model ? `${name} is on your Tiiny.` : `${name} is converted.`),
      h('span', {class: 'small'}, job.meta?.kit ? 'Choose a model to convert.' : !model ? 'The finished file is under Model files.' : S.running.has(model) ? 'It’s loaded and ready.' : 'Load it to use it. You also find it under “On this device”.')),
    h('div', {class: 'row wrap'}, model ? useIt(model) : null, btn('OK', () => { Converting.last = null; renderProgress(); input.focus(); }, {kind: 'ghost', small: true})));
  }
  const WORDS = {done: 'done', now: 'running', todo: 'waiting', failed: 'stopped'};
  function runCard(job) {
    const left = h('span'), list = h('ol', {class: 'cv-steps'}), plain = h('div', {class: 'stack-sm'}), rows = new Map(), run = job.meta?.run;
    let now = '';
    const box = h('div', {class: 'log-box', tabindex: '0', role: 'region', 'aria-label': 'Log'});
    const log = run ? h('details', {class: 'fold', ontoggle: () => readLog(true)}, h('summary', {}, icon('chevron', 'chev'), h('span', {}, 'What it’s doing exactly')), h('div', {class: 'fold-body'}, box)) : null;
    async function readLog(first) {
      if (!log.open || !log.isConnected) return;
      const down = first || box.scrollTop + box.clientHeight > box.scrollHeight - 40;
      try { box.textContent = await logText(run); } catch { /* next time */ }
      if (down) box.scrollTop = box.scrollHeight;
      if (Converting.job?.id === job.id) setTimeout(readLog, 2500);
    }
    function row(x) {
      const time = h('span', {class: 'small muted'}), bar = progressBar(x.share * 100, {label: x.title}), text = h('span', {class: 'small muted'});
      return {state: x.state, time, bar, text, el: h('li', {class: `cv-step ${x.state}`, 'aria-current': x.state === 'now' ? 'step' : undefined},
        h('span', {class: 'cv-dot', 'aria-hidden': 'true'}, x.state === 'done' ? icon('check') : x.state === 'failed' ? icon('x') : x.state === 'now' ? h('span', {class: 'spinner'}) : null),
        h('div', {class: 'cv-step-main'}, h('div', {class: 'row'}, h('strong', {class: 'spacer'}, x.title, h('span', {class: 'only-read'}, `, ${WORDS[x.state]}`)), x.state === 'now' ? time : null), x.state === 'now' ? bar : null, text))};
    }
    const halt = btn('Stop', () => stop(job), {small: true, kind: 'ghost', icon: 'stop'});
    const el = card({title: job.title || 'Converting', icon: 'cpu', sub: left, actions: [halt]}, h('div', {class: 'stack'}, list, plain, log));
    el.querySelector('h2').tabIndex = -1;
    return {id: job.id, title: job.title, el, update(j) {
      const steps = j.live?.steps || [], total = j.live?.left;
      for (const x of steps) {
        let r = rows.get(x.key);
        if (!r || r.state !== x.state) { const old = r; r = row(x); rows.set(x.key, r); if (old) old.el.replaceWith(r.el); else list.append(r.el); }
        setProgress(r.bar, x.share * 100);
        r.time.textContent = x.left != null ? `${aboutTime(x.left)} left` : '';
        r.text.textContent = x.text || '';
        r.text.hidden = !x.text;
        if (x.state === 'now' && x.key !== now) { now = x.key; tell(`${x.title}. ${total ? `${aboutTime(total)} left in all.` : ''}`); }
      }
      halt.disabled = j.live?.stop === false;
      halt.title = halt.disabled ? 'Your Tiiny is adding it already. That can’t be stopped.' : '';
      const time = total ? aboutTime(total) : '';
      left.textContent = `${time ? `${time[0].toUpperCase()}${time.slice(1)} left. ` : ''}You can close this page; it goes on.`;
      list.hidden = !steps.length;
      if (!steps.length) redraw(plain, e => append(e, [progressBar((j.progress || 0) * 100, {label: j.title || 'Converting', indeterminate: j.progress == null}), h('p', {class: 'small muted'}, j.message || 'Starting…')]));
      else clear(plain);
    }};
  }
  async function stop(job) {
    const ok = await confirmDialog({title: `Stop ${job.title ? job.title[0].toLowerCase() + job.title.slice(1) : 'this'}?`, message: 'What’s done so far is kept, so you can go on later from there.', confirmLabel: 'Stop'});
    if (ok) await api(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, {method: 'POST', body: {}});
  }
  function unfinished(r) {
    const step = {kit: 'while the converter was set up', download: 'while it was downloading', convert: 'while it was converted', send: 'while it was sent to your Tiiny'}[r.step] || '';
    const why = r.reason === 'restart' ? `The panel was closed ${step}.` : r.state === 'failed' ? r.error : `Stopped ${step}.`;
    return h('div', {class: `banner ${r.state === 'failed' ? 'warn' : 'info'}`}, icon(r.state === 'failed' ? 'alert' : 'pause'), h('div', {class: 'text'}, h('strong', {}, `${r.title} isn’t finished`), h('span', {class: 'small'}, why, r.held > 5e6 ? ` It holds ${gigabytes(r.held)} of ${hereName()}’s disk.` : '')),
      h('div', {class: 'row wrap'}, btn('Continue', async () => { const j = await api('/api/convert/continue', {method: 'POST', body: {id: r.id}}); Converting.last = null; Converting.follow(j); await load(); }, {small: true, icon: 'play', kind: 'primary', disabled: !!Converting.job, title: `Continue with ${r.title}`}),
        menuButton([{label: 'Show the log', icon: 'list', fn: () => showLog(r)}, r.repo && {label: 'Look at the model', icon: 'search', fn: () => look(r.repo)},
          {label: 'Give up and free the space', icon: 'trash', danger: true, fn: async () => { if (await confirmDialog({title: `Give up on ${r.title}?`, message: 'What was downloaded and converted for it so far is deleted from this computer.', confirmLabel: 'Delete', danger: true})) { st = await api('/api/convert/forget', {method: 'POST', body: {id: r.id}}); render(); } }}], {title: `More for ${r.title}`})));
  }
  async function logText(id) {
    const r = await fetch(`/api/convert/log/${encodeURIComponent(id)}`, {headers: {'X-Tiiny-Token': TOKEN}});
    if (!r.ok) throw new Error('The log couldn’t be read.');
    return r.text();
  }
  async function showLog(r) {
    const text = await logText(r.id);
    const m = modal({title: `Log: ${r.title}`, size: 'wide', body: h('div', {class: 'log-box', tabindex: '0'}, text || 'Nothing was written down.'),
      actions: [btn('Copy', () => copyText(text, 'Log copied'), {icon: 'copy', kind: 'ghost'}), h('button', {class: 'btn', type: 'button', onclick: () => m.close()}, 'Close')]});
  }

  // ---- model files, and the converter itself
  function filesCard() {
    const files = st?.files || [], choose = h('input', {type: 'file', accept: '.zst', hidden: true, 'aria-hidden': 'true', tabindex: '-1', onchange: () => { const f = choose.files[0]; choose.value = ''; if (f) addFile(f); }});
    const row = f => h('li', {class: 'cv-hit'}, h('div', {class: 'cv-hit-main'}, h('strong', {}, f.title), h('div', {class: 'small muted'}, [gigabytes(f.bytes), f.params, f.npu ? `${f.npu}% of the Tiiny’s memory` : '', `made ${fmtAgo(f.when)}`].filter(Boolean).join(' · '))),
      btn('Save a copy', () => triggerDownload(`/api/convert/files/${encodeURIComponent(f.name)}?token=${encodeURIComponent(TOKEN)}&download=1`, f.name), {small: true, icon: 'download', title: `Save a copy of ${f.title}`}),
      menuButton([{label: 'Send it to my Tiiny', icon: 'send', fn: async () => { const j = await api('/api/convert/files/send', {method: 'POST', body: {name: f.name}}); Converting.last = null; Converting.follow(j); await load(); }},
        {label: 'Delete the file', icon: 'trash', danger: true, fn: async () => { if (await confirmDialog({title: `Delete the file of ${f.title}?`, message: `This frees ${gigabytes(f.bytes)} on ${hereName()}. The model on your Tiiny stays.`, confirmLabel: 'Delete', danger: true})) { st = await api('/api/convert/files/delete', {method: 'POST', body: {name: f.name}}); render(); } }}], {title: `More for ${f.title}`}));
    return card({title: 'Model files', icon: 'file', sub: 'A converted model as one file: for another Tiiny, for a friend, or for later.', actions: [btn('Add a model file…', () => choose.click(), {small: true, icon: 'upload'})]},
      choose, files.length ? h('ul', {class: 'cv-hits'}, files.map(row)) : h('p', {class: 'muted small'}, 'None on this computer yet. To keep one, choose “Keep the finished file” under More options when you convert a model. Files from others end with .tiinymodel.tar.zst.'));
  }

  async function addFile(f) {
    if (!/\.tar\.zst$/.test(f.name)) { toast('That isn’t a model file', 'err', {detail: 'A model file’s name ends with .tiinymodel.tar.zst.'}); return; }
    const status = h('p', {class: 'small muted', role: 'status'}, 'Asking your Tiiny…'), bar = progressBar(0, {label: `Sending ${f.name}`}), body = h('div', {class: 'stack'}, h('p', {}, h('strong', {}, f.name), ` (${gigabytes(f.size)})`), bar, status);
    let id = '', over = false, added = false;
    const cut = new AbortController();
    const cancel = h('button', {class: 'btn ghost', type: 'button', onclick: () => m.close()}, 'Cancel'), yes = h('button', {class: 'btn primary', type: 'button', hidden: true}, 'Add it to my Tiiny');
    const refuse = () => { if (id && !added) api(`/api/convert/incoming/${id}/refuse`, {method: 'POST', body: {}}).catch(() => {}); };
    const m = modal({title: 'Add a model file', body, size: 'wide', actions: [cancel, yes], onClose: () => { over = true; cut.abort(); refuse(); }});
    try {
      const r = await api('/api/convert/incoming', {method: 'POST', body: {name: f.name, size: f.size}});
      id = r.id;
      if (over) { refuse(); return; }   // closed while the Tiiny was asked: its place is free again
      const began = Date.now();
      for (let n = 0; n < r.count && !over; n++) {
        const blob = f.slice(n * r.piece, (n + 1) * r.piece);
        for (let tries = 0; ; tries++) {
          try {
            const res = await fetch(`/api/convert/incoming/${id}/${n}`, {method: 'PUT', headers: {'X-Tiiny-Token': TOKEN, 'Content-Type': 'application/octet-stream'}, body: blob, signal: cut.signal});
            if (res.ok) break;
            const e = await res.json().catch(() => ({}));
            throw Object.assign(new Error(e.error || `HTTP ${res.status}`), {final: res.status === 400});
          } catch (e) {
            if (tries >= 4 || over || e.final) throw e;
            await new Promise(ok => setTimeout(ok, 2000 * (tries + 1)));
          }
        }
        const share = Math.min(1, (n + 1) * r.piece / f.size), left = (Date.now() - began) / 1000 * (1 - share) / share;
        setProgress(bar, share * 100);
        status.textContent = share < 1 ? `Sending it to your Tiiny: ${gigabytes(share * f.size)} of ${gigabytes(f.size)}, ${aboutTime(left)} left. Nothing is added yet.` : 'Your Tiiny is looking at it…';
      }
      if (over) return;
      const said = await api(`/api/convert/incoming/${id}/look`, {method: 'POST', body: {}});
      if (over) return;
      const a = said.about, bad = said.errors.length || said.have;
      append(clear(body), [h('h3', {class: 'cv-name', tabindex: '-1'}, a.title || f.name), a.description ? h('p', {class: 'small muted'}, a.description) : null,
        kvList([['ID', a.model], ['Kind', a.type], ['Size', [a.params, gigabytes(a.bytes)].filter(Boolean).join(', ')], ['On your Tiiny', a.npu ? `${a.npu}% of its memory while it’s loaded` : ''], ['Made from', a.source], ['Licence', a.license], ['Made with', a.made_with], ['Its program', a.program]]),
        said.errors.length ? h('div', {class: 'banner err'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'Your Tiiny doesn’t take this file'), h('span', {class: 'small'}, said.errors.join(' ')))) : null,
        said.have ? h('div', {class: 'banner warn'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'You have a model with this ID already'), h('span', {class: 'small'}, 'Delete that one first if you want this one instead.'))) : null,
        said.warnings.length ? h('p', {class: 'small muted'}, `Your Tiiny notes: ${said.warnings.join(' ')}`) : null,
        bad ? null : h('div', {class: 'banner warn'}, icon('shield'), h('div', {class: 'text'}, h('strong', {}, 'Do you know where this file comes from?'), h('span', {class: 'small'}, 'A model file brings its own program, and that program runs on your Tiiny. What it says about itself above can’t be checked. Add it only if you trust whoever gave it to you.')))]);
      if (bad) { cancel.textContent = 'Close'; return; }
      yes.hidden = false;
      body.querySelector('[tabindex="-1"]').focus();
      yes.onclick = async () => {
        yes.disabled = true; added = true;
        const failed = why => {
          if (over) { toast(`${a.title}: your Tiiny couldn’t add it`, 'err', {detail: why}); return; }   // the dialog is closed already
          clear(body).append(errorBlock(why, {title: 'Your Tiiny couldn’t add it'})); cancel.textContent = 'Close'; yes.hidden = true; cancel.focus();
        };
        let job;
        try { job = await api(`/api/convert/incoming/${id}/add`, {method: 'POST', body: {}}); }
        catch (e) { added = false; failed(e.message); return; }
        append(clear(body), [h('p', {}, 'Your Tiiny is adding it. You can close this; it goes on.'), bar]);
        cancel.textContent = 'Close';
        setProgress(bar, 0);
        const j = await followJob(job.id, x => { if (x.progress !== null) setProgress(bar, x.progress * 100); });
        if (j?.status === 'done') {
          await refreshModels();
          m.close();
          if (ctx.alive()) {   // the same card as after a conversion: with a button to load it
            Converting.last = {...j, meta: {...j.meta, title: a.title}};
            renderProgress();
            doneBox.querySelector('.banner')?.focus();
          } else toast(`${a.title} is on your Tiiny`, 'ok', {detail: 'Load it on the Models page to use it.'});
        }
        else failed(j?.error || 'It didn’t say why.');
      };
    } catch (e) {
      if (!over) { clear(body).append(errorBlock(e.message, {title: 'That didn’t work'})); cancel.textContent = 'Close'; }
    }
  }

  function converterCard() {
    const k = st.kit, held = (k.installed?.bytes || 0) + (st.held.models || 0) + (st.held.server || 0);
    const row = (label, what, ...actions) => h('div', {class: 'cv-row'}, h('div', {}, h('strong', {}, label), h('div', {class: 'small muted'}, what)), h('div', {class: 'row wrap'}, actions));
    return card({title: 'For experts', icon: 'settings', sub: 'The converter, locked models, and models that are on this computer already.'}, h('div', {class: 'cv-rows'},
      k.able ? row('Tiiny’s converter', k.ready ? `Version ${k.converter}, set up ${fmtAgo(k.installed.when)}. With what it keeps for next time it takes ${gigabytes(held)} in the panel’s own folder.` : k.old ? 'This version of the panel comes with a newer one. It’s set up with the next model you convert.' : `Not set up yet: ${gigabytes(k.download)} to download, ${gigabytes(k.disk)} on the disk. That happens with the first model you convert.${k.left > 1e6 ? ` An earlier try left ${gigabytes(k.left)} here.` : ''}${k.tried_here ? '' : ' Nobody has tried it on a computer with this kind of processor yet.'}`,
        k.ready || k.old || k.left > 1e6 ? btn('Remove…', removeKit, {small: true, kind: 'ghost', icon: 'trash', disabled: !!Converting.job}) : null,
        k.ready || k.old ? null : btn('Set it up now', async () => { const j = await api('/api/convert/install', {method: 'POST', body: {}}); Converting.last = null; Converting.follow(j); renderProgress(); }, {small: true, icon: 'download', disabled: !!Converting.job}))
        : row('Tiiny’s converter', k.why),
      k.able ? row('A model in a folder', `Convert one that’s on ${hereName()} already, such as your own fine-tune.`, btn('Choose a folder…', async () => {
        const p = await folderPicker({title: 'The folder with the model (it has a config.json)'});
        if (!p) return;
        const r = await api('/api/convert/folder', {method: 'POST', body: {folder: p}});
        found = r; input.value = ''; renderAnswer(); answer.scrollIntoView({block: 'nearest'}); answer.querySelector('[tabindex="-1"]')?.focus();
      }, {small: true, icon: 'folder'})) : null,
      row('Hugging Face token', st.token ? 'Saved. It’s used for models you have to agree to, and only sent to huggingface.co.' : 'None. You only need one for models whose makers want you to agree to their terms: the panel asks for it then.',
        st.token ? btn('Forget it', async () => { await api('/api/convert/token', {method: 'POST', body: {token: ''}}); await load(); }, {small: true, kind: 'ghost', icon: 'trash'}) : null)));
  }
  async function removeKit() {
    const ok = await confirmDialog({title: 'Remove the converter?', danger: true, confirmLabel: 'Remove', message: h('div', {class: 'stack-sm'}, h('p', {}, 'The converter, the models it downloaded and everything unfinished are deleted from this computer. Finished model files stay, and so does everything on your Tiiny.'), h('p', {class: 'muted small'}, 'It’s set up again by itself with the next model you convert.'))});
    if (ok) { st = await api('/api/convert/remove', {method: 'POST', body: {}}); render(); }
  }

  let shown = '';
  function render() {
    renderProgress();
    if (!found && !busy && !answer.contains(document.activeElement)) renderAnswer();
    if (limited) return;
    const now = JSON.stringify([st?.kit, st?.files, st?.token, st?.held, stError, !!Converting.job]);
    if (now === shown) return;
    shown = now;
    keepFocus(rest, () => append(clear(rest), stError ? [errorBlock(stError, {retry: load})] : st ? [filesCard(), converterCard()] : []));
  }
  async function load() {
    if (limited) { render(); return; }
    try { st = await api('/api/convert'); stError = ''; if (st.job) Converting.follow(st.job); }
    catch (e) { stError = e.message; }
    if (ctx.alive()) render();
  }
  let was = null;
  ctx.on('converting', () => {
    const now = !!Converting.job, last = Converting.last;
    renderProgress();
    if (was && !now && last) tell(last.status === 'done' ? (last.meta?.kit ? 'The converter is ready.' : last.result?.model ? `${last.meta?.title} is on your Tiiny.` : `${last.meta?.title} is converted.`) : last.status === 'failed' ? `It stopped. ${last.error || ''}` : 'Stopped.');
    if (was !== now) { was = now; load(); }
  });
  ctx.on('models', renderProgress);
  ctx.on('running', renderProgress);
  render();
  load();
  const wanted = sessionStorage.getItem('tiiny.convertThis');
  if (wanted) { sessionStorage.removeItem('tiiny.convertThis'); look(wanted); }
}
