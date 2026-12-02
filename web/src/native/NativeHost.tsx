import * as React from 'react'
import { useNavigate } from 'react-router-dom'
import { registerWebMethods } from './bridge'
import { useDeviceTokenHandshake } from './useDeviceTokenHandshake'

/** Mounted once by the shell (lazily, only inside the Android app). Renders nothing. */
export default function NativeHost(): null {
  useDeviceTokenHandshake()
  const navigate = useNavigate()
  React.useEffect(() => registerWebMethods((p) => { void navigate(p) }), [navigate])
  return null
}
