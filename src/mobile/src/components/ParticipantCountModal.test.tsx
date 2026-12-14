import React from 'react'
import { Button, Pressable, VirtualizedList } from 'react-native'
import { act, create, type ReactTestRenderer } from 'react-test-renderer'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ParticipantCountModal } from './ParticipantCountModal'

vi.mock('react-native', () => ({
  Button: 'Button',
  Modal: 'Modal',
  Pressable: 'Pressable',
  Text: 'Text',
  View: 'View',
  VirtualizedList: 'VirtualizedList',
  StyleSheet: { create: (styles: unknown) => styles },
}))

vi.mock('@react-native-vector-icons/lucide', () => ({ Lucide: 'Lucide' }))

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key.split('.').at(-1) }),
}))

describe('participant count selection', () => {
  let screen: ReactTestRenderer

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  })

  afterEach(() => {
    act(() => screen?.unmount())
    vi.unstubAllGlobals()
  })

  const render = (maxParticipantCount: number, onComplete = vi.fn()) => {
    act(() => {
      screen = create(
        <ParticipantCountModal
          maxParticipantCount={maxParticipantCount}
          onComplete={onComplete}
        />
      )
    })
    return onComplete
  }

  const other = () =>
    screen.root
      .findAllByType(Pressable)
      .find(({ props }) => props.accessibilityLabel === 'other')!

  const presets = () =>
    screen.root
      .findAllByType(Pressable)
      .filter(({ props }) => props.accessibilityState?.selected !== undefined)

  const continueButton = () =>
    screen.root
      .findAllByType(Button)
      .find(({ props }) => props.title === 'continue')!

  it('keeps the dropdown and presets in sync and submits the selected count', () => {
    const onComplete = render(20)

    expect(other().props.accessibilityValue.text).toBe('auto')
    act(() => presets()[5].props.onPress())
    expect(other().props.accessibilityValue.text).toBe('5')

    act(() => other().props.onPress())
    const { props } = screen.root.findByType(VirtualizedList)
    expect(props.getItemCount(props.data)).toBe(21)
    const lastRow = props.renderItem({ item: props.getItem(props.data, 20) })
    act(() => lastRow.props.onPress())

    expect(other().props.accessibilityValue.text).toBe('20')
    expect(
      presets().some(({ props }) => props.accessibilityState.selected)
    ).toBe(false)
    act(() => continueButton().props.onPress())
    expect(onComplete).toHaveBeenLastCalledWith(20)

    act(() => other().props.onPress())
    const row = screen.root
      .findByType(VirtualizedList)
      .props.renderItem({ item: 3 })
    act(() => row.props.onPress())

    expect(presets()[3].props.accessibilityState.selected).toBe(true)
    expect(other().props.accessibilityValue.text).toBe('3')
    act(() => continueButton().props.onPress())
    expect(onComplete).toHaveBeenLastCalledWith(3)
  })

  it('defaults to Auto and limits the presets to the configured maximum', () => {
    const onComplete = render(2)

    expect(presets()).toHaveLength(3)
    expect(presets()[0].props.accessibilityState.selected).toBe(true)
    act(() => continueButton().props.onPress())
    expect(onComplete).toHaveBeenLastCalledWith(null)
  })
})
