# AGHAT SETHU Mobile App

Expo / React Native client for AGHAT SETHU. It provides citizen, authority, admin, and super-admin workflows, including crash alerts, vehicle and profile management, location sharing, incident maps, and Google sign-in.

This directory contains the mobile client only. The FastAPI backend is a separate service and must be running or deployed at the API URL configured for the app.

## Requirements

- Node.js compatible with Expo SDK 58 and npm
- Android Studio and an Android SDK for local Android builds, or an Android device with Expo Go for basic development
- macOS with Xcode for local iOS builds
- An Expo account and EAS CLI for cloud Android builds

## Install and run

From this directory:

```bash
npm ci
```

Create a local `.env` from the safe template and set the API address:

```bash
cp .env.example .env
```

On PowerShell, use `Copy-Item .env.example .env`. Set `EXPO_PUBLIC_API_URL` to the backend base URL (for local development, use a reachable address for the device; `localhost` on a physical phone refers to the phone itself).

Start the development server:

```bash
npm start
```

Available scripts:

```bash
npm run android
npm run ios
npm run web
npm run lint
npx tsc --noEmit
```

Local iOS builds require macOS. The Android crash-monitor service, native Google sign-in, and native map require a development or production build; Expo Go does not include these app-specific native modules. `npm run android` generates the native Android project when needed.

## Environment and integrations

`.env.example` lists the app-side variables:

| Variable | Required | Purpose |
| --- | --- | --- |
| `EXPO_PUBLIC_API_URL` | Yes | Base URL of the separately deployed FastAPI backend |
| `EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID` | Optional | Web OAuth client ID used to request a Google ID token |
| `GOOGLE_MAPS_ANDROID_API_KEY` | Optional | Android Maps SDK key, restricted to this app's package and signing certificate |
| `GOOGLE_IOS_URL_SCHEME` | Optional | Reversed iOS OAuth client ID for native Google sign-in |

Never put backend secrets, service-account credentials, or private OAuth credentials in Expo public variables or commit a real `.env` file. Google sign-in also requires matching Android OAuth credentials (package `com.aghatsethu.mobile` and the signing-key SHA-1) and backend verification configuration. The native map requires the Android Maps SDK key. Without optional Google configuration, the core app remains available and map screens use their fallback behavior.

The app communicates with the backend over its HTTP API and WebSocket endpoints. Backend deployment, database setup, bootstrap admin credentials, and server-only Google Routes credentials are intentionally outside this app folder.

## Android cloud builds

The EAS profiles in `eas.json` build an internal APK (`preview`) and a Play Store AAB (`production`). Link this app to an Expo project if it is not already linked, configure environment values in EAS, then run:

```bash
npx eas-cli@latest login
npx eas-cli@latest init
npx eas-cli@latest build --platform android --profile preview
npx eas-cli@latest build --platform android --profile production
```

Set the API URL and optional native Google/Maps values in the matching EAS environments before building. Increment `expo.android.versionCode` in `app.json` for each Play Store release. Play Store submission requires a configured Play Console account.

## Verification

```bash
npm run lint
npx tsc --noEmit
npx expo-doctor
npx expo export --platform android
```

## Included app files

- `App.tsx`, `index.ts`, and `src/`: screens, API integration, alarms, notifications, maps, location, and settings
- `assets/`: app icons, notification art, and the crash-alarm sound
- `app.json`, `app.config.js`, `eas.json`, and TypeScript/ESLint configuration
- `modules/crash-monitor/`: app-owned Android native crash-monitor module and its Expo module registration
- `plugins/` and `scripts/`: native config plugins and the install-time C++ runtime patch
- `package.json` and `package-lock.json`: reproducible JavaScript dependencies
- `.env.example` and this README

Generated Android/iOS projects, build outputs, dependency folders, local environments, backend code/data, and unrelated computer-vision/RFID components are not part of this app package.