<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Data Librarian — DragonflyDB Agent</title><style>
% include('common_css.tpl')

.container { max-width: 820px; margin: 40px auto; padding: 0 20px; }
h1 { font-size: 24px; font-weight: 700; margin-bottom: 6px; }
.subtitle { color: #718096; margin-bottom: 28px; font-size: 14px; }
.card { background: #1a202c; border: 1px solid #2d3748; border-radius: 10px; padding: 20px; margin-bottom: 16px; }
.ds-name { font-family: monospace; font-size: 15px; color: #63b3ed; font-weight: 700; }
.ds-fields { color: #4a5568; font-size: 12px; margin: 6px 0 12px; }
textarea { width: 100%; min-height: 64px; background: #0f1117; border: 1px solid #4a5568; border-radius: 6px; color: #e2e8f0; padding: 8px 12px; font-size: 14px; font-family: inherit; resize: vertical; }
textarea:focus { outline: none; border-color: #3182ce; }
.row-actions { display: flex; align-items: center; gap: 12px; margin-top: 10px; }
.ds-status { font-size: 12px; color: #68d391; }
.ds-status.error { color: #fc8181; }
.empty { color: #4a5568; font-style: italic; font-size: 14px; }
h2.section-title { font-size: 15px; font-weight: 700; margin: 34px 0 6px; }
.shared-prompt { font-size: 13px; color: #a0aec0; margin-bottom: 8px; }
.shared-prompt b { color: #e2e8f0; }
.shared-meta { font-size: 11px; color: #4a5568; font-family: monospace; margin-bottom: 10px; }
.sq-input { width: 100%; background: #0f1117; border: 1px solid #4a5568; border-radius: 6px; color: #e2e8f0; padding: 8px 12px; font-size: 14px; font-family: inherit; margin-bottom: 8px; box-sizing: border-box; }
.sq-input:focus { outline: none; border-color: #3182ce; }
.sq-sql { font-family: monospace; min-height: 90px; resize: vertical; }
.sq-result { background: #0f1117; border: 1px solid #2d3748; border-radius: 6px; padding: 10px 12px; font-family: monospace; font-size: 12px; color: #cbd5e0; white-space: pre-wrap; word-break: break-word; margin-top: 10px; max-height: 240px; overflow-y: auto; }
.sq-shape { font-family: monospace; font-size: 12px; color: #63b3ed; margin-bottom: 4px; }
.trim-form { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.trim-form select, .trim-form input[type=number] { background: #0f1117; border: 1px solid #4a5568; border-radius: 6px; color: #e2e8f0; padding: 6px 10px; font-size: 13px; font-family: inherit; }
.trim-form input[type=number] { width: 80px; }
.kb-kind { background: #0f1117; border: 1px solid #4a5568; border-radius: 6px; color: #e2e8f0; padding: 8px 12px; font-size: 14px; font-family: inherit; margin-bottom: 8px; }
.rep-table { width: 100%; border-collapse: collapse; font-size: 13px; margin: 6px 0 14px; }
.rep-table th { text-align: left; color: #718096; font-weight: 600; border-bottom: 1px solid #2d3748; padding: 4px 8px 4px 0; }
.rep-table td { border-bottom: 1px solid #1f2733; padding: 5px 8px 5px 0; vertical-align: top; color: #cbd5e0; }
.rep-h { font-size: 13px; font-weight: 700; color: #a0aec0; margin: 14px 0 4px; }
.rep-finding { font-size: 14px; color: #e2e8f0; margin: 0 0 8px 18px; }
.rep-ai { white-space: pre-wrap; font-size: 14px; color: #e2e8f0; background: #0f1117; border: 1px solid #2d3748; border-radius: 6px; padding: 12px; }
</style></head><body>
<div class='container'>
  <h1>Data Librarian</h1>
  <p class='subtitle'>Add a short description to a dataset to improve dataset-routing accuracy for sessions that select it.</p>
  <div id='ds-list'><div class='empty'>Loading datasets&hellip;</div></div>

  <h2 class='section-title'>Sample Queries</h2>
  <p class='subtitle'>Provide a question and the SQL that correctly answers it. Preview runs it for real against live data; Confirm records it as a permanent, curated example so the model learns the right tool, query shape, and target dataset for similar future questions.</p>
  <div class='card'>
    <input id='sq-prompt' class='sq-input' type='text' placeholder='Example question, e.g. "Which city has the most vehicles?"'>
    <textarea id='sq-sql' class='sq-input sq-sql' placeholder='SELECT ... FROM &lt;table&gt; WHERE ... GROUP BY ...'></textarea>
    <div class='row-actions'>
      <button class='btn-secondary btn-sm' onclick='previewSample()'>Preview</button>
      <button class='btn-primary btn-sm' onclick='confirmSample()'>Confirm &amp; Add to History</button>
      <span id='sq-status' class='ds-status'></span>
    </div>
    <div id='sq-result' class='sq-result' style='display:none;'></div>
  </div>
  <div id='sample-list'><div class='empty'>Loading sample queries&hellip;</div></div>

  <h2 class='section-title'>Knowledge Base</h2>
  <p class='subtitle'>A rule is always-on and is added to every system prompt; a fact is looked up per question and only surfaces when it matches. This card manages CURATED entries only &mdash; builtin entries are shipped content that does not appear here and cannot be edited here.</p>
  <div class='card'>
    <input id='kb-title' class='sq-input' type='text' placeholder='Title'>
    <input id='kb-domain' class='sq-input' type='text' placeholder='Domain, e.g. tone, policy, glossary'>
    <select id='kb-kind' class='kb-kind'>
      <option value='rule'>rule (always-on, goes into every system prompt)</option>
      <option value='fact'>fact (looked up per question)</option>
    </select>
    <textarea id='kb-text' class='sq-input' placeholder='The knowledge text itself'></textarea>
    <div class='row-actions'>
      <button class='btn-primary btn-sm' onclick='addKnowledge()'>Add</button>
      <span id='kb-status' class='ds-status'></span>
    </div>
  </div>
  <div id='knowledge-list'><div class='empty'>Loading knowledge base entries&hellip;</div></div>

  <h2 class='section-title'>Usage Report</h2>
  <p class='subtitle'>What the audit trail, tool log and decision ledger say about where this deployment can improve: slow and failing calls, tools that keep erroring, cache effectiveness and token cost. Every number is computed from stored data. AI recommendations add one model pass over the finished report and take longer.</p>
  <div class='card'>
    <form class='trim-form' onsubmit='return runReport(event)'>
      <span>Last</span>
      <select id='rep-days'><option value='1'>1 day</option><option value='7' selected>7 days</option><option value='30'>30 days</option><option value='90'>90 days</option><option value='365'>1 year</option></select>
      <label><input id='rep-ai' type='checkbox'> AI recommendations</label>
      <button type='submit' class='btn-primary btn-sm'>Run report</button>
      <span id='rep-status' class='ds-status'></span>
    </form>
    <div id='rep-out'></div>
    <div class='rep-h'>Saved reports</div>
    <div id='rep-saved'><div class='empty'>Loading saved reports&hellip;</div></div>
  </div>

  <h2 class='section-title'>Decisions</h2>
  <p class='subtitle'>Query shapes this deployment has come to trust, either by succeeding enough times on their own or by being confirmed in Sample Queries above. Read-only &mdash; a decision is earned, never declared. Reset forgets one entry; if the pattern is still succeeding, the next successful call re-earns it.</p>
  <div id='decision-list'><div class='empty'>Loading decisions&hellip;</div></div>

  <h2 class='section-title'>Scheduled Jobs</h2>
  <p class='subtitle'>Background work this deployment has queued, soonest due first. Read-only &mdash; jobs are armed by the app, not created here. Cancel drops one job; if whatever armed it is still active, it will simply be armed again.</p>
  <div id='scheduler-list'><div class='empty'>Loading scheduled jobs&hellip;</div></div>

  <h2 class='section-title'>Shared Memory</h2>
  <p class='subtitle'>Cached prompt/response pairs users have opted to share across sessions. Edit a response to correct it, or un-share to pull an entry back out of the pool &mdash; the entry stays intact in its original session either way.</p>
  <div id='shared-list'><div class='empty'>Loading shared entries&hellip;</div></div>

  <h2 class='section-title'>Session Trimming</h2>
  <p class='subtitle'>Delete old sessions and their memories in bulk, for one user or every user. Individual users can trim their own sessions the same way from their own Sessions page.</p>
  <div class='card'>
    <form class='trim-form' onsubmit='return trimSessions(event)'>
      <span>User</span>
      <select id='trim-user'><option value=''>All users</option></select>
      <span>&mdash; keep only the</span>
      <select id='trim-mode'>
        <option value='volume'>most recent N sessions</option>
        <option value='date'>sessions from the last N days</option>
      </select>
      <input id='trim-value' type='number' min='1' required placeholder='N'>
      <button type='submit' class='btn-secondary btn-sm'>Trim</button>
      <span id='trim-status' class='ds-status'></span>
    </form>
  </div>
</div>
<script>
function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }

async function loadDatasets() {
  const el = document.getElementById('ds-list');
  try {
    const r = await fetch('/librarian/datasets');
    const datasets = await r.json();
    if (!datasets.length) { el.innerHTML = "<div class='empty'>No datasets found.</div>"; return; }
    el.innerHTML = datasets.map(ds => {
      const fields = (ds.fields || []).map(f => f.name).join(', ');
      return `<div class='card' data-name='${esc(ds.name)}'>
        <div class='ds-name'>${esc(ds.name)}</div>
        <div class='ds-fields'>${esc(fields) || '(no fields)'}</div>
        <textarea placeholder='Short description of what this dataset contains…'>${esc(ds.description || '')}</textarea>
        <div class='row-actions'>
          <button class='btn-primary btn-sm' onclick='saveDescription(this)'>Save</button>
          <span class='ds-status'></span>
        </div>
      </div>`;
    }).join('');
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load datasets: " + esc(e.message) + "</div>";
  }
}

async function saveDescription(btn) {
  const card = btn.closest('.card');
  const name = card.dataset.name;
  const description = card.querySelector('textarea').value;
  const status = card.querySelector('.ds-status');
  btn.disabled = true;
  status.textContent = '';
  status.classList.remove('error');
  try {
    const r = await fetch('/librarian/datasets/' + encodeURIComponent(name), {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({description}),
    });
    const d = await r.json();
    if (d.ok) { status.textContent = 'Saved'; } else { throw new Error(d.error || 'unknown error'); }
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  } finally {
    btn.disabled = false;
  }
}

loadDatasets();

async function previewSample() {
  const sql = document.getElementById('sq-sql').value.trim();
  const status = document.getElementById('sq-status');
  const resultEl = document.getElementById('sq-result');
  status.textContent = '';
  status.classList.remove('error');
  if (!sql) { status.textContent = 'Enter a SQL query first'; status.classList.add('error'); return; }
  resultEl.style.display = 'block';
  resultEl.textContent = 'Running…';
  try {
    const r = await fetch('/librarian/sample_queries/preview', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({sql}),
    });
    const d = await r.json();
    resultEl.textContent = d.ok ? d.result : ('Error: ' + d.error);
  } catch(e) {
    resultEl.textContent = 'Error: ' + e.message;
  }
}

async function confirmSample() {
  const prompt = document.getElementById('sq-prompt').value.trim();
  const sql = document.getElementById('sq-sql').value.trim();
  const status = document.getElementById('sq-status');
  status.textContent = '';
  status.classList.remove('error');
  if (!prompt || !sql) { status.textContent = 'Question and SQL are both required'; status.classList.add('error'); return; }
  try {
    const r = await fetch('/librarian/sample_queries/confirm', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({prompt, sql}),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    status.textContent = 'Added to history (shape: ' + d.shape + ')';
    document.getElementById('sq-prompt').value = '';
    document.getElementById('sq-sql').value = '';
    document.getElementById('sq-result').style.display = 'none';
    loadSamples();
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  }
}

async function loadSamples() {
  const el = document.getElementById('sample-list');
  try {
    const r = await fetch('/librarian/sample_queries');
    const entries = await r.json();
    if (!entries.length) { el.innerHTML = "<div class='empty'>No confirmed sample queries yet.</div>"; return; }
    el.innerHTML = entries.map(e => `<div class='card' data-entry-id='${esc(e.entry_id)}'>
      <div class='shared-prompt'><b>Q:</b> ${esc(e.prompt)}</div>
      <div class='sq-shape'>${esc(e.shape)}</div>
      <div class='row-actions'>
        <button class='btn-secondary btn-sm' onclick='deleteSample(this)'>Delete</button>
        <span class='ds-status'></span>
      </div>
    </div>`).join('');
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load sample queries: " + esc(e.message) + "</div>";
  }
}

async function deleteSample(btn) {
  const card = btn.closest('.card');
  const entryId = card.dataset.entryId;
  btn.disabled = true;
  try {
    const r = await fetch('/librarian/sample_queries/' + encodeURIComponent(entryId) + '/delete', {method: 'POST'});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    card.remove();
  } catch(e) {
    card.querySelector('.ds-status').textContent = 'Error: ' + e.message;
    card.querySelector('.ds-status').classList.add('error');
    btn.disabled = false;
  }
}

loadSamples();

async function addKnowledge() {
  const title = document.getElementById('kb-title').value.trim();
  const domain = document.getElementById('kb-domain').value.trim();
  const kind = document.getElementById('kb-kind').value;
  const text = document.getElementById('kb-text').value.trim();
  const status = document.getElementById('kb-status');
  status.textContent = '';
  status.classList.remove('error');
  if (!title || !text) { status.textContent = 'Title and text are both required'; status.classList.add('error'); return; }
  try {
    const r = await fetch('/librarian/knowledge/add', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({title, domain, kind, text}),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    status.textContent = 'Added';
    document.getElementById('kb-title').value = '';
    document.getElementById('kb-domain').value = '';
    document.getElementById('kb-text').value = '';
    loadKnowledge();
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  }
}

async function loadKnowledge() {
  const el = document.getElementById('knowledge-list');
  try {
    const r = await fetch('/librarian/knowledge');
    const entries = await r.json();
    if (!entries.length) { el.innerHTML = "<div class='empty'>No curated knowledge base entries yet.</div>"; return; }
    el.innerHTML = entries.map(e => `<div class='card' data-entry-id='${esc(e.entry_id)}'>
      <div class='shared-prompt'><b>${esc(e.title)}</b> &middot; ${esc(e.kind)} &middot; ${esc(e.domain) || '(no domain)'}</div>
      <div class='sq-result'>${esc(e.text)}</div>
      <div class='row-actions'>
        <button class='btn-secondary btn-sm' onclick='deleteKnowledge(this)'>Delete</button>
        <span class='ds-status'></span>
      </div>
    </div>`).join('');
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load knowledge base entries: " + esc(e.message) + "</div>";
  }
}

async function deleteKnowledge(btn) {
  const card = btn.closest('.card');
  const entryId = card.dataset.entryId;
  btn.disabled = true;
  try {
    const r = await fetch('/librarian/knowledge/' + encodeURIComponent(entryId) + '/delete', {method: 'POST'});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    card.remove();
  } catch(e) {
    card.querySelector('.ds-status').textContent = 'Error: ' + e.message;
    card.querySelector('.ds-status').classList.add('error');
    btn.disabled = false;
  }
}

loadKnowledge();

async function loadDecisions() {
  const el = document.getElementById('decision-list');
  try {
    const r = await fetch('/librarian/decisions');
    const entries = await r.json();
    if (!entries.length) { el.innerHTML = "<div class='empty'>No decisions recorded yet.</div>"; return; }
    el.innerHTML = entries.map(e => {
      const shape = e.shape.length > 160 ? e.shape.slice(0, 160) + '…' : e.shape;
      const when = e.last_confirmed_at ? new Date(e.last_confirmed_at * 1000).toLocaleString() : '(never)';
      return `<div class='card' data-shape-key='${esc(e.shape_key)}'>
        <div class='shared-prompt'><b>${esc(e.tool)}</b> &middot; ${esc(e.status)}</div>
        <div class='sq-shape'>${esc(shape)}</div>
        <div class='shared-meta'>confirmations: ${esc(e.confirmations)} &middot; corrections: ${esc(e.corrections)} &middot; last confirmed: ${esc(when)}</div>
        <div class='row-actions'>
          <button class='btn-secondary btn-sm' onclick='resetDecision(this)'>Reset</button>
          <span class='ds-status'></span>
        </div>
      </div>`;
    }).join('');
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load decisions: " + esc(e.message) + "</div>";
  }
}

async function resetDecision(btn) {
  const card = btn.closest('.card');
  const shapeKey = card.dataset.shapeKey;
  btn.disabled = true;
  try {
    const r = await fetch('/librarian/decisions/' + encodeURIComponent(shapeKey) + '/reset', {method: 'POST'});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    card.remove();
  } catch(e) {
    card.querySelector('.ds-status').textContent = 'Error: ' + e.message;
    card.querySelector('.ds-status').classList.add('error');
    btn.disabled = false;
  }
}

loadDecisions();

function repTable(rows, cols) {
  if (!rows || !rows.length) return "<div class='empty'>None.</div>";
  const head = cols.map(c => `<th>${esc(c[1])}</th>`).join('');
  const body = rows.map(r => '<tr>' + cols.map(c => `<td>${esc(c[2] ? c[2](r[c[0]], r) : r[c[0]])}</td>`).join('') + '</tr>').join('');
  return `<table class='rep-table'><tr>${head}</tr>${body}</table>`;
}

const pct = v => (v * 100).toFixed(1) + '%';
const secs = v => (v / 1000).toFixed(1) + 's';
const when = v => v ? new Date(v * 1000).toLocaleString() : '';
const size = v => v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : (v / 1e3).toFixed(1) + ' KB';

async function runReport(ev) {
  ev.preventDefault();
  const status = document.getElementById('rep-status');
  const ai = document.getElementById('rep-ai').checked;
  status.classList.remove('error');
  status.textContent = ai ? 'Running (AI recommendations can take a minute or two)…' : 'Running…';
  try {
    const r = await fetch('/librarian/report?days=' + document.getElementById('rep-days').value + (ai ? '&ai=1' : ''));
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    renderReport(d, d.saved ? 'Saved as ' + d.saved.id : '');
    status.textContent = '';
    loadSavedReports();
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  }
  return false;
}

function renderReport(d, note) {
  const out = document.getElementById('rep-out');
  const w = d.window, c = d.cache, b = d.backlog, q = d.reasks, t = d.tool_loop;
  let html = (note ? `<div class='shared-meta'><b>${esc(note)}</b></div>` : '') + `<div class='shared-meta'>${w.finished} completed call(s) since ${esc(when(w.since))}; ${w.detailed} with cache/tool/token detail</div>`;
  html += "<div class='rep-h'>Findings</div>" + (d.findings.length
    ? '<ol>' + d.findings.map(f => `<li class='rep-finding'>${esc(f)}</li>`).join('') + '</ol>'
    : "<div class='empty'>Nothing stands out.</div>");
  if (d.recommendations) html += "<div class='rep-h'>AI recommendations</div><div class='rep-ai'>" + esc(d.recommendations) + '</div>';
  html += "<div class='rep-h'>Calls by door</div>" + repTable(d.doors, [
    ['door', 'Door'], ['calls', 'Calls', (v, r) => `${v} (${pct(r.share)})`], ['error_rate', 'Errors', (v, r) => `${r.errors} (${pct(v)})`],
    ['abandoned', 'Unanswered'], ['p50_ms', 'p50', secs], ['p95_ms', 'p95', secs], ['queue_p95_ms', 'Queue p95', secs],
    ['tool_use_rate', 'Used tools', pct], ['cache_hit_rate', 'Cache hits', pct], ['avg_tokens', 'Tokens/turn']]);
  html += "<div class='rep-h'>Answer paths</div>" + repTable(d.paths, [
    ['path', 'Path'], ['calls', 'Calls', (v, r) => `${v} (${pct(r.share)})`], ['error_rate', 'Errors', (v, r) => `${r.errors} (${pct(v)})`],
    ['run_p50_ms', 'Run p50', secs], ['run_p95_ms', 'Run p95', secs], ['avg_tool_calls', 'Tool calls/turn'], ['avg_tokens', 'Tokens/turn']]);
  const unacked = Object.entries(b.unacked).map(([g, n]) => `${n} in ${g}`).join(', ');
  html += `<div class='rep-h'>Backlog</div><div class='shared-prompt'>${b.pending} pending, ${b.abandoned} past the door's wait${b.pending ? `, oldest ${b.oldest_pending_s}s` : ''}. Unacknowledged after a handler error: ${esc(unacked)}</div>`;
  html += `<div class='rep-h'>Re-asks</div><div class='shared-prompt'>${q.reasks} of ${q.turns} answers were followed by the same question within 5 minutes (${pct(q.rate)})</div>`
    + repTable(q.by_path, [['path', 'After path'], ['reasks', 'Re-asked', (v, r) => `${v} of ${r.turns} (${pct(r.rate)})`]])
    + repTable(q.examples, [['path', 'Path'], ['prompt', 'Asked'], ['again', 'Asked again']]);
  html += `<div class='rep-h'>Semantic cache</div><div class='shared-prompt'>${c.hits} hit(s) of ${c.checked} checked (${pct(c.hit_rate)}), average hit distance ${c.avg_hit_distance}, threshold ${c.threshold}. Hits that look wrong: ${c.forgotten_hits} forgotten, ${c.reasked_hits} asked again (up to ${pct(c.false_hit_rate)})</div>`;
  html += `<div class='rep-h'>Tool loop</div><div class='shared-prompt'>${t.turns} turn(s): ${pct(t.answered_rate)} answered, ${pct(t.gave_up_rate)} gave up, ${pct(t.rounds_exhausted_rate)} ran out of the ${t.max_rounds} rounds. Answered turns made ${t.avg_tool_calls} tool calls, ${t.avg_failed_calls} of them failed, on average</div>`;
  html += "<div class='rep-h'>Turns that asked the user first</div>" + repTable(d.friction, [
    ['path', 'Path'], ['calls', 'Calls', (v, r) => `${v} (${pct(r.share)})`], ['abandon_rate', 'Abandoned', (v, r) => `${r.abandoned} (${pct(v)})`]]);
  html += "<div class='rep-h'>Calls that skip the request stream</div>" + repTable(d.direct, [['door', 'Door'], ['call', 'Call'], ['count', 'Count']]);
  html += "<div class='rep-h'>Tools</div>" + repTable(d.tools, [
    ['tool', 'Tool'], ['calls', 'Calls'], ['failure_rate', 'Failures', (v, r) => `${r.failures} (${pct(v)})`], ['top_error', 'Most common error']]);
  html += "<div class='rep-h'>Recent failures</div>" + repTable(d.failures, [
    ['submitted_at', 'When', when], ['route', 'Route'], ['prompt', 'Prompt'], ['error', 'Error', (v, r) => v || (r.outcome !== 'ok' ? r.outcome : 'a tool call failed')]]);
  html += "<div class='rep-h'>Slowest calls</div>" + repTable(d.slowest, [
    ['latency_ms', 'Time', secs], ['route', 'Route'], ['tool_calls', 'Tool calls'], ['tokens', 'Tokens'], ['prompt', 'Prompt']]);
  html += "<div class='rep-h'>Query shapes needing correction</div>" + repTable(d.shapes, [
    ['tool', 'Tool'], ['corrections', 'Corrections'], ['status', 'Status'], ['shape', 'Shape']]);
  html += "<div class='rep-h'>Token cost by user</div>" + repTable(d.top_cost, [['actor', 'User'], ['tokens', 'Tokens']]);
  const st = d.storage;
  html += `<div class='rep-h'>Storage by user (top ${st.top.length} of ${st.users_counted}, right now)</div><div class='shared-prompt'>${size(st.user_bytes)} in ${st.user_keys} keys held for users, out of ${st.scanned_keys} keys scanned. ${st.unattributed.keys} key(s) (${size(st.unattributed.bytes)}) belong to sessions with no known owner.</div>`;
  for (const u of st.top) {
    html += `<div class='shared-prompt'><b>${esc(u.user)}</b>: ${size(u.bytes)} in ${u.keys} keys across ${u.sessions} session(s)</div>`
      + repTable(u.rows, [['category', 'Category'], ['type', 'Type'], ['keys', 'Keys'], ['bytes', 'Size', size]]);
  }
  const wk = Object.entries(d.workarounds).map(([k, v]) => ({name: k, count: v}));
  html += "<div class='rep-h'>Workaround counters (all time)</div>" + repTable(wk, [['name', 'Counter'], ['count', 'Count']]);
  out.innerHTML = html;}

// Every report the Run button makes is saved (no expiry); this lists them and
// redraws one with the same renderer as a fresh report.
async function loadSavedReports() {
  const el = document.getElementById('rep-saved');
  try {
    const r = await fetch('/librarian/reports');
    const rows = await r.json();
    if (!rows.length) { el.innerHTML = "<div class='empty'>No saved reports yet.</div>"; return; }
    el.innerHTML = repTable(rows, [['created_at', 'Created', when], ['created_by', 'By'], ['days', 'Days'],
      ['ai', 'AI', v => v ? 'yes' : ''], ['calls', 'Calls'], ['findings', 'Findings'], ['bytes', 'Size', size]]);
    const ids = rows.map(r => r.id);
    el.querySelectorAll('tr').forEach((tr, i) => {
      if (i === 0) { tr.insertAdjacentHTML('beforeend', '<th></th>'); return; }
      const td = document.createElement('td');
      const btn = document.createElement('button');
      btn.className = 'btn-secondary btn-sm';
      btn.textContent = 'View';
      btn.onclick = () => viewSavedReport(ids[i - 1]);
      td.appendChild(btn);
      tr.appendChild(td);
    });
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load saved reports: " + esc(e.message) + "</div>";
  }
}

async function viewSavedReport(id) {
  const status = document.getElementById('rep-status');
  status.classList.remove('error');
  try {
    const r = await fetch('/librarian/reports/' + encodeURIComponent(id));
    const doc = await r.json();
    if (doc.error) throw new Error(doc.error);
    renderReport(doc.report, `Saved report ${doc.id} · by ${doc.created_by} · last ${doc.days} day(s)${doc.ai ? ' · with AI recommendations' : ''}`);
    status.textContent = '';
    document.getElementById('rep-out').scrollIntoView({behavior: 'smooth'});
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  }
}

async function loadSchedulerJobs() {
  const el = document.getElementById('scheduler-list');
  try {
    const r = await fetch('/librarian/scheduler/jobs');
    const jobs = await r.json();
    if (!jobs.length) { el.innerHTML = "<div class='empty'>No scheduled jobs.</div>"; return; }
    el.innerHTML = jobs.map(j => {
      const due = j.run_at ? new Date(j.run_at * 1000).toLocaleString() : '(unset)';
      const err = j.last_error
        ? `<div class='sq-shape'>${esc(j.last_error)}</div>`
        : '';
      return `<div class='card' data-job-id='${esc(j.job_id)}'>
        <div class='shared-prompt'><b>${esc(j.kind)}</b> &middot; ${esc(j.status)}</div>
        <div class='shared-meta'>due: ${esc(due)} &middot; attempts: ${esc(j.attempts)} &middot; id: ${esc(j.job_id)}</div>
        ${err}
        <div class='row-actions'>
          <button class='btn-secondary btn-sm' onclick='cancelSchedulerJob(this)'>Cancel</button>
          <span class='ds-status'></span>
        </div>
      </div>`;
    }).join('');
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load scheduled jobs: " + esc(e.message) + "</div>";
  }
}

async function cancelSchedulerJob(btn) {
  const card = btn.closest('.card');
  const jobId = card.dataset.jobId;
  btn.disabled = true;
  try {
    const r = await fetch('/librarian/scheduler/jobs/' + encodeURIComponent(jobId) + '/cancel', {method: 'POST'});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    card.remove();
  } catch(e) {
    card.querySelector('.ds-status').textContent = 'Error: ' + e.message;
    card.querySelector('.ds-status').classList.add('error');
    btn.disabled = false;
  }
}

loadSchedulerJobs();
loadSavedReports();

async function loadShared() {
  const el = document.getElementById('shared-list');
  try {
    const r = await fetch('/librarian/shared');
    const entries = await r.json();
    if (!entries.length) { el.innerHTML = "<div class='empty'>No shared entries yet.</div>"; return; }
    el.innerHTML = entries.map(e => {
      const datasets = (e.datasets || '').split('|').filter(Boolean).join(', ');
      return `<div class='card' data-entry-id='${esc(e.entry_id)}'>
        <div class='shared-prompt'><b>Prompt:</b> ${esc(e.prompt)}</div>
        <div class='shared-meta'>user: ${esc(e.user_id)} &middot; session: ${esc((e.session_id || '').slice(0, 8))} &middot; datasets: ${esc(datasets) || '(none)'}</div>
        <textarea placeholder='Cached response…'>${esc(e.response || '')}</textarea>
        <div class='row-actions'>
          <button class='btn-primary btn-sm' onclick='saveSharedResponse(this)'>Save</button>
          <button class='btn-secondary btn-sm' onclick='unshareEntry(this)'>Un-share</button>
          <span class='ds-status'></span>
        </div>
      </div>`;
    }).join('');
  } catch(e) {
    el.innerHTML = "<div class='empty'>Failed to load shared entries: " + esc(e.message) + "</div>";
  }
}

async function saveSharedResponse(btn) {
  const card = btn.closest('.card');
  const entryId = card.dataset.entryId;
  const responseText = card.querySelector('textarea').value;
  const status = card.querySelector('.ds-status');
  btn.disabled = true;
  status.textContent = '';
  status.classList.remove('error');
  try {
    const r = await fetch('/librarian/shared/' + encodeURIComponent(entryId), {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({response: responseText}),
    });
    const d = await r.json();
    if (d.ok) { status.textContent = 'Saved'; } else { throw new Error(d.error || 'unknown error'); }
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  } finally {
    btn.disabled = false;
  }
}

async function unshareEntry(btn) {
  const card = btn.closest('.card');
  const entryId = card.dataset.entryId;
  btn.disabled = true;
  try {
    const r = await fetch('/librarian/shared/' + encodeURIComponent(entryId) + '/unshare', {method: 'POST'});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    card.remove();
  } catch(e) {
    card.querySelector('.ds-status').textContent = 'Error: ' + e.message;
    card.querySelector('.ds-status').classList.add('error');
    btn.disabled = false;
  }
}

loadShared();

async function loadTrimUsers() {
  const sel = document.getElementById('trim-user');
  try {
    const r = await fetch('/librarian/sessions/users');
    const users = await r.json();
    for (const u of users) {
      const opt = document.createElement('option');
      opt.value = u; opt.textContent = u;
      sel.appendChild(opt);
    }
  } catch(e) { /* leave just "All users" if this fails */ }
}

async function trimSessions(evt) {
  evt.preventDefault();
  const userId = document.getElementById('trim-user').value;
  const mode = document.getElementById('trim-mode').value;
  const value = parseInt(document.getElementById('trim-value').value, 10);
  const status = document.getElementById('trim-status');
  status.textContent = '';
  status.classList.remove('error');
  if (!value || value < 1) { status.textContent = 'Enter a positive N'; status.classList.add('error'); return false; }
  const scope = userId ? `user '${userId}'` : 'ALL users';
  if (!confirm(`Delete the matching sessions and all their memories for ${scope}? This cannot be undone.`)) return false;
  try {
    const r = await fetch('/librarian/sessions/trim', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({user_id: userId, mode, value}),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    status.textContent = `Deleted ${d.total} session(s)` + (d.total ? ' across ' + Object.keys(d.deleted).length + ' user(s)' : '');
  } catch(e) {
    status.textContent = 'Error: ' + e.message;
    status.classList.add('error');
  }
  return false;
}

loadTrimUsers();
</script>
</body></html>
