# Optional iPhone hardware ID lookup

**Skip this for Pi Box setup.** The box generates its own per-installation USB identity
and pairing keys. It never needs your phone's chip ID, UDID, serial number or pairing records.
The helper below runs on a computer you control. It is excluded from the installed runtime.

The **ECID** is the phone's permanent chip identifier. The
[libimobiledevice project](https://github.com/libimobiledevice/idevicerestore/blob/master/src/restore.c)
calls this value `UniqueChipID`. The UDID identifies the device and is a different value.
Keep both private. Do not put them in a pull request, screenshot, shell command, log or chat.

## Check availability without revealing the value

1. On a trusted personal computer, install [libimobiledevice on macOS](https://formulae.brew.sh/formula/libimobiledevice)
   with `brew install libimobiledevice`, or on Debian use
   `sudo apt install libimobiledevice-utils usbmuxd`.
2. Connect just your own unlocked iPhone with a USB data cable. Handle any trust prompts
   yourself. Only trust a computer you control.
3. From this checkout run the masked check. A coding agent may run only this form, and only
   when specifically asked by the owner.

```sh
python3 tools/iphone_id.py
```

The helper counts [USB devices](https://manpages.debian.org/trixie/libimobiledevice-utils/idevice_id.1.en.html)
in memory, then uses a [single-key query](https://manpages.debian.org/trixie/libimobiledevice-utils/ideviceinfo.1.en.html)
without automatic pairing. It reports availability, suppresses device-tool errors and writes no ID file.
If iOS withholds the key, check the cable and that the phone is unlocked and trusted. Some
versions restrict this query. Installation and mirroring work independently of this diagnostic.

## Owner only

If you actually need the number, open a private local terminal outside the agent, with session
recording and screen sharing off. Run `python3 tools/iphone_id.py --show` there and type
`SHOW` at the prompt. The result is hexadecimal. Redirected input and output are refused.
Do not paste the result into Pi Box. Close the terminal and clear its scrollback when finished.
