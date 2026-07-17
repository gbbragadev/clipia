import assert from 'node:assert/strict'
import test from 'node:test'

import {
  DASHBOARD_HIDDEN_POLL_MS,
  DASHBOARD_VISIBLE_POLL_MS,
  DashboardPoller,
  dashboardPollDelayMs,
  type PollingClock,
} from './dashboard-polling.ts'

interface TimerTask {
  at: number
  callback: () => void
}

class FakeClock implements PollingClock {
  time = 0
  nextId = 1
  tasks = new Map<number, TimerTask>()

  setTimeout = (callback: () => void, delayMs: number): number => {
    const id = this.nextId++
    this.tasks.set(id, { at: this.time + delayMs, callback })
    return id
  }

  clearTimeout = (timer: unknown): void => {
    this.tasks.delete(timer as number)
  }

  pendingCount(): number {
    return this.tasks.size
  }

  nextDelay(): number | null {
    const next = [...this.tasks.values()].sort((left, right) => left.at - right.at)[0]
    return next ? next.at - this.time : null
  }

  async advance(delayMs: number): Promise<void> {
    const target = this.time + delayMs
    while (true) {
      const due = [...this.tasks.entries()]
        .filter(([, task]) => task.at <= target)
        .sort((left, right) => left[1].at - right[1].at)[0]
      if (!due) break
      const [id, task] = due
      this.tasks.delete(id)
      this.time = task.at
      task.callback()
      await Promise.resolve()
      await Promise.resolve()
    }
    this.time = target
    await Promise.resolve()
    await Promise.resolve()
  }
}

test('visible polling uses an 8-10 second jittered window and hidden polling uses 20 seconds', () => {
  assert.equal(dashboardPollDelayMs(true, () => 0), DASHBOARD_VISIBLE_POLL_MS)
  assert.equal(dashboardPollDelayMs(true, () => 0.5), 9_000)
  assert.equal(dashboardPollDelayMs(true, () => 1), 10_000)
  assert.equal(dashboardPollDelayMs(false, () => 0), DASHBOARD_HIDDEN_POLL_MS)
})

test('returning to a visible tab refreshes immediately and restores jittered polling', async () => {
  const clock = new FakeClock()
  let calls = 0
  const poller = new DashboardPoller({
    poll: async () => { calls += 1 },
    visible: false,
    random: () => 0.25,
    clock,
  })

  poller.start()
  assert.equal(clock.nextDelay(), 20_000)
  await clock.advance(5_000)

  poller.setVisible(true)
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(calls, 1)
  assert.equal(clock.nextDelay(), 8_500)

  await clock.advance(8_500)
  assert.equal(calls, 2)
  assert.equal(clock.nextDelay(), 8_500)

  poller.dispose()
  assert.equal(clock.pendingCount(), 0)
})

test('slow requests never overlap and visibility regain queues only one immediate refresh', async () => {
  const clock = new FakeClock()
  let calls = 0
  let active = 0
  let maxActive = 0
  const resolvers: Array<() => void> = []
  const poller = new DashboardPoller({
    poll: () => new Promise<void>((resolve) => {
      calls += 1
      active += 1
      maxActive = Math.max(maxActive, active)
      resolvers.push(() => {
        active -= 1
        resolve()
      })
    }),
    visible: true,
    random: () => 0,
    clock,
  })

  poller.start({ immediate: true })
  assert.equal(calls, 1)
  assert.equal(clock.pendingCount(), 0)

  poller.setVisible(false)
  poller.setVisible(true)
  poller.setVisible(false)
  poller.setVisible(true)
  assert.equal(calls, 1)

  resolvers.shift()?.()
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(calls, 2)
  assert.equal(maxActive, 1)

  resolvers.shift()?.()
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(clock.nextDelay(), 8_000)

  poller.dispose()
})

test('failed polls keep the loop alive without creating concurrent timers', async () => {
  const clock = new FakeClock()
  let calls = 0
  const poller = new DashboardPoller({
    poll: async () => {
      calls += 1
      throw new Error('network blip')
    },
    visible: true,
    random: () => 0,
    clock,
  })

  poller.start({ immediate: true })
  await Promise.resolve()
  await Promise.resolve()
  assert.equal(calls, 1)
  assert.equal(clock.pendingCount(), 1)

  await clock.advance(8_000)
  assert.equal(calls, 2)
  assert.equal(clock.pendingCount(), 1)

  poller.dispose()
})
