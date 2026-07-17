export const DASHBOARD_VISIBLE_POLL_MS = 8_000
export const DASHBOARD_VISIBLE_JITTER_MS = 2_000
export const DASHBOARD_HIDDEN_POLL_MS = 20_000

export interface PollingClock {
  setTimeout: (callback: () => void, delayMs: number) => unknown
  clearTimeout: (timer: unknown) => void
}

interface DashboardPollerOptions {
  poll: () => Promise<void>
  visible: boolean
  random?: () => number
  clock?: PollingClock
}

interface StartOptions {
  immediate?: boolean
}

export function dashboardPollDelayMs(
  visible: boolean,
  random: () => number = Math.random,
): number {
  if (!visible) return DASHBOARD_HIDDEN_POLL_MS

  const normalizedRandom = Math.min(1, Math.max(0, random()))
  return DASHBOARD_VISIBLE_POLL_MS + Math.round(normalizedRandom * DASHBOARD_VISIBLE_JITTER_MS)
}

const browserClock: PollingClock = {
  setTimeout: (callback, delayMs) => window.setTimeout(callback, delayMs),
  clearTimeout: (timer) => window.clearTimeout(timer as number),
}

/**
 * One visibility-aware, self-scheduling poll loop.
 *
 * A new timer is created only after the previous request settles, so a slow
 * response can never overlap its successor. Returning to a visible tab queues
 * one immediate refresh (or runs it as soon as an in-flight request settles).
 */
export class DashboardPoller {
  private readonly poll: () => Promise<void>
  private readonly random: () => number
  private readonly clock: PollingClock
  private visible: boolean
  private started = false
  private disposed = false
  private inFlight = false
  private refreshAfterFlight = false
  private timer: unknown = null

  constructor(options: DashboardPollerOptions) {
    this.poll = options.poll
    this.visible = options.visible
    this.random = options.random ?? Math.random
    this.clock = options.clock ?? browserClock
  }

  start(options: StartOptions = {}): void {
    if (this.started || this.disposed) return
    this.started = true
    if (options.immediate) {
      void this.run()
    } else {
      this.schedule()
    }
  }

  setVisible(visible: boolean): void {
    if (this.disposed || visible === this.visible) return
    this.visible = visible
    this.clearTimer()

    if (!this.started) return
    if (visible) {
      if (this.inFlight) {
        this.refreshAfterFlight = true
      } else {
        void this.run()
      }
      return
    }

    if (!this.inFlight) this.schedule()
  }

  dispose(): void {
    this.disposed = true
    this.refreshAfterFlight = false
    this.clearTimer()
  }

  private clearTimer(): void {
    if (this.timer === null) return
    this.clock.clearTimeout(this.timer)
    this.timer = null
  }

  private schedule(): void {
    if (!this.started || this.disposed || this.inFlight) return
    this.clearTimer()
    const delayMs = dashboardPollDelayMs(this.visible, this.random)
    this.timer = this.clock.setTimeout(() => {
      this.timer = null
      void this.run()
    }, delayMs)
  }

  private async run(): Promise<void> {
    if (!this.started || this.disposed || this.inFlight) return
    this.clearTimer()
    this.inFlight = true

    try {
      await this.poll()
    } catch {
      // Poll consumers own user-facing errors. A failed tick must not stop the loop.
    } finally {
      this.inFlight = false
      if (this.disposed) return
      if (this.refreshAfterFlight && this.visible) {
        this.refreshAfterFlight = false
        void this.run()
      } else {
        this.refreshAfterFlight = false
        this.schedule()
      }
    }
  }
}
