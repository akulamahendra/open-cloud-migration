import { useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { api, unwrap, type Schemas } from '../api/client';
import { TextAreaField } from '../components/Field';
import { errorMessageKey } from '../lib/errors';

// Chat_Assistant (Req 24): the assistant runs Assistant_Actions with the signed-in
// Administrator's own permissions. Apply, cancel and rollback are shown with their
// parameters and run only after the Confirm button (24.3); declines state the reason (24.4).

type ChatOut = Schemas['ChatOut'];

export interface ChatEntry {
  role: 'user' | 'assistant';
  text: string;
  result?: ChatOut;
}

const HISTORY = 20;

/** The chat history sent with a message: the latest turns, text only. */
export function historyOf(entries: ChatEntry[]): Schemas['ChatTurn'][] {
  return entries
    .filter((e) => e.text.trim())
    .slice(-HISTORY)
    .map((e) => ({ role: e.role, message: e.text.slice(0, 4000) }));
}

export function ChatPage() {
  const { t, i18n } = useTranslation();
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [message, setMessage] = useState('');
  const [pending, setPending] = useState<ChatOut | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  function describe(result: ChatOut): string {
    switch (result.status) {
      case 'executed':
        return t('assistant.executed', { action: result.action ?? '' });
      case 'failed':
        return t('assistant.failed', { action: result.action ?? '', reason: result.reason ?? '' });
      case 'declined':
        return t(`assistant.reasons.${result.reason ?? 'no_matching_action'}`, {
          action: result.action ?? '',
          defaultValue: result.reason ?? '',
        });
      case 'confirmation_required':
        return t('assistant.confirmNeeded', { action: result.action ?? '' });
      default:
        return result.message ?? '';
    }
  }

  async function send(body: Schemas['ChatIn'], userText: string | null) {
    setBusy(true);
    setError(null);
    const before = entries;
    const withUser: ChatEntry[] = userText ? [...before, { role: 'user', text: userText }] : before;
    setEntries(withUser);
    try {
      const result = await unwrap(api.POST('/api/v1/assistant/chat', { body }));
      const text = [result.message, describe(result)].filter(Boolean).join(' ');
      setEntries([...withUser, { role: 'assistant', text, result }]);
      setPending(result.status === 'confirmation_required' ? result : null);
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const text = message.trim();
    if (!text) return;
    setMessage('');
    void send({ message: text, history: historyOf(entries) }, text);
  };

  const confirm = () => {
    if (!pending?.action) return;
    void send({ confirm: { action: pending.action, params: pending.params } }, null);
  };

  return (
    <section aria-labelledby="assistant-title">
      <h2 id="assistant-title">{t('assistant.title')}</h2>
      <p>{t('assistant.intro')}</p>
      <ol className="chat-log" aria-live="polite" aria-label={t('assistant.log')}>
        {entries.map((entry, n) => (
          <li key={n} className={`chat-${entry.role}`}>
            <span className="visually-hidden">
              {entry.role === 'user' ? t('assistant.you') : t('assistant.assistant')}
            </span>
            <bdi>{entry.text}</bdi>
          </li>
        ))}
      </ol>
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
      {pending && (
        <div className="banner warning" role="group" aria-labelledby="assistant-confirm-title">
          <h3 id="assistant-confirm-title">{t('assistant.confirmTitle')}</h3>
          <dl className="summary">
            <div>
              <dt>{t('assistant.action')}</dt>
              <dd>
                <code>{pending.action}</code>
              </dd>
            </div>
            {Object.entries(pending.params).map(([key, value]) => (
              <div key={key}>
                <dt>
                  <code>{key}</code>
                </dt>
                <dd>
                  <bdi>{String(value)}</bdi>
                </dd>
              </div>
            ))}
          </dl>
          <div className="actions">
            <button type="button" className="button primary" disabled={busy} onClick={confirm}>
              {t('assistant.confirm')}
            </button>
            <button type="button" className="button secondary" disabled={busy} onClick={() => setPending(null)}>
              {t('common.cancel')}
            </button>
          </div>
        </div>
      )}
      <form onSubmit={submit}>
        <TextAreaField
          id="assistant-message"
          label={t('assistant.message')}
          hint={t('assistant.hint')}
          value={message}
          onChange={(e) => setMessage(e.target.value)}
          rows={3}
        />
        <button type="submit" className="button primary" disabled={busy || !message.trim()}>
          {t('assistant.send')}
        </button>
      </form>
    </section>
  );
}
