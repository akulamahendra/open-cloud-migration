import { useTranslation } from 'react-i18next';
import { SUPPORTED_LOCALES, setLocale } from '../i18n';
import { localeDisplayName } from '../lib/format';
import { Select } from './ui/Select';

/** Lists every bundled locale by its native name; choosing one also sets <html dir>. */
export function LanguagePicker() {
  const { t, i18n } = useTranslation();
  const options = SUPPORTED_LOCALES.map((lng) => ({ value: lng, label: localeDisplayName(lng) }));
  return (
    <div className="language-picker">
      <Select
        id="language-picker"
        label={t('language.label')}
        value={i18n.resolvedLanguage ?? i18n.language}
        options={options}
        onValueChange={(lng) => void setLocale(lng)}
      />
    </div>
  );
}
