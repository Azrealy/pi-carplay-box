# Pi CarPlay Box

Build a **custom Chromium dashboard** for a Raspberry Pi 4 and a car with wired CarPlay.
The Pi runs the sites. The car displays the Pi desktop and sends touch input back over USB.
YouTube is the only web app included. A second tile opens **iPhone Share** for screen mirroring.

![Pi Box with YouTube and iPhone Share](docs/home.png)

**Experimental. Use video and mirroring only while parked.** There is no motion interlock.
Development checks cover arm64 Linux and simulated head units. This standalone release still
needs a full Pi and car test.

## Customize the dashboard

Every web tile is an entry in [apps.json](apps.json). Give a coding agent this prompt, or
append an entry yourself and run `make test` with Python 3 and Make.

> Read AGENTS.md. Add Example at https://example.org/ as a tablet tile with a mint accent.
> Keep YouTube and iPhone Share. Run make test and show the diff. Do not install or push.

```json
{
  "id": "example",
  "name": "Example",
  "url": "https://example.org/",
  "layout": "tablet",
  "color": "#85EED0",
  "zoom": 1.1,
  "video": "auto"
}
```

Only `id`, `name` and a public HTTPS `url` are required. The launcher adds a letter icon,
pages, navigation and a touch keyboard. [The app guide](AGENTS.md#add-a-chromium-app)
covers the optional settings and [how to apply them](docs/setup.md#update-apps).
An agent can work on your checkout without a Pi, an account on the box or cloud credentials.

## Start here

- **Install with an agent.** Open the checkout in Codex, Claude Code or your preferred coding agent.
  Ask it to *follow [the installation checklist](docs/agent-install.md), run the non-installing
  checks first and explain the changes before applying them*.
- **Install by hand.** Follow [Pi 4 setup](docs/setup.md) with a spare card, Raspberry Pi OS Lite
  64-bit, stable power and a USB data cable. The Pi generates its own identity. No real iPhone
  identifier or phone connection is needed to install, pair with the car or play YouTube.
  The [private iPhone ID lookup](docs/iphone-id.md) is an optional, separate diagnostic.
- **Try the UI offline.** On [a Linux desktop](docs/setup.md#preview-without-a-car), run
  `make preview`. Set `VIEW_WIDTH=800 VIEW_HEIGHT=480 make preview` to check a smaller screen.
  The preview never starts Chromium, AirPlay or USB.

## Using the screen

**YouTube** opens the mobile site in a full-screen Chromium window. Tap a text field and then
**Keyboard**. Use **Back**, **Reload** and **Home** on the bottom bar. **Hide bar** makes room
for the video controls. **Show bar** brings it back. Each launch uses a fresh temporary profile.
Home closes the app and discards that profile, so sign-ins do not carry over.

**iPhone Share** starts a temporary [UxPlay](https://github.com/FDH2/UxPlay) receiver.
Put both devices on the same trusted Wi-Fi, then open **Control Center → Screen Mirroring → Pi Box**
on the phone. Enter the code shown on the dash. If the code disappears before you finish,
return Home and open iPhone Share again. Control the mirrored content on your phone.
**Stop sharing · Home** shuts down the receiver. This is [AirPlay mirroring](https://support.apple.com/en-us/102661).
Native iPhone CarPlay passthrough and protected video are outside the scope of this launcher.

<details>
<summary>See the iPhone sharing screen</summary>

![Instructions for iPhone Share](docs/iphone-share.png)

</details>

## Display and video

- **Automatic sizing.** On each connection the box reads the main screen, visible rectangle,
  safe area and frame rate. The desktop and touch input share that rectangle. It can switch
  between advertised views. A size change returns to Home. The Pi 4 sender accepts even frames
  from 320 × 240 through 1920 × 1080 at up to 30 fps. [Display limits](docs/setup.md#automatic-display-sizing)
- **Hardware decoding.** Chromium can decode compatible H.264 video on the Pi 4. YouTube defaults to
  an H.264 preference. Other sites choose their own codec. [Check the active decoder](docs/setup.md#check-video-acceleration)
  during playback. Browser builds, streams and drivers can still cause software decoding.
- **Hardware encoding.** A separate V4L2 encoder sends the complete dashboard to the head unit.
  The [Pi 4 hardware specification](https://www.raspberrypi.com/products/raspberry-pi-4-model-b/specifications/)
  lists H.264 decode up to 1080p60 and encode up to 1080p30. Pi 5 needs a different encoder.

## Code map

| Files | What to change |
| --- | --- |
| [apps.json](apps.json) · [ui/programs.py](ui/programs.py) | Web apps and Chromium launch options |
| [ui/](ui/) | GTK home screen, keyboard, controls and [YouTube codec preference](ui/youtube/) |
| [link/display.py](link/display.py) · [desktop/](desktop/) | Display negotiation, headless Wayland desktop and hardware capture |
| [link/](link/) | Wired USB, pairing, audio, video, touchscreen and camera handoffs |
| [config/](config/) · [install.sh](install.sh) | Pi services, audio routing and installation |
| [AGENTS.md](AGENTS.md) · [tests/](tests/) | Contribution workflow and offline checks |

Chromium and the launcher run as a dedicated user. The root USB service requests frames over
a private local socket. There is no remote browser control port. See [what gets installed](docs/setup.md#what-gets-installed)
for trust boundaries, storage and rollback.

## License and credits

Original code is available under the [MIT License](LICENSE). The [Wayland screencopy protocol](desktop/wlr-screencopy-unstable-v1.xml)
retains its authors' notice. [UxPlay](https://github.com/FDH2/UxPlay) runs as a separate system package.
The optional USB driver is downloaded separately from Raspberry Pi Linux for
[6.12](https://github.com/raspberrypi/linux/blob/ef065c4d4a2d84a010dd21f1e13a3a0b4a099840/drivers/usb/gadget/legacy/raw_gadget.c)
and [6.18](https://github.com/raspberrypi/linux/blob/0ee8ea6879f3fb11df93ec906ccc37a7ef93fc1f/drivers/usb/gadget/legacy/raw_gadget.c)
and keeps its GPL-2.0 license. Thanks to
[xcertplay](https://github.com/shilapi/xcertplay) for the wired protocol reference and
[Pi2Carplay](https://github.com/Fotsbeats/Pi2Carplay/blob/HEAD/src/bridge/DISPLAY-NEGOTIATION.md)
for display negotiation and its [USB configuration layout](https://github.com/Fotsbeats/Pi2Carplay/blob/HEAD/src/bridge/prepare-handshake-usb.sh).

This independent project is unaffiliated with Apple, Google and Raspberry Pi.
CarPlay, AirPlay, iPhone and YouTube belong to their respective owners.
