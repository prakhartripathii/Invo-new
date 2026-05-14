/**
 * ChatMessage — renders one conversation turn.
 *
 *   role = 'user'      → right-aligned blue bubble
 *   role = 'assistant' → left-aligned card with summary, understood-chips,
 *                        result table, follow-up suggestions, downloads.
 *                        If `error` is set, renders an error variant.
 */
import { useState } from 'react';

import { formatMoney } from '../../utils/money.js';

function fmtCell(v, type, currency) {
  if (v == null || v === '') return '—';
  if (type === 'money') {
    return formatMoney(v, 'INR', currency);
  }
  if (type === 'date') {
    try {
      const d = new Date(v);
      if (!Number.isNaN(d.getTime())) {
        return d.toLocaleDateString(undefined, {
          year: 'numeric', month: 'short', day: 'numeric',
        });
      }
    } catch {
      /* fall through */
    }
    return String(v);
  }
  if (type === 'number') return String(v);
  return String(v);
}

const UNDERSTOOD_LABELS = {
  vendor: 'Vendor',
  gstin: 'GSTIN',
  status: 'Status',
  amount_min: '≥ Amount',
  amount_max: '≤ Amount',
  date_from: 'After',
  date_to: 'Before',
  free_text: 'Search',
  aggregate: 'Mode',
  intent: 'Target',
  limit: 'Limit',
};

export default function ChatMessage({
  message,
  preferredCurrency,
  onSuggestion,
  onDownload,
}) {
  const [showAllRows, setShowAllRows] = useState(false);

  if (message.role === 'user') {
    return (
      <div className="chat-msg chat-msg--user">
        <div className="chat-bubble chat-bubble--user">{message.text}</div>
      </div>
    );
  }

  // ---- Error variant ----
  if (message.error) {
    return (
      <div className="chat-msg chat-msg--assistant">
        <div className="chat-bubble chat-bubble--assistant chat-bubble--error">
          ⚠ {message.error}
        </div>
      </div>
    );
  }

  const r = message.payload || {};
  const cols = r.columns || [];
  const rows = r.rows || [];
  const understoodEntries = Object.entries(r.understood || {}).filter(
    ([k]) => k !== 'limit' && UNDERSTOOD_LABELS[k],
  );

  // Help intent: show suggestions only.
  if (r.intent === 'help') {
    return (
      <div className="chat-msg chat-msg--assistant">
        <div className="chat-bubble chat-bubble--assistant">
          <div className="chat-summary">{r.summary}</div>
          <div className="chat-suggestions">
            {(r.suggestions || []).map((s) => (
              <button
                key={s}
                type="button"
                className="chat-suggestion"
                onClick={() => onSuggestion?.(s)}
              >
                {s}
              </button>
            ))}
          </div>
        </div>
      </div>
    );
  }

  const ROWS_VISIBLE = 8;
  const visibleRows = showAllRows ? rows : rows.slice(0, ROWS_VISIBLE);
  const truncated = !showAllRows && rows.length > ROWS_VISIBLE;

  return (
    <div className="chat-msg chat-msg--assistant">
      <div className="chat-bubble chat-bubble--assistant">
        <div className="chat-summary">{r.summary}</div>

        {understoodEntries.length > 0 && (
          <div className="chat-chips">
            {understoodEntries.map(([k, v]) => (
              <span key={k} className="chat-chip" title={`${k}: ${v}`}>
                <span className="chat-chip__label">{UNDERSTOOD_LABELS[k]}</span>
                <span className="chat-chip__value">{String(v)}</span>
              </span>
            ))}
          </div>
        )}

        {cols.length > 0 && rows.length > 0 && (
          <>
            <div className="chat-table-wrap">
              <table className="chat-table">
                <thead>
                  <tr>
                    {cols.map((c) => (
                      <th key={c.key} style={{ textAlign: c.align || 'left' }}>
                        {c.label}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {visibleRows.map((row, ri) => (
                    <tr key={ri}>
                      {cols.map((c, ci) => (
                        <td
                          key={c.key}
                          style={{ textAlign: c.align || 'left' }}
                          title={row[ci] != null ? String(row[ci]) : ''}
                          className={c.type === 'money' ? 'mono' : ''}
                        >
                          {fmtCell(row[ci], c.type, preferredCurrency)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {truncated && (
              <button
                type="button"
                className="chat-link"
                onClick={() => setShowAllRows(true)}
              >
                Show all {rows.length} rows
              </button>
            )}

            {r.result_id && (
              <div className="chat-actions">
                <button
                  type="button"
                  className="btn btn--ghost btn--sm"
                  onClick={() => onDownload?.(r.result_id, 'pdf')}
                  title="Download as PDF"
                >
                  PDF
                </button>
                <button
                  type="button"
                  className="btn btn--primary btn--sm"
                  onClick={() => onDownload?.(r.result_id, 'xlsx')}
                  title="Download as Excel"
                >
                  Excel
                </button>
              </div>
            )}
          </>
        )}

        {(r.suggestions || []).length > 0 && (
          <div className="chat-suggestions chat-suggestions--inline">
            {r.suggestions.map((s) => (
              <button
                key={s}
                type="button"
                className="chat-suggestion chat-suggestion--small"
                onClick={() => onSuggestion?.(s)}
              >
                {s}
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
