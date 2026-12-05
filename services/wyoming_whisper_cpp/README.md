# rsc-stt: whisper.cpp behind Wyoming

`server.py` takes a recording over [Wyoming](https://github.com/rhasspy/wyoming)
(port 10300), hands it to whisper.cpp's own `whisper-server` (port 10301), and
answers with the text. It starts `whisper-server` as its child, starts it again
if it dies, and stops it when it stops. Both listen on `127.0.0.1` only, because
Wyoming has no password.

Sounds that whisper writes as `[BLANK_AUDIO]` or `(wind blowing)` are removed.
While `whisper-server` isn't up (loading its model, or missing), `describe`
answers without a program, which rsc-host reads as "not running".

## By hand, on the robot

`scripts/provision-pi.sh` does the same once its versions are filled in.

1. Build whisper.cpp (MIT):

   ```bash
   sudo apt install -y git cmake build-essential
   sudo mkdir -p /opt/rsc-voice/models && sudo chown -R "$USER" /opt/rsc-voice
   git clone --depth 1 --branch <version> https://github.com/ggml-org/whisper.cpp /opt/rsc-voice/whisper.cpp
   cd /opt/rsc-voice/whisper.cpp
   cmake -B build -DCMAKE_BUILD_TYPE=Release
   cmake --build build -j 4 --target whisper-server
   ```

2. Download the model (MIT), and `base.en` the same way:

   ```bash
   cd /opt/rsc-voice/whisper.cpp && sh ./models/download-ggml-model.sh tiny.en /opt/rsc-voice/models
   ```

3. Install `wyoming` in the Python that runs `server.py` (it comes with rsc-host):

   ```bash
   ~/rsc-env/bin/pip install "wyoming>=1.11,<2"
   ```

4. Try it:

   ```bash
   ~/rsc-env/bin/python services/wyoming_whisper_cpp/server.py \
       --whisper-server /opt/rsc-voice/whisper.cpp/build/bin/whisper-server \
       --model /opt/rsc-voice/models/ggml-tiny.en.bin
   ```

5. Install the unit, with the user, the Python and the repo folder it should use
   (the unit in the repo says `rsc`, `/home/rsc/rsc-env` and `/home/rsc/rsc-host`):

   ```bash
   sed -e "s#^User=.*#User=$USER#" -e "s#/home/rsc/rsc-env#$HOME/rsc-env#" \
       -e "s#/home/rsc/rsc-host#$PWD#" systemd/rsc-stt.service \
       | sudo tee /etc/systemd/system/rsc-stt.service
   sudo systemctl daemon-reload && sudo systemctl enable --now rsc-stt
   ```

## Switching

- **Another model:** change `--model` in the unit, then
  `sudo systemctl daemon-reload && sudo systemctl restart rsc-stt`.
- **Another engine:** install any Wyoming speech-to-text server on port 10300 in
  place of this one. rsc-host doesn't change.

`WHISPER_CPP_VERSION` (or `--engine-version`) is what `describe` gives as the
version, for the research log.
