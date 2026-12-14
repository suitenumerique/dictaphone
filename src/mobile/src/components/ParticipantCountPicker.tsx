import React from 'react'
import { Lucide } from '@react-native-vector-icons/lucide'
import { Pressable, StyleSheet, View, VirtualizedList } from 'react-native'
import { useTranslation } from 'react-i18next'
import { AppText } from './AppText'
import { colors } from './colors'

const PRESET_LIMIT = 5

export function ParticipantCountPicker({
  maxParticipantCount,
  participantCount,
  onChange,
  isDropdownOpen,
  setIsDropdownOpen,
  disabled = false,
  secondary = false,
}: {
  maxParticipantCount: number
  participantCount: number | null
  onChange: (participantCount: number | null) => void
  isDropdownOpen: boolean
  setIsDropdownOpen: (open: boolean) => void
  disabled?: boolean
  secondary?: boolean
}) {
  const { t } = useTranslation()
  const count = participantCount ?? 0
  const presets = Array.from(
    { length: Math.min(PRESET_LIMIT, maxParticipantCount) + 1 },
    (_, index) => index
  )
  const autoLabel = t('home.participantCount.auto')
  const otherLabel = t('home.participantCount.other')
  const selectedLabel = count === 0 ? autoLabel : String(count)

  const selectCount = (value: number) => {
    onChange(value || null)
    setIsDropdownOpen(false)
  }

  return (
    <>
      <View style={styles.grid}>
        {presets.map((value) => (
          <Pressable
            key={value}
            disabled={disabled}
            accessibilityRole="button"
            accessibilityState={{ selected: value === count }}
            style={[
              styles.preset,
              secondary
                ? styles.secondaryPreset
                : value === count && styles.presetSelected,
              secondary && value === count && styles.secondaryPresetSelected,
            ]}
            onPress={() => selectCount(value)}
          >
            <AppText
              variant="bodyMedium"
              align="center"
              color={
                value === count
                  ? secondary
                    ? colors.secondaryContent
                    : colors.backgroundBase
                  : colors.textPrimary
              }
            >
              {value === 0 ? autoLabel : value}
            </AppText>
          </Pressable>
        ))}
      </View>
      <Pressable
        accessibilityRole="button"
        accessibilityLabel={otherLabel}
        disabled={disabled}
        accessibilityValue={{ text: selectedLabel }}
        accessibilityState={{ expanded: isDropdownOpen }}
        onPress={() => setIsDropdownOpen(!isDropdownOpen)}
        style={styles.dropdown}
      >
        <View>
          <AppText variant="muted">{otherLabel}</AppText>
          <AppText variant="bodyMedium">{selectedLabel}</AppText>
        </View>
        <Lucide
          name={isDropdownOpen ? 'chevron-up' : 'chevron-down'}
          size={20}
          color={colors.textPrimary}
        />
      </Pressable>
    </>
  )
}

/** Render the expanded choices in their own bounded, virtualized list. */
export function ParticipantCountOptions({
  maxParticipantCount,
  participantCount,
  onChange,
  onClose,
  disabled = false,
}: {
  maxParticipantCount: number
  participantCount: number | null
  onChange: (participantCount: number | null) => void
  onClose: () => void
  disabled?: boolean
}) {
  const { t } = useTranslation()
  const count = participantCount ?? 0

  // Index counts directly so large configured ranges need no backing array.
  return (
    <VirtualizedList
      style={styles.options}
      data={maxParticipantCount}
      getItemCount={(max: number) => max + 1}
      getItem={(_max: number, index) => index}
      keyExtractor={(value: number) => String(value)}
      renderItem={({ item }: { item: number }) => (
        <Pressable
          accessibilityRole="radio"
          disabled={disabled}
          accessibilityState={{ checked: item === count }}
          onPress={() => {
            onChange(item || null)
            onClose()
          }}
          style={[styles.option, item === count && styles.optionSelected]}
        >
          <AppText variant="bodyMedium">
            {item === 0 ? t('home.participantCount.auto') : item}
          </AppText>
        </Pressable>
      )}
    />
  )
}

const styles = StyleSheet.create({
  grid: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 8,
  },
  preset: {
    flexBasis: '30%',
    flexGrow: 1,
    minHeight: 44,
    alignItems: 'center',
    justifyContent: 'center',
    borderWidth: 1,
    borderColor: colors.neutralTertiary,
    borderRadius: 8,
    padding: 8,
  },
  presetSelected: {
    borderColor: colors.primary,
    backgroundColor: colors.primary,
  },
  secondaryPreset: {
    borderColor: 'transparent',
    backgroundColor: colors.backgroundNeutralSecondary,
  },
  secondaryPresetSelected: {
    backgroundColor: colors.secondary,
  },
  dropdown: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    borderWidth: 1,
    borderColor: colors.neutralTertiary,
    borderRadius: 8,
    paddingHorizontal: 12,
    paddingVertical: 8,
  },
  options: {
    flexGrow: 0,
    flexShrink: 1,
    maxHeight: 220,
    borderWidth: 1,
    borderColor: colors.neutralTertiary,
    borderRadius: 8,
  },
  option: {
    minHeight: 44,
    justifyContent: 'center',
    paddingHorizontal: 12,
    paddingVertical: 8,
  },
  optionSelected: {
    backgroundColor: colors.secondary,
  },
})
