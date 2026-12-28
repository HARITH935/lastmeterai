import { useSyncExternalStore } from 'react'
import { isWakeNoticeVisible, subscribeToWakeNotice } from '../../api/serverFetch'

/** Shown while a request is waiting for the sleeping free-plan server to start. */
export function ServerWakeNotice() {
  const visible = useSyncExternalStore(subscribeToWakeNotice, isWakeNoticeVisible)
  if (!visible) return null

  return (
    <div
      role="status"
      className="fixed bottom-0 inset-x-0 z-[60] flex items-center justify-center gap-2.5 bg-slate-900 text-white text-center text-xs font-semibold py-2.5 px-4 shadow-lg"
    >
      <span className="w-3 h-3 shrink-0 rounded-full border-2 border-white/30 border-t-white animate-spin motion-reduce:animate-none" />
      Waking up the server. This can take a minute or two, and the page will load by itself.
    </div>
  )
}
