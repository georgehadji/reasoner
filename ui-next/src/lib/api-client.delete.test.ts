import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocked = vi.hoisted(() => ({ fetchWithCsrf: vi.fn() }));
vi.mock('@/lib/security-client', () => ({ fetchWithCsrf: mocked.fetchWithCsrf }));
vi.mock('./security-client', () => ({ fetchWithCsrf: mocked.fetchWithCsrf }));

import { deleteAccount } from './api-client';

function reply(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

beforeEach(() => mocked.fetchWithCsrf.mockReset());

describe('deleteAccount errors', () => {
  it('shows the message a failed subscription cancel nests under detail', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(reply(502, {
      detail: { error: 'Could not cancel your subscription, so the account was not deleted.', subscriptions: ['sub_1'] },
    }));
    await expect(deleteAccount()).rejects.toThrow('Could not cancel your subscription');
  });

  it('still shows a plain string detail', async () => {
    mocked.fetchWithCsrf.mockResolvedValue(reply(409, { detail: 'A run is still going.' }));
    await expect(deleteAccount()).rejects.toThrow('A run is still going.');
  });
});
