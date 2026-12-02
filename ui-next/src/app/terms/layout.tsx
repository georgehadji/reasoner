import type { Metadata } from 'next';
import { PENDING_FACTS_ROBOTS, absoluteUrl } from '@/lib/site';

export const metadata: Metadata = {
  title: 'Terms of Service',
  description:
    'The terms governing use of Reasoner: ownership of your work, AI accuracy, prohibited uses, availability, and governing law.',
  alternates: { canonical: absoluteUrl('/terms') },
  robots: PENDING_FACTS_ROBOTS,
};

export default function TermsLayout({ children }: { children: React.ReactNode }) {
  return children;
}
