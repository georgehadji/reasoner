// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';

const mocked = vi.hoisted(() => ({
  deleteAccount: vi.fn(),
  deleteHistory: vi.fn(),
  signOut: vi.fn(),
  logout: vi.fn(),
  push: vi.fn(),
}));

vi.mock('@/lib/api-client', () => ({ deleteAccount: mocked.deleteAccount }));
vi.mock('@/lib/db', () => ({ deleteHistory: mocked.deleteHistory }));
vi.mock('@/lib/supabase', () => ({ supabase: { auth: { signOut: mocked.signOut } } }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: mocked.push }) }));
vi.mock('@/hooks/useRequireAuth', () => ({ useRequireAuth: () => 'authenticated' }));
vi.mock('@/hooks/useSubscription', () => ({ useSubscription: () => ({ subscription: null }) }));
vi.mock('@/stores/app-store', () => ({
  useAppStore: (select: (s: unknown) => unknown) =>
    select({ user: { id: 'u1', email: 'ada@example.com' }, logout: mocked.logout }),
}));
vi.mock('@/components/layout/SiteHeader', () => ({ SiteHeader: () => null }));
vi.mock('@/components/layout/SiteFooter', () => ({ SiteFooter: () => null }));

import SettingsPage from './page';

beforeEach(() => {
  Object.values(mocked).forEach((fn) => fn.mockReset());
  mocked.deleteHistory.mockResolvedValue(undefined);
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('delete account', () => {
  it('signs out only once every store was erased', async () => {
    mocked.deleteAccount.mockResolvedValue({ status: 'deleted', erased: ['events'], failed: [] });
    render(<SettingsPage />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete account' }));

    await vi.waitFor(() => expect(mocked.push).toHaveBeenCalledWith('/?deleted=true'));
    expect(mocked.logout).toHaveBeenCalled();
    expect(mocked.deleteHistory).toHaveBeenCalledWith('u1');
  });

  it('keeps the user signed in and says so when the erase was partial', async () => {
    mocked.deleteAccount.mockResolvedValue({
      status: 'partial',
      erased: ['events'],
      failed: ['uploads: down', 'identity: skipped: uploads not erased'],
    });
    render(<SettingsPage />);
    fireEvent.click(screen.getByRole('button', { name: 'Delete account' }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('could not be deleted yet');
    // Every route but the delete refuses the account now; it is not open.
    expect(alert.textContent).toContain('account is closed');
    expect(mocked.logout).not.toHaveBeenCalled();
    expect(mocked.signOut).not.toHaveBeenCalled();
    expect(mocked.deleteHistory).not.toHaveBeenCalled();
    expect(mocked.push).not.toHaveBeenCalled();
  });
});
