# Start Foto Nerve Shatter on a Mac

1. Extract the ZIP into a writable folder and keep all the extracted files together.
2. Make sure Python 3.12 or later is installed. From Terminal in that folder, run `./server.sh start`. It opens the UI and installs dependencies into `.venv` on first start. An internet connection is needed for that setup.
3. Stop the app with `./server.sh stop`.

The `.app` and `.command` are included as launch shortcuts, but the app bundle is not notarized. If macOS blocks the downloaded launchers, use the Terminal method above. Keep the launchers beside `app.conf` and `server.sh`.

The optional Blur Check model is not bundled. Choose **Download model** within Blur Check to get it from the pinned model release; the app verifies its checksum.
