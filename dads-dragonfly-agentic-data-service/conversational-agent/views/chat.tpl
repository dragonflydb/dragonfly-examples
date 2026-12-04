<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{{user_id}} / {{session_id[:8]}} &mdash; Agent</title><style>
% include('common_css.tpl')

body { display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
header { background: #1a202c; border-bottom: 1px solid #2d3748; padding: 12px 20px; display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
header h1 { font-size: 15px; font-weight: 700; }
.user-badge { background: #2c5282; color: #90cdf4; padding: 3px 8px; border-radius: 4px; font-size: 12px; font-weight: 700; }
.sid-badge  { font-family: monospace; font-size: 11px; color: #63b3ed; background: #1a365d; padding: 3px 8px; border-radius: 4px; }
.header-actions { margin-left: auto; display: flex; gap: 8px; align-items: center; }
.back-link { color: #718096; font-size: 13px; }
.main { display: flex; flex: 1; overflow: hidden; }
.conv-pane { flex: 1; display: flex; flex-direction: column; overflow: hidden; min-width: 0; }
.messages { flex: 1; overflow-y: auto; padding: 20px; display: flex; flex-direction: column; gap: 14px; }
.msg { max-width: 78%; }
.msg.user      { align-self: flex-end; }
.msg.assistant { align-self: flex-start; }
.msg.system-note { align-self: center; max-width: 92%; }
.bubble { padding: 11px 15px; border-radius: 12px; font-size: 14px; line-height: 1.6; white-space: pre-wrap; word-break: break-word; }
.msg.user .bubble      { background: #2b6cb0; color: #fff; border-bottom-right-radius: 3px; }
.msg.assistant .bubble { background: #1a202c; border: 1px solid #2d3748; color: #e2e8f0; border-bottom-left-radius: 3px; }
.msg.system-note .bubble { background: #1c4532; border: 1px solid #276749; color: #9ae6b4; font-size: 13px; }
.msg-label { font-size: 11px; color: #4a5568; margin-bottom: 3px; }
.msg.user .msg-label { text-align: right; }
.flag-btn { background: none; border: none; cursor: pointer; font-size: 12px; color: #718096; padding: 0 0 0 5px; opacity: .6; }
.cache-note { margin-top: 4px; font-size: 11.5px; color: #718096; display: flex; align-items: center; gap: 6px; }
.cache-note .forget-btn { background: none; border: 1px solid #4a5568; border-radius: 4px; color: #a0aec0; font-size: 11px; padding: 0 6px; cursor: pointer; }
.cache-note .forget-btn:hover { border-color: #e53e3e; color: #fc8181; }
.cache-note.forgotten { opacity: .5; text-decoration: line-through; }
.cache-note .no-data-note, .cache-note .memory-note { color: #d69e2e; }
.lookup-btn { margin-top: 6px; background: none; border: 1px solid #4a5568; border-radius: 4px; color: #a0aec0; font-size: 11.5px; padding: 2px 8px; cursor: pointer; }
.lookup-btn:hover { border-color: #63b3ed; color: #90cdf4; }
.share-memory-label { display: block; margin-top: 5px; font-size: 11.5px; color: #718096; cursor: pointer; user-select: none; }
.share-memory-label input { vertical-align: middle; margin-right: 4px; }
.raw-links { margin-top: 6px; display: flex; flex-wrap: wrap; gap: 10px; }
.raw-link { font-size: 11.5px; color: #63b3ed; text-decoration: none; }
.raw-link:hover { text-decoration: underline; }
.raw-link-error { color: #fc8181; }
.flag-btn:hover:not(:disabled) { opacity: 1; color: #ecc94b; }
.flag-btn:disabled { cursor: default; opacity: .8; }
.input-area { padding: 14px 18px; background: #1a202c; border-top: 1px solid #2d3748; display: flex; gap: 10px; align-items: flex-end; flex-shrink: 0; }
textarea { flex: 1; background: #0f1117; border: 1px solid #2d3748; border-radius: 8px; color: #e2e8f0; padding: 10px 14px; font-size: 14px; resize: none; min-height: 44px; max-height: 140px; line-height: 1.5; font-family: inherit; }
textarea:focus { outline: none; border-color: #3182ce; }
.tool-toggle { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #a0aec0; flex-shrink: 0; padding-bottom: 10px; }
.tool-toggle label { display: flex; align-items: center; gap: 4px; cursor: pointer; white-space: nowrap; }
.tool-toggle input[type=radio] { accent-color: #6b46c1; }
#spinner { color: #718096; font-size: 13px; display: none; }
#spinner.on { display: inline; }
.pane-resize-handle { position: absolute; top: 0; left: -3px; width: 6px; height: 100%; cursor: col-resize; z-index: 5; }
.pane-resize-handle:hover, .pane-resize-handle.dragging { background: #3182ce; opacity: .6; }
.tool-help-empty { color: #4a5568; font-style: italic; font-size: 13px; text-align: center; padding: 20px; }
.activity-pane { width: 340px; flex-shrink: 0; border-left: 1px solid #2d3748; display: flex; flex-direction: column; overflow: hidden; background: #0d1117; transition: width .15s ease; }
.activity-pane.collapsed { width: 40px; }
.activity-header { padding: 11px 14px; font-size: 11px; font-weight: 700; color: #4a5568; text-transform: uppercase; letter-spacing: .07em; border-bottom: 1px solid #2d3748; flex-shrink: 0; display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.activity-pane.collapsed .activity-header span { display: none; }
.activity-toggle { background: none; border: none; color: #718096; cursor: pointer; font-size: 13px; padding: 0; line-height: 1; flex-shrink: 0; }
.activity-toggle:hover { color: #e2e8f0; }
.activity-list { flex: 1; overflow-y: auto; padding: 10px; display: flex; flex-direction: column; gap: 5px; }
.activity-pane.collapsed .activity-list { display: none; }
.ae { background: #1a202c; border-radius: 5px; padding: 7px 10px; font-size: 12px; border-left: 3px solid #4a5568; }
.ae.CACHE_CHECK   { border-color: #4299e1; }
.ae.CACHE_HIT     { border-color: #68d391; }
.ae.CACHE_MISS    { border-color: #fc8181; }
.ae.CACHE_STORE   { border-color: #4299e1; }
.ae.MEMORY_SEARCH { border-color: #48bb78; }
.ae.MEMORY_FOUND  { border-color: #68d391; }
.ae.MEMORY_ITEM   { border-color: #276749; }
.ae.LLM_CALL      { border-color: #ed8936; }
.ae.LLM_RESPONSE  { border-color: #f6ad55; }
.ae.EXTRACT_TRIGGER { border-color: #9f7aea; }
.ae.SUMMARIZE_SEARCH,.ae.SUMMARIZE_FOUND,.ae.SUMMARIZE_LLM,
.ae.SUMMARIZE_STORED,.ae.SUMMARIZE_DONE,.ae.SUMMARIZE_EMPTY,
.ae.SUMMARIZE_ERROR { border-color: #b794f4; }
.ae-type   { font-weight: 700; color: #718096; font-size: 10px; letter-spacing: .05em; }
.ae-msg    { color: #e2e8f0; margin-top: 2px; }
.ae-detail { color: #718096; margin-top: 3px; font-style: italic; font-size: 11px; }
.ae-empty  { color: #4a5568; font-style: italic; font-size: 13px; text-align: center; padding: 20px; }
.results-pane { width: 340px; flex-shrink: 0; border-left: 1px solid #2d3748; display: flex; flex-direction: column; overflow: hidden; background: #0d1117; position: relative; transition: width .15s ease; }
.results-pane.collapsed { width: 40px; }
.results-header { padding: 11px 14px; font-size: 11px; font-weight: 700; color: #4a5568; text-transform: uppercase; letter-spacing: .07em; border-bottom: 1px solid #2d3748; flex-shrink: 0; display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.results-pane.collapsed .results-header span { display: none; }
.results-toggle { background: none; border: none; color: #718096; cursor: pointer; font-size: 13px; padding: 0; line-height: 1; flex-shrink: 0; }
.results-toggle:hover { color: #e2e8f0; }
.results-list { flex: 1; overflow-y: auto; padding: 10px; display: flex; flex-direction: column; gap: 8px; }
.results-pane.collapsed .results-list { display: none; }
.result-item { background: #1a202c; border-radius: 6px; padding: 9px 11px; font-size: 12px; border-left: 3px solid #4a5568; }
.result-item.ok { border-color: #68d391; }
.result-item.error { border-color: #fc8181; }
.result-item.pending { border-color: #ed8936; }
.result-tool { font-family: monospace; font-weight: 700; color: #63b3ed; font-size: 11.5px; }
.result-status { float: right; font-size: 10px; font-weight: 700; text-transform: uppercase; }
.result-item.ok .result-status { color: #68d391; }
.result-item.error .result-status { color: #fc8181; }
.result-item.pending .result-status { color: #ed8936; }
.result-body { margin-top: 6px; white-space: pre-wrap; word-break: break-word; color: #cbd5e0; font-family: monospace; font-size: 11.5px; max-height: 220px; overflow-y: auto; }
.results-empty { color: #4a5568; font-style: italic; font-size: 13px; text-align: center; padding: 20px; }
.modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: none; align-items: center; justify-content: center; z-index: 100; }
.modal-overlay.open { display: flex; }
.modal { background: #1a202c; border: 1px solid #2d3748; border-radius: 10px; width: 480px; max-width: 92vw; max-height: 86vh; overflow-y: auto; padding: 22px; }
.modal h2 { font-size: 16px; margin-bottom: 6px; }
.modal-sub { color: #a0aec0; font-size: 13px; margin-bottom: 16px; line-height: 1.5; }
.modal-field { margin-bottom: 14px; }
.modal-field label { display: block; font-size: 12px; color: #a0aec0; margin-bottom: 5px; }
.required-mark { color: #fc8181; margin-left: 3px; }
.modal-field input[type=text], .modal-field input[type=number], .modal-field select, .modal-field textarea {
  width: 100%; background: #0f1117; border: 1px solid #2d3748; border-radius: 6px; color: #e2e8f0; padding: 8px 10px; font-size: 13px; font-family: inherit; box-sizing: border-box;
}
.modal-field textarea { min-height: 60px; resize: vertical; font-family: monospace; }
.modal-field.checkbox-field { display: flex; align-items: center; gap: 8px; }
.modal-field.checkbox-field label { margin-bottom: 0; }
.modal-actions { display: flex; gap: 10px; margin-top: 18px; justify-content: flex-end; }
.tool-picker-list { display: flex; flex-direction: column; gap: 6px; max-height: 320px; overflow-y: auto; margin-bottom: 16px; }
.tool-picker-item { display: flex; align-items: flex-start; gap: 8px; padding: 8px 10px; border-radius: 6px; cursor: pointer; border: 1px solid transparent; }
.tool-picker-item:hover { background: #232b3a; }
.tool-picker-item input[type=radio] { margin-top: 3px; }
.tool-picker-name { font-family: monospace; font-size: 13px; color: #63b3ed; }
.tool-picker-desc { font-size: 11.5px; color: #718096; margin-top: 2px; }
.dataset-banner { background: #1e3a5f; border-bottom: 1px solid #2c5282; color: #90cdf4; font-size: 12.5px; padding: 7px 20px; }
.dataset-banner b { color: #bee3f8; }
.dataset-picker-list { display: flex; flex-direction: column; gap: 6px; max-height: 360px; overflow-y: auto; margin-bottom: 16px; }
.dataset-picker-item { display: flex; align-items: flex-start; gap: 8px; padding: 8px 10px; border-radius: 6px; border: 1px solid transparent; }
.dataset-picker-item:hover { background: #232b3a; }
.dataset-picker-item input[type=checkbox] { margin-top: 3px; }
.dataset-picker-name { font-family: monospace; font-size: 13px; color: #63b3ed; }
.dataset-picker-fields { font-size: 11.5px; color: #718096; margin-top: 2px; }
.dataset-picker-error { color: #fc8181; font-size: 12.5px; margin-top: 8px; min-height: 16px; }
.modal-header-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 6px; }
.modal-header-row h2 { margin-bottom: 0; }
.sql-tool-modal { width: 640px; min-width: 420px; min-height: 320px; resize: both; overflow: auto; }
.sql-tool-tab-header { font-size: 11px; font-weight: 700; color: #718096; text-transform: uppercase; letter-spacing: .07em; margin: 18px 0 8px; }
.sql-tool-help { margin-top: 18px; border-top: 1px solid #2d3748; padding-top: 14px; }
#sql-help-answer { margin-top: 10px; font-size: 13px; color: #cbd5e0; white-space: pre-wrap; }
.sql-query-details { background: #1a202c; border-radius: 6px; padding: 9px 11px; font-size: 11.5px; font-family: monospace; color: #cbd5e0; white-space: pre-wrap; word-break: break-word; }
.sql-result-table-wrap { max-height: 260px; overflow: auto; border: 1px solid #2d3748; border-radius: 6px; }
.sql-result-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.sql-result-table th, .sql-result-table td { padding: 6px 10px; text-align: left; border-bottom: 1px solid #2d3748; white-space: nowrap; }
.sql-result-table th { background: #1a202c; color: #718096; font-weight: 700; text-transform: uppercase; font-size: 10.5px; letter-spacing: .05em; position: sticky; top: 0; }
.sql-result-table td { color: #cbd5e0; }
.sql-result-table tbody tr:last-child td { border-bottom: none; }
</style></head><body>

<header>
  <h1>DragonflyDB Agent</h1>
  <span class='user-badge'>{{user_id}}</span>
  <span class='sid-badge'>{{session_id}}</span>
  <div class='header-actions'>
    <a class='back-link' href='/u/{{user_id}}/'>&#8592; Sessions</a>
    <button class='btn-secondary' onclick="window.open('/u/'+USER_ID+'/facts','_blank')">Review My Facts &amp; Preferences</button>
    <button class='btn-purple' onclick='doSummarize()'>Summarize</button>
    <button class='btn-danger'  onclick='endSession()'>End Session</button>
  </div>
</header>
<div class='dataset-banner' id='dataset-banner' style='display:none'></div>

<div class='main'>
  <div class='conv-pane'>
    <div class='messages' id='messages'>
      % for msg in history:
      <div class='msg {{msg["role"]}}'>
        <div class='msg-label'>{{msg["role"].capitalize()}}
          % if msg["role"] == "user":
          <button class='flag-btn' onclick='flagExemplar(this)' title='Flag this prompt as a good example for the Manual-Query-Mode nudge'>&#9873;</button>
          % end
        </div>
        <div class='bubble'>{{msg["content"]}}</div>
        % if msg["cache"]:
        <div class='cache-note' data-cache='{{json.dumps(msg["cache"])}}'></div>
        % end
        % if msg["path"] == "chat_memory":
        <div class='cache-note'><span class='memory-note' title='The model answered from its training and/or facts and preferences saved from your earlier messages, without querying the selected data.'>Based on agent training and/or your saved notes, not a data query</span></div>
        % end
      </div>
      % end
      % if not history:
      <div style='color:#4a5568;text-align:center;margin-top:60px;font-size:14px'>Session started. Send a message to begin.</div>
      % end
    </div>
    <div class='input-area'>
      <div class='tool-toggle' title='Chat-Only: no DragonflyDB tools. Assisted-Query: the agent decides each turn whether to look the answer up (#DFLY-ASSISTED). Manual-Query: every message uses DragonflyDB tools (#DFLY-TOOL-ON).'>
        <label><input type='radio' name='tool-mode' value='chat' checked> Chat-Only-Mode</label>
        <label><input type='radio' name='tool-mode' value='assisted'> Assisted-Query-Mode</label>
        <label><input type='radio' name='tool-mode' value='manual'> Manual-Query-Mode</label>
      </div>
      <textarea id='inp' placeholder='Select datasets to start chatting…' rows='1' disabled></textarea>
      <button class='btn-secondary' id='tools-form-btn' onclick='openToolsForm()' disabled title="Select a query mode to call a DragonflyDB tool directly">Tools Form</button>
      <button class='btn-secondary' id='sql-tool-btn' onclick='openSqlTool()' disabled title="Select a query mode to run a SQL query directly">SQL Tool</button>
      <button class='btn-primary' id='send-btn' onclick='sendMessage()' disabled>Send</button>
      <span id='spinner'>&#9203;</span>
    </div>
  </div>

  <div class='activity-pane collapsed' id='activity-pane'>
    <div class='activity-header'>
      <span>Memory &amp; LLM Activity</span>
      <button class='activity-toggle' id='activity-toggle-btn' onclick='toggleActivityPane()' title='Show activity'>&#9664;</button>
    </div>
    <div class='activity-list' id='activity-list'>
      <div class='ae-empty'>Activity will appear here as you chat.</div>
    </div>
  </div>

  <div class='results-pane collapsed' id='results-pane'>
    <div class='pane-resize-handle' id='results-resize-handle' title='Drag to resize'></div>
    <div class='results-header'>
      <span>Results</span>
      <button class='results-toggle' id='results-toggle-btn' onclick='toggleResultsPane()' title='Show results'>&#9664;</button>
    </div>
    <div class='results-list' id='results-list'>
      <div class='results-empty'>Direct tool-call results (from "Tools Form") appear here. These never go through the LLM and are never saved to memory, history, or facts.</div>
    </div>
  </div>
</div>

<div class='modal-overlay' id='tool-modal-overlay'>
  <div class='modal'>
    <div id='tool-picker-step'>
      <h2>Run a Tool Directly</h2>
      <div class='modal-sub'>Select a tool to call it directly — this bypasses the LLM entirely; the result appears in the Results pane, not the conversation, and is never saved to memory.</div>
      <div class='tool-picker-list' id='tool-picker-list'>
        <div class='tool-help-empty'>Loading tools…</div>
      </div>
      <div class='modal-actions'>
        <button class='btn-secondary' onclick='closeToolsModal()'>Cancel</button>
        <button class='btn-primary' onclick='selectTool()'>Select Tool</button>
      </div>
    </div>
    <div id='tool-args-step' style='display:none'>
      <h2 id='tool-args-title'></h2>
      <div class='modal-sub' id='tool-args-prompt'></div>
      <form id='tool-args-form'></form>
      <div class='modal-actions'>
        <button class='btn-secondary' onclick='backToToolPicker()'>&#8592; Back</button>
        <button class='btn-primary' onclick='submitToolForm()'>Run Tool</button>
      </div>
    </div>
  </div>
</div>

<div class='modal-overlay' id='sql-tool-overlay'>
  <div class='modal sql-tool-modal'>
    <div class='modal-header-row'>
      <h2>SQL Tool</h2>
      <button class='btn-secondary' onclick='dismissSqlTool()'>Dismiss</button>
    </div>
    <div class='modal-sub'>Run a read-only SQL query directly (SELECT / SHOW TABLES / DESCRIBE) — bypasses the LLM; never saved to memory, history, or facts. This panel stays open across queries until you click Dismiss.</div>
    <div class='modal-field'>
      <label for='sql-tool-input'>SQL query</label>
      <textarea id='sql-tool-input' placeholder='SHOW TABLES;&#10;&#10;SELECT CURRENT_CITY, COUNT(*) AS cnt FROM idx_takearide_vehicles&#10;GROUP BY CURRENT_CITY ORDER BY cnt DESC LIMIT 5;'></textarea>
    </div>
    <div class='modal-actions' style='justify-content:flex-start'>
      <button class='btn-primary' onclick='runSqlTool()'>Run Query</button>
    </div>

    <div class='sql-tool-tab-header'>Most recent query</div>
    <div class='results-list' id='sql-tool-results'>
      <div class='results-empty'>Run a query to see its result here.</div>
    </div>

    <div class='sql-tool-help'>
      <button class='btn-secondary' onclick='toggleSqlHelp()'>Get Help</button>
      <div id='sql-help-panel' style='display:none'>
        <div class='modal-field'>
          <label for='sql-help-question'>Ask about the most recent query (works whether Tool is On or Off)</label>
          <textarea id='sql-help-question' placeholder='e.g. why did this return no rows?'></textarea>
        </div>
        <div class='modal-actions' style='justify-content:flex-start'>
          <button class='btn-primary' onclick='askSqlHelp()'>Ask</button>
        </div>
        <div id='sql-help-answer'></div>
      </div>
    </div>
  </div>
</div>

<div class='modal-overlay' id='dataset-modal-overlay'>
  <div class='modal'>
    <h2>Which datasets are you interested in?</h2>
    <div class='modal-sub'>Pick the datasets this session should be about. Messages unrelated to them will be politely declined instead of sent to the model. This choice is locked for the session — start a new session to pick differently.</div>
    <div class='dataset-picker-list' id='dataset-picker-list'>
      <div class='tool-help-empty'>Loading datasets…</div>
    </div>
    <div class='modal-field checkbox-field'>
      <input type='checkbox' id='shared-memory-optin'>
      <label for='shared-memory-optin'>Make this part of shared memory &mdash; lets me flag individual responses this session to share with other opted-in users, and lets this session benefit from theirs. Locked for the session.</label>
    </div>
    <div class='dataset-picker-error' id='dataset-picker-error'></div>
    <div class='modal-actions'>
      <button class='btn-primary' onclick='submitDatasetSelection()'>Start Chatting</button>
    </div>
  </div>
</div>

<div class='modal-overlay' id='sql-wizard-overlay'>
  <div class='modal'>
    <h2>Which table and columns should I use?</h2>
    <div class='modal-sub'>Pick the table and column(s) this question should be answered from, then Run to get your answer.</div>
    <div class='modal-field'>
      <label for='sql-wizard-table-select'>Table</label>
      <select id='sql-wizard-table-select' onchange='onSqlWizardTableChange()'></select>
    </div>
    <div class='modal-field'>
      <label>Columns</label>
      <div class='dataset-picker-list' id='sql-wizard-columns-list'>
        <div class='tool-help-empty'>Pick a table first.</div>
      </div>
    </div>
    <div class='dataset-picker-error' id='sql-wizard-error'></div>
    <div class='modal-actions'>
      <button class='btn-secondary' onclick='cancelSqlWizard()'>Cancel</button>
      <button class='btn-primary' onclick='submitSqlWizard()'>Run</button>
    </div>
  </div>
</div>

<script>
const USER_ID = {{!json.dumps(user_id)}};
const SID     = {{!json.dumps(session_id)}};
const BASE    = '/u/' + USER_ID + '/chat/' + SID;
const TOOL_JSON_NUDGE_ENABLED = {{!json.dumps(tool_json_nudge_enabled)}};
const TOOL_JSON_NUDGE_TEXT    = {{!json.dumps(tool_json_nudge_text)}};
let sessionEnded = false;
// Fire cleanup (final extraction + summarization) if the tab/window is closed
// without clicking "End Session" -- sendBeacon fires-and-forgets the request
// without blocking or delaying the unload. Guarded by sessionEnded so the
// explicit End Session flow (which already sent its own beacon) doesn't
// trigger a redundant second cleanup when its own redirect unloads the page.
window.addEventListener('pagehide', () => {
  if (!sessionEnded) navigator.sendBeacon(BASE + '/end');
});

function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function renderActivity(entries) {
  const el = document.getElementById('activity-list');
  if (!entries || !entries.length) { el.innerHTML = "<div class='ae-empty'>No activity recorded.</div>"; return; }
  el.innerHTML = entries.map(e =>
    `<div class='ae ${esc(e.type)}'><div class='ae-type'>${esc(e.type)}</div><div class='ae-msg'>${esc(e.msg)}</div>${e.detail ? `<div class='ae-detail'>${esc(e.detail)}</div>` : ''}</div>`
  ).join('');
  el.scrollTop = el.scrollHeight;
}
function toggleActivityPane() {
  const pane = document.getElementById('activity-pane');
  const btn = document.getElementById('activity-toggle-btn');
  const collapsed = pane.classList.toggle('collapsed');
  btn.innerHTML = collapsed ? '&#9664;' : '&#9654;';
  btn.title = collapsed ? 'Show activity' : 'Hide activity';
}
function initPaneResize(handleId, paneId, minWidth, maxWidth) {
  const handle = document.getElementById(handleId);
  const pane = document.getElementById(paneId);
  let startX = 0, startWidth = 0;

  function onMouseMove(e) {
    const newWidth = Math.max(minWidth, Math.min(maxWidth, startWidth + (startX - e.clientX)));
    pane.style.width = newWidth + 'px';
  }
  function onMouseUp() {
    handle.classList.remove('dragging');
    document.body.style.userSelect = '';
    document.removeEventListener('mousemove', onMouseMove);
    document.removeEventListener('mouseup', onMouseUp);
  }
  handle.addEventListener('mousedown', function(e) {
    startX = e.clientX;
    startWidth = pane.getBoundingClientRect().width;
    handle.classList.add('dragging');
    document.body.style.userSelect = 'none';
    document.addEventListener('mousemove', onMouseMove);
    document.addEventListener('mouseup', onMouseUp);
    e.preventDefault();
  });
}
initPaneResize('results-resize-handle', 'results-pane', 200, 720);

// ── Dataset picker (session-level semantic routing) ─────────────────────────
// On load: if this session already has a locked-in dataset selection, just
// show the banner and enable chat. Otherwise block chat behind a modal until
// the user checks at least one dataset -- see app.py's chat_select_datasets
// and is_message_on_topic for how the choice then scopes every later message.

let SHARED_MEMORY_ENABLED = false;

function applyDatasetSelection(datasets, sharedMemory) {
  SHARED_MEMORY_ENABLED = !!sharedMemory;
  document.getElementById('dataset-modal-overlay').classList.remove('open');
  const inp = document.getElementById('inp');
  const sendBtn = document.getElementById('send-btn');
  inp.disabled = false;
  sendBtn.disabled = false;
  inp.placeholder = 'Type a message… (Enter to send, Shift+Enter for newline)';
  const banner = document.getElementById('dataset-banner');
  const names = datasets.map(d => d.name).join(', ');
  const sharedNote = SHARED_MEMORY_ENABLED ? ' &middot; <b>shared memory on</b>' : '';
  banner.innerHTML = `Datasets in scope for this session: <b>${esc(names)}</b>${sharedNote}`;
  banner.style.display = 'block';
}

function renderDatasetPicker(catalog) {
  const el = document.getElementById('dataset-picker-list');
  document.getElementById('dataset-modal-overlay').classList.add('open');
  if (!catalog.length) {
    el.innerHTML = "<div class='tool-help-empty'>No datasets available yet — an administrator needs to build a search index before this session can start.</div>";
    return;
  }
  el.innerHTML = catalog.map(ds => {
    const fields = (ds.fields || []).map(f => f.name).join(', ');
    return `<label class='dataset-picker-item'>
      <input type='checkbox' value='${esc(ds.name)}'>
      <span><div class='dataset-picker-name'>${esc(ds.name)}</div><div class='dataset-picker-fields'>${esc(fields) || '(no fields)'}</div></span>
    </label>`;
  }).join('');
}

async function submitDatasetSelection() {
  const checked = Array.from(document.querySelectorAll('#dataset-picker-list input[type=checkbox]:checked')).map(c => c.value);
  const sharedMemory = document.getElementById('shared-memory-optin').checked;
  const errEl = document.getElementById('dataset-picker-error');
  if (!checked.length) { errEl.textContent = 'Pick at least one dataset.'; return; }
  errEl.textContent = '';
  try {
    const r = await fetch(BASE + '/select_datasets', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({datasets: checked, shared_memory: sharedMemory}),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    applyDatasetSelection(d.datasets, d.shared_memory);
  } catch(e) {
    errEl.textContent = 'Failed to save selection: ' + e.message;
  }
}

async function checkDatasetSelection() {
  try {
    const r = await fetch(BASE + '/dataset_selection');
    const d = await r.json();
    if (d.datasets) { applyDatasetSelection(d.datasets, d.shared_memory); return; }
    const catalogResp = await fetch(BASE + '/datasets');
    renderDatasetPicker(await catalogResp.json());
  } catch(e) {
    document.getElementById('dataset-picker-list').innerHTML =
      "<div class='tool-help-empty'>Failed to load datasets: " + esc(e.message) + "</div>";
    document.getElementById('dataset-modal-overlay').classList.add('open');
  }
}
checkDatasetSelection();

// ── Results pane ─────────────────────────────────────────────────────────────
// Fed only by direct tool calls from the "Tools Form" modal below -- never by
// the chat pipeline. These results are shown raw (success or error, exactly
// as the tool returned it) and are never sent through the LLM or written to
// session history/memory/facts, by construction: the /tools_call route
// they come from doesn't touch any of that.

function toggleResultsPane() {
  const pane = document.getElementById('results-pane');
  const btn = document.getElementById('results-toggle-btn');
  const collapsed = pane.classList.toggle('collapsed');
  btn.innerHTML = collapsed ? '&#9664;' : '&#9654;';
  btn.title = collapsed ? 'Show results' : 'Hide results';
}
function expandResultsPane() {
  const pane = document.getElementById('results-pane');
  if (!pane.classList.contains('collapsed')) return;
  pane.classList.remove('collapsed');
  const btn = document.getElementById('results-toggle-btn');
  btn.innerHTML = '&#9654;';
  btn.title = 'Hide results';
}
function addResultPlaceholder(toolName) {
  const el = document.getElementById('results-list');
  const empty = el.querySelector('.results-empty');
  if (empty) empty.remove();
  const div = document.createElement('div');
  div.className = 'result-item pending';
  div.id = 'result-pending';
  div.innerHTML = `<span class='result-tool'>${esc(toolName)}</span><span class='result-status'>Running&hellip;</span>`;
  el.prepend(div);
  expandResultsPane();
}
function renderToolResult(toolName, ok, result, error) {
  const el = document.getElementById('results-list');
  const pending = document.getElementById('result-pending');
  if (pending) pending.remove();
  const div = document.createElement('div');
  div.className = 'result-item ' + (ok ? 'ok' : 'error');
  const body = ok ? (result || '(empty result)') : (error || 'Unknown error');
  div.innerHTML = `<span class='result-tool'>${esc(toolName)}</span><span class='result-status'>${ok ? 'OK' : 'ERROR'}</span><div class='result-body'>${esc(body)}</div>`;
  el.prepend(div);
}

// ── Tools Form modal ─────────────────────────────────────────────────────────
// Step 1: pick a tool (list fetched once from /tools_schema, which reflects
// the real bound MCP tools/schemas). Step 2: a tool-specific form built by
// that tool's entry in TOOL_FORMS below (falls back to a generic schema-
// derived form for any tool without a hand-written entry). Submitting calls
// /tools_call directly -- no LLM involved at any point in this flow.

let TOOLS_SCHEMA = null; // {name: {name, description, schema}}

function fld(name, label, type, opts) {
  return Object.assign({name, label, type, required: false, placeholder: ''}, opts || {});
}

// Generic fallback: derive a plain field list from a tool's raw JSON schema
// alone, for any tool that doesn't have a hand-written TOOL_FORMS entry below
// (keeps newly-added tools usable immediately, without a matching UI entry).
function genericFieldsFromSchema(schema) {
  const properties = (schema && schema.properties) || {};
  const required = new Set((schema && schema.required) || []);
  return Object.keys(properties).map(name => {
    const propSchema = properties[name] || {};
    const types = [];
    if (propSchema.type) types.push(propSchema.type);
    (propSchema.anyOf || []).forEach(s => { if (s.type) types.push(s.type); });
    let type = 'text';
    if (types.includes('boolean')) type = 'checkbox';
    else if (types.includes('array') || types.includes('object')) type = 'textarea';
    else if (types.includes('integer') || types.includes('number')) type = 'number';
    return fld(name, name, type, {required: required.has(name)});
  });
}

// One entry per currently-registered DragonflyDB MCP tool -- friendly labels/
// placeholders/widget choices tailored to what that tool actually expects,
// instead of a one-size-fits-all rendering of the raw schema. `note` (optional)
// appends a tool-specific caveat after the auto-generated "this tool requires
// N arguments" sentence.
const TOOL_FORMS = {
  list_search_indexes: () => ({
    fields: [ fld('index', 'Index name (leave blank to list all)', 'text', {placeholder: 'idx_takearide_vehicles'}) ],
  }),
  sample_data: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('count', 'Sample count', 'number', {placeholder: '3'}),
    ],
  }),
  ft_search: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('query', 'Query (RediSearch syntax, "*" for everything)', 'text', {required: true, placeholder: '@CURRENT_CITY:{paris}'}),
      fld('limit', 'Limit', 'number', {placeholder: '10'}),
      fld('offset', 'Offset', 'number', {placeholder: '0'}),
      fld('return_fields', 'Return fields (comma-separated)', 'text', {placeholder: 'CURRENT_CITY, VEHICLE_TYPE'}),
      fld('sort_by', 'Sort by field', 'text'),
      fld('sort_desc', 'Sort descending', 'checkbox'),
      fld('no_content', 'No content (IDs only)', 'checkbox'),
      fld('params', 'Query params as JSON', 'textarea', {placeholder: '{"paramName": "value"}'}),
      fld('dialect', 'Dialect', 'number', {placeholder: '2'}),
    ],
  }),
  ft_aggregate: () => ({
    note: 'Prefer numeric_aggregate for simple counts/totals — use this only for pipelines it can’t express.',
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('query', 'Query ("*" for everything)', 'text', {required: true, placeholder: '@CURRENT_CITY:{paris} @VEHICLE_TYPE:{scooter}'}),
      fld('pipeline', 'Pipeline (GROUPBY/REDUCE/SORTBY/LIMIT)', 'textarea', {placeholder: 'GROUPBY 0 REDUCE COUNT 0 AS num'}),
      fld('dialect', 'Dialect', 'number', {placeholder: '2'}),
    ],
  }),
  numeric_aggregate: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('numeric_field', 'Numeric field (any real field if stat=COUNT)', 'text', {required: true, placeholder: 'VEHICLE_ID'}),
      fld('stat', 'Stat', 'select', {required: true, options: ['COUNT', 'SUM', 'AVG', 'MIN', 'MAX']}),
      fld('group_by', 'Group by field(s) (comma-separated)', 'text', {placeholder: 'CURRENT_CITY, VEHICLE_TYPE'}),
      fld('filters', 'Filters as JSON', 'textarea', {placeholder: '{"CURRENT_CITY": "paris", "VEHICLE_TYPE": "scooter"}'}),
      fld('limit', 'Limit', 'number', {placeholder: '100'}),
    ],
  }),
  sql_query: () => ({
    note: 'SELECT / SHOW TABLES / DESCRIBE run immediately, translated to FT.SEARCH/FT.AGGREGATE (the exact command comes back as "dragonfly_command"). INSERT/UPDATE are recognized but never run from here — they come back with instructions to confirm via POST .../confirm_command (librarian accounts only). DELETE/DROP/CREATE/ALTER are rejected outright.',
    fields: [
      fld('sql', 'SQL query', 'textarea', {required: true, placeholder: 'SHOW TABLES;\n\nSELECT CURRENT_CITY, COUNT(*) AS cnt FROM idx_takearide_vehicles\nGROUP BY CURRENT_CITY ORDER BY cnt DESC LIMIT 5;'}),
    ],
  }),
  build_filter_query: () => ({
    note: 'Feed the returned "query" string into ft_search/ft_aggregate, or into vector_search’s/hybrid_search’s filter_expression.',
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('filters', 'Filters as JSON (TAG/NUMERIC/TEXT, ANDed; list = OR match for TAG, [min, max] for NUMERIC)', 'textarea', {required: true, placeholder: '{"CURRENT_CITY": "paris", "VEHICLE_TYPE": ["scooter", "bike"]}'}),
    ],
  }),
  zoo_revenue_totals_by_item: () => ({ fields: [] }),
  tag_values: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('field', 'TAG field name', 'text', {required: true, placeholder: 'VEHICLE_TYPE'}),
    ],
  }),
  search_text: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_musicequipment_reviews'}),
      fld('field', 'TEXT field name', 'text', {required: true, placeholder: 'reviewText'}),
      fld('phrase', 'Phrase to search for', 'text', {required: true, placeholder: 'guitar strings'}),
      fld('limit', 'Limit', 'number', {placeholder: '5'}),
    ],
  }),
  search_numeric: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_musicequipment_reviews'}),
      fld('field', 'NUMERIC field name', 'text', {required: true, placeholder: 'helpful_1'}),
      fld('value', 'Value (a number, or [min, max] for a range)', 'text', {required: true, placeholder: '300 or [5, 10]'}),
      fld('limit', 'Limit', 'number', {placeholder: '5'}),
    ],
  }),
  search_tag: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('field', 'TAG field name', 'text', {required: true, placeholder: 'CURRENT_CITY'}),
      fld('value', 'Value (or comma-separated for an OR match)', 'text', {required: true, placeholder: 'paris'}),
      fld('limit', 'Limit', 'number', {placeholder: '5'}),
    ],
  }),
  search_geo: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}),
      fld('field', 'GEO field name', 'text', {required: true}),
      fld('lon', 'Longitude', 'number', {required: true, placeholder: '2.3522'}),
      fld('lat', 'Latitude', 'number', {required: true, placeholder: '48.8566'}),
      fld('radius', 'Radius', 'number', {required: true, placeholder: '5'}),
      fld('unit', 'Unit', 'select', {options: ['km', 'm', 'mi', 'ft']}),
      fld('limit', 'Limit', 'number', {placeholder: '5'}),
    ],
  }),
  search_geoshape: () => ({
    note: 'Known limitation: this Dragonfly build doesn’t support GEOSHAPE fields — this call will likely fail.',
    fields: [
      fld('index', 'Index name', 'text', {required: true}),
      fld('field', 'GEOSHAPE field name', 'text', {required: true}),
      fld('wkt', 'WKT shape', 'text', {required: true, placeholder: 'POINT(2.3522 48.8566)'}),
      fld('relation', 'Relation', 'select', {options: ['WITHIN', 'CONTAINS']}),
      fld('limit', 'Limit', 'number', {placeholder: '5'}),
    ],
  }),
  review_rating_counts: () => ({
    fields: [
      fld('index', 'Index name', 'text', {placeholder: 'idx_musicequipment_reviews'}),
      fld('overall_field', 'Overall rating field', 'text', {placeholder: 'overall'}),
      fld('helpful_not_field', 'Helpful-no field', 'text', {placeholder: 'helpful_0'}),
      fld('helpful_yes_field', 'Helpful-yes field', 'text', {placeholder: 'helpful_1'}),
      fld('positive_min', 'Positive threshold (>=)', 'number', {placeholder: '4'}),
      fld('negative_max', 'Negative threshold (<=)', 'number', {placeholder: '2'}),
      fld('min_helpful_ratio', 'Min helpful ratio (0-1)', 'number', {placeholder: '0.5'}),
    ],
  }),
  vehicle_color_presentation: () => ({
    fields: [ fld('index', 'Index name', 'text', {placeholder: 'idx_takearide_vehicles'}) ],
  }),
  vector_search: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true}),
      fld('text', 'Text to embed and search for', 'text', {required: true, placeholder: 'comfortable red bike'}),
      fld('vector_field', 'Vector field (auto-detects if only one)', 'text'),
      fld('limit', 'Limit', 'number', {placeholder: '10'}),
      fld('return_fields', 'Return fields (comma-separated)', 'text'),
      fld('filter_expression', 'Filter expression (ft_search syntax)', 'text', {placeholder: '@CURRENT_CITY:{paris}'}),
    ],
  }),
  hybrid_search: () => ({
    fields: [
      fld('index', 'Index name', 'text', {required: true}),
      fld('text', 'Text (used for full-text QUERY and embedded for KNN)', 'text', {required: true, placeholder: 'wireless keyboard'}),
      fld('query', 'Override full-text query (defaults to text)', 'text'),
      fld('vector_field', 'Vector field (auto-detects if only one)', 'text'),
      fld('limit', 'Limit', 'number', {placeholder: '10'}),
      fld('return_fields', 'Return fields (comma-separated)', 'text'),
    ],
  }),
  topk_reserve: () => ({
    fields: [
      fld('key', 'Top-K key name', 'text', {required: true, placeholder: 'topk:my_key'}),
      fld('k', 'K (top items to track)', 'number', {required: true, placeholder: '100'}),
      fld('width', 'Width', 'number', {placeholder: '8'}),
      fld('depth', 'Depth', 'number', {placeholder: '7'}),
      fld('decay', 'Decay', 'number', {placeholder: '0.9'}),
    ],
  }),
  topk_add: () => ({
    fields: [
      fld('key', 'Top-K key name', 'text', {required: true}),
      fld('items', 'Items (comma-separated, or JSON array)', 'textarea', {required: true, placeholder: 'item1, item2, item3'}),
    ],
  }),
  topk_incrby: () => ({
    fields: [
      fld('key', 'Top-K key name', 'text', {required: true}),
      fld('items', 'Items (comma-separated, or JSON array)', 'textarea', {required: true, placeholder: 'item1, item2'}),
      fld('increments', 'Increments (comma-separated ints, parallel to items)', 'textarea', {required: true, placeholder: '5, 10'}),
    ],
  }),
  topk_query: () => ({
    fields: [
      fld('key', 'Top-K key name', 'text', {required: true}),
      fld('items', 'Items (comma-separated, or JSON array)', 'textarea', {required: true, placeholder: 'item1, item2'}),
    ],
  }),
  topk_count: () => ({
    fields: [
      fld('key', 'Top-K key name', 'text', {required: true}),
      fld('items', 'Items (comma-separated, or JSON array)', 'textarea', {required: true, placeholder: 'item1, item2'}),
    ],
  }),
  topk_list: () => ({
    fields: [
      fld('key', 'Top-K key name', 'text', {required: true}),
      fld('with_count', 'Include counts', 'checkbox'),
    ],
  }),
  topk_info: () => ({
    fields: [ fld('key', 'Top-K key name', 'text', {required: true}) ],
  }),
  run_readonly_lua: () => ({
    note: 'Only read-only Redis commands are allowed inside the script.',
    fields: [
      fld('script', 'Lua script', 'textarea', {required: true, placeholder: "return redis.call('GET', KEYS[1])"}),
      fld('keys', 'KEYS (comma-separated)', 'text', {placeholder: 'mykey'}),
      fld('args', 'ARGV (comma-separated)', 'text'),
    ],
  }),
  redis_command: () => ({
    note: 'Administrative/destructive commands (FLUSHALL, CONFIG, SHUTDOWN, ...) are blocked.',
    fields: [
      fld('command', 'Redis/Dragonfly command', 'text', {required: true, placeholder: 'HGETALL'}),
      fld('args', 'Command arguments (comma-separated)', 'text', {placeholder: 'mykey'}),
    ],
  }),
  find_join_candidates: () => ({
    fields: [ fld('index', 'Index name', 'text', {required: true, placeholder: 'idx_takearide_vehicles'}) ],
  }),
  build_join_index: () => ({
    fields: [
      fld('index1', 'First index', 'text', {required: true}),
      fld('index2', 'Second index', 'text', {required: true}),
      fld('field1', 'Field on first index', 'text', {required: true}),
      fld('field2', 'Field on second index (defaults to field1)', 'text'),
      fld('demo', 'Demo mode', 'checkbox'),
      fld('force', 'Force rebuild', 'checkbox'),
      fld('max_rows', 'Max rows', 'number', {placeholder: '50000'}),
    ],
  }),
  query_via_join: () => ({
    fields: [
      fld('join_index', 'Join index name', 'text', {required: true}),
      fld('source_index', 'Source index', 'text', {required: true}),
      fld('source_query', 'Source query (ft_search syntax)', 'text', {required: true, placeholder: '@START_ADDRESS:"123 Main St"'}),
      fld('target_field', 'Target field to return', 'text', {required: true, placeholder: 'VEHICLE_TYPE'}),
      fld('limit', 'Limit', 'number', {placeholder: '20'}),
    ],
  }),
  create_embeddings: () => ({
    fields: [
      fld('key_prefix', 'Key prefix', 'text', {required: true, placeholder: 'takearide:vehicle:'}),
      fld('key_type', 'Key type', 'select', {required: true, options: ['hash', 'json']}),
      fld('source_attribute', 'Source attribute (text to embed)', 'text', {required: true, placeholder: 'description'}),
      fld('embedding_attribute', 'Embedding attribute name', 'text', {placeholder: 'embedding'}),
      fld('timestamp_attribute', 'Timestamp attribute name', 'text', {placeholder: 'embedding_last_updated'}),
      fld('staleness_seconds', 'Re-embed if older than N seconds', 'number'),
      fld('batch_size', 'Batch size', 'number', {placeholder: '256'}),
      fld('limit', 'Limit keys processed', 'number'),
    ],
  }),
  help: () => ({ fields: [] }),
  doc: () => ({ fields: [] }),
};

function getToolFormSpec(name, schema) {
  const custom = TOOL_FORMS[name];
  if (custom) return custom();
  return { fields: genericFieldsFromSchema(schema) };
}

const NUM_WORDS = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten'];
function numWord(n) { return n <= 10 ? NUM_WORDS[n] : String(n); }

// 'chat' | 'assisted' | 'manual' -- the selected Chat-Only / Assisted-Query /
// Manual-Query radio.
function currentMode() { return document.querySelector('input[name="tool-mode"]:checked').value; }

async function openToolsForm() {
  // Belt-and-suspenders: the button itself is disabled in Chat-Only-Mode, but
  // guard here too in case this ever gets invoked another way.
  if (currentMode() === 'chat') return;
  document.getElementById('tool-modal-overlay').classList.add('open');
  showToolPickerStep();
  if (!TOOLS_SCHEMA) {
    document.getElementById('tool-picker-list').innerHTML = "<div class='tool-help-empty'>Loading tools&hellip;</div>";
    try {
      const r = await fetch(BASE + '/tools_schema');
      const d = await r.json();
      TOOLS_SCHEMA = {};
      (d.tools || []).forEach(t => { TOOLS_SCHEMA[t.name] = t; });
    } catch (e) {
      document.getElementById('tool-picker-list').innerHTML = `<div class='tool-help-empty'>Failed to load tools: ${esc(e.message)}</div>`;
      return;
    }
  }
  renderToolPicker();
}
function renderToolPicker() {
  const el = document.getElementById('tool-picker-list');
  const names = Object.keys(TOOLS_SCHEMA).sort();
  if (!names.length) { el.innerHTML = "<div class='tool-help-empty'>No tools available.</div>"; return; }
  el.innerHTML = names.map((name, i) => {
    const desc = (TOOLS_SCHEMA[name].description || '').split('\n')[0].slice(0, 140);
    return `<label class='tool-picker-item'>
      <input type='radio' name='tool-pick' value='${esc(name)}'${i === 0 ? ' checked' : ''}>
      <div>
        <div class='tool-picker-name'>${esc(name)}</div>
        <div class='tool-picker-desc'>${esc(desc)}</div>
      </div>
    </label>`;
  }).join('');
}
function showToolPickerStep() {
  document.getElementById('tool-picker-step').style.display = '';
  document.getElementById('tool-args-step').style.display = 'none';
}
function closeToolsModal() {
  document.getElementById('tool-modal-overlay').classList.remove('open');
}
function backToToolPicker() { showToolPickerStep(); }

function selectTool() {
  const picked = document.querySelector('input[name="tool-pick"]:checked');
  if (!picked) return;
  const name = picked.value;
  const info = TOOLS_SCHEMA[name] || {};
  renderToolArgsForm(name, getToolFormSpec(name, info.schema));
  document.getElementById('tool-picker-step').style.display = 'none';
  document.getElementById('tool-args-step').style.display = '';
}

// Per-tool form state (field values + a freeform note) persisted in
// sessionStorage, scoped to this user+chat session -- so reopening a tool's
// form later in the same session pre-fills what was last typed instead of
// starting blank every time. Cleared automatically when the tab/session ends
// (sessionStorage), and namespaced by USER_ID+SID so switching chat sessions
// in the same tab doesn't leak one session's values into another's.
function toolFormStorageKey(toolName) {
  return 'toolForm:' + USER_ID + ':' + SID + ':' + toolName;
}
function loadToolFormState(toolName) {
  try { return JSON.parse(sessionStorage.getItem(toolFormStorageKey(toolName)) || '{}'); }
  catch (e) { return {}; }
}
function persistToolFormState(name, fields) {
  const args = {};
  for (const f of fields) {
    const el = document.getElementById('tf_' + f.name);
    if (!el) continue;
    args[f.name] = f.type === 'checkbox' ? String(el.checked) : el.value;
  }
  const noteEl = document.getElementById('tool-note');
  try {
    sessionStorage.setItem(toolFormStorageKey(name), JSON.stringify({args, note: noteEl ? noteEl.value : ''}));
  } catch (e) { /* storage unavailable/full -- the note/prior args are a convenience, not required */ }
}

function renderToolArgsForm(name, spec) {
  document.getElementById('tool-args-title').textContent = name;
  const fields = spec.fields || [];
  const required = fields.filter(f => f.required).length;
  const optional = fields.length - required;
  let prompt;
  if (!fields.length) {
    prompt = 'This tool takes no arguments — click "Run Tool" to call it.';
  } else {
    prompt = `This tool requires ${numWord(required)} argument${required === 1 ? '' : 's'}` +
             (optional ? ` (plus ${numWord(optional)} optional)` : '') +
             ': please fill in the form with the field names and values you wish to use.';
  }
  if (spec.note) prompt += ' ' + spec.note;
  document.getElementById('tool-args-prompt').textContent = prompt;

  const saved = loadToolFormState(name);
  const savedArgs = saved.args || {};

  const form = document.getElementById('tool-args-form');
  const fieldsHtml = fields.map(f => {
    const reqAttr = f.required ? ' required' : '';
    const mark = f.required ? "<span class='required-mark'>*</span>" : '';
    const id = 'tf_' + f.name;
    const savedVal = savedArgs[f.name];
    if (f.type === 'checkbox') {
      return `<div class='modal-field checkbox-field'>
        <input type='checkbox' id='${id}' name='${esc(f.name)}'${savedVal === 'true' ? ' checked' : ''}>
        <label for='${id}'>${esc(f.label)}${mark}</label>
      </div>`;
    }
    if (f.type === 'select') {
      const opts = (f.options || []).map(o => `<option value='${esc(o)}'${o === savedVal ? ' selected' : ''}>${esc(o)}</option>`).join('');
      return `<div class='modal-field'>
        <label for='${id}'>${esc(f.label)}${mark}</label>
        <select id='${id}' name='${esc(f.name)}'${reqAttr}>${opts}</select>
      </div>`;
    }
    if (f.type === 'textarea') {
      return `<div class='modal-field'>
        <label for='${id}'>${esc(f.label)}${mark}</label>
        <textarea id='${id}' name='${esc(f.name)}' placeholder='${esc(f.placeholder || '')}'${reqAttr}>${esc(savedVal || '')}</textarea>
      </div>`;
    }
    const inputType = f.type === 'number' ? 'number' : 'text';
    const step = f.type === 'number' ? " step='any'" : '';
    return `<div class='modal-field'>
      <label for='${id}'>${esc(f.label)}${mark}</label>
      <input type='${inputType}'${step} id='${id}' name='${esc(f.name)}' placeholder='${esc(f.placeholder || '')}' value='${esc(savedVal || '')}'${reqAttr}>
    </div>`;
  }).join('');

  const noteHtml = `<div class='modal-field'>
    <label for='tool-note'>Notes (kept for this session; not sent to the tool)</label>
    <textarea id='tool-note' placeholder='Scratch notes — e.g. why this query, what to try next'>${esc(saved.note || '')}</textarea>
  </div>`;

  form.innerHTML = fieldsHtml + noteHtml;
  form.dataset.toolName = name;
  form.dataset.fields = JSON.stringify(fields);
  form.oninput = form.onchange = () => persistToolFormState(name, fields);
}

async function submitToolForm() {
  const form = document.getElementById('tool-args-form');
  const toolName = form.dataset.toolName;
  const fields = JSON.parse(form.dataset.fields || '[]');
  if (!form.reportValidity()) return;

  const args = {};
  for (const f of fields) {
    const el = document.getElementById('tf_' + f.name);
    if (!el) continue;
    if (f.type === 'checkbox') { args[f.name] = el.checked ? 'true' : 'false'; continue; }
    const val = el.value.trim();
    if (val === '') continue; // omit empty optional fields so the tool's own default applies
    args[f.name] = val;
  }

  closeToolsModal();
  addResultPlaceholder(toolName);
  try {
    const r = await fetch(BASE + '/tools_call', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: toolName, args}),
    });
    const d = await r.json();
    renderToolResult(toolName, !!d.ok, d.result, d.error);
  } catch (e) {
    renderToolResult(toolName, false, null, e.message);
  }
}

// The brain icon under a reply that came from (or was just saved to) the
// semantic cache, with a Forget button when this user owns the entry.
function cacheNoteHtml(cache) {
  const title = cache.status === 'hit'
    ? (cache.forgettable ? 'Answered from the semantic cache' : 'Answered from shared memory (cached by another user)')
    : 'Saved to the semantic cache: a similar question will get this answer';
  const forget = cache.forgettable
    ? ` <button class='forget-btn' onclick='forgetEntry(this, "${esc(cache.entry_id)}", "${esc(cache.status)}")' title='Delete this cached answer so the question is answered fresh next time'>Forget</button>`
    : '';
  // Only non-tool answers are ever cached, so the brain icon also marks a
  // reply no query produced.
  return `<span title="${esc(title)}">&#129504; ${cache.status === 'hit' ? 'cached answer' : 'cached'}</span>`
    + `<span class='no-data-note' title="${esc(noDataTitle())}">Answer not based on data</span>${forget}`;
}
function noDataTitle() {
  const base = 'The model answered without querying the selected data.';
  return currentMode() === 'chat' ? base + ' Switch to Assisted mode to have answers looked up in the data.' : base;
}
function refreshNoDataNotes() {
  document.querySelectorAll('.no-data-note').forEach(el => { el.title = noDataTitle(); });
}
async function forgetEntry(btn, entryId, status) {
  if (!confirm('Forget this cached answer? The next similar question will be answered fresh.')) return;
  btn.disabled = true;
  try {
    const r = await fetch(BASE + '/forget_entry', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({entry_id: entryId, status})});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'forget failed');
    const note = btn.parentElement;
    note.classList.add('forgotten');
    note.title = 'Removed from the semantic cache';
    btn.remove();
  } catch (e) { btn.disabled = false; alert('Forget failed: ' + e.message); }
}
document.querySelectorAll('.cache-note[data-cache]').forEach(el => {
  el.innerHTML = cacheNoteHtml(JSON.parse(el.dataset.cache));
});

function addMsg(role, content, cacheEntryId, toolLogRefs, cache) {
  const msgs = document.getElementById('messages');
  const d = document.createElement('div');
  d.className = 'msg ' + role;
  const flagBtn = role === 'user'
    ? " <button class='flag-btn' onclick='flagExemplar(this)' title='Flag this prompt as a good example for the Manual-Query-Mode nudge'>&#9873;</button>"
    : '';
  const shareHtml = (role === 'assistant' && cacheEntryId)
    ? `<label class='share-memory-label'><input type='checkbox' onchange='shareEntry(this, "${esc(cacheEntryId)}")'> Add to shared memory</label>`
    : '';
  // Raw-result links: one per tool call this turn made, straight to the
  // stored toollog: entry (see app.py's /tool_log/<entry_id> route) -- opens
  // exactly what the tool returned, with no LLM summarization involved.
  const rawLinksHtml = (role === 'assistant' && toolLogRefs && toolLogRefs.length)
    ? `<div class='raw-links'>${toolLogRefs.map(r =>
        `<a href='${BASE}/tool_log/${encodeURIComponent(r.entry_id)}' target='_blank' rel='noopener' class='raw-link${r.success ? '' : ' raw-link-error'}'>view raw: ${esc(r.tool)}</a>`
      ).join(' ')}</div>`
    : '';
  const cacheHtml = (role === 'assistant' && cache) ? `<div class='cache-note'>${cacheNoteHtml(cache)}</div>` : '';
  d.innerHTML = `<div class='msg-label'>${role.charAt(0).toUpperCase()+role.slice(1)}${flagBtn}</div><div class='bubble'>${esc(content)}</div>${cacheHtml}${shareHtml}${rawLinksHtml}`;
  msgs.appendChild(d); msgs.scrollTop = msgs.scrollHeight;
}
async function shareEntry(checkbox, entryId) {
  checkbox.disabled = true;
  const label = checkbox.parentElement;
  try {
    const r = await fetch(BASE + '/share_entry', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({entry_id: entryId}),
    });
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || 'unknown error');
    label.innerHTML = '&#10003; Added to shared memory';
  } catch(e) {
    checkbox.disabled = false;
    checkbox.checked = false;
    label.title = 'Failed: ' + e.message;
  }
}
async function flagExemplar(btn) {
  const bubble = btn.closest('.msg').querySelector('.bubble');
  const text = bubble.textContent;
  btn.disabled = true;
  const original = btn.innerHTML;
  btn.innerHTML = '&hellip;';
  try {
    const r = await fetch(BASE + '/flag_exemplar', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({text})});
    const d = await r.json();
    btn.innerHTML = d.ok ? '&#10003;' : '&#10007;';
    if (!d.ok) { btn.disabled = false; }
  } catch(e) {
    btn.innerHTML = '&#10007;';
    btn.disabled = false;
  }
}
function addPlaceholderMsg() {
  const msgs = document.getElementById('messages');
  const d = document.createElement('div');
  d.className = 'msg assistant';
  d.innerHTML = "<div class='msg-label'>Assistant</div><div class='bubble' style='color:#718096;font-style:italic'>Calculating response…</div>";
  msgs.appendChild(d); msgs.scrollTop = msgs.scrollHeight;
  return d;
}
function addNote(content) {
  const msgs = document.getElementById('messages');
  const d = document.createElement('div');
  d.className = 'msg system-note';
  d.innerHTML = `<div class='bubble'>${esc(content)}</div>`;
  msgs.appendChild(d); msgs.scrollTop = msgs.scrollHeight;
}
function busy(on) { document.getElementById('spinner').className = on ? 'on' : ''; }

async function sendMessage() {
  const inp = document.getElementById('inp');
  const text = inp.value.trim();
  if (!text) return;
  const mode = currentMode();
  const nudge = TOOL_JSON_NUDGE_ENABLED ? ' ' + TOOL_JSON_NUDGE_TEXT : '';
  const payload = mode === 'manual' ? text + nudge + ' #DFLY-TOOL-ON'
    : mode === 'assisted' ? text + ' #DFLY-ASSISTED'
    : text;
  inp.value = ''; inp.style.height = '';
  addMsg('user', text); busy(true);
  try { await postMessage(payload, null, text); } finally { busy(false); }
}
// Shared by sendMessage and submitSqlWizard (the picker's Run button
// resubmits the same payload with sql_wizard filled in) -- a wizard reply
// isn't a completed turn, so it opens the picker modal instead of adding an
// assistant bubble; see chat_message's handling of resp_payload["wizard"].
//
// The POST only submits the turn and returns its request_id; the reply is
// polled from /result. The id is kept in sessionStorage until the reply
// lands, so a reload mid-turn resumes waiting (resumePendingTurn) instead of
// losing the answer.
const PENDING_KEY = 'pending-turn:' + SID;
const RESULT_WINDOW_MS = 600 * 1000;  // REQUEST_TIMEOUT_S: results expire after this
function savePending(p) { try { sessionStorage.setItem(PENDING_KEY, JSON.stringify(p)); } catch(_) {} }
function loadPending() { try { return JSON.parse(sessionStorage.getItem(PENDING_KEY)); } catch(_) { return null; } }
function clearPending() { try { sessionStorage.removeItem(PENDING_KEY); } catch(_) {} }

async function postMessage(payload, sqlWizard, text) {
  const placeholder = addPlaceholderMsg();
  let d;
  try {
    const body = {input: payload};
    if (sqlWizard) body.sql_wizard = sqlWizard;
    const r = await fetch(BASE + '/message', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    d = await r.json();
    if (d.error) {
      placeholder.remove();
      addMsg('assistant', d.error);
      if (r.status === 409) checkDatasetSelection();  // selection not saved -- reopen the picker
      return;
    }
  } catch(e) { placeholder.remove(); addMsg('assistant', 'Error: ' + e.message); return; }
  const pending = {id: d.request_id, payload, text, submittedAt: Date.now()};
  savePending(pending);
  await awaitTurn(pending, placeholder);
}

// Poll until the turn's reply is stored. A failed poll (network blip, server
// restart) is retried, not reported: the turn is still running server-side.
async function pollResult(pending) {
  while (Date.now() - pending.submittedAt < RESULT_WINDOW_MS) {
    try {
      const r = await fetch(BASE + '/result/' + encodeURIComponent(pending.id));
      const d = await r.json();
      if (d.status !== 'pending') return d;
    } catch(_) {}
    await new Promise(res => setTimeout(res, 1000));
  }
  return null;
}

async function awaitTurn(pending, placeholder) {
  const d = await pollResult(pending);
  placeholder.remove();
  clearPending();
  if (!d) {
    addMsg('assistant', 'No response within 10 minutes. Reload the page to check whether the turn completed.');
    return;
  }
  renderReply(d, pending.payload);
}

// Tool Nudge: an Assisted turn answered without the tools (or one that
// failed) gets a button that re-sends it with #DFLY-LOOKUP, which skips
// Assisted mode's "is this a data question?" check.
const NO_LOOKUP_PATHS = ['chat_llm', 'cache_hit', 'chat_memory'];
// Memory-based replies aren't cached, so they get no brain icon; this note
// takes its place (the server renders the same note for reloaded history).
function addMemoryNote() {
  const note = document.createElement('div');
  note.className = 'cache-note';
  note.innerHTML = "<span class='memory-note' title='The model answered from its training and/or facts and preferences saved from your earlier messages, without querying the selected data.'>Based on agent training and/or your saved notes, not a data query</span>";
  document.getElementById('messages').lastElementChild.appendChild(note);
}
function addLookupButton(payload) {
  const text = payload.replace(/\s*#DFLY-(ASSISTED|LOOKUP)/g, '').trim();
  const btn = document.createElement('button');
  btn.className = 'lookup-btn';
  btn.textContent = '\u{1F50D} Look it up';
  btn.title = 'Answer this from the selected data using the DragonflyDB tools';
  btn.onclick = async () => {
    btn.remove();
    addMsg('user', text); busy(true);
    try { await postMessage(text + ' #DFLY-ASSISTED #DFLY-LOOKUP', null, text); } finally { busy(false); }
  };
  document.getElementById('messages').lastElementChild.appendChild(btn);
}

function renderReply(d, payload) {
  const assisted = /#DFLY-ASSISTED/.test(payload || '');
  if (d.error) {
    addMsg('assistant', d.error);
    if (assisted) addLookupButton(payload);
    return;
  }
  if (d.wizard) {
    renderActivity(d.activity);
    openSqlWizard(d.wizard.tables, payload);
    return;
  }
  addMsg('assistant', d.reply, d.cache_entry_id, d.tool_log_refs, d.cache);
  if (d.path === 'chat_memory') addMemoryNote();
  if (assisted && NO_LOOKUP_PATHS.includes(d.path)) addLookupButton(payload);
  renderActivity(d.activity);
  if (d.extraction_triggered) {
    addNote('Background memory extraction scheduled (every ' + d.extraction_every + ' turns)');
    pollExtraction();
  }
}

// A turn submitted before a reload. If it finished in the meantime, the page's
// server-rendered history already shows it -- unless it finished between that
// render and now, which the last assistant bubble tells apart.
async function resumePendingTurn() {
  const pending = loadPending();
  if (!pending) return;
  if (Date.now() - pending.submittedAt >= RESULT_WINDOW_MS) { clearPending(); return; }
  let d = null;
  try { d = await (await fetch(BASE + '/result/' + encodeURIComponent(pending.id))).json(); } catch(_) {}
  if (d && d.status !== 'pending') {
    clearPending();
    const bubbles = document.querySelectorAll('#messages .msg.assistant .bubble');
    const lastReply = bubbles.length ? bubbles[bubbles.length - 1].textContent : null;
    if (!d.error && !d.wizard && d.reply === lastReply) return;
    if (pending.text) addMsg('user', pending.text);
    renderReply(d, pending.payload);
    return;
  }
  if (pending.text) addMsg('user', pending.text);
  busy(true);
  try { await awaitTurn(pending, addPlaceholderMsg()); } finally { busy(false); }
}
resumePendingTurn();

// ── SQL table/column picker modal ───────────────────────────────────────────
let _sqlWizardPayload = null;
function openSqlWizard(tables, originalPayload) {
  _sqlWizardPayload = originalPayload;
  document.getElementById('sql-wizard-table-select').innerHTML =
    "<option value=''>Choose a table…</option>" + tables.map(t => `<option value='${esc(t)}'>${esc(t)}</option>`).join('');
  document.getElementById('sql-wizard-columns-list').innerHTML = "<div class='tool-help-empty'>Pick a table first.</div>";
  document.getElementById('sql-wizard-error').textContent = '';
  document.getElementById('sql-wizard-overlay').classList.add('open');
}
async function onSqlWizardTableChange() {
  const table = document.getElementById('sql-wizard-table-select').value;
  const listEl = document.getElementById('sql-wizard-columns-list');
  if (!table) { listEl.innerHTML = "<div class='tool-help-empty'>Pick a table first.</div>"; return; }
  listEl.innerHTML = "<div class='tool-help-empty'>Loading columns…</div>";
  try {
    const r = await fetch(BASE + '/sql_wizard/columns?table=' + encodeURIComponent(table));
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    listEl.innerHTML = (d.columns || []).map(c =>
      `<label class='dataset-picker-item'><input type='checkbox' value='${esc(c)}'><span>${esc(c)}</span></label>`
    ).join('') || "<div class='tool-help-empty'>No columns found.</div>";
  } catch(e) {
    listEl.innerHTML = "<div class='tool-help-empty'>Failed to load columns: " + esc(e.message) + "</div>";
  }
}
function cancelSqlWizard() {
  document.getElementById('sql-wizard-overlay').classList.remove('open');
  addNote('Table/column selection cancelled.');
  _sqlWizardPayload = null;
}
async function submitSqlWizard() {
  const table = document.getElementById('sql-wizard-table-select').value;
  const columns = Array.from(document.querySelectorAll('#sql-wizard-columns-list input[type=checkbox]:checked')).map(c => c.value);
  const errEl = document.getElementById('sql-wizard-error');
  if (!table) { errEl.textContent = 'Pick a table.'; return; }
  if (!columns.length) { errEl.textContent = 'Pick at least one column.'; return; }
  document.getElementById('sql-wizard-overlay').classList.remove('open');
  busy(true);
  try { await postMessage(_sqlWizardPayload, {table, columns}); } finally { busy(false); _sqlWizardPayload = null; }
}
function pollExtraction() {
  const iv = setInterval(async () => {
    try {
      const r = await fetch(BASE + '/extraction-status');
      const d = await r.json();
      if (d.status === 'complete') {
        clearInterval(iv);
        addNote('EXTRACTION COMPLETE — memory updated in DragonflyDB');
      }
    } catch(_) { clearInterval(iv); }
  }, 1500);
}
async function doSummarize() {
  addNote('Running "Summarize Information"…'); busy(true);
  try {
    const r = await fetch(BASE + '/summarize', {method:'POST'});
    const d = await r.json();
    renderActivity(d.activity);
    if (d.summary) addNote('Curated Summary:\n\n' + d.summary);
  } catch(e) { addNote('Summarize failed: ' + e.message); }
  finally { busy(false); }
}
function endSession() {
  if (!confirm('End this session? Final memory extraction will run in the background and you will return to the session picker.')) return;
  sessionEnded = true;
  navigator.sendBeacon(BASE + '/end');
  window.location.href = '/u/' + USER_ID + '/';
}
function updateToolsFormButton() {
  const toolOn = currentMode() !== 'chat';
  const btn = document.getElementById('tools-form-btn');
  btn.disabled = !toolOn;
  btn.title = toolOn
    ? 'Call a DragonflyDB tool directly, bypassing the LLM'
    : 'Select a query mode to call a DragonflyDB tool directly';
  const sqlBtn = document.getElementById('sql-tool-btn');
  sqlBtn.disabled = !toolOn;
  sqlBtn.title = toolOn
    ? 'Run a SQL query directly, bypassing the LLM'
    : 'Select a query mode to run a SQL query directly';
}

// ── SQL Tool ─────────────────────────────────────────────────────────────────
// A dedicated shortcut to the sql_query tool, distinct from the general Tools
// Form modal in one way: it does NOT auto-close after running a query. It
// stays open -- showing its own Results tab for the most recent query -- until
// the user clicks Dismiss, so a query and its result/errors remain visible
// while iterating. Like Tools Form, opening it requires a query mode (it calls
// /tools_call, same as Tools Form). Get Help is deliberately NOT gated by
// the mode -- it just asks the LLM about whatever query+result is already
// on screen, via /sql_help, which never touches the graph/session pipeline.

let lastSqlQuery = null;
let lastSqlResult = null; // {ok, result, error}

function openSqlTool() {
  if (currentMode() === 'chat') return;
  document.getElementById('sql-tool-overlay').classList.add('open');
}
function dismissSqlTool() {
  document.getElementById('sql-tool-overlay').classList.remove('open');
}
function renderSqlResult() {
  const el = document.getElementById('sql-tool-results');
  if (!lastSqlResult) {
    el.innerHTML = "<div class='results-empty'>Run a query to see its result here.</div>";
    return;
  }
  const ok = lastSqlResult.ok;
  if (!ok) {
    el.innerHTML = `<div class='result-item error'>
      <span class='result-tool'>sql_query</span><span class='result-status'>ERROR</span>
      <div class='result-body'>${esc(lastSqlResult.error || 'Unknown error')}</div>
    </div>`;
    return;
  }
  // sql_query's documented success shape is {"columns": [...], "rows": [[...], ...],
  // "dragonfly_command": "..."} (dragonfly_command is absent for SHOW TABLES/DESCRIBE).
  // Split that into a details section (everything but the rows) and a results
  // section (rows parsed into an actual table) instead of dumping raw JSON.
  let parsed = null;
  try { parsed = JSON.parse(lastSqlResult.result); } catch (e) { parsed = null; }
  if (!parsed || !Array.isArray(parsed.columns) || !Array.isArray(parsed.rows)) {
    el.innerHTML = `<div class='result-item ok'>
      <span class='result-tool'>sql_query</span><span class='result-status'>OK</span>
      <div class='result-body'>${esc(lastSqlResult.result || '(empty result)')}</div>
    </div>`;
    return;
  }
  const { columns, rows, dragonfly_command } = parsed;
  const detailsText = dragonfly_command || '(no Dragonfly command — direct index inspection)';
  const resultsHtml = rows.length
    ? `<div class='sql-result-table-wrap'><table class='sql-result-table'>
        <thead><tr>${columns.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead>
        <tbody>${rows.map(row => `<tr>${row.map(v => `<td>${esc(v === null || v === undefined ? '' : v)}</td>`).join('')}</tr>`).join('')}</tbody>
      </table></div>`
    : "<div class='results-empty'>No rows returned.</div>";
  el.innerHTML = `<div class='result-item ok'>
      <span class='result-tool'>sql_query</span><span class='result-status'>OK</span>
    </div>
    <div class='sql-tool-tab-header'>Query details</div>
    <div class='sql-query-details'>${esc(detailsText)}</div>
    <div class='sql-tool-tab-header'>Results (${rows.length} row${rows.length === 1 ? '' : 's'})</div>
    ${resultsHtml}`;
}
async function runSqlTool() {
  const input = document.getElementById('sql-tool-input');
  const sql = input.value.trim();
  if (!sql) return;
  lastSqlQuery = sql;
  document.getElementById('sql-tool-results').innerHTML =
    "<div class='result-item pending'><span class='result-tool'>sql_query</span><span class='result-status'>Running&hellip;</span></div>";
  try {
    const r = await fetch(BASE + '/tools_call', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: 'sql_query', args: {sql}}),
    });
    const d = await r.json();
    lastSqlResult = {ok: !!d.ok, result: d.result, error: d.error};
  } catch (e) {
    lastSqlResult = {ok: false, result: null, error: e.message};
  }
  renderSqlResult();
}
function toggleSqlHelp() {
  const panel = document.getElementById('sql-help-panel');
  panel.style.display = panel.style.display === 'none' ? '' : 'none';
}
async function askSqlHelp() {
  const qEl = document.getElementById('sql-help-question');
  const question = qEl.value.trim();
  const answerEl = document.getElementById('sql-help-answer');
  if (!lastSqlQuery) { answerEl.textContent = "Run a query first — there's no recent query to ask about."; return; }
  if (!question) return;
  answerEl.textContent = 'Thinking…';
  try {
    const r = await fetch(BASE + '/sql_help', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        sql: lastSqlQuery,
        result: lastSqlResult ? (lastSqlResult.ok ? lastSqlResult.result : lastSqlResult.error) : '',
        question,
      }),
    });
    const d = await r.json();
    answerEl.textContent = d.ok ? d.answer : ('Failed: ' + (d.error || 'unknown error'));
  } catch (e) {
    answerEl.textContent = 'Failed: ' + e.message;
  }
}
document.querySelectorAll('input[name="tool-mode"]').forEach(radio => {
  radio.addEventListener('change', updateToolsFormButton);
  radio.addEventListener('change', refreshNoDataNotes);
});
document.getElementById('inp').addEventListener('input', function() {
  this.style.height = 'auto'; this.style.height = Math.min(this.scrollHeight, 140) + 'px';
});
document.getElementById('inp').addEventListener('keydown', function(e) {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
});
window.addEventListener('load', () => { const m = document.getElementById('messages'); m.scrollTop = m.scrollHeight; });
</script>
</body></html>
