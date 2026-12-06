/* Board reads are GET-only; opt-in authentication uses isolated browser routes. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let token = '', snapshot = null, extras = null, project = null, thread = null, pending = null;
  let persistent = false, stream = null, lastRevision = null;
  const text = (value, fallback = '') => typeof value === 'string' ? value : fallback;
  function node(tag, value, className) {
    const result = document.createElement(tag);
    if (value !== undefined) result.textContent = value;
    if (className) result.className = className;
    return result;
  }
  function date(value) {
    if (!value || !Number.isFinite(Date.parse(value))) return 'Time unavailable';
    return new Date(value).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'});
  }
  function notice(message, error = false) {
    $('notice').textContent = message;
    $('notice').className = error ? 'error' : '';
  }
  function empty(target, message) { target.replaceChildren(node('p', message, 'empty')); }
  function messages(item) { return Array.isArray(item.messages) ? item.messages : []; }
  function projectThreads() { return snapshot ? snapshot.threads.filter(t => t.project === project) : []; }
  function stopStream() {
    if (stream) { stream.close(); stream = null; }
  }
  function startStream() {
    stopStream();
    if (!persistent || !$('live-updates').checked || typeof EventSource === 'undefined') return;
    stream = new EventSource('/browser/events');
    stream.addEventListener('board', event => {
      try {
        const data = JSON.parse(event.data);
        if (typeof data.revision === 'number' && data.revision !== lastRevision) {
          lastRevision = data.revision;
          if (!pending) load();
        }
      } catch { /* ignore malformed event */ }
    });
    stream.onerror = () => {
      if (stream?.readyState === EventSource.CLOSED) {
        stopStream();
        $('connection-state').textContent = 'Connected · manual refresh';
      }
    };
  }
  function reset() {
    stopStream();
    pending?.abort(); pending = null; token = ''; persistent = false; snapshot = null; extras = null; lastRevision = null; project = null; thread = null;
    $('token').value = ''; $('filter').value = '';
    $('refresh').disabled = true; $('disconnect').disabled = true; $('connect').disabled = false;
    $('live-updates').checked = false; $('live-updates').disabled = true;
    if ($('connect-form')) $('connect-form').hidden = false;
    if ($('session-bar')) $('session-bar').hidden = true;
    if ($('app-version')) { $('app-version').textContent = ''; $('app-version').hidden = true; }
    $('connection-state').textContent = 'Disconnected'; $('updated').textContent = 'No snapshot loaded';
    render();
  }
  function render() {
    const projects = snapshot?.projects || [];
    $('project-count').textContent = projects.length;
    $('projects').replaceChildren();
    if (!projects.length) empty($('projects'), snapshot ? 'No accessible projects.' : 'No projects loaded.');
    for (const item of projects) {
      const button = node('button'); button.type = 'button';
      button.setAttribute('aria-label', text(item.name, item.slug));
      button.setAttribute('aria-current', String(item.slug === project));
      button.append(node('strong', text(item.name, item.slug)), node('small', `Default agent · ${text(item.default_agent, 'Unassigned')}`));
      button.addEventListener('click', () => {
        project = item.slug; thread = null; $('filter').value = ''; render();
      });
      $('projects').append(button);
    }
    $('sessions').replaceChildren();
    const sessions = (snapshot?.sessions || []).filter(s => s.project === project);
    if (!sessions.length) empty($('sessions'), project ? 'No registered sessions.' : 'Select a project.');
    for (const session of sessions) {
      const card = node('div', undefined, 'session');
      // Explicit allowlist: never display native IDs, runner scopes, or trust scopes.
      card.append(node('strong', text(session.label) || 'Unlabeled session'),
        node('small', `${text(session.actor, 'Agent')} · ${text(session.provider, 'Provider unavailable')}`),
        node('small', `Registered ${date(session.registered_at)}`),
        node('small', 'Resumability unverified · Not a live presence indicator'));
      $('sessions').append(card);
    }
    renderDeliveries();
    renderThreads(); renderConversation();
  }
  function renderDeliveries() {
    const badge = $('worker-badge');
    const container = $('deliveries');
    if (!badge || !container) return;
    container.replaceChildren();
    if (!extras) {
      badge.textContent = snapshot ? 'Unavailable' : 'Unknown';
      badge.className = 'badge';
      empty(container, snapshot ? 'Delivery endpoint not available.' : 'No delivery data loaded.');
      return;
    }
    const worker = extras.worker || {};
    const status = text(worker.status, 'unknown');
    badge.textContent = status === 'running' ? 'Worker running' : status === 'error' ? 'Worker error' : `Worker ${status}`;
    badge.className = `badge ${status === 'running' ? 'good' : status === 'error' || worker.uncertain_count ? 'danger' : 'wait'}`;
    const list = (extras.deliveries || []).filter(d => d.project === project);
    if (!list.length) {
      empty(container, project ? 'No deliveries for this project.' : 'Select a project.');
      return;
    }
    for (const item of list) {
      const card = node('div', undefined, 'delivery-card');
      const stateClass = item.state === 'completed' ? 'good' : (item.state === 'failed' || item.state === 'uncertain') ? 'danger' : 'wait';
      const head = node('div', undefined, 'badges');
      head.append(node('span', item.state, `badge ${stateClass}`));
      if (item.reason) head.append(node('span', item.reason, 'badge'));
      card.append(head, node('small', `Updated ${date(item.updated_at)} · ${item.event_count || 0} events`));
      if (item.completion && typeof item.completion === 'object') {
        const box = node('div', undefined, 'delivery-summary');
        box.append(node('strong', text(item.completion.summary)));
        if (item.completion.owner_follow_up) box.append(node('small', `Follow-up: ${text(item.completion.owner_follow_up)}`));
        if (item.completion.new_job) box.append(node('small', `Proposed job: ${text(item.completion.new_job)}`));
        card.append(box);
      }
      container.append(card);
    }
  }
  function renderThreads() {
    const all = projectThreads();
    const query = $('filter').value.toLocaleLowerCase();
    const visible = all.filter(t => `${text(t.assigned_agent)} ${messages(t).map(m => text(m.body)).join(' ')}`.toLocaleLowerCase().includes(query));
    $('thread-count').textContent = query ? `${visible.length} / ${all.length}` : all.length;
    $('threads').replaceChildren();
    if (!visible.length) empty($('threads'), query ? 'No matching threads.' : project ? 'No threads in this project.' : 'Select a project to see its threads.');
    for (const item of visible) {
      const list = messages(item), first = list[0], last = list.at(-1);
      const replies = list.filter(m => m.reply_to && list.some(other => other.id === m.reply_to)).length;
      const queued = list.filter(m => m.status === 'queued' && !m.acknowledged_at).length;
      const lastKind = extras?.message_kinds?.[last?.id];
      const button = node('button', undefined, 'thread'); button.type = 'button';
      button.setAttribute('aria-current', String(item.id === thread));
      const metaLine = `${list.length} messages · ${queued} queued · ${replies} linked ${replies === 1 ? 'reply' : 'replies'}`;
      button.append(node('strong', text(first?.body, 'Empty thread').slice(0, 180)),
        node('small', `Assigned · ${text(item.assigned_agent, 'Unassigned')}${lastKind === 'waiting_for_owner' ? ' · Needs owner' : ''}`),
        node('div', metaLine, 'preview'),
        node('small', date(last?.created_at)));
      button.addEventListener('click', () => {
        thread = item.id; renderThreads(); renderConversation(); $('conversation-title').focus();
      });
      $('threads').append(button);
    }
  }
  function renderConversation() {
    const item = projectThreads().find(t => t.id === thread);
    $('conversation-title').textContent = 'Conversation'; $('thread-meta').replaceChildren();
    $('messages').replaceChildren();
    if (!item) {
      empty($('messages'), 'Select a thread to read its messages.'); return;
    }
    const list = messages(item);
    $('thread-meta').append(node('p', `Assigned to ${text(item.assigned_agent, 'Unassigned')} · ${list.length} messages`));
    if (!list.length) empty($('messages'), 'This thread has no messages.');
    for (const message of list) {
      const article = node('article', undefined, 'message');
      if (message.id) article.dataset.messageId = message.id;
      const heading = node('div', undefined, 'message-head');
      heading.append(node('strong', `${text(message.sender, 'Unknown sender')} → ${text(message.recipient, 'Unknown recipient')}`), node('span', date(message.created_at)));
      const badges = node('div', undefined, 'badges');
      const kind = extras?.message_kinds?.[message.id];
      if (kind && kind !== 'message' && kind !== 'reply') {
        const kindClass = kind === 'answered' ? 'good' : kind === 'failed' ? 'danger' : 'wait';
        badges.append(node('span', kind.replaceAll('_', ' '), `badge ${kindClass}`));
      }
      const acknowledged = Boolean(message.acknowledged_at) || message.status === 'acknowledged';
      const known = acknowledged || message.status === 'queued';
      const ack = node('span', acknowledged ? 'Acknowledged' : known ? 'Queued · not acknowledged' : 'Acknowledgment unknown', `badge ${acknowledged ? 'good' : 'wait'}`);
      if (message.acknowledged_at) ack.title = date(message.acknowledged_at);
      badges.append(ack);
      const replied = list.some(m => m.reply_to === message.id);
      if (replied) badges.append(node('span', 'Replied', 'badge good'));
      else badges.append(node('span', 'No linked reply', 'badge'));
      if (message.reply_to) {
        const hasParent = list.some(m => m.id === message.reply_to);
        if (hasParent) {
          const jump = node('button', 'Linked reply', 'badge badge-btn info');
          jump.type = 'button';
          jump.addEventListener('click', () => {
            const target = $('messages').querySelector(`[data-message-id="${CSS.escape(message.reply_to)}"]`);
            if (target) {
              target.scrollIntoView({behavior: 'smooth', block: 'center'});
              target.classList.add('flash');
              setTimeout(() => target.classList.remove('flash'), 1200);
            }
          });
          badges.append(jump);
        } else {
          badges.append(node('span', 'Reply target unavailable', 'badge'));
        }
      }
      article.append(heading, node('p', text(message.body), 'body'), badges);
      $('messages').append(article);
    }
  }
  async function load(resume = false) {
    if (!token && !persistent && !resume) return;
    pending?.abort(); const controller = new AbortController(); pending = controller;
    const timeout = setTimeout(() => controller.abort(), 15000);
    $('refresh').disabled = true;
    if (resume) {$('connect').disabled = true; $('disconnect').disabled = false;}
    notice(snapshot ? 'Refreshing snapshot…' : 'Loading board snapshot…');
    try {
      const useSession = persistent || resume;
      const response = await fetch(useSession ? '/browser/monitor' : '/api/monitor', {
        method: 'GET', headers: useSession ? {'X-Board-CSRF': '1', Accept: 'application/json'} : {Authorization: `Bearer ${token}`, Accept: 'application/json'},
        mode: 'same-origin', credentials: useSession ? 'same-origin' : 'omit', redirect: 'error', cache: 'no-store', signal: controller.signal
      });
      if (pending !== controller) return;
      if (response.status === 401 || response.status === 403) {
        reset(); notice('Access denied. Enter an authorized owner token to reconnect.', true); return;
      }
      if (response.status === 404 || response.status === 501) throw new Error('Monitor endpoint is not available. The service must provide GET /api/monitor.');
      if (!response.ok) throw new Error(`Snapshot request failed (HTTP ${response.status}).`);
      const value = await response.json();
      if (pending !== controller) return;
      if (!value || !Array.isArray(value.projects) || !Array.isArray(value.threads) || !Array.isArray(value.sessions) ||
          ![...value.projects, ...value.threads, ...value.sessions].every(item => item && typeof item === 'object') ||
          !value.projects.every(p => typeof p.slug === 'string') ||
          !value.threads.every(t => typeof t.id === 'string' && typeof t.project === 'string' && Array.isArray(t.messages) && t.messages.every(m => m && typeof m === 'object'))) {
        throw new Error('The monitor snapshot has an unsupported format.');
      }
      snapshot = value;
      if (resume) {persistent = true; $('connect').disabled = true; $('disconnect').disabled = false; $('keep-signed-in').checked = true;}
      if ($('connect-form')) $('connect-form').hidden = true;
      if ($('session-bar')) {
        $('session-bar').hidden = false;
        $('session-mode').textContent = persistent ? '7-day browser session (resumes on reload; service restart signs out)' : 'This tab only (memory)';
      }
      $('live-updates').disabled = !persistent;
      try {
        const extraResp = await fetch(useSession ? '/browser/extras' : '/api/monitor/extras', {
          method: 'GET', headers: useSession ? {'X-Board-CSRF': '1', Accept: 'application/json'} : {Authorization: `Bearer ${token}`, Accept: 'application/json'},
          mode: 'same-origin', credentials: useSession ? 'same-origin' : 'omit', redirect: 'error', cache: 'no-store', signal: controller.signal
        });
        if (pending !== controller) return;
        if (extraResp.ok) {
          const extraData = await extraResp.json();
          if (extraData && typeof extraData === 'object') {
            extras = extraData;
            if (typeof extraData.revision === 'number') lastRevision = extraData.revision;
            if ($('app-version') && typeof extraData.version === 'string') {
              const rel = typeof extraData.release === 'string' && extraData.release ? ` · ${extraData.release}` : '';
              $('app-version').textContent = `v${extraData.version}${rel}`;
              $('app-version').hidden = false;
            }
          }
        } else {
          extras = null;
        }
      } catch {
        extras = null;
      }
      if (!value.projects.some(p => p.slug === project)) {project = value.projects[0]?.slug || null; thread = null;}
      if (!projectThreads().some(t => t.id === thread)) thread = null;
      render();
      $('connection-state').textContent = (persistent && $('live-updates').checked) ? 'Connected · live updates' : 'Connected · manual refresh';
      $('updated').textContent = `Fetched ${date(new Date().toISOString())}`;
      notice('Snapshot loaded. Acknowledgments and linked replies are distinct; registration does not imply an agent is running.');
      if (persistent && $('live-updates').checked && !stream) startStream();
    } catch (error) {
      if (pending !== controller) return;
      if (resume) {
        reset(); $('disconnect').disabled = false;
        notice('Session resume could not be verified. Disconnect to sign out, or reconnect to retry.', true);
        return;
      }
      $('connection-state').textContent = snapshot ? 'Stale snapshot' : 'Not connected';
      notice(`${snapshot ? 'Showing the previous snapshot. ' : ''}${controller.signal.aborted ? 'Request timed out.' : error instanceof SyntaxError ? 'The service returned invalid JSON.' : text(error.message, 'Unable to load the board.')} Refresh to retry.`, true);
    } finally {
      clearTimeout(timeout);
      if (pending === controller) { pending = null; $('refresh').disabled = !token && !persistent; }
    }
  }
  async function sessionRequest(path, bearer, signal) {
    const headers = {'Content-Type': 'application/json', 'X-Board-CSRF': '1'};
    if (bearer) headers.Authorization = `Bearer ${bearer}`;
    return fetch(path, {method: 'POST', headers, body: '{}', credentials: 'same-origin',
      mode: 'same-origin', redirect: 'error', cache: 'no-store', signal});
  }
  async function revokeSession() {
    const controller = new AbortController(); pending = controller;
    const timeout = setTimeout(() => controller.abort(), 15000);
    $('connect').disabled = true; $('disconnect').disabled = true;
    try {
      const response = await sessionRequest('/browser/logout', null, controller.signal);
      if (pending !== controller) return false;
      if (!response.ok) throw new Error('Sign out failed');
      return true;
    } catch {
      if (pending !== controller) return false;
      $('disconnect').disabled = false;
      notice('Page cleared, but session sign-out failed. Retry Disconnect before leaving this browser.', true);
      return false;
    } finally {
      clearTimeout(timeout);
      if (pending === controller) pending = null;
    }
  }
  $('connect-form').addEventListener('submit', async event => {
    event.preventDefault(); const entered = $('token').value.trim();
    if (!entered) return;
    const remember = $('keep-signed-in').checked;
    reset(); $('connect').disabled = true;
    notice('Signing in…');
    if (remember) {
      const controller = new AbortController(); pending = controller;
      const timeout = setTimeout(() => controller.abort(), 15000);
      try {
        const response = await sessionRequest('/browser/session', entered, controller.signal);
        if (pending !== controller) return;
        if (!response.ok) throw new Error(response.status === 401 || response.status === 403 ? 'Access denied.' : `Sign in failed (HTTP ${response.status}).`);
        persistent = true; pending = null;
      } catch (error) {
        if (pending !== controller) return;
        reset(); $('disconnect').disabled = false;
        notice(text(error.message, 'Sign in failed. Please retry.'), true); return;
      } finally {clearTimeout(timeout);}
    } else {
      // A failed resume can leave a valid HttpOnly cookie we cannot inspect.
      if (!await revokeSession()) return;
      token = entered;
    }
    $('disconnect').disabled = false; load();
  });
  $('refresh').addEventListener('click', () => load());
  $('live-updates').addEventListener('change', () => {
    if ($('live-updates').checked) {
      startStream();
      $('connection-state').textContent = 'Connected · live updates';
    } else {
      stopStream();
      $('connection-state').textContent = snapshot ? 'Connected · manual refresh' : 'Disconnected';
    }
  });
  $('disconnect').addEventListener('click', async () => {
    reset();
    if (!await revokeSession()) return;
    $('connect').disabled = false;
    notice('Disconnected. Token and snapshot cleared from this page.'); $('token').focus();
  });
  $('filter').addEventListener('input', renderThreads);
  window.addEventListener('pagehide', reset);
  load(true);
})();
