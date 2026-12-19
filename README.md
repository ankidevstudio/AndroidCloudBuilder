# Android Cloud Builder

A lightweight MVP for building Android APKs/AABs remotely: a Python CLI in Termux uploads a Gradle project to a FastAPI service on Railway, the service runs one Gradle build at a time, streams real process output, and uploads the resulting artifact to a Railway Bucket.

## Repository layout

- `android-cloud-server/` — FastAPI API, Docker image, Android SDK/JDK setup, sequential worker and tests.
- `android-cloud-client/` — installable Python CLI (`acb`) for Termux.

## Quick start

1. Deploy `android-cloud-server/` as a Railway Docker service.
2. Attach/configure a Railway Bucket and set the server environment variables listed in `android-cloud-server/.env.example`.
3. Set a strong `ACB_API_TOKEN`; deploy and verify `/health`.
4. Install the client in Termux: `cd android-cloud-client && pip install .`
5. Run `acb login`, then `acb build ~/path/to/project --output apk`.

See each component README for full instructions and caveats.

## MVP scope

Supported: authenticated upload, bounded ZIP extraction, Gradle task discovery, APK debug/AAB release build, sequential execution, real Gradle output, WebSocket logs, reconnect/replay, cancellation, timeout, bucket upload and signed artifact URL.

Not included: persistent job database, multi-replica coordination, release signing, arbitrary Gradle task selection, tenant isolation, build cache persistence, or guarantee that all Android projects fit a 1 GB memory budget. The server is single-instance and intended for trusted projects only.
