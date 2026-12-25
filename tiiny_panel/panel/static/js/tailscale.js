/* Network → Tailscale: reach your Tiiny when you're away from home. tiinyui/tailnet.py asks the Tiiny, tiinyui/route.py
   picks the address the panel uses. Only this computer and devices with full access see this card. */
'use strict';

const TS_LOGIN = 'https://login.tailscale.com/';   // the only place a sign-in link may lead to
const TS_MACHINES = 'https://login.tailscale.com/admin/machines';   // where a network's owner lets new devices in

/* While you're connected over Tailscale, for everything that restarts the Tiiny: it could shut you out. */
function awayWarning(after = 'After a restart') {
  if (S.overview?.conn?.via !== 'tailscale') return null;
  return h('div', {class: 'banner warn small'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'You’re connected over Tailscale'),
    `${after} your Tiiny is locked until someone logs in, and it may not answer over Tailscale before that. You may then have to log in at home.`));
}

/* Says when the panel follows your Tiiny to its Tailscale address, and back. */
let lastVia = '';
function noteRoute(conn) {
  const via = conn?.hold ? '' : conn?.via || '';
  if (lastVia && via && via !== lastVia) {
    if (via === 'tailscale') toast('Reaching your Tiiny over Tailscale', 'info', {detail: 'It doesn’t answer at its usual address.'});
    else toast('Your Tiiny answers at its usual address again', 'info');
  }
  lastVia = via || lastVia;
}

