# Android Cloud Builder — server

FastAPI build service intended for a single Railway service and one sequential Gradle worker.

## Deploy

1. Create a Railway project and add a **Bucket**. Copy its S3-compatible endpoint, access key, secret, bucket name and region from Railway.
2. Add a service from this directory/repository. Railway uses `Dockerfile` and `railway.json`.
3. Set `ACB_API_TOKEN` to a long random secret and set all `RAILWAY_BUCKET_*` variables shown in `.env.example`. Never commit these values.
4. Deploy and check `https://YOUR-SERVICE/health`.

The Docker image installs OpenJDK 17, Android SDK platform 35 and build-tools 35.0.0. Projects targeting another SDK/build-tools version may require changing the SDK package list in the Dockerfile.

## API

All `/v1` HTTP endpoints require `Authorization: Bearer <ACB_API_TOKEN>`.
- `POST /v1/builds?build_type=apk|aab` — multipart field `project` containing a ZIP.
- `GET /v1/builds/{id}` — status and signed artifact URL.
- `GET /v1/builds/{id}/logs?since=N` — replayable log entries.
- `POST /v1/builds/{id}/cancel` — request cancellation.
- `WS /v1/ws/builds/{id}?token=...&since=N` — live log stream.

## Resource profile and limitations

- Exactly one worker consumes the in-memory queue; Gradle gets `--max-workers=1` and a 512 MB JVM heap cap.
- Build state and queue are in memory. A service restart loses active job metadata and queued jobs. This MVP is deliberately single-instance; do not scale replicas.
- The SDK plus JDK makes the image relatively large. A 1 GB Railway memory limit may still be exceeded by some Android projects; Gradle daemons are disabled, but Android plugins and Kotlin compilation can have substantial peaks.
- `BUILD_TIMEOUT_SECONDS` defaults to 1800.
- Artifacts are uploaded to the configured S3-compatible Railway Bucket and the API returns a presigned URL. The local artifact is deleted with the temporary build workspace.
- The API token is used only by the API layer. It is not forwarded into the Gradle process. Do not put signing keys, passwords, local.properties secrets or other credentials in uploaded project files. Build scripts are untrusted code and execute inside the service container; this MVP is not a hardened multi-tenant sandbox. Only accept projects from trusted users.
- AAB builds use `bundleRelease`; APK builds use `assembleDebug`. Release signing is intentionally not configured.
- Module selection is best-effort. Multi-app or unusual Gradle layouts may need explicit task selection added for that project.

## Tests

From this directory:
```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## Troubleshooting

- **401:** confirm client and server use exactly the same `ACB_API_TOKEN`.
- **Bucket upload error:** verify bucket endpoint, key, secret, region and name; check that credentials permit object upload and presigned GET.
- **SDK not found / license error:** inspect Docker build logs; verify SDK package versions and that project compile SDK is installed.
- **Gradle plugin resolution fails:** ensure the project has working repositories and compatible Gradle/AGP/Kotlin versions. The server has no offline plugin cache guarantee.
- **Out of memory:** reduce project complexity, remove parallel tasks, lower Gradle heap only if necessary, or use a larger Railway plan. 1 GB is not guaranteed for arbitrary Android builds.
- **No artifact found:** APK task is `assembleDebug`; AAB task is `bundleRelease`. Confirm the module applies the Android application plugin.
- **Connection lost:** the client reconnects to the WebSocket and replays server-side logs. The server keeps only the last 3000 entries.
