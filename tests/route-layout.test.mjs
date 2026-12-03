import assert from 'node:assert/strict'
import test from 'node:test'
import { getRouteLayout } from '../src/components/Layout/routeLayout.js'

test('lobbies and rooms retain their own desktop and mobile controls', () => {
  for (const [path, copilot, allowBackground, hideMobileTabs] of [
    ['/', 'default', true, false],
    ['/interview/lobby', 'default', true, false],
    ['/interview/room/id', 'hidden', false, true],
    ['/interview/oneway/id', 'hidden', false, true],
    ['/interview/structured/lobby', 'hidden', false, false],
    ['/interview/structured/id', 'hidden', false, true],
    ['/coding/lobby', 'hidden', false, false],
    ['/coding/id', 'hidden', false, true],
    ['/lgd/lobby', 'default', true, false],
    ['/lgd/room/id', 'elevated', false, true],
    ['/case/room/id', 'elevated', false, true],
    ['/questions', 'default', true, false],
    ['/questions/id', 'elevated', false, false],
    ['/management/framework', 'hidden', true, false],
    ['/research/posttest', 'hidden', true, false],
    ['/challenge', 'elevated', true, false],
    ['/studio', 'elevated', true, false],
  ]) {
    const route = getRouteLayout(path)
    assert.equal(route.copilot, copilot, path)
    assert.equal(route.allowBackground, allowBackground, path)
    assert.equal(route.hideMobileTabs, hideMobileTabs, path)
  }
})
