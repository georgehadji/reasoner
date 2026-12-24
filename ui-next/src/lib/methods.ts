/**
 * Reasoning methods the user can pick in the composer instead of letting
 * HyperGate choose. Each slug is the preset family's prefix in
 * domain/preset_registry.py: the run sends `<slug>[-western]-<tier>`, and
 * every method listed here has all four of those presets
 * (tests/unit/test_ui_method_presets.py fails if one is missing).
 *
 * Images are not a method: the composer's Image toggle calls
 * POST /api/generate-image.
 */
export const METHOD_OPTIONS = [
  { slug: 'multi-perspective', label: 'Multi-Perspective' },
  { slug: 'debate', label: 'Debate' },
  { slug: 'jury', label: 'Jury' },
  { slug: 'research', label: 'Research' },
  { slug: 'scientific', label: 'Scientific' },
  { slug: 'socratic', label: 'Socratic' },
  { slug: 'pre-mortem', label: 'Pre-Mortem' },
  { slug: 'bayesian', label: 'Bayesian' },
  { slug: 'dialectical', label: 'Dialectical' },
  { slug: 'analogical', label: 'Analogical' },
  { slug: 'delphi', label: 'Delphi' },
  { slug: 'cove', label: 'Chain-of-Verification' },
  { slug: 'sot', label: 'Skeleton-of-Thought' },
  { slug: 'tot', label: 'Tree-of-Thoughts' },
  { slug: 'pot', label: 'Program-of-Thoughts' },
  { slug: 'self-discover', label: 'Self-Discover' },
  { slug: 'iterative-critique', label: 'Iterative Critique' },
  { slug: 'self-refine', label: 'Self-Refine' },
  { slug: 'brainstorming', label: 'Brainstorming' },
  { slug: 'writing', label: 'Writing' },
  { slug: 'article', label: 'Article' },
  { slug: 'coding', label: 'Coding' },
] as const;

export type MethodSlug = (typeof METHOD_OPTIONS)[number]['slug'];

/**
 * Menu order per tier, cheapest first, by the backend's per-run estimate
 * (spend_limit_service.estimate_run_cost of `<slug>-<tier>`). The two tiers
 * route to different models, so their orders differ. The estimate counts one
 * call per role: looping methods (self-refine, iterative-critique) can cost
 * more than their place suggests. tests/unit/test_ui_method_presets.py fails
 * when prices change the order.
 */
export const METHOD_ORDER_BY_COST: Record<'budget' | 'premium', readonly MethodSlug[]> = {
  budget: [
    'sot', 'pot', 'analogical', 'pre-mortem', 'socratic', 'dialectical', 'cove', 'tot',
    'self-discover', 'delphi', 'self-refine', 'jury', 'scientific', 'brainstorming',
    'bayesian', 'iterative-critique', 'debate', 'multi-perspective', 'coding', 'writing',
    'research', 'article',
  ],
  premium: [
    'sot', 'pot', 'scientific', 'analogical', 'tot', 'pre-mortem', 'cove', 'socratic',
    'dialectical', 'bayesian', 'self-refine', 'self-discover', 'brainstorming', 'delphi',
    'debate', 'jury', 'research', 'iterative-critique', 'multi-perspective', 'coding',
    'writing', 'article',
  ],
};

/** The menu for *tier*, cheapest method first. */
export function methodsByCost(tier: string) {
  const order = METHOD_ORDER_BY_COST[tier === 'premium' ? 'premium' : 'budget'];
  return [...METHOD_OPTIONS].sort((a, b) => order.indexOf(a.slug) - order.indexOf(b.slug));
}

/** Same id rule as the backend's core/model_policy.run_blocs. */
export function isWesternPreset(preset: string | null | undefined): boolean {
  return !!preset?.includes('-western-');
}

/** The preset for a run: HyperGate's `auto-…` family, or the picked method's. */
export function presetFor(method: MethodSlug | null, westernOnly: boolean, tier: string): string {
  return `${method ?? 'auto'}-${westernOnly ? 'western-' : ''}${tier}`;
}
