# React + TypeScript + Vite

This template provides a minimal setup to get React working in Vite with HMR and some ESLint rules.

Currently, two official plugins are available:

- [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react/README.md) uses [Babel](https://babeljs.io/) for Fast Refresh
- [@vitejs/plugin-react-swc](https://github.com/vitejs/vite-plugin-react-swc) uses [SWC](https://swc.rs/) for Fast Refresh

## Expanding the ESLint configuration

If you are developing a production application, we recommend updating the configuration to enable type aware lint rules:

- Configure the top-level `parserOptions` property like this:

```js
export default {
  // other rules...
  parserOptions: {
    ecmaVersion: 'latest',
    sourceType: 'module',
    project: ['./tsconfig.json', './tsconfig.node.json'],
    tsconfigRootDir: __dirname,
  },
}
```

- Replace `plugin:@typescript-eslint/recommended` to `plugin:@typescript-eslint/recommended-type-checked` or `plugin:@typescript-eslint/strict-type-checked`
- Optionally add `plugin:@typescript-eslint/stylistic-type-checked`
- Install [eslint-plugin-react](https://github.com/jsx-eslint/eslint-plugin-react) and add `plugin:react/recommended` & `plugin:react/jsx-runtime` to the `extends` list

## Manual validation for web recording

Use a disposable browser profile against a test deployment over HTTPS or localhost. Record the browser version, OS, and whether the browser granted persistent storage. Repeat on Chrome or Edge, Firefox desktop, Safari on macOS and iOS, and Chrome on Android. On a browser without native Opus encoding or worker OPFS access, verify that the recording page explains the limitation and capture never starts.

1. Record a signal with an audible marker once per second. Pause, resume, and switch between two microphones. Check the level meter and timer. Confirm that the audio PUT begins only after stop and the uploaded recording can be processed by the backend.
2. Run a three-hour session with the same signal. Sample browser CPU and memory for the tab and worker every 15 minutes. Verify that memory use levels off, that auto-split runs at the configured limit, and that both parts can be decoded.
3. In separate runs, reload, navigate away, crash the recording tab, and forcibly terminate the browser process. Reopen the same profile and use the recordings list to download and retry the saved audio. Repeat abrupt termination at different points between flushes. Record the cutoff time and last intact marker, then report tail loss with the median and maximum. The normal-operation target is approximately one to three seconds.
4. Repeat while the tab is backgrounded, while the device is locked, under CPU contention, and after disconnecting the active microphone. Check the decoded marker sequence for gaps and verify that a sustained capture failure leaves an interruption message and any recoverable audio.
5. On a disposable profile with limited disk or origin quota, verify startup rejection, the warning and clean stop as storage fills, and recovery after an actual quota error. Confirm previous recordings remain available.
6. Keep the recordings list open in a second tab while the first records. Check that the active file is hidden, then that it appears after a crash. Retry or discard from one tab and confirm the other cannot simultaneously act on the same file.
7. Leave an ownerless IndexedDB draft and upgrade using the same profile. Sign in as a different account and verify that the draft appears and can be uploaded manually to that account. If the draft has a checkpoint from another account, verify that retry starts a new upload.
8. Stop a recording or leave it interrupted while signed in as account A, then sign in as account B in another tab. Verify B cannot list, download, discard, or upload A's draft. Sign back in as A and verify the draft can still be recovered.
9. Verify that a recording uploads with the ACL header omitted when the API returns `acl: null`. Pause network progress for over one minute and check that the upload fails locally, releases the lock, and remains available to retry. Repeat with a lost finalization response after the server reaches `ready`. The app should recognize the completed upload without a second PUT.

### Upgrading from unowned browser storage

Any signed-in account using the same browser profile can manually upload ownerless IndexedDB drafts. The upload goes to the account that starts it, and only that account can resume its upload checkpoint. OPFS drafts are available only to the account that recorded them.

For each playable Ogg download from the OPFS recorder, verify the duration and mono Opus stream and run a full decode. Compare the decoded markers with the input signal to distinguish gaps from tail loss.

```sh
ffprobe -v error -show_entries stream=codec_name,channels,sample_rate:format=duration -of json recording.ogg
ffmpeg -v error -xerror -i recording.ogg -f null -
```

For **Download original file**, compare the exported bytes with the original stored file. For ownerless IndexedDB drafts, verify that the download preserves the format of the original chunks.
