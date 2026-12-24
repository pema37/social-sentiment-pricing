// frontend/components/features/embedded/index.ts
//
// The app inside the Shopify admin: the dashboard's gate, its cards, and the store link
// (BUG-902's frontend half, design R9 4.4 and 4.7).

export { EmbeddedGate, EmbeddedSessionBanner } from './EmbeddedGate';
export type { EmbeddedGateProps } from './EmbeddedGate';
export { EmbeddedAccountLink } from './EmbeddedAccountLink';
export type { EmbeddedAccountLinkProps } from './EmbeddedAccountLink';
export { EmbeddedClaim } from './EmbeddedClaim';
export type { EmbeddedClaimProps } from './EmbeddedClaim';
export { EmbeddedCard } from './EmbeddedCard';
export type { EmbeddedCardProps } from './EmbeddedCard';
export { EmbeddedSignInPageNotice, EmbeddedReturning } from './EmbeddedSignInPageNotice';
export { embeddedReturnPath, embeddedShopOf } from './embedded-return';
