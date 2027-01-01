import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { Downloaded } from '../api/download';
import { saveFile } from '../api/download';
import { errorMessageKey } from '../lib/errors';

export interface DownloadOption {
  label: string;
  fetch(): Promise<Downloaded>;
}

/** A row of download buttons; errors are announced in an alert. */
export function DownloadButtons({ label, options }: { label: string; options: DownloadOption[] }) {
  const { t, i18n } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function run(option: DownloadOption) {
    setBusy(true);
    setError(null);
    try {
      saveFile(await option.fetch());
    } catch (caught) {
      setError(errorMessageKey(caught, i18n));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="toolbar" role="group" aria-label={label}>
      {options.map((option) => (
        <button
          key={option.label}
          type="button"
          className="button secondary"
          disabled={busy}
          onClick={() => void run(option)}
        >
          {option.label}
        </button>
      ))}
      {error && (
        <p className="banner error" role="alert">
          {t(error)}
        </p>
      )}
    </div>
  );
}
