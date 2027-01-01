import * as RadixSelect from '@radix-ui/react-select';

export interface SelectOption {
  value: string;
  label: string;
}

interface SelectProps {
  id: string;
  label: string;
  value: string;
  options: readonly SelectOption[];
  onValueChange(value: string): void;
  description?: string;
}

/** A labelled select built on Radix Select (keyboard and screen-reader accessible). */
export function Select({ id, label, value, options, onValueChange, description }: SelectProps) {
  const descriptionId = description ? `${id}-description` : undefined;
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <RadixSelect.Root value={value} onValueChange={onValueChange}>
        <RadixSelect.Trigger id={id} className="select-trigger" aria-describedby={descriptionId}>
          <RadixSelect.Value />
          <RadixSelect.Icon className="select-icon" aria-hidden />
        </RadixSelect.Trigger>
        <RadixSelect.Portal>
          <RadixSelect.Content className="select-content" position="popper" sideOffset={4}>
            <RadixSelect.Viewport>
              {options.map((option) => (
                <RadixSelect.Item key={option.value} value={option.value} className="select-item">
                  <RadixSelect.ItemText>{option.label}</RadixSelect.ItemText>
                </RadixSelect.Item>
              ))}
            </RadixSelect.Viewport>
          </RadixSelect.Content>
        </RadixSelect.Portal>
      </RadixSelect.Root>
      {description && (
        <p id={descriptionId} className="hint">
          {description}
        </p>
      )}
    </div>
  );
}
