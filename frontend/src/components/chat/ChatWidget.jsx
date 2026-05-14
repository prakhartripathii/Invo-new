/**
 * ChatWidget — floating "DocuSense Assistant" bubble (bottom-right).
 *
 * UX
 * --
 *   • Closed: small circular button with a chat-bubble icon. Click → opens.
 *   • Open: fixed panel docked to the right edge, full viewport height,
 *     480 px wide. Slide-in animation.
 *   • Empty state: friendly welcome + chips of suggested prompts.
 *   • While typing: enter sends, shift-enter newlines.
 *   • Each assistant response renders the parser's understood-fields as
 *     small chips ("vendor: Pacetel", "after Mar 1, 2026"), the summary
 *     line, the table (compact, scrollable), and per-message
 *     Excel / PDF download buttons.
 *
 * State is local + persisted to localStorage (per browser, not per user).
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useSelector } from 'react-redux';
import toast from 'react-hot-toast';

import { chatApi } from '../../services/api.js';
import { saveBlob } from '../../utils/download.js';
import { formatMoney } from '../../utils/money.js';

import ChatMessage from './ChatMessage.jsx';
import ChatComposer from './ChatComposer.jsx';

const STORAGE_KEY = 'docusense.chat.history';
const SESSION_KEY = 'docusense.chat.session';
const MAX_HISTORY = 60;

const SUGGESTED_PROMPTS = [
  'Show me invoices from Pace Tel',
  'Give me invoices whose asset name is Oppo',
  'Invoices having brand OPPO',
  'Invoices above 1 lakh in March 2026',
  'Pending review invoices',
  'Top 5 vendors by total spend',
  'Invoice details whose GST no is 06AAGCV4048L1Z0',
  'How many invoices last month',
];

function loadHistory() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr : [];
  } catch {
    return [];
  }
}

function persistHistory(messages) {
  try {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(messages.slice(-MAX_HISTORY)),
    );
  } catch {
    /* localStorage may be full — silently ignore */
  }
}

function getOrCreateSession() {
  let id = localStorage.getItem(SESSION_KEY);
  if (!id) {
    id = `s_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    localStorage.setItem(SESSION_KEY, id);
  }
  return id;
}

export default function ChatWidget() {
  const preferredCurrency = useSelector((s) => s.ui.currency);

  const [open, setOpen] = useState(false);
  const [messages, setMessages] = useState(loadHistory);
  const [pending, setPending] = useState(false);
  const sessionId = useMemo(getOrCreateSession, []);
  const listRef = useRef(null);

  // ---- Persistence + autoscroll ----------------------------------------
  useEffect(() => {
    persistHistory(messages);
  }, [messages]);

  useEffect(() => {
    if (open && listRef.current) {
      // Scroll to bottom when new content appears or panel opens.
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [open, messages.length, pending]);

  // ---- Sending ---------------------------------------------------------
  const submit = async (text) => {
    const prompt = (text || '').trim();
    if (!prompt || pending) return;

    const userMsg = { role: 'user', text: prompt, ts: Date.now() };
    setMessages((m) => [...m, userMsg]);
    setPending(true);

    try {
      const res = await chatApi.query(prompt, sessionId);
      setMessages((m) => [
        ...m,
        { role: 'assistant', payload: res, ts: Date.now() },
      ]);
    } catch (err) {
      const detail =
        err?.response?.data?.detail || err?.message || 'Something went wrong';
      setMessages((m) => [
        ...m,
        { role: 'assistant', error: detail, ts: Date.now() },
      ]);
      toast.error(detail);
    } finally {
      setPending(false);
    }
  };

  const handleDownload = async (resultId, kind) => {
    try {
      const blob =
        kind === 'pdf'
          ? await chatApi.downloadPdf(resultId)
          : await chatApi.downloadXlsx(resultId);
      saveBlob(blob, `chat_${resultId.slice(0, 8)}.${kind}`);
    } catch (err) {
      toast.error(
        err?.response?.data?.detail ||
          'Result expired — please re-run the query.',
      );
    }
  };

  const clearHistory = () => {
    setMessages([]);
    persistHistory([]);
  };

  const empty = messages.length === 0;

  return (
    <>
      {/* ----- Launcher button ----- */}
      {!open && (
        <button
          type="button"
          className="chat-launcher"
          onClick={() => setOpen(true)}
          aria-label="Open InvoiceIQ assistant"
          title="Ask InvoiceIQ"
        >
          {/* Chat-bubble glyph */}
          <svg
            width="22"
            height="22"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden
          >
            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
          </svg>
          <span className="chat-launcher__label">InvoiceIQ</span>
        </button>
      )}

      {/* ----- Slide-in panel ----- */}
      <aside
        className={`chat-panel${open ? ' chat-panel--open' : ''}`}
        aria-hidden={!open}
      >
        <header className="chat-panel__head">
          <div className="chat-panel__title">
            <div className="chat-panel__logo">IQ</div>
            <div>
              <div className="chat-panel__name">InvoiceIQ</div>
              <div className="chat-panel__subtitle">
                Your invoice assistant — ask in plain English
              </div>
            </div>
          </div>
          <div className="row" style={{ gap: 4 }}>
            {!empty && (
              <button
                type="button"
                className="chat-icon-btn"
                onClick={clearHistory}
                title="Clear conversation"
                aria-label="Clear conversation"
              >
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none"
                  stroke="currentColor" strokeWidth="2" strokeLinecap="round"
                  strokeLinejoin="round">
                  <polyline points="3 6 5 6 21 6" />
                  <path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6" />
                  <path d="M10 11v6M14 11v6" />
                  <path d="M9 6V4a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2" />
                </svg>
              </button>
            )}
            <button
              type="button"
              className="chat-icon-btn"
              onClick={() => setOpen(false)}
              title="Close"
              aria-label="Close assistant"
            >
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none"
                stroke="currentColor" strokeWidth="2" strokeLinecap="round"
                strokeLinejoin="round">
                <line x1="18" y1="6" x2="6" y2="18" />
                <line x1="6" y1="6" x2="18" y2="18" />
              </svg>
            </button>
          </div>
        </header>

        <div className="chat-panel__body" ref={listRef}>
          {empty && (
            <div className="chat-welcome">
              <div className="chat-welcome__title">
                Hi 👋 I'm InvoiceIQ.
              </div>
              <div className="chat-welcome__hint">
                Ask me anything about your invoices, products, or assets —
                in plain English. A few examples:
              </div>
              <div className="chat-suggestions">
                {SUGGESTED_PROMPTS.map((p) => (
                  <button
                    key={p}
                    type="button"
                    className="chat-suggestion"
                    onClick={() => submit(p)}
                  >
                    {p}
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map((m, i) => (
            <ChatMessage
              key={m.ts + ':' + i}
              message={m}
              preferredCurrency={preferredCurrency}
              onSuggestion={submit}
              onDownload={handleDownload}
            />
          ))}

          {pending && (
            <div className="chat-msg chat-msg--assistant">
              <div className="chat-bubble chat-bubble--assistant chat-typing">
                <span></span><span></span><span></span>
              </div>
            </div>
          )}
        </div>

        <ChatComposer disabled={pending} onSubmit={submit} />
      </aside>
    </>
  );
}
