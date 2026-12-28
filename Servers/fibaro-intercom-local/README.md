# Fibaro Intercom local audio for Homebridge

This module repackages the working Hillhouse 1.1 Baresip/ALSA/PCM bridge (including the final preview-audio correction) and confirmed Nginx MJPEG reverse proxy as a fresh-install wizard. It targets the **Fibaro FGIC-002**, a 64-bit Raspberry Pi running Debian Bookworm/Raspberry Pi OS, and Homebridge Camera FFmpeg on the same host. The original implementation was tested on a Raspberry Pi 5. This portable packaging has simulated tests, but has **not yet been deployed to a second intercom**.

It does not pair an intercom, discover credentials, create a gate-unlock endpoint, or change firmware. It installs the video proxy and audio service, generates a camera configuration, and preserves any existing Homebridge/HC3 setup. The video and audio services work locally with the supported intercom firmware; Apple Home remote access and HomePods may still need internet.

## What you need

- Raspberry Pi with static/reserved private IPv4 address, 64-bit OS and the kernel's `snd-aloop` module.
- Docker Engine and Docker Compose v2 already installed, with systemd. Install them using [Docker's Debian installation instructions](https://docs.docker.com/engine/install/debian/) if missing. The wizard deliberately does not run remote scripts as root.
- FGIC-002 connected to the LAN, with its device SIP identity (such as `FGIC-XXXXXXXX`) and its existing **SIP account password**. The account name on the tested device was `fibaro` at `sip.cloud.fibaro.com`; supply the SIP password under your control, not a Fibaro ID cloud password. This method requires firmware supporting TCP 5060 for the local SIP registrar and TCP 35060 for direct calls, plus authenticated local HTTP MJPEG on TCP 8080 at `/live/mjpeg`. The latter uses the Fibaro email/username and local intercom HTTP password (separate prompts from the SIP password). Do not factory-reset or change firmware to obtain this configuration.
- [Homebridge Camera FFmpeg](https://github.com/homebridge-plugins/homebridge-camera-ffmpeg) installed on the Pi (tested with 4.5.0-beta.4). Homebridge and its FFmpeg process must share the Pi host's loopback interface with these services, e.g. a native Homebridge installation. Verify the plugin's current two-way audio support and settings against its documentation.
- HC3 local doorbell detection (if using HC3), already triggering a QuickApp, or another authorized local physical-button event source.

Do not run a second SIP client with the same registered account while testing. A second installation must not compete for existing ALSA loopback endpoints or fixed ports, including TCP 8500. The wizard refuses existing installation directories, containers and occupied ports. It is not designed to replace an already-running host Nginx proxy.

## Installation

From the repository module directory, as your normal Pi user:

```sh
./install.sh --check
./install.sh
```

The check validates configuration generation and exercises the SIP state machine with a simulated Baresip control server. It does not install packages or contact any intercom.

The wizard asks for the Pi and intercom addresses, the intercom SIP identity, the Camera FFmpeg camera name, the camera plugin's HTTP port (default 8558), and the SIP account password, local HTTP username and local HTTP password (not echoed). It creates a private directory at `~/hillhouse/intercom` by default, refusing to overwrite an existing one. To choose another fresh directory: `./install.sh --dest ~/hillhouse/intercom-new`.

For preparation alone, without changing the host or Docker:

```sh
./install.sh --prepare-only --dest ~/hillhouse/intercom-staging
```

Review this generated configuration as private: it contains a SIP credential. Preparation does not start anything; use a new destination for an actual installation. It is not a migration of a working deployment.

After explicit confirmation, installation validates that all three remote TCP ports can be reached, builds the audio image from Debian Bookworm and pulls an ARM64-compatible Nginx image. It checks the generated Nginx configuration before host changes, loads ALSA Loopback and persists the module via `/etc/modules-load.d/hillhouse-intercom.conf`, enables Docker at boot, and starts two dedicated containers with `restart: unless-stopped`. A bounded local MJPEG response test verifies authentication/stream availability without saving images. It stops the new stack if that response fails. Internet access is needed for initial image build/pull. If the script stops at a prerequisite or a conflict, review the error; never prune Docker globally. Prior existing services and their directories are not modified. The Nginx sidecar never installs, reloads or changes host Nginx.

## Complete Homebridge and doorbell setup

Review the generated files `camera-setup.txt` and `homebridge-camera-audio.json`. The latter is a **camera object**, not the whole Homebridge platform configuration. Merge it into the Camera FFmpeg platform's cameras array; for an already-known camera preserve its name, child bridge identity, accessories and unrelated settings. The builder does not need to store your intercom HTTP username/password in Homebridge. The Nginx sidecar listens on loopback and authenticates to the intercom on your behalf.

The generated camera settings use:

1. Main source (one video input followed by the SIP audio PCM input):
   ```
   -i http://127.0.0.1:8500 -f s16le -ar 8000 -ac 1 -i tcp://127.0.0.1:8561
   ```
2. Video-only `stillImageSource`:
   ```
   -i http://127.0.0.1:8500
   ```
3. Audio enabled, `mapvideo` = `0:v:0`, `mapaudio` = `1:a:0`, and `returnAudioTarget`:
   ```
   -acodec pcm_s16le -ar 8000 -ac 1 -f s16le tcp://127.0.0.1:8562
   ```
4. Enable Doorbell for the camera. Set `porthttp` on the **platform**, to the selected HTTP automation port ([HTTP automation documentation](https://homebridge-plugins.github.io/homebridge-camera-ffmpeg/automation/http.html)).
5. Keep HKSV/prebuffer disabled during initial acceptance. Automated preview connections can otherwise trigger audio calls when nobody intentionally views the camera. Restart only the camera bridge; do not remove or re-pair existing Apple Home accessories unnecessarily.

The provided `acodec` setting uses the plugin's supported AAC-ELD encoder `libfdk_aac`; a custom FFmpeg binary must include that encoder or be explicitly configured for a supported alternative.

The generated `hc3-doorbell.lua` is an example for an **existing local binary-sensor QuickApp**. Save its original code and carefully merge the `triggerBell` HTTP request into the scene/event that is already triggered by the actual doorbell. The HTTP request notifies the video associated Doorbell accessory; it does not unlock the door. If you have an older separate Doorbell accessory, you can turn off only its notifications once the camera notification works, without deleting its HC3 QA or physical scene. No plugin patch is required to send the direct camera HTTP event. This installer does not modify Homebridge or HC3 automatically.

## Validate on your own hardware

In the generated installation directory:

```sh
sudo docker compose ps
sudo docker compose logs --tail=80
```

- Open the actual camera in Apple Home, not just its snapshot. Listen and use Talk; verify audio in both directions physically. Close the camera and confirm the call is closed.
- Ring the physical doorbell and confirm the camera notification. Open the live camera while the intercom is ringing; log should show incoming call pending, accept, established. Close the camera and confirm hangup.
- Ring the bell again without answering: it must remain unanswered and enter the intercom's own voicemail as configured. Confirm no unexpected SIP sessions from snapshots/preview clients.
- Repeat regular preview / close several times. Verify no stranded call. A 120-second limit protects against indefinitely open audio sessions.
- Reboot the Pi and check that Docker, ALSA Loopback and the container start; retest both audio directions.
- Once local operation is confirmed, optionally isolate **only the intercom's WAN access** in your router. Retest ringing, video and audio. Keep the Pi/intercom LAN connectivity and Apple Home hub's required access. Test normal appearance/LEDs and voicemail for your own firmware.

The authenticated Nginx MJPEG reverse proxy uses localhost TCP 8500 and forwards only the root stream to the intercom's fixed local HTTP endpoint on port 8080. It does not expose a credential-bearing URL or open the video stream to the LAN. The bridge uses localhost TCP 4447 for Baresip control, 8561 for PCM from the intercom, 8562 for PCM talkback, and binds SIP at the configured Pi IPv4 address on port 5079. Baresip registers to the intercom's **local** Kamailio TCP 5060 via a container-only hostname override; outbound direct preview calls TCP 35060. There is no global DNS rewrite. Only the expected registered SIP peer is eligible for incoming-call acceptance. Mere ringing does not automatically answer; an active stream is required. PCM is not written to disk.

## Security and privacy

- Use only a trusted LAN or appropriately filtered IoT subnet, and never forward SIP, control, PCM, MJPEG proxy or Camera FFmpeg HTTP ports to WAN. SIP signaling here uses **plain TCP** and carries SDES SRTP keys. SRTP audio is not equivalent to encrypted signaling. Do not describe this as end-to-end TLS. Do not open the control or PCM listeners to the LAN.
- The Camera FFmpeg HTTP doorbell trigger is local and can be unauthenticated. Restrict its port to your HC3/authorized trigger host and trusted LAN access; no firewall rules are installed automatically.
- The registered SIP account and Nginx Basic Authorization header are injected via **separate** read-only secret files, chmod 0600 and root-owned after installation. Base64 is reversible, not encryption. The intercom's local HTTP connection remains plain HTTP; restrict network access accordingly. No passwords are Docker build arguments or environment variables. Only nonsecret IP/device parameters enter runtime Compose environment. The images are independent of site config; `.dockerignore` explicitly allows only required source. Never commit or share the generated installation directory, credential files, backups, unredacted diagnostics or logs containing authentication material/SIP SDP.
- The included installer requires Docker access; Docker privileges are effectively root privileges. Review code before running. The wizard does not change existing firewall, global DNS, other home automation, or gate unlocking configuration.

## Update, backup and recovery

This is a fresh-install release; do not point it at an existing live installation. For upgrades, retain the currently working source/configuration, export its image and back it up before a controlled migration. Stop only the intended test container if returning to your previous working stack.

After validating the service, export both images for offline recovery:

```sh
sudo docker image save -o intercom-image.tar hillhouse/intercom:1.1-portable nginx:stable-alpine
sudo sh -c 'sha256sum intercom-image.tar > intercom-image.sha256'
sudo sha256sum -c intercom-image.sha256
```

Add the whole private install directory (including `.env`, `cfg`, `secrets`, and image archive), Homebridge's config/storage and the ALSA module configuration to your **encrypted** backup. If using the accompanying Hillhouse backup, explicitly confirm that the chosen install directory and these paths are included by the backup job. Never upload this private backup to a public repository.

Recovery after restoring the private directory and Homebridge configuration:

```sh
sudo sha256sum -c intercom-image.sha256
sudo docker load -i intercom-image.tar
sudo chown root:root secrets/fibaro-account secrets/mjpeg-nginx.conf
sudo chmod 600 secrets/fibaro-account secrets/mjpeg-nginx.conf
sudo modprobe snd-aloop
sudo docker compose up -d --no-build
sudo docker compose ps
```

The audio image can alternatively be rebuilt and the Nginx image pulled with internet access. Restore `/etc/modules-load.d/hillhouse-intercom.conf` separately. Use the same reserved Pi/intercom IP addresses or regenerate the configuration accordingly. The simulator tests do not validate Docker/Nginx runtime, FFmpeg plugin version, ALSA kernel behavior, UDP/RTP transport or the physical intercom; these require the above acceptance procedure.
