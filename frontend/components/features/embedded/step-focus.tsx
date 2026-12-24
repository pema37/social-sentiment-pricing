'use client';

// frontend/components/features/embedded/step-focus.tsx
//
// Where the keyboard focus goes when a step inside the Shopify admin takes away the control the
// merchant just used ("Try again", "Sign in", "Review", "Cancel"): without this it falls to the
// document's body, and a screen reader says nothing about what replaced the control.
//
// Only for changes the merchant's own action caused: a card that changes on its own (the first
// sign-in, a session lost later) must not take the focus from the admin around the frame.
// The focus moves in a layout effect, so that it is never on the body in between.

import { useLayoutEffect, useRef, type ReactNode } from 'react';

/**
 * Moves the focus to `target`, unless the merchant is somewhere else by now: in the admin around
 * the frame (this document has no focus), or on a control of this page that is still there.
 * Text that took the focus here before (tabIndex -1) gives it up.
 */
export function moveFocusTo(target: HTMLElement | null): void {
  if (target === null || !document.hasFocus()) return;
  const active = document.activeElement;
  if (active instanceof HTMLElement && active.tabIndex >= 0) return;
  target.focus();
}

export interface StepTextProps {
  /** 'alert' for a problem, 'status' for something under way. */
  role: 'alert' | 'status';
  className?: string;
  children: ReactNode;
}

/** A text that a step of the merchant's brought up: it takes the focus when it appears or changes. */
export function StepText({ role, className, children }: StepTextProps) {
  const text = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    moveFocusTo(text.current);
  }, [children]);
  return (
    <p ref={text} role={role} tabIndex={-1} className={className}>
      {children}
    </p>
  );
}
