<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Raw tool result — DragonflyDB Agent</title><style>
% include('common_css.tpl')

.container { max-width: 900px; margin: 40px auto; padding: 0 20px; }
.breadcrumb { color: #4a5568; font-size: 13px; margin-bottom: 20px; }
h1 { font-size: 20px; font-weight: 700; margin-bottom: 6px; }
.meta { display: flex; flex-wrap: wrap; gap: 8px 18px; color: #718096; font-size: 13px; margin-bottom: 24px; }
.meta b { color: #cbd5e0; }
.badge { display: inline-block; padding: 2px 9px; border-radius: 4px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em; }
.badge-ok { background: #22543d; color: #68d391; }
.badge-error { background: #63171b; color: #fc8181; }
.section { margin-bottom: 22px; }
.section-title { font-size: 11px; font-weight: 700; color: #718096; text-transform: uppercase; letter-spacing: .07em; margin-bottom: 8px; }
pre { background: #1a202c; border: 1px solid #2d3748; border-radius: 8px; padding: 14px; font-size: 12.5px; line-height: 1.5; color: #e2e8f0; overflow-x: auto; white-space: pre-wrap; word-break: break-word; }
.empty { color: #4a5568; font-style: italic; font-size: 13px; padding: 30px 0; text-align: center; }
</style></head><body>
<div class='container'>
  <div class='breadcrumb'><a href='{{chat_url}}'>&#8592; Back to chat</a></div>
  % if entry:
  <h1>{{entry['tool']}}<span style='margin-left:10px'>
    % if entry['success'] == '1':
    <span class='badge badge-ok'>success</span>
    % else:
    <span class='badge badge-error'>error</span>
    % end
  </span></h1>
  <div class='meta'>
    <span><b>Triggering prompt:</b> {{entry.get('prompt','')}}</span>
  </div>
  <div class='section'>
    <div class='section-title'>Arguments</div>
    <pre>{{args_json}}</pre>
  </div>
  % if entry.get('error'):
  <div class='section'>
    <div class='section-title'>Error</div>
    <pre>{{entry['error']}}</pre>
  </div>
  % end
  <div class='section'>
    <div class='section-title'>Raw result &mdash; exactly what the tool returned, unedited</div>
    <pre>{{entry.get('result','') or '(empty)'}}</pre>
  </div>
  % else:
  <h1>Not found</h1>
  <div class='empty'>This tool call's log entry doesn't exist or has aged out (entries are kept {{ttl_days}} days).</div>
  % end
</div>
</body></html>
