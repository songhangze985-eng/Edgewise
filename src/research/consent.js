export function activeConsentCycle(user) {
  const consent = user?.researchConsent
  return user?.id && consent?.accepted && !consent.withdrawnAt ? consent.acceptedAt || null : null
}
