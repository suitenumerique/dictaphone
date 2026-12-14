import React, { useState } from 'react'
import { Button, Modal, StyleSheet, View } from 'react-native'
import { useTranslation } from 'react-i18next'
import { AppText } from './AppText'
import { colors } from './colors'

import {
  ParticipantCountOptions,
  ParticipantCountPicker,
} from './ParticipantCountPicker'

export function ParticipantCountModal({
  maxParticipantCount,
  onComplete,
}: {
  maxParticipantCount: number
  onComplete: (participantCount: number | null) => void
}) {
  const { t } = useTranslation()
  const [selection, setSelection] = useState<number | null>(null)
  const [isDropdownOpen, setIsDropdownOpen] = useState(false)
  const count =
    selection !== null && selection <= maxParticipantCount ? selection : null

  return (
    <Modal
      visible
      transparent
      animationType="fade"
      onRequestClose={() => {
        if (isDropdownOpen) setIsDropdownOpen(false)
        else onComplete(null)
      }}
    >
      <View style={styles.backdrop}>
        <View style={styles.card} accessibilityViewIsModal>
          <AppText variant="heading" accessibilityRole="header">
            {t('home.participantCount.title')}
          </AppText>
          <AppText variant="subtitle">
            {t('home.participantCount.description')}
          </AppText>
          <ParticipantCountPicker
            maxParticipantCount={maxParticipantCount}
            participantCount={count}
            onChange={setSelection}
            isDropdownOpen={isDropdownOpen}
            setIsDropdownOpen={setIsDropdownOpen}
          />
          {isDropdownOpen && (
            <ParticipantCountOptions
              maxParticipantCount={maxParticipantCount}
              participantCount={count}
              onChange={setSelection}
              onClose={() => setIsDropdownOpen(false)}
            />
          )}
          <View style={styles.actions}>
            <Button
              title={t('home.participantCount.skip')}
              onPress={() => onComplete(null)}
            />
            <Button
              title={t('home.participantCount.continue')}
              onPress={() => onComplete(count)}
            />
          </View>
        </View>
      </View>
    </Modal>
  )
}

const styles = StyleSheet.create({
  backdrop: {
    flex: 1,
    justifyContent: 'center',
    backgroundColor: colors.overlayBackdrop,
    padding: 20,
  },
  card: {
    backgroundColor: colors.backgroundBase,
    borderRadius: 12,
    padding: 20,
    gap: 12,
    flexShrink: 1,
  },
  actions: {
    flexDirection: 'row',
    justifyContent: 'flex-end',
    flexWrap: 'wrap',
    gap: 8,
  },
})
