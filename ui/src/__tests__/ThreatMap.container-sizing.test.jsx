import { render, waitFor } from '@testing-library/react'
import { vi } from 'vitest'

const mapCtor = vi.fn()

vi.mock('maplibre-gl', () => {
  class Map {
    constructor(opts) { mapCtor(opts) }
    addControl() {}
    on() {}
    once() {}
    off() {}
    remove() {}
    isStyleLoaded() { return false }
  }
  class Control {}
  class Popup {}
  return {
    setWorkerUrl: () => {},
    Map,
    NavigationControl: Control,
    AttributionControl: Control,
    Popup,
    Marker: Control,
  }
})
vi.mock('maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url', () => ({ default: '' }))
vi.mock('maplibre-gl/dist/maplibre-gl.css', () => ({}))
vi.mock('../api', () => ({
  fetchThreatGeo: vi.fn(() => Promise.resolve({ type: 'FeatureCollection', features: [], summary: null })),
}))

import ThreatMap from '../components/ThreatMap'

describe('ThreatMap container sizing', () => {
  it('does not size the map container with absolute positioning', async () => {
    render(<ThreatMap maxFilterDays={null} />)
    await waitFor(() => expect(mapCtor).toHaveBeenCalled())

    // MapLibre adds `.maplibregl-map { position: relative }` to the container,
    // and its CSS loads after index.css (lazy chunk), overriding Tailwind's
    // `.absolute`. A container sized by `absolute inset-0` collapses to 0px
    // height and the map renders blank on the default view.
    const { classList } = mapCtor.mock.calls[0][0].container
    expect(classList.contains('absolute')).toBe(false)
    expect(classList.contains('h-full')).toBe(true)
  })
})
