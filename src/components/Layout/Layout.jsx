import { useEffect, useState, useRef } from 'react'
import { Outlet, useLocation } from 'react-router-dom'
import Sidebar from './Sidebar'
import LazyThreeBackground from '../ThreeBackground/LazyThreeBackground'
import AICopilot from '../AICopilot/AICopilot'
import Toast from '../Toast/Toast'
import ErrorBoundary from '../ErrorBoundary/ErrorBoundary'
import ResearchConsentModal from '../ResearchConsentModal/ResearchConsentModal'
import ResearchExperimentOnboarding from '../ResearchExperimentOnboarding/ResearchExperimentOnboarding'
import MicroSurveyModal from '../MicroSurveyModal/MicroSurveyModal'
import useAuthStore from '../../stores/authStore'
import useResearchStore from '../../stores/researchStore'
import useSurveyStore from '../../stores/surveyStore'
import useSettingsStore from '../../stores/settingsStore'
import MobileTabBar from './MobileTabBar'
import OfflineNotice from '../OfflineNotice/OfflineNotice'
import { getRouteLayout } from './routeLayout'
import { useIsMobileLayout } from '../../hooks/useMediaQuery'
import { useEffectiveReduceMotion } from '../../hooks/useEffectiveReduceMotion'
import styles from './Layout.module.css'

const SIDEBAR_COLLAPSED_KEY = 'edgewise.sidebar.collapsed'

function readSidebarCollapsed() {
  try {
    return localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}

function ResearchConsentGate() {
  const user = useAuthStore((s) => s.user)
  const needsConsent = Boolean(user && user.researchConsent === null)
  if (!needsConsent) return null
  return <ResearchConsentModal />
}

function ResearchExperimentGate() {
  const user = useAuthStore((s) => s.user)
  const shouldShowOnboarding = useResearchStore((s) => s.shouldShowOnboarding)
  const [open, setOpen] = useState(false)

  useEffect(() => {
    const assignment = user?.experimentAssignment
    const accepted = user?.researchConsent?.accepted
    if (accepted && assignment?.arm && shouldShowOnboarding(assignment.arm)) {
      setOpen(true)
    } else {
      setOpen(false)
    }
  }, [user, shouldShowOnboarding])

  if (!open || !user?.experimentAssignment) return null

  return (
    <ResearchExperimentOnboarding
      assignment={user.experimentAssignment}
      onDismiss={() => setOpen(false)}
    />
  )
}

function MicroSurveyGate({ isBlocked }) {
  const user = useAuthStore((s) => s.user)
  const checkPending = useSurveyStore((s) => s.checkPending)
  const busy = useSurveyStore((s) => s.loading || s.submitting)
  const checkedScope = useRef(null)
  const consent = user?.researchConsent
  const scope = user?.id && consent?.accepted && !consent.withdrawnAt && consent.acceptedAt
    ? `${user.id}:${consent.acceptedAt}`
    : null

  useEffect(() => {
    if (!scope) checkedScope.current = null
    if (scope && !isBlocked && !busy && checkedScope.current !== scope) {
      checkedScope.current = scope
      checkPending('app_ready')
    }
  }, [scope, isBlocked, busy, checkPending])

  if (!scope || isBlocked) return null

  return <MicroSurveyModal />
}

export default function Layout() {
  const location = useLocation()
  const prefersReducedMotion = useEffectiveReduceMotion()
  const [sidebarCollapsed, setSidebarCollapsed] = useState(readSidebarCollapsed)
  const aiCopilotEnabled = useSettingsStore((s) => s.aiCopilotEnabled)

  const isMobileLayout = useIsMobileLayout()

  const route = getRouteLayout(location.pathname)
  const threeBackgroundMode = isMobileLayout || !route.allowBackground
    ? 'off'
    : prefersReducedMotion ? 'static' : 'active'

  const toggleSidebar = () => {
    setSidebarCollapsed((prev) => {
      const next = !prev
      try {
        localStorage.setItem(SIDEBAR_COLLAPSED_KEY, next ? '1' : '0')
      } catch {
        /* ignore quota / private mode */
      }
      return next
    })
  }

  return (
    <div
      className={`${styles.layout} ${sidebarCollapsed ? styles['sidebar-collapsed'] : ''} ${
        isMobileLayout ? styles['layout-mobile'] : ''
      }`}
    >
      <LazyThreeBackground mode={threeBackgroundMode} opacity={0.25} />
      <Sidebar collapsed={sidebarCollapsed} onToggleCollapse={toggleSidebar} />
      <main className={styles['main-content']}>
        <div className={styles['content-area']}>
          <ErrorBoundary>
            <Outlet />
          </ErrorBoundary>
        </div>
      </main>
      {aiCopilotEnabled && route.copilot !== 'hidden' && <AICopilot elevatedFab={route.copilot === 'elevated'} />}
      <Toast />
      <ResearchConsentGate />
      <ResearchExperimentGate />
      <MicroSurveyGate isBlocked={route.surveyBlocked} />
      {!route.hideMobileTabs && <MobileTabBar />}
      <OfflineNotice />
    </div>
  )
}
