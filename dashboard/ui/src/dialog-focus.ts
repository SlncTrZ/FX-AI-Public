/**
 * Top-most modal keyboard contract — AI-UI-03.
 *
 * Only the top-most dialog owns Escape. Tab/Shift+Tab stay inside it, the first control
 * receives focus on open, and the opener is restored on close. Confirmation still happens
 * through a button; this hook never submits anything by itself.
 */
import {useLayoutEffect, useRef} from "react";

const stack: number[] = [];
let sequence = 0;

const FOCUSABLE = [
  "button:not(:disabled)",
  "input:not(:disabled)",
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  "summary",
  "a[href]",
  '[tabindex="0"]',
].join(",");

function focusable(container: HTMLElement | null): HTMLElement[] {
  if (!container) return [];
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE))
    .filter(element => element.tabIndex >= 0 && !element.matches(':disabled') &&
      !element.closest('[inert]') && element.getClientRects().length > 0 &&
      getComputedStyle(element).visibility === 'visible');
}

export function useDialogFocus<T extends HTMLElement>({
  open,
  onClose,
  busy = false,
}: {
  open: boolean;
  onClose: () => void;
  busy?: boolean;
}): React.RefObject<T | null> {
  const dialogRef = useRef<T>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const busyRef = useRef(busy);
  busyRef.current = busy;

  // Install the keyboard trap before the first frame can receive Tab.
  useLayoutEffect(() => {
    if (!open) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current;
    const id = ++sequence;
    stack.push(id);
    (focusable(dialog)[0] ?? dialog)?.focus();

    // An asynchronous refresh can disable or remove the focused button.
    // Restore focus only when the browser dropped it back to the document.
    const restoreLostFocus = () => {
      if (stack.at(-1) !== id || !dialog?.isConnected || document.activeElement !== document.body) return;
      (focusable(dialog)[0] ?? dialog).focus();
    };
    // Chromium may dispatch blur after the disabled attribute mutation.
    // Let a normal transfer between controls finish before checking focus.
    const onFocusOut = (event: FocusEvent) => {
      if (event.relatedTarget === null) queueMicrotask(restoreLostFocus);
    };
    dialog?.addEventListener('focusout', onFocusOut);
    const observer = new MutationObserver(restoreLostFocus);
    if (dialog) observer.observe(dialog, {
      subtree: true, childList: true, attributes: true, attributeFilter: ['disabled', 'hidden', 'inert'],
    });

    const onKeyDown = (event: KeyboardEvent) => {
      if (stack[stack.length - 1] !== id) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (!busyRef.current) closeRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const items = focusable(dialogRef.current);
      if (!items.length) {
        event.preventDefault();
        dialogRef.current?.focus();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement as HTMLElement | null;
      const inside = active !== null && items.includes(active);
      if (event.shiftKey && (!inside || active === first)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (!inside || active === last)) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      observer.disconnect();
      dialog?.removeEventListener('focusout', onFocusOut);
      document.removeEventListener("keydown", onKeyDown, true);
      const index = stack.lastIndexOf(id);
      if (index >= 0) stack.splice(index, 1);
      if (opener?.isConnected) opener.focus();
    };
  }, [open]);

  return dialogRef;
}
