<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Token Usage — DragonflyDB Agent</title><style>
% include('common_css.tpl')

.container { max-width: 1100px; margin: 40px auto; padding: 0 20px; }
.breadcrumb { color: #4a5568; font-size: 13px; margin-bottom: 20px; }
h1 { font-size: 24px; font-weight: 700; margin-bottom: 6px; }
.subtitle { color: #718096; margin-bottom: 32px; font-size: 14px; }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
.card { background: #1a202c; border: 1px solid #2d3748; border-radius: 10px; padding: 20px; }
.card-header { display: flex; align-items: baseline; gap: 10px; margin-bottom: 14px; }
.card-title { font-size: 14px; font-weight: 700; color: #e2e8f0; }
.card-scope { font-size: 11px; font-weight: 700; color: #718096; text-transform: uppercase; letter-spacing: .07em; }
.card-dim { font-size: 11px; background: #2c5282; color: #90cdf4; padding: 2px 8px; border-radius: 4px; font-weight: 600; }
.card-key { font-size: 10px; font-family: monospace; color: #4a5568; margin-bottom: 10px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; padding: 6px 8px; color: #4a5568; font-weight: 600; border-bottom: 1px solid #2d3748; font-size: 11px; text-transform: uppercase; letter-spacing: .05em; }
td { padding: 7px 8px; border-bottom: 1px solid #1e2533; }
tr:last-child td { border-bottom: none; }
.rank { color: #4a5568; font-size: 12px; width: 28px; }
.rank-1 { color: #f6e05e; font-weight: 700; }
.rank-2 { color: #a0aec0; font-weight: 700; }
.rank-3 { color: #c05621; font-weight: 700; }
.entry { font-family: monospace; font-size: 12px; color: #63b3ed; }
.tokens { text-align: right; font-variant-numeric: tabular-nums; color: #68d391; font-weight: 600; }
.empty { color: #4a5568; font-style: italic; font-size: 13px; padding: 14px 0; text-align: center; }
.refresh { float: right; font-size: 12px; color: #4a5568; }
@media (max-width: 700px) { .grid { grid-template-columns: 1fr; } }
</style></head><body>
<div class='container'>
  <div class='breadcrumb'><a href='/'>&#8592; Home</a></div>
  <h1>Token Usage Rankings <span class='refresh'>auto-refreshes every 30s</span></h1>
  <p class='subtitle'>Top-100 token consumers tracked via Dragonfly TOPK &mdash; across all time scopes</p>

  <div class='grid'>
    % for section in sections:
    <div class='card'>
      <div class='card-header'>
        <span class='card-scope'>{{section['scope']}}</span>
        <span class='card-dim'>{{section['dimension']}}</span>
      </div>
      <div class='card-key'>{{section['key']}}</div>
      % if section['rows']:
      <table>
        <thead><tr><th>#</th><th>Entry</th><th style='text-align:right'>Tokens</th></tr></thead>
        <tbody>
          % for i, row in enumerate(section['rows']):
          <tr>
            <td class='rank rank-{{i+1 if i < 3 else 0}}'>{{i+1}}</td>
            <td class='entry'>{{row['entry']}}</td>
            <td class='tokens'>{{'{:,}'.format(row['tokens'])}}</td>
          </tr>
          % end
        </tbody>
      </table>
      % else:
      <div class='empty'>No data yet</div>
      % end
    </div>
    % end
  </div>
</div>
<script>setTimeout(() => location.reload(), 30000);</script>
</body></html>
