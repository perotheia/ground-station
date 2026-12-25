import React, { useEffect, useRef, useState } from 'react'

// What lies over the page: a dialog in the middle, or a drawer at the side (`side`). Escape, and a click beside it,
// close the uppermost one; were words typed or something chosen in it, it asks first.
const open = []

export function Overlay({ onClose, side = false, children }) {
  const [asking, setAsking] = useState(false)
  const typed = useRef(false), pressed = useRef(false)
  const leave = useRef(null)
  leave.current = () => (typed.current ? setAsking((a) => !a) : onClose())   // Escape again: stay
  useEffect(() => {
    const me = {}
    open.push(me)
    const key = (e) => {
      if (e.key !== 'Escape' || open[open.length - 1] !== me) return
      e.stopImmediatePropagation()                 // one Escape closes one
      leave.current()
    }
    document.addEventListener('keydown', key)
    return () => { open.splice(open.indexOf(me), 1); document.removeEventListener('keydown', key) }
  }, [])
  return (
    <div className={`fixed inset-0 flex z-50 ${side ? 'bg-black/40 justify-end' : 'bg-black/50 items-center justify-center'}`}
         data-testid="overlay"
         onInput={(e) => { if (e.target.type !== 'checkbox') typed.current = true }}
         // begun and ended beside it: marking text that ends outside is no wish to close
         onMouseDown={(e) => { pressed.current = e.target === e.currentTarget }}
         onClick={(e) => { if (pressed.current && e.target === e.currentTarget && !asking) leave.current() }}>
      {children}
      {asking && (
        <div className="absolute top-6 left-1/2 -translate-x-1/2 card px-4 py-2 text-sm flex items-center gap-3 border-amber-400/50"
             data-testid="throw-away">
          <span>Close it and throw away what you entered?</span>
          <button className="text-danger hover:underline" onClick={onClose}>Throw away</button>
          <button className="text-ok hover:underline" autoFocus onClick={() => setAsking(false)}>Stay</button>
        </div>
      )}
    </div>
  )
}
