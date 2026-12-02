import type { Metadata } from 'next';
import { PENDING_FACTS_ROBOTS, absoluteUrl } from '@/lib/site';

export const metadata: Metadata = {
  title: 'Cookie Policy',
  description:
    'Which cookies Reasoner sets, what each one is for, and how to control them.',
  alternates: { canonical: absoluteUrl('/cookies') },
  robots: PENDING_FACTS_ROBOTS,
};

export default function CookiesLayout({ children }: { children: React.ReactNode }) {
  return children;
}
