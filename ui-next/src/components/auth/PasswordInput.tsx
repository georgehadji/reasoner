'use client';

import { useState } from 'react';
import { Eye, EyeOff } from 'lucide-react';
import { cn } from '@/lib/utils';

/**
 * A password field with a show/hide button. Hidden is the default on every
 * visit. The button sits after the field in the tab order and keeps one name,
 * so `aria-pressed` alone says which state it is in.
 */
export function PasswordInput({ className, disabled, ...props }: Omit<React.ComponentProps<'input'>, 'type'>) {
  const [shown, setShown] = useState(false);
  const Icon = shown ? EyeOff : Eye;
  return (
    <div className="relative">
      <input
        {...props}
        type={shown ? 'text' : 'password'}
        disabled={disabled}
        autoCapitalize="none"
        spellCheck={false}
        className={cn(className, 'pr-[var(--space-12)]')}
      />
      <button
        type="button"
        onClick={() => setShown((v) => !v)}
        disabled={disabled}
        aria-label="Show password"
        aria-pressed={shown}
        className="min-touch absolute right-[var(--space-1)] top-1/2 -translate-y-1/2 cursor-pointer rounded-[var(--radius)] text-[var(--text-muted)] transition-colors duration-[var(--dur-micro)] hover:text-[var(--text)] disabled:cursor-not-allowed disabled:opacity-60"
      >
        <Icon className="h-4 w-4" aria-hidden="true" />
      </button>
    </div>
  );
}
