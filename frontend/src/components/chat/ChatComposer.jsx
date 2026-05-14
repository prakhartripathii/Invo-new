/**
 * ChatComposer — input box at the bottom of the chat panel.
 *
 *   • Auto-resizing textarea (1–4 rows).
 *   • Enter sends; Shift+Enter inserts a newline.
 *   • Disabled while a request is in flight (parent passes `disabled`).
 */
import { useEffect, useRef, useState } from 'react';

export default function ChatComposer({ disabled, onSubmit }) {
  const [value, setValue] = useState('');
  const ref = useRef(null);

  // Auto-grow up to 4 lines.
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 110)}px`;
  }, [value]);

  const send = () => {
    const text = value.trim();
    if (!text || disabled) return;
    onSubmit?.(text);
    setValue('');
  };

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  };

  return (
    <form
      className="chat-composer"
      onSubmit={(e) => {
        e.preventDefault();
        send();
      }}
    >
      <textarea
        ref={ref}
        className="chat-composer__input"
        placeholder="Ask about an invoice or product…"
        rows={1}
        value={value}
        disabled={disabled}
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={handleKeyDown}
      />
      <button
        type="submit"
        className="chat-composer__send"
        disabled={disabled || !value.trim()}
        aria-label="Send"
        title="Send (Enter)"
      >
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none"
          stroke="currentColor" strokeWidth="2" strokeLinecap="round"
          strokeLinejoin="round" aria-hidden>
          <line x1="22" y1="2" x2="11" y2="13" />
          <polygon points="22 2 15 22 11 13 2 9 22 2" />
        </svg>
      </button>
    </form>
  );
}
