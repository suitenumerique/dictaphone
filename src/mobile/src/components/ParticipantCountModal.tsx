import React, { useState } from 'react'
import {
  Button,
  KeyboardAvoidingView,
  Modal,
  Platform,
  StyleSheet,
  TextInput,
  View,
} from 'react-native'
import { useTranslation } from 'react-i18next'
import { AppText } from './AppText'
import { colors } from './colors'

export function ParticipantCountModal({
  maxParticipantCount,
  onComplete,
}: {
  maxParticipantCount: number
  onComplete: (participantCount: number | null) => void
}) {
  const { t } = useTranslation()
  const label = t('home.participantCount.label', { max: maxParticipantCount })
  const [value, setValue] = useState('')
  const count = Number(value)
  const isValid =
    /^\d+$/.test(value) && count > 0 && count <= maxParticipantCount

  return (
    <Modal
      visible
      transparent
      animationType="fade"
      onRequestClose={() => onComplete(null)}
    >
      <KeyboardAvoidingView
        style={styles.backdrop}
        behavior={Platform.OS === 'ios' ? 'padding' : undefined}
      >
        <View style={styles.card} accessibilityViewIsModal>
          <AppText variant="heading" accessibilityRole="header">
            {t('home.participantCount.title')}
          </AppText>
          <AppText>{label}</AppText>
          <TextInput
            style={styles.input}
            accessibilityLabel={label}
            keyboardType="number-pad"
            value={value}
            onChangeText={setValue}
          />
          <View style={styles.actions}>
            <Button
              title={t('home.participantCount.skip')}
              onPress={() => onComplete(null)}
            />
            <Button
              title={t('home.participantCount.continue')}
              disabled={!isValid}
              onPress={() => onComplete(count)}
            />
          </View>
        </View>
      </KeyboardAvoidingView>
    </Modal>
  )
}

const styles = StyleSheet.create({
  backdrop: {
    flex: 1,
    justifyContent: 'center',
    backgroundColor: colors.overlayBackdrop,
    paddingHorizontal: 20,
  },
  card: {
    backgroundColor: colors.backgroundBase,
    borderRadius: 12,
    padding: 20,
    gap: 12,
  },
  input: {
    borderWidth: 1,
    borderColor: colors.neutralTertiary,
    borderRadius: 8,
    padding: 12,
    color: colors.textPrimary,
  },
  actions: {
    flexDirection: 'row',
    justifyContent: 'flex-end',
    flexWrap: 'wrap',
    gap: 8,
  },
})
