import * as RadixDialog from '@radix-ui/react-dialog';
import { useRef, type ReactNode } from 'react';

interface ConfirmDialogProps {
  open: boolean;
  onOpenChange(open: boolean): void;
  title: string;
  description: ReactNode;
  confirmLabel: string;
  cancelLabel: string;
  onConfirm(): void;
}

/** A modal confirmation built on Radix Dialog: focus trap, Escape to close, labelled. */
export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel,
  cancelLabel,
  onConfirm,
}: ConfirmDialogProps) {
  // The dialog is opened from code (e.g. a form submit), not a Dialog.Trigger, so Radix has
  // no trigger to refocus on close. Remember what had focus and return focus there (Req 28.2).
  const returnFocus = useRef<HTMLElement | null>(null);
  return (
    <RadixDialog.Root open={open} onOpenChange={onOpenChange}>
      <RadixDialog.Portal>
        <RadixDialog.Overlay className="dialog-overlay" />
        <RadixDialog.Content
          className="dialog-content"
          onOpenAutoFocus={() => {
            const active = document.activeElement;
            returnFocus.current = active instanceof HTMLElement && active !== document.body ? active : null;
          }}
          onCloseAutoFocus={(event) => {
            const target = returnFocus.current;
            returnFocus.current = null;
            // Leave focus alone if the caller already moved it (e.g. to the next step heading).
            const unclaimed = !document.activeElement || document.activeElement === document.body;
            if (target?.isConnected && unclaimed) {
              event.preventDefault();
              target.focus();
            }
          }}
        >
          <RadixDialog.Title className="dialog-title">{title}</RadixDialog.Title>
          <RadixDialog.Description className="dialog-description">{description}</RadixDialog.Description>
          <div className="actions">
            <RadixDialog.Close asChild>
              <button type="button" className="button secondary">
                {cancelLabel}
              </button>
            </RadixDialog.Close>
            <button type="button" className="button primary" onClick={onConfirm}>
              {confirmLabel}
            </button>
          </div>
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}
