import { test, expect } from '@playwright/test';

// Audit 8 WS9-2. jsdom has no real <dialog>, so the unit tests stub showModal.
// These are the browser behaviours the stub cannot show: Tab never reaches the
// page behind the open palette, and Escape closes it. Past the last command,
// Chrome moves focus to its own toolbar (activeElement is <body>), as the HTML
// spec allows for a modal dialog; the next Tab comes back into the palette.
test('the command palette traps Tab and closes on Escape', async ({ page }) => {
  await page.goto('/chat');
  // Ctrl+K is ignored while typing, and the composer may take focus on load.
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await page.keyboard.press('Control+k');

  const dialog = page.locator('dialog[open]');
  await expect(dialog).toBeVisible();
  await expect(page.getByRole('combobox', { name: 'Search commands' })).toBeFocused();

  for (let i = 0; i < 25; i++) {
    await page.keyboard.press('Tab');
    const where = await page.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return 'browser';
      return el.closest('dialog[open]') ? 'palette' : 'page';
    });
    expect(where, `Tab ${i + 1} reached the page behind the palette`).not.toBe('page');
  }

  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
});
