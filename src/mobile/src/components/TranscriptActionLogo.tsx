import { useState } from 'react'
import { Image } from 'react-native'
import { SvgCssUri } from 'react-native-svg/css'

const LOGO_SIZE = 20

/** Render tenant logos in SVG or in any raster format supported by Image. */
export function TranscriptActionLogo({ uri }: { uri: string }) {
  const [failedRasterUri, setFailedRasterUri] = useState<string>()
  const pathname = uri.split(/[?#]/, 1)[0].toLowerCase()

  // Image cannot decode remote SVGs. A failed raster load also covers SVG URLs
  // served without a file extension, such as a logo endpoint.
  if (pathname.endsWith('.svg') || failedRasterUri === uri) {
    return (
      <SvgCssUri key={uri} uri={uri} width={LOGO_SIZE} height={LOGO_SIZE} />
    )
  }

  return (
    <Image
      source={{ uri }}
      style={{ width: LOGO_SIZE, height: LOGO_SIZE }}
      resizeMode="contain"
      onError={() => setFailedRasterUri(uri)}
    />
  )
}
