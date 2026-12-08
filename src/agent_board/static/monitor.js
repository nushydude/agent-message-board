/* Board reads are GET-only; opt-in authentication uses isolated browser routes. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let token = '', snapshot = null, extras = null, project = null, thread = null, pending = null;
  let persistent = false, stream = null, lastRevision = null;
  let statusFilter = 'all', newestFirst = false, sortAlertsFirst = true;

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
  function relativeTime(value) {
    const ts = Date.parse(value || '');
    if (!Number.isFinite(ts)) return 'Time unavailable';
    const diff = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diff < 60) return 'just now';
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    if (diff < 7 * 86400) return `${Math.floor(diff / 86400)}d ago`;
    return date(value);
  }
  function notice(message, error = false) {
    $('notice').textContent = message;
    $('notice').className = error ? 'error' : '';
  }
  function empty(target, message) { target.replaceChildren(node('p', message, 'empty')); }
  function messages(item) { return Array.isArray(item.messages) ? item.messages : []; }
  function messageKind(msg) { return msg?.id ? extras?.message_kinds?.[msg.id] : undefined; }
  function threadLastTime(item) {
    const last = messages(item).at(-1);
    const ts = Date.parse(last?.created_at || '');
    return Number.isFinite(ts) ? ts : 0;
  }
  function threadState(item) {
    const list = messages(item);
    const last = list.at(-1);
    const lastKind = messageKind(last);
    const queued = list.filter(m => m.status === 'queued' && !m.acknowledged_at).length;
    return {
      needsOwner: lastKind === 'waiting_for_owner',
      failed: lastKind === 'failed',
      answered: lastKind === 'answered',
      queued,
      lastKind,
      lastTime: threadLastTime(item),
    };
  }
  function projectStats(slug) {
    const pThreads = (snapshot?.threads || []).filter(t => t.project === slug);
    let needsOwner = 0, failed = 0, queued = 0, latestTime = 0, firstAlertThread = null;
    for (const t of pThreads) {
      const st = threadState(t);
      if (st.needsOwner) { needsOwner++; if (!firstAlertThread) firstAlertThread = t.id; }
      if (st.failed) { failed++; if (!firstAlertThread) firstAlertThread = t.id; }
      queued += st.queued;
      if (st.lastTime > latestTime) latestTime = st.lastTime;
    }
    const pDeliveries = (extras?.deliveries || []).filter(d => d.project === slug);
    const uncertain = pDeliveries.filter(d => d.state === 'uncertain').length;
    const activeDeliveries = pDeliveries.filter(d => d.state === 'queued' || d.state === 'delivered').length;
    return {threads: pThreads.length, needsOwner, failed, queued, uncertain, activeDeliveries, latestTime, firstAlertThread};
  }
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
    if ($('attention-bar')) $('attention-bar').hidden = true;
    if ($('app-version')) { $('app-version').textContent = ''; $('app-version').hidden = true; }
    $('connection-state').textContent = 'Disconnected'; $('updated').textContent = 'No snapshot loaded';
    render();
  }
  function scrollToLatest(highlight = false) {
    const box = $('messages');
    const items = box.querySelectorAll('article.message');
    if (!items.length) return;
    const target = newestFirst ? items[0] : items[items.length - 1];
    target.scrollIntoView({behavior: 'smooth', block: 'end'});
    if (highlight) {
      target.classList.add('flash');
      setTimeout(() => target.classList.remove('flash'), 1200);
    }
  }
  function renderAttentionBar() {
    const bar = $('attention-bar');
    if (!bar) return;
    bar.replaceChildren();
    if (!snapshot) { bar.hidden = true; return; }
    const alerts = [];
    let totalNeeds = 0, totalFailed = 0, totalUncertain = 0;
    for (const p of snapshot.projects) {
      const st = projectStats(p.slug);
      totalNeeds += st.needsOwner;
      totalFailed += st.failed;
      totalUncertain += st.uncertain;
      if (st.needsOwner || st.failed || st.uncertain) {
        alerts.push({project: p, stats: st});
      }
    }
    if (!alerts.length) { bar.hidden = true; return; }
    const summary = node('div', undefined, 'attention-summary');
    const parts = [];
    if (totalNeeds) parts.push(`${totalNeeds} waiting for owner`);
    if (totalFailed) parts.push(`${totalFailed} failed`);
    if (totalUncertain) parts.push(`${totalUncertain} uncertain delivery`);
    summary.append(node('span', `Pending alerts: ${parts.join(' · ')}`));
    const jumps = node('div', undefined, 'attention-jumps');
    for (const {project: p, stats: st} of alerts) {
      const count = st.needsOwner + st.failed + st.uncertain;
      const btn = node('button', `${text(p.name, p.slug)} (${count})`, `jump-pill${(st.failed || st.uncertain) ? ' danger' : ''}`);
      btn.type = 'button';
      btn.addEventListener('click', () => {
        project = p.slug;
        thread = st.firstAlertThread || null;
        $('filter').value = '';
        render();
        if (thread) scrollToLatest(true);
      });
      jumps.append(btn);
    }
    bar.append(summary, jumps);
    bar.hidden = false;
  }
  function render() {
    renderAttentionBar();
    const rawProjects = snapshot?.projects || [];
    const projects = [...rawProjects];
    if (sortAlertsFirst) {
      projects.sort((a, b) => {
        const sa = projectStats(a.slug), sb = projectStats(b.slug);
        const pa = (sa.needsOwner + sa.failed + sa.uncertain) * 1000 + (sa.queued > 0 ? 10 : 0);
        const pb = (sb.needsOwner + sb.failed + sb.uncertain) * 1000 + (sb.queued > 0 ? 10 : 0);
        if (pb !== pa) return pb - pa;
        if (sb.latestTime !== sa.latestTime) return sb.latestTime - sa.latestTime;
        return text(a.name, a.slug).localeCompare(text(b.name, b.slug));
      });
    }
    $('project-count').textContent = projects.length;
    $('projects').replaceChildren();
    if (!projects.length) empty($('projects'), snapshot ? 'No accessible projects.' : 'No projects loaded.');
    for (const item of projects) {
      const st = projectStats(item.slug);
      const button = node('button'); button.type = 'button';
      button.setAttribute('aria-label', text(item.name, item.slug));
      button.setAttribute('aria-current', String(item.slug === project));
      if (st.failed || st.uncertain) button.classList.add('has-danger');
      else if (st.needsOwner) button.classList.add('has-alert');
      const row = node('div', undefined, 'proj-row');
      row.append(node('strong', text(item.name, item.slug)));
      if (st.threads) row.append(node('span', String(st.threads), 'count'));
      button.append(row, node('small', `Default · ${text(item.default_agent, 'Unassigned')}`));
      if (st.needsOwner || st.failed || st.uncertain || st.queued || st.activeDeliveries) {
        const badges = node('div', undefined, 'proj-badges');
        if (st.needsOwner) badges.append(node('span', `Needs owner (${st.needsOwner})`, 'badge wait'));
        if (st.failed) badges.append(node('span', `Failed (${st.failed})`, 'badge danger'));
        if (st.uncertain) badges.append(node('span', `Uncertain (${st.uncertain})`, 'badge danger'));
        if (st.queued) badges.append(node('span', `${st.queued} queued`, 'badge'));
        if (st.activeDeliveries) badges.append(node('span', `${st.activeDeliveries} running`, 'badge info'));
        button.append(badges);
      }
      button.addEventListener('click', () => {
        project = item.slug; thread = null; $('filter').value = ''; render();
      });
      $('projects').append(button);
    }
    $('sessions').replaceChildren();
    const sessions = (snapshot?.sessions || []).filter(s => s.project === project);
    if ($('session-count')) $('session-count').textContent = sessions.length;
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
      const timeNode = node('small', `Updated ${relativeTime(item.updated_at)} · ${item.event_count || 0} events`);
      timeNode.title = date(item.updated_at);
      card.append(head, timeNode);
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
    const all = [...projectThreads()].sort((a, b) => {
      const sa = threadState(a), sb = threadState(b);
      const pa = (sa.needsOwner || sa.failed) ? 1 : 0;
      const pb = (sb.needsOwner || sb.failed) ? 1 : 0;
      if (pb !== pa) return pb - pa;
      return sb.lastTime - sa.lastTime;
    });
    const query = $('filter').value.toLocaleLowerCase();
    const visible = all.filter(t => {
      const st = threadState(t);
      if (statusFilter === 'attention' && !st.needsOwner && !st.failed) return false;
      if (statusFilter === 'queued' && st.queued === 0) return false;
      if (statusFilter === 'answered' && !st.answered) return false;
      return `${text(t.assigned_agent)} ${messages(t).map(m => text(m.body)).join(' ')}`.toLocaleLowerCase().includes(query);
    });
    $('thread-count').textContent = (query || statusFilter !== 'all') ? `${visible.length} / ${all.length}` : all.length;
    $('threads').replaceChildren();
    if (!visible.length) empty($('threads'), (query || statusFilter !== 'all') ? 'No matching threads.' : project ? 'No threads in this project.' : 'Select a project to see its threads.');
    for (const item of visible) {
      const list = messages(item), first = list[0], last = list.at(-1);
      const replies = list.filter(m => m.reply_to && list.some(other => other.id === m.reply_to)).length;
      const st = threadState(item);
      const button = node('button', undefined, 'thread'); button.type = 'button';
      button.setAttribute('aria-current', String(item.id === thread));
      if (st.failed) button.classList.add('is-failed');
      else if (st.needsOwner) button.classList.add('needs-owner');
      const metaLine = `${list.length} messages · ${st.queued} queued · ${replies} linked ${replies === 1 ? 'reply' : 'replies'}`;
      const foot = node('div', undefined, 'thread-foot');
      const timeEl = node('small', relativeTime(last?.created_at));
      timeEl.title = date(last?.created_at);
      foot.append(timeEl);
      if (st.needsOwner) foot.append(node('span', 'Needs owner', 'badge wait'));
      else if (st.failed) foot.append(node('span', 'Failed', 'badge danger'));
      else if (st.answered) foot.append(node('span', 'Answered', 'badge good'));
      button.append(
        node('strong', text(first?.body, 'Empty thread').slice(0, 180)),
        node('small', `Assigned · ${text(item.assigned_agent, 'Unassigned')}`),
        node('div', metaLine, 'preview'),
        foot
      );
      button.addEventListener('click', () => {
        thread = item.id; renderThreads(); renderConversation();
        scrollToLatest(false);
        $('conversation-title').focus();
      });
      $('threads').append(button);
    }
  }
  function renderConversation() {
    const item = projectThreads().find(t => t.id === thread);
    $('conversation-title').textContent = 'Conversation'; $('thread-meta').replaceChildren();
    $('messages').replaceChildren();
    const hasThread = Boolean(item);
    $('jump-latest').disabled = !hasThread;
    $('toggle-order').disabled = !hasThread;
    $('copy-thread').disabled = !hasThread;
    if (!item) {
      empty($('messages'), 'Select a thread to read its messages.'); return;
    }
    const list = messages(item);
    const ordered = newestFirst ? [...list].reverse() : list;
    $('thread-meta').append(
      node('span', `Assigned to ${text(item.assigned_agent, 'Unassigned')} · ${list.length} messages`),
      node('span', `Thread ${item.id.slice(0, 8)}…`)
    );
    if (!list.length) empty($('messages'), 'This thread has no messages.');
    for (const message of ordered) {
      const article = node('article', undefined, 'message');
      if (message.id) article.dataset.messageId = message.id;
      const heading = node('div', undefined, 'message-head');
      const when = node('span', `${relativeTime(message.created_at)} · ${date(message.created_at)}`);
      heading.append(node('strong', `${text(message.sender, 'Unknown sender')} → ${text(message.recipient, 'Unknown recipient')}`), when);
      const badges = node('div', undefined, 'badges');
      const kind = messageKind(message);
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
  $('sort-projects').addEventListener('click', () => {
    sortAlertsFirst = !sortAlertsFirst;
    $('sort-projects').textContent = sortAlertsFirst ? 'Alerts first' : 'A–Z';
    render();
  });
  $('jump-latest').addEventListener('click', () => scrollToLatest(true));
  $('toggle-order').addEventListener('click', () => {
    newestFirst = !newestFirst;
    $('toggle-order').textContent = newestFirst ? 'Newest first' : 'Oldest first';
    $('toggle-order').setAttribute('aria-pressed', String(newestFirst));
    renderConversation();
  });
  $('copy-thread').addEventListener('click', async () => {
    if (!thread) return;
    try {
      await navigator.clipboard.writeText(thread);
      notice(`Copied thread ID ${thread}`);
    } catch {
      notice(`Thread ID: ${thread}`);
    }
  });
  for (const chip of document.querySelectorAll('#status-chips .chip')) {
    chip.addEventListener('click', () => {
      statusFilter = chip.dataset.status || 'all';
      for (const other of document.querySelectorAll('#status-chips .chip')) {
        other.setAttribute('aria-pressed', String(other === chip));
      }
      renderThreads();
    });
  }
  $('filter').addEventListener('input', renderThreads);
  window.addEventListener('pagehide', reset);
  load(true);
})();
