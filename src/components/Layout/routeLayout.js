const ROOM_PREFIXES = ['/interview/room', '/interview/oneway', '/lgd/room', '/case/room']

export function getRouteLayout(pathname) {
  const room = ROOM_PREFIXES.find(prefix => pathname.startsWith(prefix))
  const interview = Boolean(room?.startsWith('/interview/'))
  const structured = pathname.startsWith('/interview/structured/')
  const coding = pathname.startsWith('/coding/')

  let copilot = 'default'
  if (interview || structured || coding || pathname.startsWith('/research/posttest') || pathname.startsWith('/management')) {
    copilot = 'hidden'
  } else if (room || pathname.startsWith('/challenge') || pathname.startsWith('/studio') || pathname.includes('/questions/')) {
    copilot = 'elevated'
  }

  return {
    copilot,
    surveyBlocked: interview || room === '/lgd/room',
    allowBackground: !room && !structured && !coding && !pathname.startsWith('/questions/'),
    hideMobileTabs: Boolean(room && pathname.startsWith(`${room}/`))
      || (structured && !pathname.includes('/lobby'))
      || (coding && !pathname.startsWith('/coding/lobby')),
  }
}