function tailscaleCard(ctx) {
  const body = h('div', {class: 'stack', 'aria-live': 'polite'}, loadingBlock('Asking your Tiiny…'));
  const here = onServer() ? 'the server this panel runs on' : 'this computer';
  let st = null, works = null, loading = false, shown = '', doing = '';   // doing: what was just pressed, until the Tiiny has done it
  let last = 0, tried = 0, quickUntil = 0;

  async function load() {
    if (loading) return;
    loading = true;
    const before = st;
    try { st = await api('/api/tailscale'); }
    catch (e) { st = {reachable: false, error: e.message}; }
    finally { loading = false; last = Date.now(); }
    if (!ctx.alive()) return;
    if (before?.supported && before.signed_in === false && st.signed_in) toast('Your Tiiny is signed in to Tailscale', 'ok');
    if (before?.operation?.active && !st.operation?.active) quickUntil = Date.now() + 12_000;   // just over: what it changed shows in a moment
    render();
    if (st.on && st.known && (Date.now() - tried > 60_000 || works?.here !== st.here)) tryIt();
  }
  async function tryIt() {   // would it work from here? That can take a few seconds, so the card is drawn first
    tried = Date.now();
    try { works = await api('/api/tailscale/reach'); } catch { return; }
    if (ctx.alive()) render();
  }

  /* Over Tailscale the Tiiny wants to hear first that cutting this connection is fine ({confirm: true}). */
  async function act(what, extra = {}) {
    doing = what; render();
    try {
      const r = await api(`/api/tailscale/${what}`, {method: 'POST', body: extra});
      if (r.confirm) {
        if (!(await confirmDialog({title: 'This cuts your own connection', confirmLabel: 'Do it anyway', danger: true, message: cutsYou()}))) return;
        await api(`/api/tailscale/${what}`, {method: 'POST', body: {...extra, confirmed: true}});
      }
    } catch (e) { toast(e.message, 'err'); }
    finally { doing = ''; tried = 0; works = null; quickUntil = Date.now() + 12_000; }
    await load();
    render();   // also puts a switch back that was pressed in vain
  }
  const overTailscale = () => !!st?.over_tailscale || st?.via === 'tailscale';
  const cutsYou = () => h('div', {class: 'banner warn'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'You’re connected over Tailscale right now'),
    h('span', {class: 'small'}, 'This cuts your own connection. You can only turn it on again at home: on the same network as your Tiiny, or over USB-C.')));
  async function ask(what, title, confirmLabel, text) {
    const over = overTailscale();
    const ok = await confirmDialog({title, confirmLabel, danger: true, message: h('div', {class: 'stack-sm'}, h('p', {}, text), over ? cutsYou() : null)});
    if (ok) await act(what, {confirmed: over});
    else { shown = ''; render(); }
  }
  const turnOff = () => ask('off', 'Turn off remote access?', 'Turn off', 'Your other devices can’t reach your Tiiny over Tailscale until you turn it on again. It stays signed in.');
  const signOut = () => ask('logout', 'Sign your Tiiny out of Tailscale?', 'Sign out', 'It leaves your Tailscale network. To use it again, you sign in on Tailscale’s page again.');

  const copyBtn = (text, what) => iconBtn('copy', `Copy ${what}`, () => copyText(text, 'Copied'), {small: true});
  const switchRow = (sw, title, text) => h('div', {class: 'ts-switch'}, sw, h('div', {}, h('strong', {}, title), text ? h('div', {class: 'small muted'}, text) : null));
  const outside = (href, text) => h('a', {href, target: '_blank', rel: 'noopener noreferrer'}, `${text} ↗`);

  function signIn(op) {   // a sign-in is under way
    const safe = op.url && op.url.startsWith(TS_LOGIN);
    const cancel = btn('Cancel', () => act('cancel', {operation: op.id}), {kind: 'ghost', icon: 'x', disabled: !!doing || /^cancell?ing$/.test(op.state)});
    if (op.odd_url) {
      return h('div', {class: 'banner err'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'The panel doesn’t open this link'),
        h('span', {class: 'small'}, 'Your Tiiny sent a sign-in link that doesn’t lead to Tailscale. Cancel, and try again.')), cancel);
    }
    if (!safe) return h('div', {class: 'stack-sm'}, loadingBlock('Getting the sign-in page from Tailscale…'), h('div', {}, cancel));
    return h('div', {class: 'stack-sm'}, h('strong', {}, 'Sign in on Tailscale’s page'),
      h('p', {class: 'muted'}, 'Use the account your other devices use, and let your Tiiny join. This card notices by itself when you’re done.'),
      h('div', {class: 'row wrap'}, h('a', {class: 'btn primary', href: op.url, target: '_blank', rel: 'noopener noreferrer'}, icon('login'), h('span', {}, 'Open Tailscale’s sign-in page')),
        btn('Copy the link', () => copyText(op.url, 'Link copied'), {kind: 'ghost', icon: 'copy'}), cancel),
      h('div', {class: 'row gap-sm small muted'}, h('span', {class: 'spinner'}), 'Waiting for you to sign in…'));
  }

  function signedOut() {
    const op = st.operation;
    if (op?.active) return [/^(down|logout|resume)$/.test(op.type) ? loadingBlock('Your Tiiny is still busy with Tailscale…') : signIn(op)];
    if (doing === 'login') return [loadingBlock('Getting the sign-in page from Tailscale…')];
    return [
      op?.state === 'timeout' ? h('div', {class: 'banner warn'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'The sign-in link has run out'),
        h('span', {class: 'small'}, 'It only works for a few minutes. Sign in again to get a new one.'))) : null,
      op?.state === 'failed' ? h('div', {class: 'banner err'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'The last sign-in didn’t work'), op.error ? h('span', {class: 'small'}, op.error) : null)) : null,
      st.no_network ? h('div', {class: 'banner warn'}, icon('wifi'), h('div', {class: 'text'}, h('strong', {}, 'Your Tiiny isn’t on a network'),
        h('span', {class: 'small'}, 'It needs internet access to sign in. Turn on its Wi-Fi above, or plug in a network cable.'))) : null,
      h('p', {}, 'Tailscale connects your own devices with each other over the internet, privately. Sign your Tiiny in, and your laptop and phone reach it from anywhere. Nothing is opened on your router.'),
      h('p', {class: 'muted small'}, 'You sign in on Tailscale’s own page. This panel never sees that login.'),
      h('div', {class: 'row wrap'}, btn('Sign in to Tailscale', () => act('login'), {kind: 'primary', icon: 'login', disabled: !!doing}), outside('https://tailscale.com/', 'What is Tailscale?')),
    ];
  }

  function fromHere() {   // can this computer reach it that way?
    if (!st.here) {
      return h('p', {class: 'small muted'}, `Tailscale isn’t running on ${here}, so the panel can’t use it yet. `, outside('https://tailscale.com/download', 'Get Tailscale'));
    }
    if (st.via === 'tailscale') return h('p', {class: 'small'}, badge('Using it now', 'ok', 'check'), ` Your Tiiny doesn’t answer at ${st.usual}.`);
    if (!works) return h('p', {class: 'small muted'}, h('span', {class: 'spinner'}), ' Trying it…');
    return works.works ? h('p', {class: 'small'}, badge(`Works from ${here}`, 'ok', 'check'))
      : h('p', {class: 'small'}, badge('Doesn’t work yet', 'warn'), ` Tailscale runs on ${here}, but your Tiiny doesn’t answer over it. Are both signed in to the same Tailscale account?`);
  }
  const autoRow = () => switchRow(switchInput(!!st.auto, async on => {
    try { st = await api('/api/tailscale/auto', {method: 'POST', body: {on}}); } catch (e) { toast(e.message, 'err'); }
    shown = ''; render(); refreshOverview();
  }, 'Use Tailscale when away from home'), 'Use Tailscale when you’re away', `When your Tiiny doesn’t answer at ${st.usual}, the panel reaches it over Tailscale, and goes back by itself.`);

  function signedIn() {
    const op = st.operation;
    const sw = switchInput(!!st.on, on => on ? act('on') : turnOff(), 'Remote access');
    sw.querySelector('input').disabled = !!doing || !!op?.active;
    const addresses = st.ipv4.length ? st.ipv4 : st.ipv6;
    const names = {openai: 'OpenAI', anthropic: 'Anthropic', ollama: 'Ollama'};
    return [
      switchRow(sw, doing === 'on' ? 'Turning remote access on…' : doing === 'off' ? 'Turning remote access off…' : st.on ? 'Remote access is on' : 'Remote access is off',
        st.on ? 'Your other devices with Tailscale reach your Tiiny from anywhere.' : 'Turn it on to reach your Tiiny from your other devices.'),
      st.approval ? h('div', {class: 'banner warn'}, icon('alert'), h('div', {class: 'text'}, h('strong', {}, 'Your Tailscale network has to let your Tiiny in'),
        h('span', {class: 'small'}, 'It’s set to approve new devices by hand. Approve your Tiiny there, and this card notices by itself. ', outside(TS_MACHINES, 'Open Tailscale’s list of devices')))) : null,
      /^(failed|timeout)$/.test(op?.state || '') && op.error ? h('div', {class: 'banner err small'}, icon('alert'), h('div', {class: 'text'}, op.error)) : null,
      kvList([['Signed in as', st.account || 'yes'], ['Name in Tailscale', st.name],
        ['Tailscale address', addresses.length ? h('div', {class: 'ts-addresses'}, addresses.map(a => h('span', {}, h('code', {}, a), copyBtn(a, 'the address')))) : null]]),
      st.on && st.urls.openai ? h('div', {class: 'stack-sm'}, h('div', {class: 'section-title'}, 'For apps on your other devices'),
        Object.entries(names).filter(([k]) => st.urls[k]).map(([k, name]) => h('div', {class: 'ts-url'}, h('span', {class: 'muted'}, name), h('input', {class: 'input', readOnly: true, value: st.urls[k], 'aria-label': `Address for ${name} apps`}), copyBtn(st.urls[k], 'the address'))),
        h('p', {class: 'small muted'}, 'Pick the kind your app speaks. It also needs your API key: ', h('a', {href: '#/account'}, 'Account → API access'), '.')) : null,
      st.on ? h('div', {class: 'stack-sm'}, h('div', {class: 'section-title'}, 'This panel, away from home'), autoRow(), st.auto ? fromHere() : null) : null,
      h('div', {}, btn('Sign out', signOut, {small: true, kind: 'ghost', icon: 'logout', disabled: !!doing || !!op?.active})),
    ];
  }

  function render() {
    if (!st) return;
    const now = JSON.stringify([st, works, doing, S.state]);
    if (now === shown) return;   // nothing new: keep the focus and what's selected
    shown = now;
    clear(body);
    if (!st.reachable) {
      const wait = stateNote();
      append(body, [wait || errorBlock(st.error || 'No answer from your Tiiny.', {title: 'Couldn’t ask your Tiiny', retry: load}), st.known ? autoRow() : null]);
    } else if (!st.supported) {
      append(body, [h('p', {}, `Your Tiiny brings Tailscale along from TiinyOS service ${st.needs} on${st.version ? `; it runs ${st.version} now` : ''}. Update it, and you can reach it from anywhere.`),
        h('div', {}, btn('Go to Firmware', () => go('system?section=firmware'), {icon: 'download'}))]);
    } else append(body, st.signed_in ? signedIn() : signedOut());
  }

  load();
  ctx.every(1500, () => { if (st?.operation?.active || Date.now() < quickUntil || Date.now() - last > 15_000) return load(); });
  ctx.on('overview', render);
  const c = card({title: 'Tailscale', sub: 'Reach your Tiiny when you’re away from home'}, body);
  c.id = 'tailscale-card';
  return c;
}
