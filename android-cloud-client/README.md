# Android Cloud Builder — Termux client

## Install in Termux

```sh
pkg update && pkg install python
cd android-cloud-client
python -m pip install --upgrade pip
python -m pip install .
acb login
```

Enter the public Railway service URL and the same `ACB_API_TOKEN` configured on the server.

## Commands

```sh
acb login
acb build /path/to/AndroidProject --output apk
acb build /path/to/AndroidProject --output aab
acb status BUILD_ID
acb logs BUILD_ID
acb logs BUILD_ID --follow
acb cancel BUILD_ID
acb download BUILD_ID --output app-debug.apk
```

`acb build` excludes `.git`, `.gradle`, build outputs, IDE metadata and Python caches from the upload. It keeps the Gradle wrapper and source/configuration files. It follows live server logs and attempts WebSocket reconnection. If the server process restarts, in-memory job state is lost.

## Notes

- The client stores its token in `~/.config/android-cloud-builder/config.json` with mode 0600 where supported.
- For best results run the command from the project root or pass the project directory.
- The server requires a Gradle Wrapper (`gradlew`) and `settings.gradle` or `settings.gradle.kts`.
- Do not include signing credentials, API keys or private `local.properties` values in the project ZIP.
