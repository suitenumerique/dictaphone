import React from 'react'
import { Modal, Pressable, ScrollView, VirtualizedList } from 'react-native'
import { act, create, type ReactTestRenderer } from 'react-test-renderer'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { TranscriptionOptionsModal } from './TranscriptionOptionsModal'

vi.mock('react-native', () => ({
  Modal: 'Modal',
  Pressable: 'Pressable',
  ScrollView: 'ScrollView',
  Text: 'Text',
  View: 'View',
  VirtualizedList: 'VirtualizedList',
  StyleSheet: { create: (styles: unknown) => styles },
}))
vi.mock('@react-native-vector-icons/lucide', () => ({ Lucide: 'Lucide' }))
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key.split('.').at(-1) }),
}))
vi.mock('@/api/useCooldown', () => ({
  useCooldown: () => ({ isBlocked: false }),
}))
vi.mock('@/services/configStore', () => ({
  useConfigStore: (select: (state: { config: null }) => unknown) =>
    select({ config: null }),
}))

describe('TranscriptionOptionsModal', () => {
  let screen: ReactTestRenderer

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  })
  afterEach(() => {
    act(() => screen?.unmount())
    vi.unstubAllGlobals()
  })

  const actionButton = (label: string) =>
    screen.root
      .findAllByType(Pressable)
      .find(({ props }) => props.accessibilityLabel === label)!

  const presets = () =>
    screen.root
      .findAllByType(Pressable)
      .filter(({ props }) => props.accessibilityState?.selected !== undefined)

  it('submits the recording language and participant count together', () => {
    const onConfirm = vi.fn()
    act(() => {
      screen = create(
        <TranscriptionOptionsModal
          mode="recording"
          initialLanguage="fr"
          onClose={() => {}}
          onConfirm={onConfirm}
        />
      )
    })

    const languages = screen.root
      .findAllByType(Pressable)
      .filter(({ props }) => props.accessibilityRole === 'radio')
    expect(languages[0].props.accessibilityState.checked).toBe(true)
    act(() => languages[1].props.onPress())
    act(() => presets()[3].props.onPress())
    act(() => actionButton('continue').props.onPress())

    expect(onConfirm).toHaveBeenCalledWith('en', 3)
  })

  it('lets a successful transcript switch to Auto with the same language', () => {
    const onConfirm = vi.fn()
    act(() => {
      screen = create(
        <TranscriptionOptionsModal
          mode="retry"
          previousJob={{
            status: 'success',
            language: 'en',
            participant_count: 3,
          }}
          onClose={() => {}}
          onConfirm={onConfirm}
        />
      )
    })

    expect(presets()[3].props.accessibilityState.selected).toBe(true)
    expect(actionButton('retryMainAction').props.disabled).toBe(true)
    act(() => presets()[0].props.onPress())
    expect(actionButton('retryMainAction').props.disabled).toBe(false)
    act(() => actionButton('retryMainAction').props.onPress())

    expect(onConfirm).toHaveBeenCalledWith('en', null)
  })

  it('keeps the expanded participant list and actions outside the scrolling settings', () => {
    act(() => {
      screen = create(
        <TranscriptionOptionsModal
          mode="recording"
          initialLanguage="fr"
          onClose={() => {}}
          onConfirm={() => {}}
        />
      )
    })

    const settings = screen.root.findByType(ScrollView)
    const dropdown = actionButton('other')
    expect(settings.findAllByType(Pressable)).toContain(dropdown)
    act(() => dropdown.props.onPress())

    expect(screen.root.findByType(VirtualizedList)).toBeDefined()
    expect(settings.findAllByType(VirtualizedList)).toHaveLength(0)
    expect(settings.findAllByType(Pressable)).not.toContain(
      actionButton('skip')
    )
    expect(settings.findAllByType(Pressable)).not.toContain(
      actionButton('continue')
    )
  })

  it('only skips a recording through the Skip button', () => {
    const onClose = vi.fn()
    act(() => {
      screen = create(
        <TranscriptionOptionsModal
          mode="recording"
          initialLanguage="fr"
          onClose={onClose}
          onConfirm={() => {}}
        />
      )
    })

    act(() => screen.root.findByType(Modal).props.onRequestClose())
    expect(onClose).not.toHaveBeenCalled()

    act(() => actionButton('skip').props.onPress())
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('shows only language when changing a transcript with participant counts disabled', () => {
    const onConfirm = vi.fn()
    act(() => {
      screen = create(
        <TranscriptionOptionsModal
          mode="changeLanguage"
          previousJob={{
            status: 'success',
            language: 'fr',
            participant_count: 3,
          }}
          showParticipantCount={false}
          onClose={() => {}}
          onConfirm={onConfirm}
        />
      )
    })

    const languages = screen.root
      .findAllByType(Pressable)
      .filter(({ props }) => props.accessibilityRole === 'radio')
    expect(presets()).toHaveLength(0)
    expect(languages[0].props.disabled).toBe(true)
    expect(languages[1].props.accessibilityState.checked).toBe(true)
    act(() => actionButton('changeLanguageMainAction').props.onPress())
    expect(onConfirm).toHaveBeenCalledWith('en', undefined)
  })
})
