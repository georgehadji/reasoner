import { expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { PasswordInput } from './PasswordInput';

it('hides the password until asked, and hides it again', () => {
  render(<PasswordInput aria-label="Password" defaultValue="secret" autoComplete="new-password" />);
  const field = screen.getByLabelText('Password', { exact: true });
  const toggle = screen.getByRole('button', { name: 'Show password' });
  expect(field).toHaveAttribute('type', 'password');
  fireEvent.click(toggle);
  expect(field).toHaveAttribute('type', 'text');
  expect(field).toHaveAttribute('autocomplete', 'new-password');
  expect(toggle).toHaveAttribute('aria-pressed', 'true');
  fireEvent.click(toggle);
  expect(field).toHaveAttribute('type', 'password');
});
