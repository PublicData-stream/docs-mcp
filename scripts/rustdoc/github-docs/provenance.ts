import { AsyncLocalStorage } from 'node:async_hooks'
import { isAbsolute, relative, resolve } from 'node:path'

const tracked = new AsyncLocalStorage<Set<string>>()

export function collect<T>(files: Set<string>, operation: () => T): T {
  return tracked.run(files, operation)
}

export function replay(files: Set<string>) {
  const current = tracked.getStore()
  if (current) for (const file of files) current.add(file)
}

export function recordInput(filename: string) {
  const current = tracked.getStore()
  if (!current || !process.env.ROOT) return
  const path = relative(process.env.ROOT, resolve(filename))
  if (!path || isAbsolute(path) || path.startsWith('../')) {
    throw new Error('Renderer dependency escapes the approved checkout')
  }
  current.add(path)
}

const featureNames = new Set<string>()

export function trackFeatureFlags(features: Record<string, boolean>) {
  for (const feature of Object.keys(features)) featureNames.add(feature)
}

export function trackEnvironment<T extends object>(context: T): T {
  return new Proxy(context, {
    get(target, key, receiver) {
      if (typeof key === 'string' && featureNames.has(key)) {
        recordInput(resolve(process.env.ROOT!, 'data/features', `${key}.yml`))
      }
      return Reflect.get(target, key, receiver)
    },
  })
}
