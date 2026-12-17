# CarPlay Investigation Log (started 2026-11-14)

Working log for the CarPlay goal. Every fact here was read from the unpacked factory firmware (`~/Downloads/NaU/2017_G80_9_2_in_touch_USA_unpacked/`, SOP .031, kernel 7.65) unless marked otherwise. Items marked **unverified** have not been checked on the car or in the emulator.

Staged plan agreed with the owner:

1. **Stage 1 (current): feasibility probe.** Run a read-only helper as an SD-card "update" on the real car, with an iPhone plugged in, to find out whether the CarPlay part of the project is worth pursuing (§6).
2. Later stages depend on the probe: Carlinkit-dongle client, native wired CarPlay, or neither (§5).

## 1. Headline

The hardware and kernel were built for native wired CarPlay. This US 9.2" build ships none of the userspace for it.

## 2. What the factory firmware already contains

### 2.1 Kernel (`boot/config-…7.65…`, `boot/System.map-…7.65…`)

| Item | Evidence |
|---|---|
| iAP2 USB gadget, built in | `CONFIG_USB_IAP2=y`, `CONFIG_LGE_MFD_IAP2=y`; 76 `iap2` symbols: `iap2_init`, `iap2_bind`, `giap2_setup`, `giap2_tty_ops`, `mfd_iap2_chardev_open/read/write`, `set_iap2_suspend_state` (exported) |
| NCM gadget function, built in | `ncm_bind_config`, `ncm_setup`, `ncm_wrap_ntb`, `ncm_unwrap_ntb` |
| USB device controller | `CONFIG_USB_GADGET=y`, `CONFIG_USB_GADGET_EG20T=y`, `CONFIG_USB_EG20T=y`, `CONFIG_USB_GADGET_DUALSPEED=y`; `pch_udc_*` symbols |
| Host/device role switch | `pch_usb_role_switch`, `pch_vbus_monitor_work`, `micom_set_otg_mode`, `ioh_usb_role_set_mode`; triggered from userspace through `/dev/mfd-iap2` or netlink 31 (see §7) |
| Module parameters | `/sys/module/micom/parameters/`: `car_type`, `dh_car_model`, `variant_rear_usb`, `iap_ack_msg`, `country`, `hw_version`, `rear_monitor` and others. `/sys/module/g_iap2/parameters/`: `dev_addr`, `host_addr`, `qmult` (the g_ether-style Ethernet options, so `g_iap2` is a composite iAP2 + NCM gadget). `/sys/module/pch_udc/parameters/speed_fs` |
| iAP2 character device | misc device **`/dev/mfd-iap2`** (major 10, minor 62; `/sys/class/misc/mfd-iap2`) exists even with no device controller present (seen in the emulator) |
| Other | `CONFIG_IPV6=y`, `CONFIG_USB_DEVICEFS=y` (usbfs), `CONFIG_HIDRAW=y`, `CONFIG_I2C_EG20T=y`, `CONFIG_TUN=m`, `CONFIG_SND_USB_AUDIO=m` |
| NCM host driver | `mccicdcncm_net.ko` ships for 7.65 (`CONFIG_USB_NET_CDC_NCM=m`, in-tree module not shipped) |

So the kernel can present the head unit to an iPhone as an iAP2 + NCM USB **device**, which is how wired CarPlay works (the phone becomes the USB host).

### 2.2 System configuration

- `lib/udev/rules.d/10-dhavn.rules`, under the comment `# Apple CarPlay`: `ttyIAP*` owned by `meego`, `urandom` opened up to `meego`, and `ifconfig ncm0 up/down` on `ncm*` add/remove. Non-`ncm*` network interfaces are force-removed (`/lib/udev/usb-force-remove`).
- `etc/sysctl.conf`: block `# IPv6 and IPv4 configuration for CarPlay` (DAD disabled).
- In the emulator (no MICOM variant data) `car_type` and `dh_car_model` both read `0`, and the boot log shows "CarType is support CarPlay." So `car_type == 0` is just the default; `dh_car_model` is the informative one.
- `etc/rc.d/rc.sysinit` lines 208–219: if `car_type == 0` it logs "CarType is support CarPlay"; if also `dh_car_model == 2` ("DH PE", facelift) it starts `/usr/sbin/mdnsd`. **`/usr/sbin/mdnsd` is not in this rootfs.**
- `etc/udev/rules.d/10-ipod.rules`: `hidraw*`, `i2c-*` and all Apple (`05ac`) USB devices are mode 0666, group `video`.

### 2.3 MFi authentication coprocessor (from OEM source)

Source: `usr/src/debug/DHAVN_IPodController/ipodcontroller/src/DHAVN_IPodController_coprocessorDataProvider.cpp` and `common/include/DHAVN_IPodController_CommonVars.h`.

- The Apple authentication coprocessor is on **`/dev/i2c-0`, 7-bit address `0x11`** (`I2C_DEV_FILE_NAME`, `I2C_CP_SLAVE_ADDRESS`).
- Access is a combined `I2C_RDWR` transfer (1-byte register write, repeated start, read), with a 10 ms pause after each transfer (`pch_i2c_read`, `USLEEP_TIME`).
- `get_device_info()` reads 8 bytes from the device-version register: device version, firmware version, authentication protocol major, minor, 4-byte device ID. `getCertificate()` and `digitalSignature()` follow the standard coprocessor sequence (write challenge length and data, write `0x01` to the control register, poll status, read the signature).
- The iPod source works on these cars, so the chip is present and functional. It is the one CarPlay component that cannot be replaced by software.

**Chip revision, read on the car 2026-11-16 (§12): device version `0x03` = 2.0B**, firmware `0x01`, authentication protocol 2.0, device ID `00000200`. An earlier version of this section said CarPlay needs a 2.0C or 3.0 coprocessor. **No source was found for that (research 2026-11-16, §13).** Whether a 2.0B is accepted is open and is being tested on the car.

### 2.3a Front USB port switch (SMSC UCS8100x), from OEM source

Source: `usr/src/debug/DHAVN_IPodController/ucsControl/src/DHAVN_IPodController_ucsControl.cpp`, `usr/src/debug/DHAVN_UcsDaemon/`.

- `CUcsControl` in the iPod library is **not** the coprocessor path. It drives an SMSC UCS8100x USB port power/charging switch on **`/dev/i2c-1`**: front port at address `0x54`, rear port at `0x33`. Interrupts arrive on `/dev/dhavn-ucs`.
- Registers: `0x10` interrupt state, `0x14` pin state, `0x17` switch configuration. Mode values written to `0x17`: `0xBE` CDP, `0xB6` DCP, `0xAE` DCE, `0x8E` SDP, `0x92` data pass-through, `0x02` power switch off, `0x00` all off.
- `DHAVN_UcsDaemon` watches the chip, power-cycles ports on errors, and knows the port sysfs paths: `usb1/1-1`, `usb2/2-1`, `usb2/2-1/2-1.2/2-1.2.2`, `2-2`. It logs "Not found SMSC UCS8100x IC from front port. USB on use GPIO." when the chip is absent.

### 2.4 UI framework remnants

- Shared enums (visible as strings in `AppVR`, `AppRadio`, `AppXMData`): `eAPP_CARPLAY_AV`, `_CALL`, `_NAVI`, `_SIRI`, `_REQUEST_GUI`, `eAPP_HOME_ROOT_CARPLAY`, `eAPP_HOME_MEDIA_CARPLAY_AV`; events `EVT_CARPLAY_ALERT_START/END`, `EVT_CARPLAY_BACK_KEY`, `EVT_CARPLAY_DEVICE_ADDRESS`, `EVT_KEY_SOFT_CARPLAY`, `EVT_INFO_TO_CARPLAY_FROM_CLOCK`.
- `usr/sbin/dhavn_wm`: `STR_CARPLAY`, `STR_CARPLAY_CONNECT`, `STR_CARPLAY_CONNECT_BT_DETACHED`, `STR_CARPLAY_DETACHED`.
- QML: `AppSettings/qml/DHAVN_AppSettings_Sound_ConnectedDeviceMenu_3_4_depth.qml` loads `…VolumeSettings_AppleCarPlay(ForNA).qml`; `SimpleItems/DHAVN_AppSettings_SI_RadioList_Carplay.qml`; `AppBtPhone` has `popup_Bt_enter_setting_during_CarPlay`; `QmlPopUpPlugin` has a CarPlay init popup fix. `DHAVN_AppSettings_General_Menu.qml` refers to `SettingsStorage.iOSSetting`, `androidSetting` and `EngineListener.isPhoneProjectionConnected()`.
- `BTController` headers: `SetAAPMode(BTAPP_AAP_MODE)`.

## 3. What is missing

- **No CarPlay application.** `UIStateManagerDaemon`'s launch table (`/app/bin/App*`) has no CarPlay or Android Auto entry. No file in `/app`, `/usr`, `/etc`, `/sbin`, the i-Box package or the update package opens `ttyIAP*`, `ncm0` or an iAP2 device, apart from the udev rule.
- **No `mdnsd`** (§2.2).
- **Projection code compiled out of the UI binaries.** `AppSettings`, `AppHomeMenu`, `UIStateManagerDaemon`, `AppMediaPlayer`, `DHAVN_MOSTManager`, `micommanager_userspace` contain no `carplay`/`projection`/`connectedcar` strings. Only shared QML and enum names remain.

## 4. What the head unit offers a CarPlay client

- Shell and scripting: `bash` (`/bin/sh` → bash), `python` 2.6 with `ctypes`, `fcntl`, `struct`; `perl`.
- Diagnostics: `lsusb`, `usb-devices`, `lspci`, `i2cdetect`/`i2cget`/`i2cdump`, `dmidecode`, `xxd`, `hexdump`, `udevadm`. No `busybox`, no `timeout`.
- USB from userspace: `libusb-1.0.so.0`, `libusb-0.1.so.4`, usbfs.
- Video: `libva*.so.1`, GStreamer 0.10 with `libgstvaapi.so`, `libgstvaplugin.so`, `libgstmixvideoplugin.so`, `libgstffmpeg.so`, `libgsth264parse.so`, `libgstqtvideosink.so`, `libgstxvimagesink.so`.
- Graphics and audio: `libEGL`, `libGLESv2`, `libpulse`, `libgstalsa.so`. OpenSSL 1.0.0c.

## 5. Candidate routes (not decided)

1. **Carlinkit-type USB dongle + open host client.** The dongle does the Apple side (wired and wireless). The head unit stays a USB host and runs a `libusb` client that decodes H.264 and returns touch/jog input. Open clients for the dongle protocol exist (`node-carplay`, `pycarplay`). Needs: usbfs access to the dongle, an H.264 decode path that keeps up at 1280x720, audio out, a window the factory window manager will show.
2. **Native wired CarPlay.** Role-switch the port, run an iAP2 stack against the MFi chip, add mDNS, write the CarPlay receiver. No complete open-source CarPlay receiver is known to us; that would be the large piece. Needs every item in §2 to work on this trim.

Emulator note: any client needs a video surface, and the emulator has no GLES2 (TODO "GPU stand-in"). Software decode to an X11 window would work around that for testing.

## 6. Stage 1: the feasibility probe

### 6.1 How the head unit launches an update (re-derived from `UIStateManagerDaemon`)

This replaces the description in [doc 06 §2](06_access_and_tooling.md), which was partly guesswork.

- `etc/sudoers`: `meego ALL=(root) NOPASSWD:SETENV: /tmp/AppUpgrade, /bin/cp, /app/bin/AppUpgrade`. Also passwordless for `meego`: `/bin/mount`, `/bin/umount`, `/sbin/ifconfig`, `/bin/date`, `/sbin/hwclock`, `/usr/sbin/dmidecode`, `/usr/bin/trim_ssd`, `/etc/init.d/sysklogd`.
- UISM strings and code (addresses are virtual, image base 0x08048000):
  - `DBUSManager::USB1/USB2UpgradeReady` runs `/usr/bin/sudo /bin/cp -f <medium>/AppUpgrade /tmp/AppUpgrade` (strings `/bin/cp` 0x823a26c, `-f` 0x823a274, "sudo process [%1] was started successfully!").
  - `PrepareUpdateEnv(APP_EVENT_DATA_MP_T&, USB_DATA_CONTENT_MASK_T)` at ~0x811d3e8: if mask bit `0x20` is set the updater path is `/tmp/AppUpgrade`, otherwise `/app/bin/AppUpgrade` (test at 0x811d51d).
  - `StartUpdateApp` at ~0x811e6fd builds the argument list `-E`, `-n`, the path, then `-SD` or `-USB` (0x811e7ab–0x811e80c) and starts `/usr/bin/sudo` (0x811e906).
  - Net effect: **`sudo -E -n /tmp/AppUpgrade -SD|-USB …` as root.** Further arguments after `-SD`/`-USB` were not decoded.
- Checks UISM makes on the medium: it parses `.lge.upgrade.xml` (`ParseUpgradeXml`: `version`, `build-date`) and compares versions (`CheckUpgradeVersion`, "Upgrade Version Compare Result", "Old version of upgarde file is found" / "The latest version of upgrade file is found"). The strings `.ver`, `crc`, `essentials`, `upgrade-key`, `md5`, `sha1` do **not** occur in UISM. So UISM itself does not check the `.ver` CRC list; that list is for the PC downloader and/or the real `AppUpgrade`.
- `<essentials>` and `<upgrade-key>` in `.lge.upgrade.xml` are not the MD5/SHA-1 of `AppUpgrade` or the MD5 of `.lge.upgrade_enc.xml` (checked). Their meaning is unknown.
- **Update button gate (corrected 2026-11-15, evening).** The button follows `EngineListener.usbUpdatePresent`, which AppSettings sets on `EVT_USB_MOUNTED` with an update bit in the content mask. UISM sends that event for USB sticks **and** for the SD card in `/navi`, and sets the update bit only when `CheckUpgradeVersion` finds the medium's `.lge.upgrade.xml` the same as or newer than the installed software. The earlier text here ("exclusively gated by USB media") was an emulator artefact. Full account, test table and the open question about the car run: [doc 06 §2](06_access_and_tooling.md).

- When the updater process exits, `UIStateManager::OnUpgradeAppFinished(int, QProcess::ExitStatus)` (~0x8075967) only logs "exitCode=… exitStatus=…". It does not relaunch the updater or reboot.
- UISM also references `/etc/upgrade_fail`, `sudo mount -n -o remount,rw /navi` and `sudo umount /navi`; their triggers were not traced.
- `/navi` is mounted read-only (`fstab`: `vfat defaults,ro,fmask=000,umask=000,…`). Mode 0777 from `fmask=000` means the copy in `/tmp` is executable, so a `#!/bin/bash` script works as `AppUpgrade`.

**Verified in Emulator (2026-11-15):** UISM's own UI launch path in Settings → General → SW Info/Update works end-to-end with the unpatched factory QML, from an SD card (`-SD`) and from a USB stick in the console port (`-USB`); see [doc 06 §2](06_access_and_tooling.md). The modal confirmation appears, "OK" launches `/tmp/AppUpgrade -SD`, and the full probe executes cleanly to completion. Plan for a head-unit restart afterwards.

### 6.2 The probe (`tools/carprobe/`)

- `AppUpgrade`: bash script, runs as root in place of the updater. Read-only on the system. Writes a report to `g80probe/<timestamp>/` on the SD card (remounts `/navi` rw, then back to ro), falling back to `/log_data/g80probe`.
- `make_sd.sh <folder>`: assembles the three SD-card files (factory `.lge.upgrade.xml`, `.ver` with the `AppUpgrade` line patched by `tools/update_checksum.py`, the probe).
- What it records: kernel/software versions, MICOM variant parameters (`car_type`, `dh_car_model`, `variant_rear_usb`), PCI devices (looks for the device controller, `8086:8808` or `10db:801d`; v3 also reads `otg_mode` and the role-switch kernel messages), gadget/role-switch/iAP2 sysfs and `/dev` nodes, i2c adapters (list only, no bus scan), network interfaces, USB tree, `dmesg`, iPod/iAP lines from the logs.
- Targeted i2c reads (v2), both copied from what the factory iPod code does at start-up, no bus scan: coprocessor `/dev/i2c-0` @`0x11` register `0x00` (8 bytes: revision, auth protocol version, device ID) and front port switch `/dev/i2c-1` @`0x54` register `0x17` (current port mode). The interrupt-state register `0x10` is deliberately not read, in case reading it clears pending alerts.
- Test hook: `G80PROBE_VID=<vendor>` makes the probe treat another USB vendor as "the phone" (used in the emulator against the QEMU tablet, `0627`); `G80PROBE_WAIT=<seconds>` changes the wait.
- iPhone test: waits up to 60 s for a USB device with vendor `05ac`, then dumps its sysfs attributes and descriptors, `lsusb -v`, and uses usbfs (python `ctypes`, `USBDEVFS_CONTROL`) to read the device descriptor, every configuration descriptor with interface strings, and Apple vendor request `0x53` (`bmRequestType 0xC0`, 4 bytes), the "does this phone support CarPlay over USB" query. It does **not** send the role-switch request (`0x51`).
- `SUMMARY.txt` gives the verdict lines; numbered files hold the details.

What the result tells us:

| Finding | Meaning |
|---|---|
| iPhone enumerates, usbfs open works | A userspace USB client (dongle route) can talk to devices on this port |
| `carplay_usb_capable=yes` | Phone side is ready for wired CarPlay through this port and cable |
| Device controller PCI device present (driver unbound is normal in host mode), `/dev/mfd-iap2` exists, `otg_mode` reads `host`, no "FUNCSEL reg address not defined" in dmesg | The device-mode half of native CarPlay exists on this trim |
| `mfi_coprocessor … device_version=0x05/0x07` | The authentication chip is a CarPlay-capable revision |
| `front_usb_switch` | How the console port is configured (CDP/SDP) while the phone is attached |
| `car_type`, `dh_car_model` | Which factory code paths consider this car CarPlay-capable |

### 6.3 Status

- 2026-11-14: probe and builder written; SD folder builds; emulator overlay `probe` boots with the folder as `/navi`.
- 2026-11-15 (emulator, v1): launched as `meego` with `sudo /bin/cp -f /navi/AppUpgrade /tmp/AppUpgrade` then `sudo -E -n /tmp/AppUpgrade -SD`. Result: exit 0 in 14 s (with a 5 s phone wait), report written to `/navi/g80probe/<timestamp>/`, `/navi` back to `ro` afterwards. This confirms the sudoers path, that a bash script is accepted as `/tmp/AppUpgrade`, and the remount logic. It does **not** test UISM's own trigger (Settings is unreachable in the emulator).
- Emulator findings from that run: `/dev/mfd-iap2` and `/sys/module/g_iap2`, `/sys/module/pch_udc` exist; kallsyms has `pch_usb_role_switch`, `giap2_setup`, `ncm_bind_config`, `iap2_init`, `set_iap2_suspend_state`; no PCI `8086:8808`, no i2c adapters and no `/dev/ttyIAP*` (QEMU has no EG20T, so these say nothing about the car); usbfs nodes exist under `/dev/bus/usb`.
- v1 bug found and fixed in v2: two sections passed helper arguments through a wrapper that flattened them (the device-controller sysfs dump and the per-phone sysfs dump).
- 2026-11-15 (emulator, v2, `G80PROBE_VID=0627`): the phone path runs end to end against the QEMU USB tablet and keyboard. usbfs open of `/dev/bus/usb/BBB/DDD` works as root, `USBDEVFS_CONTROL` through python 2.6 `ctypes` works (device descriptor, configuration descriptor and string descriptors read correctly). The vendor request fails on those devices, as expected for non-Apple hardware. The i2c reads report "no answer" because the emulator has no `/dev/i2c-*`.
- 2026-11-15 (emulator, v4, UI launch & live logging verified):
  - In overlay `t1`, patched `DHAVN_AppSettings_System_SystemInfo.qml` with `active: true`.
  - Navigated to Settings → System Info → SW Info/Update via VNC (`vnc://127.0.0.1:5907`). The "Update" button rendered bright white.
  - Tapping "Update" popped up the system confirmation dialog. Confirming "OK" triggered `UIStateManagerDaemon` to launch `/bin/bash /tmp/AppUpgrade -SD` directly from the UI.
  - Configured `/etc/syslog.conf` with `local0.* -/navi/app_log.log` and `/etc/fstab` `/navi` `rw`, streaming all application events live to the SD card.
  - Enhanced `tools/carprobe/AppUpgrade` section 10 to copy the full `/log_data/log/log.log`, `/log_data/log/messages`, `/log_data/log/Update*.txt`, and `/rw_data/home/meego/upgrade_info` into the probe directory.
- Not testable in the emulator: the real iPhone, the i2c reads, and the EG20T device controller.
- Card contents built at `~/Downloads/NaU/carprobe_sd/` and `/Volumes/SD/`. Procedure for the car: [`tools/carprobe/README.md`](../tools/carprobe/README.md).
- 2026-11-15 (evening; emulator, probe v6, factory UI, car PCI addresses): the first car attempt ended with a grey Update button. Re-tested in the emulator: SD and USB both enable the button when the manifest is not older than the installed software; an older manifest leaves it grey on either medium ([doc 06 §2](06_access_and_tooling.md)). Changes made:
  - `make_sd.sh` stamps the manifest as downloaded version + 1 (`DH.USA.SOP.10.032`).
  - v6 fixes the report location on USB runs. v5 looked for mount points starting with `/media/`, but the kernel lists the stick as `/rw_data/media/front_usb/<label>` (`/media` is a symlink), so a `-USB` run kept its report on the head unit (`/log_data/g80probe/`). v6 matches the real path, decodes labels with spaces, and the closing message says where the report went.
  - Run from the stock UI with a USB stick in the console port and no SD card: `Launch UPGRADE`, `/bin/bash /tmp/AppUpgrade -USB`, exit 0 after 100 s, report in `/media/front_usb/G80EMU/g80probe/20261116_035416/`.
  - USB folder: `~/Downloads/NaU/carprobe_usb/`.
- **Car run done 2026-11-16**, from the SD card and from the USB stick, through the stock Update button. Results: §12.

## 7. How the kernel presents the front USB port (2026-11-15, from the 7.65 kernel image)

Method: `vmlinux` extracted from `boot/vmlinuz-…7.65-1.1` (gzip stream at file offset 14434, ELF, 5,567,676 bytes), disassembled with `objdump`, names from `System.map`. Addresses below are kernel virtual addresses. Nothing in this section has been exercised on the car.

### 7.1 Summary

The front port is a host port by default. The kernel contains a complete, self-contained switch to device mode, and **userspace controls it through two small interfaces**: a character device (`/dev/mfd-iap2`) and a netlink socket (protocol 31). In device mode the kernel itself brings up the composite gadget; userspace then sees a tty for iAP2 and a network interface for CarPlay data.

```
userspace                      kernel                                   hardware
---------                      ------                                   --------
write "T" to /dev/mfd-iap2 ─┐
netlink(31) payload 1 ──────┼─> micom_set_otg_mode(0)
                            │     ioh_usb_role_set_mode(0) ───────────> UCS81002 (i2c-1 @0x54): 0x20=0x16, 0x21=0x7f, 0x17=0xbe
                            │       pch_usb_role_switch(0) ───────────> ML7213 FUNCSEL register = 0 ("front USB mode: Device")
                            │     pch_udc_pci_init()                    device controller driver registered
                            │     iap2_init()  ("Gadget iAP2 v2.4")     -> /dev/ttyIAP2<n>, ncm<n>
read /dev/mfd-iap2 <────────┘   'O' gadget ready, 'X' bus suspend, 'Z' echo of a userspace "Z"
netlink(31) payload 4 ────────> micom_set_otg_mode(1)
                                  iap2_cleanup(); pch_udc_pci_exit(); msleep(2000)
                                  ioh_usb_role_set_mode(1) ───────────> UCS81002: 0x17=0xbc; FUNCSEL = 1 ("Host"); 0x20=0x06, 0x21=0x00, 0x17=0xbe
```

### 7.2 Details

| Piece | Fact | Evidence |
|---|---|---|
| Current role | Global `otg_mode` (0xc14f5fcc), initial value **1 = host**. Read-only sysfs attribute `otg_mode` on the MICOM SPI device prints `host` or `device` | `show_otg_mode` 0xc1270f17; attribute created in `micom_spi_probe`; no store function |
| Role setter | `micom_set_otg_mode(mode)` 0xc1271e25. No-op if already in that mode. `0` → device sequence, `1` → host sequence (see diagram) | disassembly |
| Hardware switch 1 | `pch_usb_role_switch(mode)` 0xc118f128 writes `mode` to the ML7213 IOH "front USB FUNCSEL" register (`pch_phub_usb_funcsel_addr`, set in `pch_phub_probe`). Logs "ML7213 front USB mode: Device/Host". If the address is unset it logs "ML7213 front USB FUNCSEL reg address not defined." and does nothing | disassembly |
| Hardware switch 2 | `ioh_usb_role_set_mode(mode)` 0xc1273b30 programs the SMSC UCS81002 port switch on i2c adapter 1, address 0x54 (register table `20 21 17`; device values `16 7f be`; host values `06 00 be`, preceded by `0x17=0xbc`) | tables at 0xc1380646 |
| Userspace trigger A | `/dev/mfd-iap2` (misc device, dynamic minor). **write**: first byte `'T'` (0x54) → printk "DEVICE MODE TEST START!" → `micom_set_otg_mode(0)`. First byte `'Z'` (0x5a) → wakes readers with event `'Z'`. Other bytes ignored. **read**: blocks until an event, returns 1 byte | `mfd_iap2_chardev_write` 0xc12792bc, `_read` 0xc127926f |
| Events on read | `'O'` (0x4f): gadget set up (`giap2_setup` → `set_iap2_suspend_state(1)`). `'X'` (0x58): USB suspend from the phone side (`iap2_suspend` → `set_iap2_suspend_state(0)`, log "iap2 send suspend"). `'Z'`: userspace wake-up | 0xc1279236 |
| Userspace trigger B | Kernel netlink socket, **protocol 31**, `netlink_set_nonroot(31, NL_NONROOT_RECV|SEND)`, so `meego` can use it. `recv_msg` reads the first 32-bit word after the netlink header: **1 → device mode, 4 → host mode**, anything else logs "undefined netlink msg" | `netlink_create` 0xc1273a25, `recv_msg` 0xc12738a8 |
| Way back to host | Only the netlink message (payload 4). `/dev/mfd-iap2` has no "host" command | callers of `micom_set_otg_mode`: `recv_msg`, `mfd_iap2_chardev_write` |
| Automatic fallback | In device mode `pch_vbus_monitor_work` polls UCS81002 register 0x00 every 300 ms. When it reads 0 (phone gone) it logs "[pch_udc] driver send suspend signel to gadget and stop current monitoring", calls `ucs81002_force_cut_n_host_mode()` (UCS `0x17=0xb4`, then `0xb6` = DCP; FUNCSEL = host) and the gadget's suspend callback. `otg_mode` stays 0 and the gadget stays loaded, so a full return to host still needs the netlink "4" | 0xc11dbaf8, 0xc1273ab4 |
| Device controller | `pch_udc` PCI driver matches **8086:8808** (EG20T) and **10db:801d** (ML7213), class 0c03fe. It is registered only inside the device-mode sequence, so in host mode the PCI device has **no driver bound**. That is normal | `pch_udc_pcidev_id` 0xc14b0704 |
| Gadget | Composite driver `g_iap2_driver`, "Gadget iAP2 v2.4", manufacturer string "LG Electronics". Device descriptor: USB 2.0, idVendor **0x1004** (LG), idProduct 0x0000 in the static data, bcdDevice 0x2427 on `pch_udc`, one configuration labelled "iAP2 configuration label", bmAttributes 0xc0 (self-powered) | `iap2_device_desc` 0xc14e5cbc, `iap2_bind` |
| Gadget interface 1 | "iAP Interface": vendor class **ff / f0 / 00**, two bulk endpoints. Exposed to userspace as tty **`/dev/ttyIAP2<n>`** (driver "giap2", name "ttyIAP2") | `giap2_interface_desc`, strings at 0xc14649af |
| Gadget interface 2+3 | CDC NCM: IAD 02/0d, control interface 02/0d/00 ("CDC Network Control Model (NCM)"), data interface 0a/00/01 ("CDC Network Data"). Exposed as network interface **`ncm<n>`**; MAC addresses from `g_iap2` parameters `dev_addr`/`host_addr` or random | `ncm_*` descriptors, "ncm%d" |
| Existing glue | udev already chowns `ttyIAP*` to `meego` and runs `ifconfig ncm0 up` (§2.2) | `10-dhavn.rules` |

The vendor ff/f0/00 "iAP Interface" plus CDC NCM is the interface set Apple specifies for a CarPlay accessory in device mode, so this gadget is purpose-built for it.

### 7.3 What this means for scaffolding

Already provided by the kernel (no code needed):

- Role switch in both directions, including the port power switch and the IOH mux.
- The USB gadget with the right interfaces; byte-stream transport for iAP2 (`/dev/ttyIAP2<n>`); network transport for CarPlay (`ncm0`, IPv6 enabled, DAD off).
- Gadget-ready / phone-gone notifications (`/dev/mfd-iap2` read).
- Automatic electrical fallback when the phone disappears.
- Permissions for `meego` (udev rules, non-root netlink).

To be written in userspace:

1. **Role-switch controller** (small). While still host: send the iPhone Apple vendor request `0x51` (switch the phone to host). Then write `T` to `/dev/mfd-iap2` or send netlink 1, wait for `'O'`, and on `'X'` or exit send netlink 4. The factory iPod stack (`libiPodController`, `DHAVN_UcsDaemon`) is using the phone and the UCS chip at the same time, so it has to be stopped or told to let go first. **Unverified:** how it reacts.
2. **iAP2 stack** over `/dev/ttyIAP2<n>`: link layer (sync, SYN/ACK, sessions), control session (authentication with the coprocessor at i2c-0 @0x11, identification declaring CarPlay). Medium; the protocol is documented by open implementations.
3. **Network bring-up** on `ncm0`: link-local IPv6 and an mDNS responder (the factory image expects `mdnsd`, which is not shipped).
4. **CarPlay session**: the AirPlay-based control, H.264 video, audio and input channels. This is the large piece and the one with no known open implementation.
5. **UI integration**: a window the factory window manager shows, input from touch/jog, audio routing.

Items 1–3 are thin because the kernel does the heavy lifting. Item 4 dominates the effort.

### 7.4 Open questions for the car

- Does `pch_phub_usb_funcsel_addr` get set on this board (i.e. does dmesg avoid "FUNCSEL reg address not defined")? Which PCI ID does the device controller have?
- What does `otg_mode` read at idle? (expected `host`)
- Is the UCS81002 present on the front port, or does `DHAVN_UcsDaemon` log "USB on use GPIO"?
- idProduct of the gadget at runtime (static data has 0).
- Probe v3 collects the first three (`04_gadget_role.txt`, `SUMMARY.txt`).
- Answers from the car (2026-11-16, §12): device controller is `10db:801d` at `02:02.2`; `otg_mode` reads `host`; the UCS8100x answers on i2c-1 @`0x54` (register `0x17` = `0xbe`, CDP). The kernel log has no FUNCSEL line either way (the controller driver is not bound while the port is a host), and the gadget idProduct is still unread.

## 8. Userspace scaffolding written so far (2026-11-15)

Code: [`carplay/`](../carplay/README.md). All of it targets the head unit's Python 2.6 (modules present there: `ctypes`, `socket` with `AF_NETLINK` and IPv6 multicast options, `termios`, `select`, `struct`, `threading`).

### 8.1 Role-switch controller (`carplay/hu/roleswitch.py`, `g80usb.py`)

- `to_device()`: write `T` to `/dev/mfd-iap2` (or netlink 31 payload 1). `to_host()`: netlink 31, a 16-byte netlink header followed by the 32-bit word 4.
- `EventReader`: daemon thread reading `/dev/mfd-iap2` (`O`/`X`/`Z`). It must start before the switch, because the kernel read sleeps first and then returns the latest state, so an event that fired earlier is missed.
- `session`: gate checks → Apple request `0x53` → Apple request `0x51` (`bmRequestType 0x40`, `wValue 1`) → device mode → wait for `/dev/ttyIAP2*` → send the iAP2 detect bytes `FF 55 02 00 EE 10` once a second and log everything received → watch `ncm*` carrier → host mode. Results are printed as `RESULT key=value`.
- Three ways back to host: `finally` block, forked watchdog (hold + 60 s), wrapper limit (hold + 90 s).
- **Unverified:** the exact parameters of `0x51`/`0x53` (from memory of the public sequence; the research in §9 is to confirm them), and everything that needs the car.

### 8.2 Interaction with the factory USB daemon (from `usr/src/debug/DHAVN_UcsDaemon/`)

- `/etc/ucsd.conf`: `delay 60`, `mode cdp`.
- At start it reads the front UCS8100x interrupt-state register; if there is no answer it logs "Not found SMSC UCS8100x IC from front port. USB on use GPIO." Otherwise it power-cycles the port switch into the configured mode and, if the current register reads 0, does it again.
- Running threads: the ALERT# interrupt watcher (on an alert it switches the front port off for 100 ms and back to the configured mode, logging "Front UCS IC power enable toggle…") and the port-error watcher (reads error/reset counters from procfs and can power-cycle a port, logging "USB port under the stress condition!"). The periodic register poll is disabled in this version ("Not polling error state register after DV2.6.87").
- Consequence: during device mode the daemon could power-cycle the front port if the switch raises ALERT#. The value it writes (`0xBE`, CDP) is the same one the kernel's device sequence ends with. `roleswitch.py session --freeze-ucsd` pauses the daemon with SIGSTOP for the duration and resumes it afterwards; off by default. **Unverified** whether it is needed.

### 8.3 Network bring-up and mDNS (`carplay/hu/mdns.py`)

- `wait_link(iface)`: waits for the interface and a non-tentative link-local IPv6 address (from `/proc/net/if_inet6`), running `ifconfig <iface> up` once if needed.
- `MDNS(iface)`: one IPv6 UDP socket on port 5353 joined to `ff02::fb` on that interface; `browse(service)` (PTR → SRV/TXT/AAAA), `register()` + `serve()` (announces three times, answers PTR/SRV/TXT/AAAA/ANY queries), `dump`.
- Which CarPlay services to browse and announce is not settled; see §9.

### 8.4 Stage 2 on-car test (`carplay/stage2/`)

SD-card wrapper around `roleswitch.py session`; report in `g80probe/stage2_<timestamp>/` (`SUMMARY.txt`, `session.txt`, dmesg before/after, status before/after). Card folder built at `~/Downloads/NaU/carplay_stage2_sd/`. To be run only after the stage 1 probe is clean.

### 8.5 Emulator test results (2026-11-15)

- Python 2.6.4 on the head unit image runs all three modules; `mdns.py selftest` passes.
- `roleswitch.py status`: `/dev/mfd-iap2` present, `otg_mode` unknown (no MICOM SPI device in the emulator).
- `socket(AF_NETLINK, SOCK_RAW, 31)` fails with "Protocol not supported" in the emulator: the kernel creates that socket from the MICOM driver, which has no hardware there. On the car, check dmesg for "netlink_create: Create netlink socket successfully".
- Stage 2 wrapper through the real launch path (`sudo cp`, `sudo -E -n /tmp/AppUpgrade -SD`): exits 0, the session stops at the `otg_mode` gate without touching the port, report written, `/navi` back to read-only. A first version passed an empty argument to the controller; fixed.
- mDNS over a tap interface named `ncm9` (module `tun` loads; link-local address assigned): `announce` in one process and `browse` in another found the service with SRV, TXT and AAAA. On `lo` the same test fails with "Network is unreachable" even with a link-local address added, so loopback is not a valid test bed.
- The role switch was deliberately not triggered in the emulator: with no i2c adapter 1, `ioh_usb_role_set_mode` would hand a NULL adapter to `i2c_new_device`.
- Emulator interfaces at idle: `lo`, `mn0`, `sit0`. `mn0` cannot be brought up ("Cannot assign requested address").

## 9. FOSS CarPlay/iAP2 library research (2026-11-15)

Web research by a delegated agent. It opened the repos and pages it cites; items it could not open are marked unverified. **We have not read any of this source ourselves yet**, so treat completeness claims as the projects' own.

### 9.1 Bottom line

A usable open native CarPlay receiver exists in practice: several 2026 projects run real iPhones with a real MFi chip. None targets our platform (most are Android/Kotlin, Rust, or ARM64). The session software is therefore a porting job, not a from-scratch reverse-engineering job. This changes the estimate in §5 and §7.3.

### 9.2 Candidates

| Project | Language / license | Why it matters | Concerns |
|---|---|---|---|
| `lvalen91/carplayd` (github) | Rust + ~260-line C iAP2 program (`pi/iap2_pi.c`), Unlicense | Same architecture as ours: 0x51 flip, iAP2 over a gadget interface (class ff/f0/00), NCM gadget, head-unit mDNS, AirPlay receiver (RTSP, pair-verify, MFi-SAP, H.264, audio, mic, HID). README says device-verified on a Pi 4 | Rust officially needs kernel 3.2+, ours is 2.6.37. Its MFi source is a Carlinkit dongle used as an oracle (we use our i2c chip). Its `spec.rs` is generated from Apple-internal spec archives and its fixtures include a real MFi certificate: do not copy those. README and `receiver_core/README.md` disagree on receiver maturity |
| `boa-z/rt-carplay` (github) | C11, GPL-3.0-or-later, pthreads + mbedTLS 2.28 | Best fit for a C port: iAP2, MFi 2.0C i2c state machine, mDNS responder and browser, AirPlay RTSP, pair-setup/verify, encrypted media, 55 tests | Repo was one day old; hardware validation "Pending". Its wired transport is host-mode usbmux/lockdown, not the gadget/NCM path. GPL-3.0 |
| `1399179-hue/AllPlay` (github) | C++ core, GPL-3.0, OpenSSL | iAP2, AirPlay, MFi, usbmux; says Linux wired and wireless work end to end | Needs a modern OpenSSL; host-mode wired path; GPL-3.0 |
| DiPlay, xcertplay, OpenXPlay-Relay, TVPlay | Kotlin / Rust, GPL/AGPL | Protocol references; a DiPlay fork has the legacy role-switch gadget path | DiPlay and TVPlay ship an MFi identity extracted from Carlinkit firmware: do not use it |
| `catplay-labs/catplay` | Rust, **no license** | From-scratch implementation with gadget crates | Cannot reuse without a license |

Excluded: `45clouds/WirelessCarPlay` contains what looks like leaked Apple AirPlay/CarPlay SDK source and binaries. Not to be used.

iAP2-only options: `carplayd` `pi/iap2_pi.c` (C, detect, SYN, authentication messages `0xAA00–0xAA05`, identification `0x1D00–0x1D02`), `rt-carplay` `core/iap2/`, `usenocturne/iap2-rs` (Rust, Bluetooth only). No Python 2 iAP2 exists.

Generic AirPlay receivers (UxPlay, RPiPlay, shairport-sync, airplay2-receiver) are poor bases: CarPlay needs MFi-SAP, accessory-side pairing identity and CarPlay-specific modes/HID, which they lack.

Dongle clients (fallback): node-carplay (TypeScript, MIT), react-carplay, pycarplay (Python 3, partial), carplay-receiver (Python), LIVI (Rust, now also native with an i2c MFi chip). No C or Python 2 dongle client was found.

### 9.3 Protocol facts confirmed from sources

Sources: a USENIX VehicleSec 2025 paper, an OSU thesis, `orangecar` protocol notes, `carplayd` docs. The thesis cites a leaked Apple specification, so it is provenance-sensitive.

- **Capability query:** `bmRequestType 0xC0, bRequest 0x53, wValue 0, wIndex 0, wLength 4`; reply `01 00 00 00` when CarPlay is available. Matches `g80usb.py` and the probe.
- **Role switch:** `bmRequestType 0x40, bRequest 0x51, wValue 1, wIndex 0`, no data. Matches `g80usb.py`. One capture shows wLength 4; the other sources say 0. The phone then leaves the bus, and **the head unit must only flip after the phone has left**. `roleswitch.py` currently waits a fixed 0.5 s; it should wait for the phone to disappear from sysfs.
- **mDNS roles:** the head unit advertises `_airplay._tcp` (instance "CarPlay", port 5000 in two implementations, 7000 in one capture). The iPhone advertises `_carplay-ctrl._tcp` on an ephemeral port. The head unit browses that, resolves the link-local IPv6 address and connects out with `GET /ctrl-int/1/connect`; the iPhone then opens RTSP to the head unit. One capture shows the phone dialing the car directly instead. Behaviour depends on car and iOS version.
- All traffic is IPv6 link-local on the NCM interface; the scope id is required on bind and connect. The link-local address may not appear by itself.
- **In the role-switch (gadget) path no iAP2 "start session" message is sent.** The accessory declares a USB-host transport component with CarPlay support in its identification; sending the start-session message made iOS never connect. The host-mode usbmux path does use those messages.
- Identify promptly after the iAP2 link is up; a long delay makes the phone reset USB. The MFi chip can fail on a rapid second certificate read: read the certificate once.
- The stock OpenSSL 1.0.0c lacks X25519, Ed25519, ChaCha20-Poly1305 and HKDF (agent's own knowledge, not checked against the head unit's library). A port must bundle its own crypto (mbedTLS or libsodium).

### 9.4 Open risks from the research

- **iOS version.** DiPlay says the role-switch gadget path was validated for iOS 15 and earlier and that iOS 16+ uses its host-mode wired path. `carplayd` does not state its iOS version. Whether the gadget path works with a current iPhone is **unverified** and is exactly what stage 2 on the car tests.
- If the gadget path fails on current iOS, the alternative is the host-mode wired path (head unit stays USB host, usbmux/lockdown, the phone's own NCM interface). That needs a host-side NCM driver; `mccicdcncm_net.ko` ships (§2.1) but is untested.
- Rust on kernel 2.6.37 is unverified; C (`rt-carplay`) avoids the question.
- Licensing: `rt-carplay` and `AllPlay` are GPL-3.0; `carplayd` is Unlicense.

## 10. Getting CarPlay into the factory UI (2026-11-15, from OEM debug sources)

Sources read: `usr/src/debug/DHAVN_AppHomeScreen/`, `DHAVN_AppFramework/`, `DHAVN_AppPandora/`, `DHAVN_GSTAudioRouter*/`; enum values from the DWARF info in `usr/lib/debug/app/bin/AppHomeMenu.debug`. Nothing here has been tried in the emulator or the car.

### 10.1 How the pieces work

**Home menu.** The tiles are compiled-in tables in `AppHomeMenu` (`MENU_MODEL_MAIN_*`, `MENU_MODEL_MEDIA` in `DHAVN_AppHomeScreen_InitData.cpp`). Each row is: view id, tile id, text id, image path prefix, country-variant masks, and the data flags that enable it. Root menu for North America: Settings, Phone, Media, Radio (plus others); Pandora and Aha are tiles inside the **Media** submenu, shown for `CV_NORTH_AMERICA | CV_CANADA`.

- Tile ids in this build (`HSDefP::APP_ID_*`, 0–56) include `APP_ID_PANDORA1=13`, `APP_ID_PANDORA2=14`, `APP_ID_BT_PANDORA=17`, `APP_ID_AHA1=15`, `APP_ID_AHA2=16`, `APP_ID_BT_AHA=18`. **There is no CarPlay tile id**, although the shared enums have `eAPP_HOME_ROOT_CARPLAY=380` and `eAPP_HOME_MEDIA_CARPLAY_AV=381`.
- The Pandora tile is enabled when the UI state manager reports `tMediaEnable.bPandoraIPod1` (an Apple device on the front port) and `APP_DATA_ENABLED_MEDIA_AUDIO_PANDORA` (North America variant).
- Tapping it sends `Event(EVT_KEY_SOFT_PANDORA=159, from home, to APP_UI_MANAGER=1, state eAPP_PANDORA_MODE_IPOD1=152)`; UISM then brings Pandora to the foreground.
- Tile label: text id `STR_HOME_PANDORA_FRONT` in `/app/share/AppHomeMenu/localization/DHAVN_AppHomeScreen_<lang>.qm` (a Qt translation file, data not code). Tile images: `/app/share/images/AppHome/2dep/icon_2dep_pandora_{n,f,p}.png`.

**App launch and IPC.** UISM starts apps from a fixed path table (`/app/bin/AppPandora`, `/app/bin/AppAhaRadio`, …), in stages, with a start timer for Pandora (`TimerManager::TimeoutStartAppPandora`) and a `killall -9 AppPandora` path. Apps talk to UISM over the **session D-Bus**: each app registers service `com.lge.car.afw.app<appId>`, object `/event`, interface `com.lge.car.afw.iface` (`DHAVN_AppFramework_IPC.h`), and exchanges `Event` objects. App ids (`APP_ID_T`): `APP_UI_MANAGER=1`, `APP_MAIN_MENU=3`, `APP_PANDORA=27`, `APP_AVP=28`, `APP_AHA_RADIO=33`, `APP_MIRROR_LINK=32`, **`APP_PROJECTION=38`**.

Pandora is a `QApplication` with a `QDeclarativeView` on a `QGLWidget`, whose engine class derives from the framework's `AppEngineQML(&view, "Pandora")` and calls `ConnectToUISH()`. Events it handles: `EVT_REQUEST_PRE_FG=129`, `EVT_REQUEST_FG=2`, `EVT_REQUEST_BG=1`, `EVT_AV_MODE_CHANGE=500`, `EVT_NOTIFY_AV_MODE`, `EVT_RESTORE_LAST_AV_MODE`, `EVT_REQEUST_MUTE/UNMUTE`, `EVT_CALL_START/END`, `EVT_IPOD_MOUNTED/REMOVED`, `EVT_POWER_STATE_NORMAL_ON/OFF`, `EVT_FRONT_LCD_ON/OFF`, `EVT_DRS_SHOW/HIDE`, `EVT_LANGUAGE_CHANGED`, `EVT_UPDATE_CLUSTER`, `EVT_VR_COMMAND`, and hard keys as events: `EVT_KEY_CCP_BACK/MENU/SEEK_*`, `EVT_KEY_HU_*` (including `JOG_DIAL_ENCODER`, `TUNE_PRESSED`), `EVT_KEY_RRC_*`, `EVT_KEY_SWRC_SEEK_*`.

**Becoming the playback source.** Pandora asks for the audio path with an `EVENT_AUDIO_PATH_REQUEST_DATA` payload carrying a `MODE_STATE_T` (`MODE_STATE_IPOD1_PANDORA=12`, `MODE_STATE_IPOD2_PANDORA=15`, `MODE_STATE_BT_PANDORA=21`), sent to UISM inside an `EVT_MUTE_CANCEL` event (`NotifyAudioPathChanged`). It also posts `SET_PLAYING_MEDIA` to the home menu so the tile shows as playing. The audio itself goes through the `org.lge.GSTAudioRouterDBus` service: `AquireAudioSource(src, rate, type)` builds a GStreamer `alsasrc → alsasink` pipeline; Pandora's source is the phone's USB audio card (`plughw:1..3`). `/etc/asound.conf` makes the default PCM `hw:0,1`.

The shared enums also contain `MODE_STATE_CARPLAY_AUDIO=58`, `MODE_STATE_CARPLAY_ALERT=60`, `EVT_KEY_SOFT_CARPLAY=2803`, `EVT_CARPLAY_BACK_KEY=2812`, `EVT_CARPLAY_ALERT_START/END=2814/2815`. **Unknown:** whether this build's UISM and the MICOM firmware act on them. UISM has no CarPlay strings and no projection binary in its launch table.

### 10.2 Options, cheapest first

| Goal | What it takes | Touches |
|---|---|---|
| **A. Replace Pandora** | Install our app as `/app/bin/AppPandora`. It must register on D-Bus as app 27 and answer the foreground/background events; simplest is to link the factory `libappframework.so` and derive from `AppEngineQML` like Pandora does (framework headers ship in `usr/src/debug/DHAVN_AppFramework/hdr`). Relabel the tile by editing the `.qm` text and swapping three PNGs | One binary, data files. No factory binary is patched |
| **B. Be a playback source** | Reuse Pandora's mode: send the same audio-path request with `MODE_STATE_IPOD1_PANDORA`, then play decoded CarPlay audio to ALSA. Works with A for free because UISM and MICOM already treat app 27 as an audio source (mode restore, mute, calls, steering-wheel keys) | Nothing extra. **Unverified:** which ALSA device the router's sink is and whether writing PCM to it directly is enough |
| **C. Tile on the root menu** | The root table has no free slot and no CarPlay tile id. Needs either a binary patch of `AppHomeMenu`'s table (repoint an unused root tile such as one disabled for North America) or a rebuild of `AppHomeMenu` from the shipped sources. The rebuild needs headers that are not shipped (the shared enum/event header) and the Qt 4.8 toolchain | Patched or rebuilt factory binary |
| **D. Native CarPlay identity** | Use `APP_PROJECTION`, `MODE_STATE_CARPLAY_AUDIO`, `EVT_KEY_SOFT_CARPLAY`. Only if UISM and MICOM in this build implement them, which needs disassembly of UISM's event switch | Unknown |

Notes:

- With A, the tile appears in Media and is enabled exactly when an Apple device is on the front port, which is the condition we want. **Caveat:** after the role switch the phone is no longer a USB device on the host port, so UISM may report the iPod as removed and grey the tile or send `EVT_IPOD_REMOVED`. How UISM derives `bPandoraIPod1` needs checking.
- Aha is the alternative slot (`APP_AHA_RADIO=33`, `EVT_KEY_SOFT_AHA=212`). Using Pandora for CarPlay leaves Aha for Android Auto later.
- In the emulator `AppPandora` and `AppAhaRadio` crash for lack of GLES2 and block the Settings load stage (TODO "GPU stand-in"). A replacement app that does not need `QGLWidget` would also remove that blocker for the slot it replaces.
- Video: the app's X11 window is managed by `dhavn_wm` like any other app window; how a non-QML video surface behaves there is untested.

### 10.3 App-to-UISM wire protocol (from `DHAVN_AppFramework` source, 2026-11-15)

Enough to write a replacement app without the factory library:

- Session D-Bus. Each app owns service `com.lge.car.afw.app<appId>`, object `/event`, interface `com.lge.car.afw.iface`.
- `Event` on D-Bus is the struct **`(iiiiay)`**: event id, source app, target app, command, payload bytes (`operator<<(QDBusArgument&, const Event&)` in `DHAVN_AppFramework_Event.cpp`).
- Methods on that interface: `ReceiveEvent((iiiiay) event, i display)` and `Registered(i display, i appId)`. Signal: `BroadcastEvent((iiiiay), i)`.
- Start-up (`AppEngineBase.cpp` ~line 356): register own service, listen to `BroadcastEvent` from `com.lge.car.afw.app1` (UISM), then call `Registered(display, ownAppId)` on UISM's service, for front and/or rear display. This is the "Register X" step UISM waits for in its staged load.
- Sending to UISM: call `ReceiveEvent(event, display)` on `com.lge.car.afw.app1` with no reply expected.
- Foreground: UISM sends `EVT_REQUEST_PRE_FG=129` / `EVT_REQUEST_FG=2`; the app shows its window and answers `Event(EVT_RESPONSE_FG=3, own id, APP_UI_MANAGER)` (`SendFGResponse`, ~line 886). `EVT_REQUEST_BG=1` hides it.
- The head unit has `gcc`/`g++`, glibc 2.15 development files and Python `dbus` and `gtk-2.0` bindings, but no `qmake`/`moc`. So a replacement can be built inside the emulator, or prototyped in Python with `dbus` + `gtk`.

### 10.4 Pandora replacement installer: requirements agreed with the owner (2026-11-15)

Other cars may run other software versions, so the installer must be evidence-based: verify the software version and the hash of every file it will replace against a known-good list, back up the originals, and make no change unless every check passes. A matching restore update must put the originals back and verify them. **Not built yet.**

### 10.5 Pandora-slot placeholder and checked installer: built and run in the emulator (2026-11-15)

Code: `carplay/app/AppPandora` (placeholder app), `carplay/install/` (`AppUpgrade`, `known_versions.txt`, `make_sd.sh`). **Archived 2026-11-30** (Pandora slot suspended; the SiriusXM Data slot of docs/29 §7 and docs/34 is the approach in use): [`attic/pandora_slot/`](../attic/pandora_slot/README.md).

**Placeholder app.** A Python 2.6 script using the head unit's own `dbus` and `gtk` bindings. It owns `com.lge.car.afw.app27`, calls `Registered(1, 27)` on UISM, shows a 1280x720 page on `EVT_REQUEST_FG` and answers `EVT_RESPONSE_FG`, hides on `EVT_REQUEST_BG`, and sends `EVT_KEY_SOFT_HOME` on a Back key. No audio, no CarPlay session.

Facts established while building it:

- How UISM starts apps: `/app/bin/<App> bg -vext_display :0.2 -l:7 -cv:1 -vv:0 -screen :front -pst:1 -lm:0 -evv:0 -bdv:0`, as user `meego`, with `DISPLAY=:0`, `XAUTHORITY=/home/meego/.Xauthority`, `DBUS_SESSION_BUS_ADDRESS=unix:abstract=/tmp/dbus-…`, `PATH=/bin:/usr/bin:/app/bin`.
- A `#!/usr/bin/python` script is accepted in the slot: `ps` shows `/usr/bin/python /app/bin/AppPandora bg …`.
- Session bus names seen at runtime: `com.lge.car.afw.app0, 1, 3, 5, 9, 13, 15, 18, 22, 23, 25, 28, 36, 37`, `com.lge.car.micom`, `com.lge.car.QtDBus.QRPMClient.*`. This confirms the naming in §10.3.
- After `Registered(1, 27)`, UISM logs **"Register PANDORA"** and immediately sends the app its start-up events (ids 9110, 9111, 6018, 600, 3212, 1103, 518, 3036). So UISM accepts the replacement as the Pandora app.
- dbus-python note: proxy method calls must not be given a `signature=` keyword (it collides with an internal argument); typed `dbus.Int32`/`dbus.Struct` values are enough.
- `/app/bin/AppPandora` on this version: 404,452 bytes, `meego:meego`, mode 755, sha256 `3a9484e0773e7719c6dd86e753531e9c8c3bd2f867990a214a51ab7043cc6c03` (identical in the unpacked rootfs and in the running emulator).
- `/etc/version.txt` lists one version per region (`DH.USA.SOP.10.031`, `DH.CAN.SOP.10.031`, `DH.KR.PQ.10.76.56`, …) and ends with the build date `2023-07-12`.

**Foreground is not proven.** Sending UISM the tile's event (`EVT_KEY_SOFT_PANDORA=159` from app 3 with state 150, 151 or 152) reaches `OnHandlePandoraKey [1][state]`, but UISM sends no foreground request. Disassembly of that handler (~0x81022d4) shows two precondition calls and then, per state, an availability check (0x815aadc for state 152) before the launch call (0x80fb2fa). With no Apple device in the emulator the availability check fails. Which state feeds that check, and whether it survives the USB role switch, is the open question from §10.2.

**Installer** (`carplay/install/AppUpgrade`, driven by `g80cp/manifest` on the card; actions `check`, `install`, `restore`):

- Checks before any write: root; manifest present; software version, build date and kernel all match a `SUPPORTED` line; each target is a regular file in an allowed area whose sha256 equals the `FACTORY` hash for that version (or our payload, meaning already installed); payload on the card matches its hash; no conflicting backup; the `REQUIRE` commands succeed (Python with `dbus`, `gobject`, `gtk`); free space. Any failure ends with "NO CHANGE MADE".
- Install: copy the factory file to `/app/g80cp/backup/`, verify it, write the replacement to a temporary file beside the target, verify, keep owner and mode, rename over the target, verify again; roll back on error; record `/app/g80cp/state`.
- Restore: verify the backup equals the factory hash, put it back the same way, verify, remove `/app/g80cp`.
- The root filesystem is remounted read-write only for the write phase and back to read-only afterwards. The report (`REPORT.txt`, `RESULT`) goes to `g80probe/<action>_<timestamp>_<pid>/` on the card and always lists the unit's versions and the sha256 of every target, so owners of other versions can supply evidence for `known_versions.txt`.

**Emulator runs** (overlay `t1`, card in the emulated SD slot, launched as `meego` through `sudo /bin/cp -f /navi/AppUpgrade /tmp/AppUpgrade` and `sudo -E -n /tmp/AppUpgrade -SD`; overlay reverted to snapshot `pre-pandora` afterwards):

| Run | Result |
|---|---|
| `check` on a factory unit | 15 checks pass, "CHECK ONLY", nothing changed |
| `install` with two bytes appended to the target | refused: "content is neither the known factory file nor our replacement", nothing changed |
| `install` with `/etc/version.txt` altered to `…SOP.10.019` | refused: unsupported version, nothing changed |
| `restore` with nothing installed | "factory files are already in place" |
| `install` | backup verified, target replaced and verified, owner/mode kept (`meego:meego 755`), `/` and `/navi` back to read-only |
| `install` again | "already installed" |
| reboot | UISM launches `/usr/bin/python /app/bin/AppPandora bg …`; log shows "Launch PANDORA" then "Register PANDORA" |
| `restore` | target verified identical to the factory file, `/app/g80cp` removed |
| `restore` again | "factory files are already in place" |

Not covered: UISM's own trigger from the Settings menu (unreachable in the emulator), a power cut during the write phase, and the real car.

Emulator notes: `AppAhaRadio` still crashes and is relaunched in a loop, so the Settings load stage stays blocked there even with Pandora replaced. `g80emu`'s SD image did not contain `.lge.upgrade.xml` (hidden files appear to be skipped when the image is built), which does not matter for these runs but would for a test of UISM's own trigger.

**Update 2026-11-15 (later the same day):** the GLES2 gap is closed in the emulator by a software EGL/GLES2 stand-in (`g80emu gl-install`, docs/10 §4.4, SHIMS R7). The factory AppPandora and AppAhaRadio now start and register, and the load sequence runs through to Settings and E-Manual, so the notes above about Aha crash-looping and the Settings stage being blocked no longer apply. The placeholder runs in §10.5 have not been repeated on the fixed sequence yet. A CarPlay video surface can now use GLES2 in the emulator, but only through software rendering and without EGL images.

### 10.6 Re-run on the fixed load sequence, with a real iPhone passed through (2026-11-15)

Setup: overlay `t1` with the EGL/GLES2 stand-in, one card holding the installer (root) and the probe (`probe/AppUpgrade`), an iPhone (`05ac:12a8`, iOS-side `bcdDevice 13.01`) connected to the Mac and passed to the guest with `g80emu phone plug` in control-only mode (docs/10 §4.5). Both scripts were launched the way the head unit does it (`sudo /bin/cp -f … /tmp/AppUpgrade`, `sudo -E -n /tmp/AppUpgrade -SD`, as `meego`).

**Probe (now v4).**

- First run hung in the summary step and never wrote `DONE`: the summary read `/sys/module/micom/parameters/*` with a plain `cat`, and in the emulator those reads block in the kernel for good. Fixed: bounded read that prints "(read timed out)". On the car these reads are expected to return, but the probe must not depend on it.
- Second run finished (`DONE`, exit 0) in about 40 s. From inside the head unit, through usbfs: device descriptor, all five configurations (1 PTP; 2 "iPod USB Interface": audio + HID; 3 PTP + Apple Mobile Device; 4 adds Apple USB Ethernet; 5 "PTP + Apple Mobile Device + NCM"), and **Apple request `0x53` → `01 00 00 00`, `carplay_usb_capable=yes`**. This is the first run of the Apple request against a real phone. It says this phone offers CarPlay over USB; it says nothing yet about the car's side.
- Emulator artefacts in that report: `iOS-side configs: 0` and an empty "drivers bound" line (control-only mode: the guest does not configure the phone), micom values timed out, `/navi` stayed read-write afterwards (the two stuck `cat` processes hold files on the card).

**Installer and placeholder.**

| Run | Result |
|---|---|
| `check` | 15 checks pass, "CHECK ONLY" |
| `install` (factory AppPandora running) | backup verified, target replaced and verified, `meego:meego 755`. New: "could not remount / read-only (it will be read-only after a restart)", because the running factory AppPandora still holds the replaced file. Expect the same note on the car |
| restart | UISM runs `/usr/bin/python /app/bin/AppPandora bg …`; AppAhaRadio, AppSettings and AppUserManual are all running, so the placeholder does not disturb the rest of the load sequence. (The UI log for this boot is missing: syslogd was found dead; the process list is the evidence) |
| `install` again | "already installed" |
| `restore` | "verified identical to the factory file", `/app/g80cp` removed, sha256 back to `3a9484e0…` |
| `restore` again | "factory files are already in place" |

**Still not proven: foreground.** With the phone plugged in control-only mode the Media menu shows no Pandora tile, because no interface driver binds and the head unit never sees an iPod. Testing the tile and the foreground request needs full pass-through (QEMU as root) or the car.

### 10.7 Full pass-through: the factory iPod stack meets a real iPhone (2026-11-15)

Setup as §10.6 but with QEMU as root and `g80emu phone plug --full` (docs/10 §4.5): the guest kernel selects configuration 2 and binds the HID interface (`hidraw2`, `usb-0000:02:01.0-2`).

What AppMediaPlayer's iPod controller logged, in order:

1. `CHidDeviceDetector::HidDeviceDetected() Port Match m_currentIPodPortNum = 1` and `detectionProcessFinished(), CurrentState = eStateiAPReady, hidDevPath = /dev/hidraw2`. The match is on the sysfs path: component 8 must be `2-2` (`iPodUsbPort1` for DH in `DHAVN_IPodController_ipodcontroller.cpp`; rear is `2-1`). **Correction 2026-11-16:** `2-2` holds only for vehicle type 0. For any other `-evv` value the code uses `1-1`, and the owner's car is `-evv:17` with the console port at `usb1/1-1` (§12.2). With the phone on any other port, or at a shallower PCI depth, the stack ignores it without a log line.
2. `startiPodInitialization(), call m_Identifier->StartIDPS()` … `CIdentifierIDPSTaskHandler, emit identified(true)`, state `eStateiAPReady -> eStateIdentified`. So this iPhone (iOS-side `bcdDevice 13.01`) still completes the iAP1 IDPS identification the 2017 head unit sends.
3. `Authorization Failed!! : finished = false, emit authorised(false)` three times, then `identify_restart`, then `CIPodController::restartUcs(), Front USB port will be resetted`. Expected in the emulator: authentication needs the Apple coprocessor on i2c-0 @0x11, which QEMU does not have and which cannot be simulated (it signs with a key only the chip holds).
4. `AppHomeMenu … tMediaEnable.bIPod1Connected = 0`; the Media menu shows no iPod, Pandora or Aha entry.

What this settles and what it leaves open:

- The path from USB plug to iAP identification works with factory code and a current iPhone. The first step that needs car hardware is authentication.
- The Pandora tile depends on a state that is only reached after authentication, so the tile and the placeholder's foreground request cannot be tested in the emulator this way. They need the car, or the availability check (0x815aadc) has to be understood and satisfied another way.
- The probe (v4) also completes in this mode (`iOS-side configs: 5`, `carplay_usb_capable=yes`). Run it right after plugging: about 12 s after the plug the iPod code resets the front port, and in the emulator the phone then stays disconnected until it is re-plugged.
- No USB audio card appeared for the phone (`snd_usb_audio` is loaded, `/proc/asound/cards` lists only the two built-in cards). Not investigated.

### 10.8 Cards updated to the findings (2026-11-15)

- **Probe v5** (`tools/carprobe/AppUpgrade`): the summary names the phone's port (`2-2` console, `2-1` rear, other) and has a new section with what the factory iPod software logged (Port Match, identified, Authorization Failed, port reset counts and the last lines). Earlier today: bounded micom reads (v4).
- **Stage 2 v2** (`carplay/stage2/AppUpgrade`, `carplay/hu/roleswitch.py`, `g80usb.py`): devices carry their port and role, the console-port phone is chosen first, and the session stops if the phone is not on `2-2` (`--force` overrides). The summary quotes the factory iPod log lines.
- **Installer**: the "could not remount / read-only" note now says why (the running app still holds the replaced file).
- All card folders rebuilt: `~/Downloads/NaU/carprobe_sd`, `carplay_stage2_sd`, `carplay_install_sd/{check,install,restore}`.
- Emulator run with the phone fully attached, launched the factory way: probe v5 `DONE` (port line and iPod section correct), stage 2 v2 `DONE` (sees `iPhone on 2-2 (front port)`, stops at `otg_mode 'unknown'` as before), installer `check` passes. Open points are in TODO.md "Open problems found on 2026-11-15".

### 10.9 UI "Update" trigger and headless execution verified from VNC (2026-11-15)

> Correction (same day, evening): the `active: true` patch described below was not needed. With the emulated SD slot at the car's PCI address the factory QML enables the button by itself ([doc 06 §2](06_access_and_tooling.md)). The patch has been removed from overlay `t1`.

The entire end-to-end user update path was exercised via VNC (`vnc://127.0.0.1:5907`) through the official head-unit user interface:

**1. Button Gate and Interactive Launch:**
- In `/app/share/AppSettings/qml/DHAVN_AppSettings_System_SystemInfo.qml`, the Update button was patched with `active: true` (bypassing `EngineListener.usbUpdatePresent`, which is only set when USB media is mounted).
- Navigating to **Settings $\rightarrow$ General $\rightarrow$ S/W Info / Update** rendered the Update button active in bright white text.
- Clicking "Update" prompted the factory modal: *"If you press 'OK', the update will start. Press 'Cancel' if you don't want to update now."*
- Clicking "OK" fired Event 128 to `UIStateManagerDaemon`. UISM logged:
  ```text
  [SystemPopUp] CPopUp::responseButton result.btn = 2
  OnHandlePopupResponse [1][1][41][0][1]
  OnHandleUpgrade [1]
  Launch UPGRADE - 18:46:03.527
  ```
- UISM executed `/usr/bin/sudo /bin/cp -f /navi/AppUpgrade /tmp/AppUpgrade` followed by `/usr/bin/sudo -E -n /tmp/AppUpgrade -SD` as root.

**2. Headless Execution Profile & UI Perception:**
- When clicking "OK", the confirmation modal immediately dismissed and the head unit returned to the idle Settings screen.
- Because `tools/carprobe/AppUpgrade` is a headless maintenance shell script rather than a graphical Qt application, **no visual progress bar or splash screen is drawn in the UI**.
- The script executes in the background for ~95 seconds (including a 60-second polling timeout in step 8 looking for an Apple USB device).
- Upon completion, the script exits cleanly (`exit 0`), and UISM logs `OnUpgradeAppFinished exitCode=0` without rebooting or posting a completion popup.

**3. Output & Logging Verification:**
- The run generated `/navi/g80probe/20261115_184603/` with `DONE`, `SUMMARY.txt`, `probe.log`, `01_system.txt`, `03_pci.txt`, `04_gadget_role.txt`, `07_usb.txt`, `10_dmesg.txt`, and `10_logs_ipod.txt`.
- Live head-unit application logs (`local0`, Qt Logger) streamed concurrently to `/navi/app_log.log` via the `/etc/syslog.conf` redirect.
- All results were synchronized from the virtual SD image (`run/sd.img`) to the physical SD card at `/Volumes/SD/g80probe/20261115_184603/` and `/Volumes/SD/app_log.log`.

### 10.10 On-screen feedback (PyGTK toast) and vehicle excursion prep (2026-11-15)

To eliminate the lack of on-screen feedback when triggering updates via the UI:

1. **Option B OSD Banners Added to `AppUpgrade`:**
   - Evaluated native UISM D-Bus popups (Option C), but rejected them due to lack of arbitrary text APIs and high risk of modal input lockups in the UI state machine.
   - Implemented Option B: lightweight, unmanaged X11 popup windows (`gtk.WINDOW_POPUP`) using the stock MeeGo Python 2.6 and `python-gtk2` runtime (`DISPLAY=:0`).
   - Two-phase notification:
     - **Start Banner (3s)**: Appears instantly upon clicking OK: *"G80 CarPlay Probe Started: Analyzing USB ports and iPhone (~35s)..."*.
     - **Completion Banner (5s) + Audio**: Plays `/usr/share/sounds/meego/stereo/default-beep.wav` and renders: *"G80 CarPlay Probe Complete: iPhone Connected & CarPlay Capable (0x53 OK) • Saved to SD"*.
   - **Markup Fix**: Text strings are escaped using `glib.markup_escape_text()` to prevent unescaped ampersands (`&`) from breaking Pango XML parsing, and styled with bright `#FFFFFF` body text and `#00E5FF` cyan headers on `#181E24` dark slate.

2. **Real Vehicle Excursion Prep:**
   - Previous emulator test runs in `/Volumes/SD/g80probe/` archived to `docs/probe_runs/`.
   - Temporary logging (`app_log.log`) and test folders removed from the card.
   - Final `AppUpgrade` (23,628 bytes) deployed and manifest `2017_G80_9_2_in_touch_USA.ver` re-signed (CRC32: `0x4f9101a7`, signed: `1334903207`).
   - Physical SD card safely unmounted and ejected via `diskutil eject /Volumes/SD`.

---

## 11. iPhone screen on the head unit display: screen mirroring, not CarPlay (2026-11-15, corrected 2026-11-16)

**Status: a cool demo. This is not CarPlay, and CarPlay on the car remains the goal.** It shows the iPhone's own screen (the same picture QuickTime records over USB on a Mac) inside the emulated head unit. CarPlay is a different protocol: the phone draws a separate car interface and only does so for an accessory that passes Apple's authentication (iAP2 with the authentication coprocessor, §7 and §10.7). Nothing in this repository implements that, and the emulator has no coprocessor. The first write-up of this section called the result a "CarPlay video passthrough bridge"; that name was wrong.

### 11.1 What was built

1. **Capture on the Mac.** `carplay/tools/qvh` (built by `carplay/tools/build_qvh.sh` from `danielpaulus/quicktime_video_hack`, with local changes kept in `scratch/qvh`) switches the phone to its QuickTime configuration and reads H.264 from it.
   - Apple vendor request `0x52` (`0x40, 0x52, 0, 2`) makes the phone add configuration 6 with a vendor interface of subclass `0x2A` (bulk IN `0x86`, bulk OUT `0x05`).
   - The stream is the phone's native screen, 1082x2340 for the iPhone 12 mini used here, H.264 High profile. A picture is sent only when the screen changes.
   - Request `0x53` returns `01 00 00 00` on this phone. That says the phone supports CarPlay over USB; it is unrelated to the mirroring.
2. **Local changes to qvh** (macOS): one shared libusb context (re-creating it fails with error -99); the device is taken from the Mac's drivers before the QuickTime configuration is set (`SetAutoDetach`, needs root), without this `record` fails with "Could not retrieve config" whenever the Mac holds the phone in a usbmux configuration; a failed usbmuxd lookup is no longer fatal, because after the first capture the Mac's usbmuxd stops listing the phone and `record` then refused to start a second time; the build has no GStreamer support.
3. **Into the head unit.** `emulator/ibox_feed.py iphone` runs qvh, decodes with ffmpeg on the Mac, scales the picture to fit under the head unit's status bar (288x626 for this phone) and writes raw frames to the feed disk of the emulated iBox video input ([docs/10 §4.6](10_firmware_emulation_guide.md)). It closes each picture with an H.264 access unit delimiter when the stream goes quiet; without that a decoder holds the last picture back until the next one starts, so a still screen never appeared.

### 11.2 Result

Verified in overlay `t1` on 2026-11-16: Home > Bluelink > Apps shows the phone's live home screen in `AppIBox`, pillarboxed, updating as the phone's screen changes. One-way: no touch, no sound.

Observed on the phone and the Mac while this runs (iPhone 12 mini, macOS 15):

- The phone shows "Are you connecting a pair of headphones?". The QuickTime configuration carries an audio stream and iOS treats the Mac as an unknown audio accessory. Either answer keeps the video running.
- Once qvh has taken the phone, the Mac's `usbmuxd` no longer lists it, and it stays unlisted after the capture ends until the phone is replugged. Finder, Xcode and `g80emu phone plug` do not see the phone during that time; the capture itself can be restarted without replugging.
- A capture started too soon after the previous one ended fails at once; about 8 s is enough.
- Upstream qvh panics on exit on macOS (nil endpoint in `CloseSession`), and prints only "Could not retrieve config" when the real cause is that the Mac still holds the device. Both are fixed in `carplay/tools/qvh_macos.patch`.
- qvh writes the phone's sound as an uncompressed WAV, about 11 MB a minute. `ibox_feed.py` sends it to `/dev/null`.
- A locked or sleeping phone sends no video at all, so the head unit keeps the last picture.
- The raw H.264 has no timestamps. ffmpeg needs `-f h264 -framerate 30` on input and `-fps_mode passthrough` on output, or it buffers and duplicates frames; `-probesize 4096` gets the first picture out in about a second.

### 11.3 What the first version did (2026-11-15), for the record

`carplay/tools/iphone_video_bridge.py` records a few seconds with qvh, transcodes the clip to 1280x720 on the Mac, copies the file into the guest over the serial console and plays it once into the stand-in through a GStreamer pipeline in the guest. It is a replay of a clip, not a live picture, and it needs the hand-made `/dev/video/ibox` node and the patched `libgstvideo4linux2.so` (SHIMS R10). `ibox_feed.py` replaces it.

### 11.4 What this means for CarPlay on the car

- The display path is useful as a test bench: anything that can produce a 1280x720 picture can now be seen in the factory iBox screen of the emulator.
- It does not bring CarPlay closer. The open steps are the ones in §7 to §10: the USB role switch on the car, iAP2 with the car's authentication coprocessor, and then a CarPlay session (video over the NCM link). None of them can be done in the emulator.
- QuickTime mirroring is not a way around this on the car: the head unit would have to be the USB host with the phone unlocked and trusted, the picture is the phone's portrait screen, and there is no input channel back to the phone.

## 12. Car run of the probe (2026-11-16)

Probe v6, started from the stock Update button. Raw reports: `excursion1/probe/sd/` (two runs, 11:51 and 11:53, iPhone 12 mini in the console port) and `excursion1/probe/usb/` (11:54 complete without the phone; 11:55 cut off at step 7, the stick was pulled). Photos: `excursion1/IMG_5543`–`5549`. The reports hold the phone's serial number; keep them out of anything shared.

### 12.1 Values read

| Item | Car |
|---|---|
| Kernel | `2.6.37.6.10.8.DHAVN.7.65-1.1` (same as the downloaded package) |
| Software (`/etc/version.txt`) | `DH.KR.PQ.10.76.56 DH.USA.SOP.10.031 DH.CH.PQ.10.76.56` |
| SW Info screen | Platform "Premium-class Gen2 Navigation", Model `DHAS.P2ALC.NA`, Software `DH17MY.USA.SOP.04.031`, Firmware `DH17MY.USA.SOP.210318.001`, i-BOX `PR_DH_NA E400 20230627.`, MAP VER. and NAVI Application empty (no map card) |
| micom parameters | `car_type` 0, `dh_car_model` 17, `country` 1, `hw_version` 4, `variant_rear_usb` 0, `rear_monitor` 0. Reads return at once (they hang in the emulator) |
| App arguments | `-evv:17 -cv:1 -bdv:4 -sv:29767` (from `ps`, e.g. AppIBox) |
| Boot script | logs "CarType is support CarPlay." at every boot; `/usr/sbin/mdnsd` absent, `avahi-daemon` present |
| USB device controller | PCI `10db:801d` at `02:02.2`, no driver bound (normal in host mode); `g_iap2` and `pch_udc` are in `/sys/module`; `/dev/mfd-iap2` exists; `otg_mode` = `host` |
| Authentication coprocessor (i2c-0 @`0x11`) | present: `03 01 02 00 00 00 02 00` = **device version `0x03` (2.0B)**, firmware `0x01`, protocol 2.0, device ID `00000200` |
| Front port switch UCS8100x (i2c-1 @`0x54`) | present, register `0x17` = `0xbe` (CDP: data and charging) |
| i2c adapters | `i2c-0`, `i2c-1` (EG20T), `i2c-8`, `i2c-9` (iohub; TW9912 video decoder at `0x44` on 0 and 9) |
| Network | `mn0` (MOST) `172.16.0.100/16`, MAC `00:11:22:33:44:55`, up, **RX 0 packets** three minutes after boot; `can0` up; no other interface |
| iPhone (12 mini, `05ac:12a8`) | on **`1-1`**, 480 Mbit/s, 4 configurations, kernel chose configuration 2 (audio + HID), ALSA card 2 "iPhone", `hidraw0` |
| Request `0x53` | `01 00 00 00`: the phone offers CarPlay over USB |
| Factory iPod software | "Port Match m_currentIPodPortNum = 1", `identified(true)`, `ipod1Authorised() true`, no "Authorization Failed", no `restartUcs` |
| syslogd | running (`/sbin/syslogd -m 0`); `log.log` 10 MB, `messages` 7.6 MB |

### 12.2 USB layout on the car differs from what the emulator was given

- Six root hubs: bus 1 = EHCI `02:02.1` with **one** port, bus 2 = EHCI `02:08.3` with three ports, buses 3–6 = OHCI `02:02.0`, `02:08.0`–`.2`.
- **The console port is `usb1/1-1` on EHCI `02:02.1`.** Both the phone and the USB stick (mounted at `/rw_data/media/front_usb/G80PROBE`) appeared there. Bus 2 was empty in every run, so nothing internal (hub, iBox, modem) hangs off the head unit's USB.
- The device controller is function 2 of the same PCI device (`02:02.2`). So the console port is the one the role switch moves between host and device, as assumed.
- The factory code handles both layouts. `CIpodController` sets `iPodUsbPort1` to `2-2` for vehicle type 0 and `1-1` otherwise; Pandora and Aha do the same; `91-usb-storage.rules` has a `front_usb` rule for each path. This car is vehicle type 17 (`-evv:17`, micom `dh_car_model`).
- The emulator presents the type-0 layout (console port `2-2`, MICOM variant bytes not set to 17). It works because the factory code accepts either, but it is not this car. Moving the emulated console port to `02:02.1`/`1-1` and reporting model 17 is in TODO.md.
- Probe v6 printed "1-1 = not a port the factory iPod software accepts"; that line was wrong. Probe v7 and `carplay/hu/g80usb.py` now take the console port name from `dh_car_model`.

### 12.3 What this means for native CarPlay

- Everything on the USB side is there: the device controller, the gadget modules, the role-switch node, the port switch, and a phone that offers CarPlay.
- **The authentication chip is a 2.0B.** Whether CarPlay accepts it is not known; no source says it is refused (§13). The excursion 2 card tests the first step, iAP2 authentication, on the car.
- The factory boot script announces "CarType is support CarPlay" on this car. That only reflects `car_type == 0`; no CarPlay software is installed (§3).

### 12.4 Running a card on the car: what was learned

- **The version + 1 stamp works.** With manifest `DH.USA.SOP.10.032` against installed `10.031` the Update button was active for the SD card and for the USB stick alone, and both ran our `AppUpgrade` (`-SD` and `-USB`). This closes the grey-button question from the first attempt (docs/06 §2).
- **Wait for the head unit to finish booting before inserting the SD card.** At 11:50, about two minutes after power-on, the head unit showed "Map data was not detected. Please check that the SD Card has been inserted before using Navigation." The kernel log has no card until 196 s after boot (`mmc0: new SDHC card`, re-inserted at about 11:51); from then on it was mounted at `/navi` and Update was active.
- The kernel reported the card as `(ro)`, yet the remount to read-write and the report files worked.
- The on-screen banner showed start and end ("iPhone Connected & CarPlay Capable (0x53 OK) • Report saved to the SD card"), but it sits half below the bottom edge of the screen (photos `IMG_5547`–`5549`). The completion beep was not heard.
- Probe v6 bug: the full-log copy (`10_logs_all.txt`) wrote nowhere because `OUT` was not exported to the helper shell. Fixed in v7; the complete `log.log` and `messages` have not been collected yet.

## 13. Is the 2.0B chip enough? Research and the excursion 2 card (2026-11-16)

### 13.1 Research result (web and OEM source; a subagent's report, sources not all opened first-hand)

- **No source says CarPlay or iAP2 refuses a 2.0B chip, and none proves it works.** Verdict: unknown, not ruled out.
- Device versions: `0x05` = 2.0C, `0x07` = 3.0 (Apple HomeKitADK `HAP/HAPMFiHWAuth+Types.h`, citing the accessory specification R29/R30). `0x03` = 2.0B comes from second-hand text of the older specification.
- The car chip's registers (`03 01 02 00 00 00 02 00`) equal the 2.0C power-up values except the first byte. Protocol 2 chips (2.0B and 2.0C) sign a 20-byte SHA-1 digest with RSA-1024 and return up to 128 bytes; the register sequence in the ADK is the one the factory iPod code uses.
- The iAP2 authentication messages carry only the certificate and the signature (`0xAA00` request certificate, `0xAA01` certificate, `0xAA02` challenge, `0xAA03` response, `0xAA04` failed, `0xAA05` succeeded; confirmed in `lvalen91/carplayd` and `rGnng/iap2mediactrl`). The phone never sees the device-version register, so it can only tell the chips apart by the certificate.
- The CarPlay session adds an AirPlay-style step signed by the same chip (MFi-SAP, RSA-1024/SHA-1). No chip-version rule was found there either.
- iAP2 with the phone as USB device runs over the HID interface of configuration 2, framed as `[report id][link control byte][data]`, the same framing as iAP1 (`wiomoc.de/misc/posts/mfi_iap.html`, `iap2mediactrl`). CarPlay itself needs the phone as USB host, so this path tests authentication only.
- Hyundai's 2015–2016 CarPlay update left out the 9.2" premium unit, citing hardware. What the hardware difference is was not found.
- The factory code never uses the device version it reads; it has no 2.0C path.
- If the chip is refused: a 2.0C is a different package (USON-8 against QFN-20/SOP-8) and wants split i2c transfers, so a swap means board work; otherwise the dongle route.

Sources: [HomeKitADK](https://github.com/apple/HomeKitADK), [WACResearch](https://github.com/BertoldVdb/WACResearch), [iap2mediactrl](https://github.com/rGnng/iap2mediactrl), [carplayd](https://github.com/lvalen91/carplayd), [rt-carplay](https://github.com/boa-z/rt-carplay), [wiomoc: MFi iAP](https://wiomoc.de/misc/posts/mfi_iap.html), [Blue Oval Labs wiki](https://wiki.blueovallabs.com/wiki/Apple_Authentication_Coprocessor), [Apple Platform Security](https://support.apple.com/guide/security/sec70a4f377d/web), [AirPlay auth-setup](https://openairplay.github.io/airplay-spec/audio/rtsp_requests/post_auth_setup.html).

### 13.2 Excursion 2 card (`tools/excursion2/`)

One card, started from the Update button, built with `tools/excursion2/make_sd.sh` (folder `~/Downloads/NaU/excursion2_sd`). What it runs depends on the phone in the console port:

| Phase | When | What it answers |
|---|---|---|
| A. system report | always | full head-unit logs (`logs/`); the MOST network: does anything answer at `172.16.0.101` (the only address the head unit's `sshd` accepts, `sshd_config` `AllowUsers meego@172.16.0.101`), open ports, a packet capture of `mn0`; X screens and window tree with PNG screenshots; video, audio and Bluetooth devices; D-Bus names |
| B. `iap2auth.py` | iPhone | dumps the chip's certificate (`chip_certificate.der`), then iAP2 detect, link and authentication over HID with the chip signing. Result line `iap2_authentication=AUTHENTICATION_SUCCEEDED` or `_FAILED` |
| C. role switch | iPhone | `carplay/hu/roleswitch.py session` (stage 2, §8.4), 20 s in device mode |
| D. Android Auto stage 1 | Android phone | `androidauto/probe` in `--start` mode (docs/14 §7.1) |

Tested: phase A from the stock launch command in the emulator (47 s, report on the stick); `iap2auth.py selftest` against a mock phone and mock chip (framing, link, both verdicts). Not tested anywhere: phase B against a real phone or chip, B followed by C, and D launched from this wrapper with a real phone. B freezes AppMediaPlayer for up to 40 s and resets the phone on USB; if the UI manager objects, a restart of the head unit clears it. A failure before the certificate request says the script is wrong, not the chip.

## 14. Excursion 2 results on the car (2026-11-16, 13:35–13:47)

Raw data: `excursion2/card/x2_20261116_133457/` (iPhone run), `x2_20261116_134039/` and `aa_20261116_134142/` (Pixel run), photos in `excursion2/`. The `logs/` folders hold the head unit's call history file (`apbtphone_phonebook_recent.txt`) and the phones' identifiers; keep them out of anything shared.

### 14.1 The iPhone accepts the car's 2.0B chip over iAP2

- `iap2auth.py`, phone as USB device, iAP2 over the HID interface: detect echoed (only after a USB reset of the phone; with the factory iAP1 session running the phone does not answer the detect bytes), link up (phone offers one control session, maximum packet 65535), `RequestAuthenticationCertificate` → certificate sent → 20-byte challenge → chip signature (128 bytes) → **`AuthenticationSucceeded` (`0xAA05`)**.
- The phone repeated `0xAA05` many times because the script did not acknowledge it. No effect on the result; fix before reusing the script.
- The chip's certificate (908 bytes, PKCS#7): subject `CN=IPA_2222AA160313AA04AA8615AA506581`, `OU=Apple iPod Accessories`, issuer "Apple iPod Accessories Certification Authority", RSA-1024, SHA-1, valid 2016-03-14 to **2022-02-14**. The phone accepted it although it has expired.
- The factory iPod software took the phone back afterwards without a restart (Port Match, identified, authorised at 13:37:56).
- So iAP2 authentication is not what stops CarPlay on this car. Still open: iAP2 identification declaring CarPlay, and the CarPlay session's own signature step (§13.1).

### 14.2 The USB role switch works

`roleswitch.py session`, 20 s hold: `carplay_capable`, `phone_accepted_switch`, `phone_left_bus`, `switched`, `gadget_ready`, `phone_configured` (the iPhone enumerated the head unit as its accessory), `iap2_detect_reply` (6 bytes back on the gadget tty), `restored_host`, `phone_back_as_device`: all true. The kernel side of wired CarPlay works on this car as shipped.

### 14.3 The iBox is on the MOST network

- `172.16.0.101` answers ping (0.6 ms) and ARP, MAC of the iBox's own network card (car-specific, not published). No other address answered.
- All 16 TCP ports tried are closed there (22, 23, 80, 443, 5555, 5037, 8080, 7000, 5000, 2222, 21, 53, 111, 6000, 9000, 10000). So the iBox's `adbd` is not listening on TCP; it would need `service.adb.tcp.port` set (docs/16 §7.1), after which ADB could be reached from the head unit over MOST. The packet captures of `mn0` (`a02_mn0.pcap`, both runs, read 2026-11-16) hold only the card's own probes and the iBox's answers to them (ARP replies, ping replies, a TCP reset for every port tried). The iBox sent nothing of its own in those 70 seconds.
- The head unit's X screen is one 1280x1440 screen (front display on top, the lower half for the rear); `screen_0.png` shows both.

## 15. Excursion 3 card: is there a way into the iBox over MOST? (2026-11-16, not yet run on the car)

`tools/excursion3/` (`make_sd.sh` → `~/Downloads/NaU/excursion3_sd`). Read-only, no phone, started from the Update button like the other cards.

Why: excursion 2 tried 16 TCP ports on `172.16.0.101` and all were closed, but the list did not include **31594**, the fixed port of the iBox's Wi-Fi ADB function (docs/20 §3), and nothing was listening while the iBox engineering menus were in use.

| Step | What it does |
|---|---|
| 1. sweep | TCP connect to every port 1–65535 of `172.16.0.101` (`ibox_watch.py sweep`). Open ports get an ADB connect, else a banner read |
| 2. watch | 15 minutes: ports 31594 and 5555 (and any found open) polled every 3 s, `mn0` captured (`mn0_watch.pcap`, 256 bytes per packet), while the owner walks through the engineering menus. The on-screen message is hidden meanwhile |
| 3. ADB report | if an ADB daemon answers without key authentication (Android 2.3.4 does not ask for one): `getprop`, `ps`, mounts, USB devices, packages, `init.rc`, `dmesg`, `logcat`, saved under `adb_<port>/`. Shell commands that only read |
| end | head-unit `log.log` written during the watch, `dmesg` tail, screenshots, `SUMMARY.txt` |

Tested: `ibox_watch.py selftest` (mock ADB daemon: sweep, shell output, a command that hangs, a port that opens during the watch, a silent host) on Python 3, 2.7 and the guest's 2.6.4; the whole card in the emulator from the stock launch form (`/tmp/AppUpgrade -SD`, card on a mount under `media/`), where the iBox address does not answer and the card reports that. Not tested anywhere: a real ADB daemon, the sweep against the real iBox (expected about 2 minutes), and whether the head unit's UI can be used freely for 15 minutes while `AppUpgrade` is still running (the excursion 2 runs lasted about 5 minutes with the UI in use).


## 16. Excursion 6 card: does the iPhone start wired CarPlay with this car? (2026-11-16; v2, v3, v4 run on the car)

`tools/excursion6/` (`make_sd.sh` → `~/Downloads/NaU/excursion6_sd`). Started from the Update button like the other cards, iPhone in the console port. Nothing is written to the head unit.

### 16.1 What was learned before writing it (lvalen91/carplayd, read 2026-11-16)

Read first-hand: `pi/iap2_pi.c` (Unlicense), `docs/11_DECLARE_WIRED_ROOT_CAUSE_AND_FIX.md`, `docs/07_SESSION_LIFECYCLE.md`, `docs/PI_WIRED_CARPLAY_BREAKTHROUGH.md`, `vendor/ncm_carplayd/receiver/src/bin/rx_connect.rs`. That project says its parameter names come from an Apple-internal SDK; we take only the parameter numbers and byte layout, which it reports as verified against real iPhones, and none of its files.

- **Identification (`0x1D01`) parameters:** 0 name, 1 model, 2 manufacturer, 3 serial, 4 firmware version, 5 hardware version (UTF-8, NUL-terminated); 6 messages the accessory sends, 7 messages it receives (arrays of 16-bit ids); 8 power-providing capability (u8), 9 maximum current drawn (u16); 12 current language, 13 supported language; **16 USB host transport component** (group: 0 identifier u16, 1 name, 2 supports iAP2 (empty), 3 CarPlay interface number u8 = the accessory's NCM control interface, 4 supports CarPlay (empty)); 20 vehicle information (group); 30 route-guidance display (group).
- **No iAP2 message starts CarPlay on the gadget path.** iOS activates the NCM link because of component 16. Declaring `0x4301` CarPlayStartSession (sent) and `0x4300` CarPlayAvailability (received) makes iOS wait for a wired session start and skip mDNS; the NCM carrier then stays down. Their attempt to send a real `0x4301` also failed. Excursion 6 does not declare them. This refines §9.3.
- **Sequence that reached video there:** role switch → detect → link → authentication → `0x1D00` → `0x1D01` → `0x1D02` IdentificationAccepted → NCM carrier up → the iPhone advertises `_carplay-ctrl._tcp` → the head unit sends `GET /ctrl-int/1/connect` (headers `Host`, `User-Agent: AirPlay/320.17`, `AirPlay-Receiver-Device-ID: <MAC as decimal>`) → `200 OK` → the iPhone opens RTSP to the head unit's port 5000.
- **The head unit's `_airplay._tcp` advert** ("CarPlay", port 5000) needs TXT `features=0x44440B80,0x61` (upper word: Car, CarPlayControl, HomeKit pairing); with `0x…,0x20` the phone answered the connect-out but never opened RTSP. Other keys: `deviceid` (MAC), `flags=0x4`, `model`, `protovers=1.0`, `pi` (UUID), `srcvers=320.17`.
- They gave the NCM interface `fe80::1` and `169.254.1.1` and made sure IPv6 was on and the link up.
- **Why excursion 2 never saw identification:** `iap2auth.py` did not acknowledge `AuthenticationSucceeded`, so the phone resent it every 2 s (its retransmission time, from the SYN-ACK) instead of sending `StartIdentification`. The new script acknowledges every phone packet.
- Excursion 2's role switch logged no NCM carrier in 20 s. That fits: nothing had identified as CarPlay yet.

### 16.2 The card

| Step | What it does |
|---|---|
| 1 | system snapshot, phone check (same as the earlier cards) |
| 2 | `x6_carplay.py run`: reads the chip certificate once, before the switch |
| 3 | `roleswitch.py session --hold 90 --no-tty` (new option: leave the gadget tty to another program). As soon as `/dev/ttyIAP2<n>` appears, `x6_carplay.py` runs detect, link, authentication with the chip, then answers `StartIdentification` with the full identification above (name "G80", CarPlay interface number 1, the wired session-start ids not declared). If it is rejected, the parameters the phone names are logged and a minimal identification (no components 20 and 30, no advanced power) is sent once |
| 3, in parallel | on `ncm0`: waits for a link-local address (adds `fe80::1` if none) and adds `169.254.1.1/16`; listens on TCP 5000; mDNS advert of `_airplay._tcp` "CarPlay" with the TXT above; browses `_carplay-ctrl._tcp`; on an answer, `GET /ctrl-int/1/connect` to each resolved address. Whatever the phone sends to port 5000 is saved (`rx5000_<n>.bin`) and **not answered** (no pairing, no encryption). Packet capture of `ncm0` and its state every 2 s, as in the previous draft |
| 4 | back to host mode, factory iPod log lines, `SUMMARY.txt` |

Questions it answers, in order: is the identification accepted (`RESULT identification=`)? Which messages follow (`phone_messages`, `0x4E0E` transport notification)? Does the NCM carrier come up? Does the phone advertise `_carplay-ctrl._tcp` (`carplay_ctrl`)? What does it answer to the connect-out (`connect_out`)? Does it open port 5000, and what is its first request (`first_request`)?

The CarPlay interface number (1) is inferred from the gadget's interface order (§7.2: iAP interface first, then NCM control and data); it has not been read from the running gadget. `X6_CP_IFACE=<n>` in the environment overrides it. After a successful identification the iPhone may keep "G80" in Settings > General > CarPlay; "Forget This Car" removes it.

Tested: `x6_carplay.py selftest` on Python 3 and 2.7. It uses a mock phone that sends one message at a time and waits for an acknowledgement, as the real phone did. It covers authentication, identification accepted, rejected then accepted with the minimal variant, the identification checks (required parameters, component 16 layout, no wired ids), and connect-out and the port 5000 recorder over IPv6 loopback. The card builder runs the self-test. The emulator's serial shell did not answer on 2026-11-16, so the run on the guest's Python 2.6.4 is still to do. The constructs used are the ones `iap2auth.py` and `mdns.py` already ran on the car. Not tested anywhere: anything against a real phone in device mode beyond excursion 2's detect echo.

### 16.3 Car run of v2 (2026-11-16, 19:45–19:47)

Raw data: `excursion6/x6_20261116_194517/` (`x6_carplay.txt`, `ncm0.pcap`, `SUMMARY.txt`). The folder holds the phone's identifiers (USB serial, Bluetooth-style id, MAC addresses, device name). Keep it out of anything shared. The owner reports: CarPlay prompt allowed, the card ran to "finished", **"G80" now appears in the iPhone's CarPlay car list**, and the iPod source worked again after the port returned to host mode (the factory log shows the phone authorised again at 19:46:53).

**The phone accepted the car as a CarPlay accessory.** In order:

| Time (s after start) | Event |
|---|---|
| 1.85 | detect echoed on `/dev/ttyIAP20`, link up (phone parameters as in excursion 2) |
| 1.88–2.28 | certificate, challenge, chip signature, **AuthenticationSucceeded**. Acknowledging it was enough: StartIdentification followed 2 ms later |
| 2.29 | IdentificationInformation sent (full variant, CarPlay interface number **1**) |
| 3.40 | **IdentificationAccepted** (`0x1D02`), then `0x4E0E` DeviceTransportIdentifierNotification (param 0: an id string that equals the `id` in the phone's `_carplay-ctrl` TXT; param 1: the phone's USB serial), `0x4E0B` DeviceTimeUpdate, `0x4E0A` DeviceLanguageUpdate. No `0x4300`, as expected without the wired ids |
| ~3.4 | **NCM carrier up** (kernel: `ncm0: link becomes ready` 1.6 s after the gadget was configured). Our address `fe80::2010:1ff:fef4:c06` (from the gadget's random MAC) plus `169.254.1.1`; the phone `fe80::12:3456:789a:bcde`, MAC `02:xx:xx:xx:xx:xx` (the gadget's "host MAC"). Multicast ping answered |
| 3.88 | the phone's first mDNS burst: questions for `_companion-link`, `_rdlink`, `_homekit`, `_airplay-bds`, `_raop`, `_airplay` and others; it advertises `_apple-mobdev2._tcp` |
| 3.97 | the phone asks for `_airplay._tcp` and **advertises `_carplay-ctrl._tcp`**: instance "User’s iPhone", port **56849**, TXT `id=…`, `srcvers=950.7.1`; device-info `model=D52gAP` |
| 4.03 | our `_airplay._tcp` "CarPlay" advert goes out (three times) |
| 4.04 | **our mDNS thread died** (below) |
| 34–90 | the phone keeps resolving our service: `TXT? CarPlay._airplay._tcp`, also sent unicast to our address (answered with ICMP port unreachable, since our socket was gone), and `PTR? _airplay._tcp` every few seconds until the end |
| 4–21 | the phone also asks for DHCPv4 (no server), then takes `169.254.145.184` and repeats every mDNS question over IPv4 |

Nothing connected to port 5000, and no connect-out was made: both depended on the thread that died.

**The fault:** the phone's instance name contains a UTF-8 right single quote (U+2019). `mdns.py` decodes names to `unicode`; `iap2auth.log()` wrote that into a byte-mode file under Python 2.6 → `UnicodeEncodeError` → the network thread ended. The iAP2 side was unaffected.

**What this settles:** the car's 2.0B chip, its expired certificate and the factory gadget (`g_iap2_driver`, CarPlay on interface 1) are accepted for wired CarPlay by a current iPhone. The phone does the declarative NCM bring-up and advertises its CarPlay control service within a second of identification, as `carplayd` described. The remaining open question for the card is the next one: does the phone open RTSP to us after `GET /ctrl-int/1/connect`, and what is its first request?

### 16.4 v3 (written 2026-11-16, after the v2 run)

- `iap2auth.log()` encodes `unicode` to UTF-8 under Python 2 and never raises.
- The network thread handles each mDNS packet inside `try`, and a crash anywhere in it is logged with a traceback (`net_error`) instead of ending it silently.
- A question we answer is also answered unicast to the asker, besides multicast (the phone asked us directly at 34 s and 41 s).
- RESULT values that are not plain strings are written with `repr`.
- Self-test: replays the phone's real `_carplay-ctrl` packet from the v2 capture (embedded in `x6_carplay.py`), logging into a byte-mode file as on the car. With the old `log()` it fails with the same `UnicodeEncodeError` as on the car; with the fix it passes on Python 3 and 2.7, and checks the resolved port 56849 and address.
- Card: `X6_VERSION=3`, written to the same SD card (manifest still SOP.10.032; the card does not install anything, so the Update button stays enabled).

### 16.5 Car run of v3 (2026-11-16, 20:23–20:24): the phone starts the CarPlay session; the head unit rebooted on the way back

Raw data: `excursion6/x6_20261116_202312/` (phone identifiers inside, keep private). Owner: nothing of note on the iPhone; the car's screen stayed as it was after the iPod source disappeared, then **the head unit rebooted**.

| Time (s) | Event |
|---|---|
| 1.84–2.50 | detect, link, authentication, identification **accepted** again (0.27 s this time) |
| 2.60 | NCM up; our address `fe80::2019:1eff:fe80:cfa1` (the gadget MAC is random per switch) |
| 2.86 | `_carplay-ctrl._tcp` resolved (port 56857, the phone's link-local address); **`GET /ctrl-int/1/connect` → `HTTP/1.1 200 OK`** (headers `Date`, `Content-Length: 0`) |
| 3.40, 4.41 | the phone resolves `g80-headunit.local` (our SRV target), answered |
| **4.99** | **the phone connects to our port 5000** and sends `POST /pair-setup RTSP/1.0`, headers `X-Apple-AbsoluteTime`, `X-Apple-HKP: 0`, `X-Apple-Client-Name: <phone name>`, `Content-Type: application/x-apple-binary-plist` (although the body is TLV8), `CSeq: 0`, `User-Agent: AirPlay/950.7.1`; body 6 bytes `00 01 00 06 01 01` = TLV Method 0 (pair-setup), State 1: **pair-setup M1**, no flags (not the transient variant) |
| 20.05 | after 15 s without an answer the card closed that connection; the phone reconnected at once and sent the same M1 (connection 2) |
| 33.09 | second connect-out (30 s cooldown), `200 OK` again; connections 3 and 4 followed (their content was lost in the reboot) |
| ~44 | last lines on the card: `x6_carplay.txt` and the capture were not fsynced, so everything after the last periodic writeback was lost in the reboot |
| 90.70 | `roleswitch.py` (which fsyncs every line): "switching port back to host mode". **Nothing after it**: the netlink "host" message, which runs `iap2_cleanup()` and the gadget teardown inside the call, did not return. The head unit then rebooted |

Answered: **the phone accepts the car and starts the CarPlay session over the wired link without further prompting.** The next protocol step is HomeKit-style pair-setup (SRP-6a, then Ed25519/ChaCha20), then pair-verify, then `auth-setup` (MFi-SAP, where the car's chip signs; the 2.0B chip signs SHA-1 digests, which is what MFi-SAP asks for). `carplayd`'s receiver uses setup code `3939` in its tests; which code the phone expects here is not established. With `X-Apple-HKP: 0` and no transient flag, the phone did not ask for a code on screen.

**The reboot (first guess; §16.7 shows it was wrong, kept for the record).** v2 switched back to host without trouble, with only the packet capture open on `ncm0`. In v3, at the switch back, the script was still running: an mDNS socket joined to `ff02::fb` on `ncm0`, a listener, and connections the card had closed itself (TIME_WAIT, holding routes on `ncm0`). The kernel's switch back unregisters `ncm0`. On kernels of this age, a reference left on the device makes `unregister_netdevice` wait forever ("waiting for ncm0 to become free") while holding the network lock, which matches a call that never returns. Who then rebooted the unit (MICOM watchdog or a kernel panic) is not known. The kernel's own lines should be in `/log_data/log/messages` (syslog keeps `klogd` output across boots, §14 logs), and v4 collects them.

### 16.6 v4 (written 2026-11-16, after the v3 run)

Same test, made safe for the switch back, and it collects the v3 evidence:

- `x6_carplay.py` gets a budget of hold − 15 s from the gadget tty. When it ends, it closes every accepted connection with `SO_LINGER {1,0}` (a reset, no TIME_WAIT), closes the listener, leaves the mDNS group and closes that socket, then exits. Verified on the Mac: the client sees "connection reset", and no TIME_WAIT is left on the port.
- The wrapper, at hold − 6 s: kills `x6_carplay.py` if it is still running, stops the capture, `ifconfig ncm0 down`, `sync`.
- `roleswitch.py --ncm-down` (new): takes `ncm*` down again just before the netlink "host" message.
- Logs are fsynced line by line (`iap2auth.FSYNC`), and the wrapper runs `sync` every 10 s.
- At the start: `00_previous_boots.txt` (kernel lines from `messages`/`messages.old`: mode switches, `unregister_netdevice`, `Oops`, `panic`, hung tasks, boots), plus `messages_tail.txt` (3 MB) and `loglog_tail.txt` (2 MB). The summary quotes the relevant lines.

If v4 still reboots at the switch back, the problem is in the kernel's gadget teardown itself. The way around it is then not to switch back at all: leave the port in device mode until the phone leaves (the kernel's VBUS monitor falls back by itself, §7.2), or until the next restart.

### 16.7 Car run of v4 (2026-11-16, 20:42–20:44): clean; the cause of the v3 reboot

Raw data: `excursion6/x6_20261116_204225/` (phone identifiers inside, keep private). Owner: nothing crashed.

- Same sequence as v3: identification accepted, connect-out `200 OK` (at 3, 33 and 63 s), and **five connections to port 5000, each `POST /pair-setup` M1** with the same 6-byte body, a new one about 15 s after the card closed the previous one. The network side closed at 77 s (`net_closed=True`). At hold − 6 s the wrapper stopped the capture and took `ncm0` down; the switch back to host returned, `otg_mode` read `host`, and the iPhone was back as an iPod source and authorised at 20:44:04.

**What the kernel logged before the v3 reboot** (`messages_tail.txt`, collected by v4):

```
20:24:45 [158.685802] device ncm0 left promiscuous mode
20:24:45 [158.821872] pch_udc 0000:02:02.2: dma_pool_destroy data_requests, ed2a7000 busy
20:24:45 [158.821890] pch_udc 0000:02:02.2: dma_pool_free setup requests, ... (bad dma)
20:24:45 [158.822004] pch_udc 0000:02:02.2: PCI INT B disabled
            (nothing at all for 73 s)
20:25:58 syslogd 1.5.0: restart.   (next boot)
```

So `ncm0` *was* unregistered and the device controller *was* released: the §16.5 guess (`unregister_netdevice` waiting on a reference) is wrong. The kernel stopped between `pch_udc_pci_exit()` and the line that always follows 2 s later in good runs, "ML7213 front USB mode: Host" (the `msleep(2000)`, then `ioh_usb_role_set_mode(1)`, §7.2). Nothing was logged in the hang, so it was a hard stop of the whole system, after which the unit restarted itself (most likely the MICOM's watchdog; not seen directly).

| Run | `ncm0` at the switch back | "left promiscuous" → controller released | Result |
|---|---|---|---|
| v2 | up, phone idle (our sockets gone since 4 s) | 0.09 s | Host at +2.0 s |
| v3 | up, **phone holding open TCP sessions to us and still sending** | 0.14 s | **hang, reboot** |
| v4 | taken down 8 s before, sockets closed with RST at 77 s | 7.7 s (capture stopped at hold − 6) | Host at +2.0 s |

All three log "dma_pool_destroy … busy" and "bad dma": the gadget is torn down with USB requests still allocated. The likely mechanism: in v3, transfers from the phone were still in flight on the NCM endpoints when the controller's memory was freed, and the hardware or an interrupt then used it. Not proven (one bad run, two good). **Rule for every card from now on: quiesce the link before the switch back.** Close everything on `ncm0`, take it down, wait a few seconds, then send the netlink "host" message, as v4 and `roleswitch.py --ncm-down` do. A real receiver will eventually need a teardown order that also stops the phone first (end the CarPlay session and the iAP2 link, then switch).

**Status after excursion 6:** everything up to the CarPlay pairing request works on the car as shipped, with no changes to the head unit: role switch, iAP2 authentication with the 2.0B chip, identification, NCM link, mDNS both ways, connect-out, and the phone's RTSP connection. The next layer is the receiver handshake: pair-setup (SRP-6a 3072/SHA-512 with a setup code), pair-verify (X25519, Ed25519, ChaCha20-Poly1305), then `auth-setup` (MFi-SAP, signed by the car's chip).

## 17. Excursion 8 card: answer the phone's CarPlay session (2026-11-16; v1 and v2 run on the car; v2 got video)

`tools/excursion8/` (`make_sd.sh` → `~/Downloads/NaU/excursion8_sd`; written to the SD card "NO NAME" on 2026-11-16, replacing the excursion 6 launcher; earlier results kept). Same launch, role switch, iAP2, mDNS and connect-out as excursion 6 v4 (`x6_carplay.py` gained four hooks: `DEVICE_ID`, `TXT_EXTRA`, `LISTENER_FACTORY`, `CONNECT_OUT_ALLOWED`; with their defaults it behaves as before). The difference is what listens on port 5000.

### 17.1 What the receiver answers (`x8_receiver.py`)

| Request | Answer | Notes |
|---|---|---|
| `POST /pair-setup` M1 | M2: salt, SRP-6a `B` (3072-bit group, SHA-512) for setup code **3939** | codes come from `g80x8/state/setup_codes.txt` on the card, tried in order across runs; results in `setup_attempts.txt`. The SRP conventions (padding, `H(g)` over the single byte 5) are the ones `carplayd` reports as matching a live iPhone |
| M3 | M4 with the server proof, or Error 2 if the phone's proof does not match | a mismatch means the code is wrong, or (less likely) the SRP variant differs. A server can test only one code per attempt (SRP gives no offline check) |
| M5 | M6: our Ed25519 long-term key, signed | the phone's id and key are stored in `state/peers.txt`, our key seed in `state/identity_seed.hex`, so the next run can pair-verify |
| `POST /pair-verify` | X25519 + Ed25519, M2 and M4; then the connection is ChaCha20-Poly1305 framed (`[len u16 LE][ct][tag]`, AAD = length, nonce = counter; server reads with `Control-Write-Encryption-Key`, writes with `Control-Read-…`) | M3 is accepted even if the phone is unknown or its signature fails (logged), to see what comes next |
| `POST /auth-setup` | MFi-SAP: our X25519 key, the chip certificate, and the **car's chip signature over SHA1(our key ‖ phone key)**, AES-128-CTR encrypted (key/IV = SHA1("AES-KEY"/"AES-IV" ‖ shared)[:16]) | the second time the 2.0B chip is put in front of the phone, now for the AirPlay session |
| `GET /info` | binary plist: 1280×720 display (UUID, 205×115 mm), touch screen and media-button HID descriptors, PCM audio formats (types 100/101), features `0x6144440B80`, `pi`/`deviceID` `0A:47:38:30:00:01`, name "G80" | values from `carplayd`'s `info.rs`, display adapted |
| `SETUP` (session) | `timingPort` (NTP-style responder, 210 → 211), `eventPort`, `keepAlivePort` if asked, and the requested `mainBuffered`/`videoPlayback` features echoed | |
| `SETUP` (streams) | screen (110): a TCP data port whose bytes are saved; audio (100–102): UDP ports, packets counted, the first 40 saved | the keys for each stream (HKDF of the pair-verify secret with `DataStream-Salt<id>`) go to `keys.txt` |
| `RECORD` | accept the event connection (5 s), then send `requestUI` and `changeModes` (take the main screen) over it, encrypted with the `Events-*` keys | as `carplayd` does to get video focus |
| `GET_PARAMETER`, `SET_PARAMETER`, `FLUSH`, `TEARDOWN`, `/command`, `/feedback`, `OPTIONS` | 200 | logged |

Everything is saved: each decrypted request and response (`rtsp/`), each SRP transcript (`pairing/`), the session keys (`keys.txt`), up to 6 MB of the screen stream (`streams/screen_*.bin`). `x8_offline.py <report>` on the Mac decodes the plists into `decoded.txt`, decrypts the screen stream (opcode 1 = avcC config in clear, opcode 0 = frame, ChaCha20-Poly1305 with the stream's output key, AAD = the 128-byte header) into an H.264 file, and asks `ffmpeg` for PNG pictures. Video is not decoded or shown in the car; pure Python is far too slow for that.

Timing on the car: the hold is 150 s. The receiver closes every socket with a reset at hold − 20 s, and the link goes down at hold − 8 s (the §16.7 rule, with more margin because a video stream may be running).

### 17.2 Crypto on the head unit (`cp_crypto.py`, `bplist.py`)

The head unit's Python 2.6 has SHA-1/SHA-512 and HMAC only. `cp_crypto.py` adds HKDF-SHA512, ChaCha20-Poly1305, X25519, Ed25519, AES-128-CTR, SRP-6a and TLV8 in pure Python; `bplist.py` reads and writes binary plists. Checked with the RFC 8439, 7748, 8032, FIPS-197 and SP 800-38A vectors (in the self-test), and against `cryptography` 50.0.2 and PyNaCl 1.6.2 with random inputs (`test_against_libs.py`, no mismatches). The bplist code round-trips with Python 3's `plistlib`. On the Mac (Python 2.7) a signature takes 2 ms, an SRP step 30 ms; even 50× slower on the head unit, every handshake step stays under 2 s.

### 17.3 Tests and what they do not prove

`x8_receiver.py selftest` (run by `make_sd.sh`) drives the receiver over IPv6 loopback with a simulated iPhone: a wrong code then the right one (and the remembered result), M1–M6, pair-verify on a new connection, the encrypted channel, auth-setup with a mock chip (checks the signed digest), `/info`, session and stream SETUP, a timing request, the event channel commands, a screen stream with one config and one encrypted frame (and its offline decryption), an audio packet, TEARDOWN, and the clean stop. A second test runs `run()` with the chip, tty, iAP2 and `ncm0` replaced. Both pass on Python 3 and 2.7. Not run on the guest's Python 2.6.4: the emulator's serial shell still did not answer (another session holds the emulator); the code was checked by hand for 2.7-only constructs.

The simulated iPhone follows the same protocol notes as the receiver, so the test proves the code is consistent and the framing right, not that the iPhone agrees. The open questions for the car, in the order the phone would hit them: **is 3939 the code** (M3 result)? Does the phone accept our M6 and come back with pair-verify? Does it accept the chip's MFi-SAP signature? What does it ask for after `/info`, and does it send video after RECORD?

### 17.4 Car run of v1 (2026-11-16, 22:29–22:32): pairing and the chip work; the phone sets up no streams

Raw data: `excursion8/x8_20261116_222914/` (`x8_receiver.txt`, `decoded.txt` from `x8_offline.py`, `rtsp/`, `keys.txt`) and the card's pairing state afterwards, `excursion8/state_after_x8_20261116_222914/`. Phone identifiers and session keys inside: keep private. The owner saw nothing on the phone. The switch back was clean (iPod authorised again at 22:31:53).

The phone is an iPhone 12 mini (`iPhone13,1`), iOS 26.5 (23F77), AirPlay 950.7.1.

| Time (s) | Event |
|---|---|
| 3.6 | connection 1: `POST /pair-setup` M1 (Method 0, `X-Apple-HKP: 0`) |
| 4.6 | M2 with code **3939** (SRP 0.9 s on the head unit) |
| 5.8 | M3: **the phone's proof matches: the setup code is 3939**, no prompt on the phone; M4 |
| 6.1 | M5: controller id `fa209f2f-…`, Ed25519 signature valid; M6 sent (head unit: 0.33 s). **Paired** |
| 6.3–6.8 | `POST /pair-verify` (now `X-Apple-HKP: 2`, `X-Apple-PD: 1`) M1, M3: signature valid; channel encrypted. **The phone accepted our M6 and M2** |
| 6.8–7.4 | `POST /auth-setup` (33 bytes, version 1). The car's 2.0B chip signed SHA1(our key ‖ phone key) in 0.37 s. **The phone carried on, so it accepted the chip's MFi-SAP signature** |
| 7.5 | session `SETUP` (plist: phone `deviceID`, `macAddress`, model, OS, `sessionUUID`, its own `timingPort`, and proposed features `uiContext, viewAreas, cornerMasks, focusTransfer, h.264Level5.1, mainBuffered, altScreen, enhancedSiri, hevc, vehicleStateProtocol, sessionManagement, videoPlayback, logTransfer, iAPChannel`); we answered with timing and event ports and echoed `mainBuffered, videoPlayback` |
| 7.5 | `GET /info` (`X-Apple-ProtocolVersion: 1`) |
| 7.7 | `RECORD`; the phone connected the event channel; we sent `requestUI` and `changeModes` (take main screen, priority 500), both answered `200` |
| 7.9 | phone `POST /command` **`modesChanged`: main audio (2) → entity 1 (phone), main screen (1) → entity 2 (car)** |
| 8.0 | **TEARDOWN**, connection closed |
| 33.7–35.4 | connection 2: pair-verify (no pair-setup: the pairing held), auth-setup, SETUP, `/info`, RECORD, the same commands and the same `modesChanged` |
| 37–130 | `POST /feedback` every 2 s (session alive), nothing else: **no stream SETUP (no screen 110, no audio)** |

No timing packets in either direction, no DHCP server (the phone keeps asking for an IPv4 address and falls back to `169.254.x.x`).

**Settled by v1:** the setup code is **3939**; pair-setup, pair-verify and the encrypted control channel work against a real iPhone with the pure-Python crypto on the head unit; **the car's expired 2.0B chip is accepted for MFi-SAP as well as for iAP2**. Every handshake step took under 1.3 s on the head unit.

**Why no video (diagnosis):** two faults on our side, both visible against `carplayd`'s `info.rs`:
1. `/info` had no **`modes`** (the initial modes). `carplayd`: "iOS reads this at endpoint activation; without it the screen resource is type=N/A → StartupFailed -17483 → teardown right after RECORD/modesChanged". That is session 1's TEARDOWN 0.1 s after `modesChanged`.
2. After RECORD the card sent `changeModes` take main screen (copied from `carplayd`), and the phone duly gave the screen to the car (`modesChanged` screen → entity 2). With the car owning the screen the phone has no reason to send video, so session 2 idled on `/feedback`.

A bug too: request copies whose name contained `:` (RECORD, SETUP and TEARDOWN carry an `rtsp://` URL) could not be written on the card's FAT file system; the log has their contents anyway.

### 17.5 v2 (written 2026-11-16, after the v1 run)

- `/info` now carries `modes: {resources: [{resourceID 1 and 2, transferType 1 (Take), transferPriority 100 (NiceToHave), takeConstraint 100, borrowConstraint 100}]}`, as `carplayd`'s working default. Also its other proven defaults: display `features` 0x0A, `maxFPS` 60, no `extendedFeatures`.
- After RECORD only `requestUI` is sent; no `changeModes`.
- Each `modesChanged` is summarised in `RESULT x8_modes_changed` (`screen:phone` is what we want to see).
- File names are FAT-safe.
- The card keeps v1's pairing (`g80x8/state/`: our identity, the phone's key, code 3939 marked good), so the phone should go straight to pair-verify.
- Self-test updated (initial modes in `/info`, one event command, `modesChanged` parsing). Passes on Python 3 and 2.7.

Expected if the diagnosis is right: after RECORD the phone sends `modesChanged` with screen → phone, then a stream `SETUP` with type 110, connects to the screen port, and the card saves up to 6 MB of video for `x8_offline.py`.

Offline side, tested 2026-11-16 with real video: `test_offline_h264.py` encodes a 1280×720 clip with libx264, packs it as the phone's screen stream is described (clear avcC config, encrypted AVCC frames), and runs `x8_offline.py`. The decoded first frame is bit-identical to the original (PSNR inf). `x8_offline.py` also handles an HEVC config (hvcC, header byte 6 bit 3) in case the phone sends HEVC; the same check with libx265 is bit-identical too. v2 does not offer HEVC, so H.264 is expected.

### 17.6 Car run of v2 (2026-11-17, 12:28–12:31): **CarPlay video received and decoded**

Report: `excursion8/x8_20261117_122818/` (copied from the SD card; pairing state after the run in `excursion8/state_after_x8_20261117_122818/`). Same iPhone, same pairing (straight to pair-verify, no pair-setup).

| Time (s) | Event |
|---|---|
| ~7.0 | pair-verify (signature valid), auth-setup (2.0B chip signs), session `SETUP`, `GET /info` (now with `modes`), `RECORD`, event channel; we send only `requestUI` |
| ~7.3 | phone `modesChanged`: audio car, screen car; then `disableBluetooth` |
| 8.15 | phone `modesChanged`: **main screen → phone** (`audio:car/screen:phone`) |
| 8.3 | stream `SETUP` type **110** (main screen); the phone connects to the screen port; config frame (op 1) at 8.36, video (op 0) from 8.36 |
| 8.3–133 | video runs until **our** receiver stops on schedule (133 s); `/feedback` every 2 s. No TEARDOWN from the phone |

Totals: 13,628,671 bytes on the screen stream; frames op0 = 1326 (video), op1 = 1 (config), op5 = 125 (not decoded yet; likely keep-alive/timing). The card keeps the first 6 MB (by design): 462 frames.

**Decoded on the Mac** (`x8_offline.py`): all 462 saved frames decrypt with valid Poly1305 tags using the logged `output_key` (nonce = counter, AAD = 128-byte header), as described in 17.3. Result: H.264 **High profile, 1280×720, yuvj420p**, 431 pictures. They show the **real CarPlay home screen** (dashboard dock on the left, 12:28 clock, 5G, app grid; [docs/img/carplay_home_x8v2.png](img/carplay_home_x8v2.png); report copy `excursion8/x8_20261117_122818/`, not in git). The first five pictures are black (the phone starts with blank frames), then a "Game Maps IRL" app-name banner, then the home page.

**Settled by v2:** the 17.4 diagnosis was right. With `modes` in `/info` and no `changeModes`, iOS 26.5 takes the screen and streams H.264 to the head unit over the NCM link. Every protocol step from iAP2 to video now works from the head unit with the car's own MFi chip and pure-Python crypto.

**Not yet done:** showing the video on the car's display (decode on the head unit or the iBox; this overlaps the DIS–iBox bridge work), touch input back to the phone, audio streams (none were set up: no audio was played), and decoding op 5.

## 18. Showing the video: the head unit's own decoders (2026-11-24; decode card run on the car 2026-11-25: hardware decode works)

**Why on the head unit:** on 2026-11-24 the iBox stopped answering after the F16 quick flash (findings.md F16), so the "decode on the iBox" option in 17.6 is gone. Nothing in the CarPlay chain (front USB port, MFi chip, `x8_receiver.py`) ever used the iBox.

### 18.1 What the firmware ships for H.264 (read from the factory rootfs)

| Item | Where | Notes |
|---|---|---|
| Intel MIX hardware decoder: `MixVideoDecoderH264` → `MixVideoSink` | `usr/lib/gstreamer-0.10/libgstmixvideoplugin.so`, `libmixvideo.so.0.10.10`, `libmixvbp_h264.so` | Decoder output caps `video/x-mixvideo-private; video/x-va` (registry). Sink properties include `xwin-overlay-width/height`, `clear-drawable` (strings) |
| **The factory USB video player uses MIX** | `app/lib/libPlayerEngine.so` (`GPlayerEngine::useMixDecoder`) | `playbin2`; "Using MixVideoSink(H/W Decoder)"; window given through XOverlay `prepare-xwindow-id`; `vaimagesink` for DivX/MPEG-1/2/H.263; refuses "AVC Level 4.2 above" |
| VA-API: `vaapidecode`, `vaapisink`, `vaapipostproc`, `vaapiupload/download` | `libgstvaapi.so`, `libva*.so.1` (0.32), driver `usr/lib/dri/emgd_drv_video.so` | Intel EMGD (Atom E6xx class graphics); `vainfo` is on the unit |
| Intel VA helper sink `vaimagesink`, `vasurfaceconvert` | `libgstvaplugin.so` | `vaimagesink` has `handle-events` and mouse/key signals (strings) |
| Software: `ffdec_h264`, `h264parse`, `legacyh264parse`, `qtdemux`, `xvimagesink`, `ximagesink`, `fdsrc` | gst-ffmpeg and the usual plugins | |
| Tools | `/usr/bin/gst-launch-0.10`, `gst-inspect-0.10`, `vainfo`, `xwd`, `xwininfo`, `xprop` | No `xdotool`, no Python GStreamer bindings (`pygst`); PyGTK is present |
| C toolchain, **link only** | `/usr/bin/gcc` 4.7.2 (`i586-meego-linux`), `as`, `ld`, libc headers, `crt1.o` | **`cc1` cannot run: it needs `libgmp.so.3`, which is not shipped** (emulator, 2026-11-24). The driver links: `gcc -shared -o x.so x.o` works and the result loads with `ctypes`. No GStreamer, GTK, X11 or Python headers. Also missing: `gzip` |

Emulator (same rootfs, 2026-11-24): GStreamer core **0.10.36**; `/tmp` is a **20 MB tmpfs** (`/rw_data/tmp`); `/` is read-only but root's home is `/rw_data/root` (writable), so a GStreamer registry rescan as root would write there. The card points `GST_REGISTRY` and `HOME` at `/tmp`.

### 18.2 The stream we have to show (excursion 8 v2 capture)

`ffprobe` of the 431 decrypted pictures: H.264 **High, level 3.2**, 1280×720, yuvj420p, no B-frames, one IDR then 430 P-frames. Level 3.2 is inside the factory player's limit (≤ 4.1). The phone sent 1326 pictures in 125 s (about 10.6 a second on average; it sends on screen change).

### 18.3 Decryption has to be native

Every video frame is ChaCha20-Poly1305 (17.3). In v2 the card only saved the ciphertext; the Mac decrypted it. The head unit's OpenSSL 1.0.0c has no ChaCha20, and no library on the unit has it (searched `libcrypto`, `libgcrypt`, `libnss3` and others for chacha/poly1305 strings: none). Pure-Python ChaCha20 (`cp_crypto.py`) does about 0.94 MB/s under Python 3 on an Apple-silicon Mac; Python 2.6 on the Atom is expected to be one to two orders slower, against a stream that averaged about 110 KB/s with bursts. So: `tools/decodecard/cpchacha.c`, a dependency-free ChaCha20-Poly1305 (RFC 8439, Poly1305 donna-32) loaded with `ctypes`. `test_cpchacha.py` checks it against the RFC 8439 vector, against `cp_crypto.py` at awkward lengths, and on the real capture: all 431 frames open and the rebuilt Annex-B equals `x8_offline.py`'s output byte for byte. The card carries an i686 object cross-compiled on the Mac (`clang -target i686-linux-gnu -ffreestanding`, `make_sd.sh`) and links it on the car with the factory `gcc -shared` (checked in the emulator: links, loads under Python 2.6, `cp_version()` = 1).

### 18.4 The decode card (`tools/decodecard/`)

`make_sd.sh <out>` builds a card from the v2 capture (no phone needed): `clip.h264`/`clip3.h264` (Annex-B, 1 and 3 loops), `clip.mp4`/`clip3.mp4` (the same stream in MP4, copied, never re-encoded; packet counts checked), `stream.bin` + `stream.key` (the encrypted capture and its stream key). Tests, in order:

| Test | Pipeline | Question |
|---|---|---|
| T1 | `playbin2` MP4, `video-sink=MixVideoSink`, real time | Does the factory player's own path show CarPlay's stream? |
| T2 | `qtdemux ! MixVideoDecoderH264 ! MixVideoSink sync=false`, 3 loops | Hardware speed |
| T3 | Annex-B `h264parse` (byte-stream/au, avc/au) or `legacyh264parse` → MIX | Which input form MIX accepts from a live receiver |
| T4 | `h264parse ! vaapidecode ! vaapisink sync=false`, 3 loops | VA-API alternative |
| T5 | `ffdec_h264 ! fakesink` | Software decode cost |
| T6 | `ffdec_h264 ! xvimagesink` (fallback `ximagesink`) | Software with display |
| T7 | `dcard.py bench`: pure Python for 15 s, then the C library on every frame | Decrypt speed; gcc on the car |
| T8 | `dcard.py feed` (C decrypt, 30 frames/s, 2 loops) → FIFO → `fdsrc` → best decoder from T2–T6 | **The live chain** |

Each test records `gst-launch -v` output, frames that reached the sink (an `identity` before it), the elapsed time, CPU busy %, the windows the sink created (`xraise.py`, which also keeps them raised: the HMI repaints over other windows), an `xwd` screenshot and `top`. Results: `g80probe/dec_<time>/SUMMARY.txt`. Writes only to the card and `/tmp`.

### 18.5 Emulator run of the card (2026-11-24, instance 1, card v1 after two fixes)

The emulator has no Intel GPU, so MIX and VA-API cannot work there; the run proves the card's flow, the Python 2.6 code, the linker and the live chain on the software decoder.

| Test | Emulator result |
|---|---|
| T0 | All 16 elements present in the registry copy; `vainfo`: "va_getDriverName() returns -1" (no EMGD in QEMU) |
| T1–T3 MIX | "Failed to init mixvideo" within 1.2 s each; marked failed, card moves on |
| T4 VA-API | "Pipeline doesn't want to pause"; marked failed |
| T5 software decode only | 431/431 frames, 25.6 frames/s (emulated CPU) |
| T6 `xvimagesink` | "Could not initialise Xv output" (no Xv in QEMU); T6b `ffmpegcolorspace ! ximagesink` 431/431 at 7.9 frames/s; `xraise.py` found the sink window (1280×720+0+0, `gst-launch-0.10`) and raised it 94 times |
| T7 | Link OK. Pure Python: **13 KiB/s (2.5 frames/s)**. Native: **11 MB/s (807 frames/s)**, output byte-identical to the reference |
| T8 live chain (software) | 506 frames shown in 60 s (8.4 frames/s): decode-bound (decrypt 2.2 ms per frame on average, the pipe write blocked). The screenshot shows the CarPlay home screen: [img/decodecard_emulator_t8_live.png](img/decodecard_emulator_t8_live.png) |

Fixed on the way: Python 2.6 `bytearray.fromhex` needs unicode (now `binascii.unhexlify`); the head unit has no `gzip` (screenshots are compressed with Python's `gzip` module); gcc cannot compile (18.1), so the object is cross-compiled on the Mac.

Emulated-CPU speeds are not the car's. What the car run must answer: does MIX (T1–T3) or VA-API (T4) decode this stream, how fast, and does the picture appear on the front screen (a hardware overlay would not show in the `xwd` screenshot, so the human's notes and a phone video are the ground truth).

### 18.6 Car run of the card (2026-11-25, 09:52 and 09:56, two full runs): **the hardware decoder shows CarPlay's stream, and the live chain keeps up**

Raw results: `~/Downloads/NaU/deccard_results_20261125/dec_20261125_095238/` and `.../dec_20261125_095633/` (copied from the card, `diff -rq` clean). The two runs agree; numbers below are from the second. The human watched both. **Most tests played the CarPlay picture; some were choppier than others; only one (they believe test 6) was centred on the screen.**

| Test | Car result |
|---|---|
| T0 | All 16 elements present. CPU: Atom 1.30 GHz (`movbe`, 2 threads), 2 GB RAM. No `/dev/fb*`, no `/dev/emgd*`. **X root window is 1280×1440** (`xwd`), not 1280×720 |
| T1 factory `playbin2` + MIX | ok, 431/431, 48.7 frames/s, CPU 49% |
| T2 MIX, MP4, full speed | ok, 1293/1293, **57.9 frames/s**, CPU 49% |
| T3 MIX, raw Annex-B (`h264parse` byte-stream/au) | ok **on the first try**, 431/431, 56.9 frames/s, CPU 55%. This is the form a live receiver produces |
| T4 VA-API | **fails**: `gstvaapidecoder_h264.c:1731 exec_ref_pic_marking_adaptive: assertion failed: (0 && "unhandled MMCO")`, abort (rc 134) in 1 s. The old gstreamer-vaapi cannot handle the reference-picture commands the iPhone's encoder uses. Not needed: MIX works |
| T5 software decode only | 431/431, 32.0 frames/s, CPU 62% |
| T6 software + `xvimagesink` | 431/431, 22.8 frames/s. The human saw it centred |
| T7 decrypt | `gcc -shared` links on the car. Pure Python 20 KiB/s (2.9 frames/s): unusable. **Native: 15.6 MB/s (1110 frames/s)**, output byte-identical to the reference |
| T8 live chain: C decrypt → FIFO → `fdsrc` → `h264parse` → MIX | ok, **862/862 frames at 30.0 frames/s, 0 late frames, CPU 15%**. Decrypt 1.2 ms per frame on average (max 7.4 ms), pipe write 0.17 ms |

**Conclusion:** the decode side of head-unit CarPlay is solved. The Intel MIX hardware decoder (the factory USB-video path) takes the iPhone's stream as raw Annex-B from a pipe, at about twice the speed needed, with the CPU almost idle. Native ChaCha20 costs nothing. The chain to use is T3's: `fdsrc ! h264parse ! video/x-h264,stream-format=byte-stream,alignment=au ! MixVideoDecoderH264 ! MixVideoSink`.

**Why the MIX tests were off-centre (the human's one note):** the X screen is 1280×1440, and when nobody gives `MixVideoSink` a window it makes its own **1280×720 override-redirect window centred on the root: `+0+360`** (`T1_…_windows.txt`, `T8_…_windows.txt`). The front display shows y = 0–719, so the top half of the video appeared in the bottom half of the screen. The screenshot shows this: the HMI's Settings page above y = 360, the sink's magenta overlay colour key below it, black below y = 1080 ([img/decodecard_car_t8_live.png](img/decodecard_car_t8_live.png); the overlay itself never shows in `xwd`). What the lower 720 rows of the root are for (a second output, or unused) is not known. `xvimagesink` (T6) puts its picture where the human expected.

**Fix for the next card:** do what the factory player does and hand the sink a window. `MixVideoSink` has a `WID` property (and `Handle-XEvent`, `clear-drawable`; `inspect/MixVideoSink.txt`); create a 1280×720 window at `+0+0` (PyGTK is on the unit) and pass its id as `WID=`. Fallback: have `xraise.py` `XMoveWindow` the sink's window to `+0+0` when it appears. Either way, check the human's view, since the overlay is invisible in screenshots.

## 19. Excursion 14 card: live CarPlay on the front display, touch, audio probe (2026-11-25; emulator-tested; car run 2026-11-25 22:43: picture and touch work, no sound, no way out)

**Why now:** §18.6 settled decode (MIX from a pipe, 30 frames/s, CPU 15%), but the receiver still only saved the stream. Excursion 14 joins the pieces. The owner chose video + touch + audio probe in one card (2026-11-25).

**What is new on the wire: nothing in `/info` or SETUP** (docs/30 §7.4). Only event-channel commands are added: `hidSendReport` (touch uuid 1, media buttons uuid 2) and `forceKeyFrame` after a decoder restart. Their formats were checked against `lvalen91/carplayd` (`receiver_core/crates/receiver/src/events.rs` `send_hid_report`, `send_force_key_frame`; `hid.rs` `touch_report`, `media_button`; read 2026-11-25) **[I]** until the car run.

### 19.1 The card (`tools/excursion14/`, built by `make_sd.sh`)

| Piece | What it does |
|---|---|
| `x8_receiver.py` hooks (small, v2 behaviour unchanged by default) | `frame_hook(label, scid, op, header, body)` per screen frame; `audio_hook(label, meta, packet)` per audio packet, with the stream's SETUP values (`audioFormat`, `audioType`, `input`); `audio_save_packets` (appends instead of rewriting the file per packet); `send_event(..., quiet)` under a lock (the event channel nonce is a counter: touch and the control thread both write); `send_hid(uid, report)`; `run(..., factory)` so another card can supply the receiver |
| `x14_live.py` `Live` | decrypts each screen frame with the native library (`cpchacha.c`, now also `cp_aead_encrypt`), Annex-B → `VideoOut` (a writer thread into the FIFO: blocking writes, so the decoder pushes back; past 300 queued units, or when the reader reopens, it drops to the next IDR with the SPS/PPS first and asks for `forceKeyFrame`); counts op 5 frames and saves the first 20; touch lines from the viewer over UDP 127.0.0.1:47014 → `hidSendReport` uuid 1 `[down][x LE16][y LE16]` (motion ≤ 60 Hz, (0,0) presses dropped, a finger still down is lifted at the end); one media-button Next (uuid 2: index 4, then 0) 120 s after the first picture |
| `x14_live.py` audio | per stream: key = the stream's output key, packet = `[RTP 12][ciphertext][tag 16][nonce 8 LE]`, AAD = RTP bytes 4–12 (fallback: all 12; whichever authenticates is logged). Saves the encrypted packets (first 4000) and the decrypted payload (8 MB). `audioFormat` bit 15 = PCM 48 kHz 16-bit stereo, which carplayd says wired media uses on stream 100: that is **played live** through `aplay -D plughw:0,1` (GSTAudioRouter's sink: `alsasink` on `default` = `hw:0,1`, `/etc/asound.conf`), byte order picked from the first sound (smooth = right). `g80x14/NO_LIVE_AUDIO` on the card turns playback off |
| `x14_view.py` | PyGTK popup 1280×720 at +0+0 (front display = top half of the 1280×1440 X screen), status text until the first picture, active pointer grab (the car-proven touch path, games/gtkgamecontrols.md), raised every 250 ms. Decoder: `gst-launch-0.10 fdsrc fd=0 ! h264parse ! video/x-h264,stream-format=byte-stream,alignment=au ! MixVideoDecoderH264 ! identity ! MixVideoSink sync=false WID=<our drawing area>` (the §18.6 fix); fallbacks `ffdec_h264 ! xvimagesink`, then `ffmpegcolorspace ! ximagesink`. A rung that dies within 8 s is dropped; a restart drains the FIFO and sends "K" (resync + `forceKeyFrame`). A sink window that appears anyway is moved to +0+0 and kept on top. The FIFO is opened `O_RDWR`, so the decoder never sees EOF while the phone is quiet |
| `AppUpgrade` | as excursion 8 v2 (snapshot, chip, role switch held 210 s, receiver stops at hold−20, ncm0 down at hold−8: §16.7), plus: audio snapshot (`/proc/asound`, `aplay -l/-L`, `amixer`), native library linked with the factory gcc, **sound test** (two rounds of three numbered tones: `default`, `plughw:0,1`, `plughw:1,0`; round 2 after the human picks iPod as the source and pauses it), the viewer during the session, a summary. `g80x14/SIMULATE` = emulator mode (below) |

**Audio hypothesis the sound test checks:** the head unit's HDA output (`hw:0,1`) is what the factory iPod path plays to (GSTAudioRouter: `alsasrc plughw:2,0` from the iPhone's USB audio → `alsasink` default), so it should be audible while an internal source (iPod/USB) is the AV source, and probably not while FM is (the CD deck and tuner never touch host ALSA: doc 12). The probe beep that was never heard (TODO) ran with FM on.

### 19.2 Tests

- `python3 tools/excursion14/test_x14.py`: the simulated phone replays the v2 capture into `Live` with the v2 session secret, so the recorded ciphertext decrypts unchanged. The FIFO output **equals `x8_offline.py`'s Annex-B byte for byte** (431/431 frames). Touch, coalescing, clamping, the (0,0) drop, lift on stop, media button, `forceKeyFrame` after "K" are all checked by decrypting the event channel on the phone side. An encrypted PCM tone decrypts, is saved and reaches the player in the right byte order. The VideoOut stall → drop-to-IDR → keyframe path and the viewer's touch logic are tested too.
- `test_cpchacha.py` adds the native encrypt against RFC 8439 and `cp_crypto.py`; `x8_receiver.py selftest` still passes; both modules compile under Python 2.7.

### 19.3 Emulator run (2026-11-25, instance 6, overlay `x14`, `make_sd.sh --simulate` card launched as `/tmp/AppUpgrade -SD`)

The emulator has no MIX, Xv or sound card, and no phone, so `g80x14/SIMULATE` makes the receiver play against a simulated phone. That phone replays the v2 capture over loopback with the v2 session secret. Everything else is the car code on the guest's Python 2.6.4.

| What | Result |
|---|---|
| Native library | linked by the guest's gcc; `x14_decrypt=native` |
| Decoder ladder | `mix` exited after 3.8 s and `xv` after 0.7 s (both absent in QEMU), so the viewer fell to `x` (`ffdec_h264 ! ffmpegcolorspace ! ximagesink`). The sink's own window was 1280×720+0+0 and stayed on top |
| Picture | CarPlay home screen at +0+0 on the emulated front display ([img/x14_emulator_live.png](img/x14_emulator_live.png), from the viewer's own `xwd`) |
| Video frames | 6 replays, 2,341 units, **0 decrypt failures**. Software decode in QEMU runs at about 4 frames/s, so the queue passed 300 and the receiver resynced and asked for `forceKeyFrame` (5 times). The simulated phone does not answer it; a real phone should. On the car, MIX does 57 frames/s (§18.6) |
| Touch | taps and a drag sent through the web car panel (QEMU tablet → X → our grab) became `hidSendReport` uuid 1 on the simulated phone, byte-exact: `0180026801` / `0080026801` for a tap at (640, 360), and 6 coalesced moves for the drag |
| Audio | stream 100, PCM 48k: **818/818 packets decrypt with AAD = RTP bytes 4–12** (carplayd's layout). The player failed cleanly (`audio open error`: no sound card in QEMU) |
| Sound test | `default` and `plughw:0,1`: "audio open error" in QEMU. **`aplay -D plughw:1,0` hung in D state inside `do_exit`, unkillable**, and the first version of the card waited on it forever. Fixed: the tone loop never waits on aplay (7 s timeout, exit code through a file, `kill -9`, the device is skipped in round 2). Whether the car's I2S card (`ml7213i2s`) does the same is unknown |

Fixed on the way: the status went back from `video` to `session` when the phone set up a new screen stream; the simulated phone sent two RTSP requests at once on one socket (test only).

### 19.4 Car run (2026-11-25, 22:43–22:48; results `~/Downloads/NaU/x14_results_20261125/`, copied from the card and `diff -rq` clean)

Owner's notes (verbatim gist): (1) not one tone was ever heard, from this card or any other update card; switching to iPod and playing music also gave nothing (the phone may have been on Bluetooth at first). (2) The CarPlay video started and laid out right, but froze around "10:45" (the phone's clock, i.e. about 22:45); home/back etc. could not leave it. (3) The screen went black for a while after MEDIA, then Sirius, then back.

**What the logs add** (everything `[V]` is in the result folder):

| Question | Result |
|---|---|
| Session | pair-verify OK, MFi-SAP, `/info`, RECORD, one stream (type 110) as in v2. First picture **6.7 s** after the receiver started (viewer: `waiting -> video` at 8.8 s). Phone sent `modesChanged` ×2 and `disableBluetooth`. **No audio stream was ever set up** (`x8_streams_setup=110`, 0 audio files, no player). |
| Decoder | `mix` rung chosen at once, window 0x900001e, never dropped to a fallback. Picture laid out right (owner) |
| Frames | 200 op-0 frames, 4 op-5, **0 decrypt failures**, 0 dropped, 0 resyncs, max queue 30; one FIFO write blocked 1.2 s. (v2 got 431 frames in 125 s; here 200 in 187 s, so the phone sent far fewer, consistent with a freeze.) |
| Touch | first drag at 12 s: 26 down / 87 move / 26 up, all `hidSendReport` accepted. **The event channel died between 113.4 and 113.96 s**: from then on every `event send` timed out (122 touch reports "NOT SENT" to the end), so the phone stopped reading its event channel. The media-button Next (due 120 s after the first picture) was therefore never sent (`x8_x14_button_next=not sent`) |
| Freeze | **Explained in §19.5 (written afterwards): the USB link to the phone dropped ~13 s into the session; the rest of this row was written before that was seen.** The owner saw the picture stop around 22:45, i.e. before the event channel died. Not established why (at the time). The receiver logs only the first 12 frames and `ncm0.pcap` stops at about 10 s (770 KB), so frame timing after that is unknown. The `/feedback` POSTs the phone sends every ~2 s show only the first three in the log. Candidates `[I]`: the phone stopped sending screen frames when it decided the screen was not ours any more (the car's own UI redrew or UISM took focus), a missing reply the phone waits for, or the session simply wedged on the phone. Next run must log a per-5-second frame/byte count, every `/feedback`, and keep the pcap running |
| Tones, round 1 (FM on) | `default`, `plughw:0,1`, `plughw:1,0` all returned rc 0 (the device took the data) and **nothing was heard**. `plughw:1,0` printed an ALSA "Calling My Poll" warning (the I2S card stalls) |
| Tones, round 2 (iPod source chosen) | `default` and `plughw:0,1` both **"Device or resource busy"**: something (the factory media player's GStreamer path, `AppMediaPlayer`) held the HDA output while iPod was the source, yet no iPhone sound came out either; `plughw:1,0` rc 0, not heard. `/proc/asound/.../status` was not captured (the glob failed) |
| Factory HMI | UISM logged MEDIA presses at 22:47:24–22:47:36 (`OnHandleMediaKey`, AV mode 31, `SetNextAvEntryPoint` AV 31 / FE 29): **the hard keys do reach UISM and the car's own screens change underneath**. `07_windows_after.txt` shows AppMediaPlayer, AppXMData, AppPandora, AppAhaRadio all mapped at 1280×720+0+0, i.e. the car UI was running behind our window the whole time. The iPhone only registered as an iPod (`OnHandleIPod1Enabled`) at 22:48:24, **after** the session ended |

**Reading of the three notes**

1. *No sound ever.* Two separate facts. (a) The host's own ALSA devices accept PCM but nothing reaches the speakers on any update card; the earlier probe beep (FM on) agrees. With iPod selected the HDA device is *busy*, so the factory path owns it and it is unusable to us there. (b) CarPlay audio did not even start: the phone never set up an audio stream, so there was nothing to play. The `modesChanged` resource/appState values are in `streams/` and `rtsp/` for decoding; the audio request most likely needs the `/info` / SETUP of a media-audio stream the car has not offered (compare `lvalen91/carplayd`'s `/info` audio formats). Sound over the iPhone's own iPod/USB audio path (what the factory player uses) was not tested properly: during the card the phone was a CarPlay device, not an iPod.
2. *Stuck, no exit.* The viewer is a topmost GTK window raised every 250 ms with an active pointer grab (§19.1). Hard keys are not X events for us (UISM holds passive grabs on 79 keysyms) and UISM changed screens behind the window, which is why HOME / BACK / MEDIA appeared to do nothing and the screen could look black (our window or the MIX overlay on top of nothing). Pressing the keys never ended the session.
3. *Black after MEDIA → Sirius → back.* The overlay and window outlived the car's own screen changes; same cause as 2.

**Priorities (owner, 2026-11-26): interactivity first, sound last.** The owner listens to SiriusXM, Bluetooth and DVD through the car's own sources and is not interested in routing CarPlay audio. So: (1) exit, (2) input takeover, (3) the freeze, and only then, if ever, sound. The sound findings above stay as reference.

**Requirements for any CarPlay card from here (decided 2026-11-26 from this run)**

- **Always an exit.** A card must never hold the screen without a way out that the owner can find without instructions. Two independent ways: (a) hard keys read straight from evdev (`/dev/input/micom/micom_buttons` 016e:0002 for Back/Home/Menu/centre; `/dev/input/micom/rotary_encoders` 016e:0003 for the jog) by a small watcher that does not need X and does not grab (docs/30 §4: UISM reads them without a grab, so a second reader is expected to work `[I]`, to be tested in the emulator and on the car), mapping Back/Home to "stop the viewer and end the session", centre-push to nothing; (b) an on-screen exit that is **not under the overlay**: shrink the video to leave a strip (for example 1280×680 plus a 40 px bar drawn by GTK), or a corner button drawn in a separate topmost window above the overlay (the overlay only hides things below it in xwd; not tested). Plus (c) a short fixed run time (3–4 min) until the exit has been proven on the car.
- **Full input takeover while it runs** (owner): the jog and hard keys are CarPlay's, not the car's. Route jog rotation / push / tilts to the phone (CarPlay knob HID, docs/30 §6.4, §7.4) and keep one reserved key for exit. Because UISM still acts on the same keys, plan on swallowing or ignoring its AV-mode change (or accept it, since the window stays on top).
- **Log for the freeze**: per-5-second frame and byte counters, every `/feedback`, event channel send/recv state, pcap not capped, and the viewer's own idea of "last frame age" on the status line so the owner can read it.

Next car card (not built), in priority order: (1) exit watcher + exit strip + short run time; (2) full input takeover (jog, keys, touch); (3) freeze logging. **Parked (low priority, owner): a corrected sound probe and the `/info` audio change.** See TODO.md.

### 19.5 Re-reading the run (2026-11-26): the "freeze" was a USB link drop 4.7 s after the hardware decoder started

Re-reading the same result folder (nothing new from the car) overturns the §19.4 "Freeze" row. **The phone did not freeze and the decoder did not stall: the USB/NCM link to the phone went down about 13 s into the session and never came back.** Everything after that was written into a dead link.

| Evidence | What it shows |
|---|---|
| `ncm0_state.txt` (per-2 s deltas) | `rx_bytes`: +4.05 MB in the window ending t=8 s, +0.42 MB, +0.13 MB at t=12 s with **`carrier=0`**, then **exactly 0 for the remaining 190 s**. The 4.3 MB equals `x8_screen_stream110_C1_10_bytes=4345193`: **the whole video of the run (200 frames) arrived in about 5 s** |
| `RESULT carrier_end=0`, `ncm0.pcap` | the net phase read carrier 0 at the end; the pcap stops at ~10 s because the interface lost its link, not because of a cap (the §19.4 "pcap capped at 10 s" note is wrong) |
| `dmesg_new.txt` | kernel 143.206 `MSVDX: Upload firmware by DMA … MSVDX COMMS Signature OK` (the **Intel hardware video decoder starts**, aligned with the first video frame at receiver time 8.73 s); **147.88 `[pch_udc] suspend detect`**, **148.18 `g_iap2_driver gadget: high speed config #1` again** (the phone re-enumerated the gadget), 148.56 `ncm0: no IPv6 routers present`; **no second `link becomes ready`**; next USB event 250.18 (bus end) |
| `x8_receiver.txt` | **three** `POST /feedback` (9.3, 11.4, 13.4 s); the reply to the third took **0.92 s** (the others 0.04 s); then none. The excursion 8 v2 run had **62** `/feedback`, one every 2 s, for 130 s on the same phone and car. Kernel 147.88 ↔ receiver 13.4 s (the MSVDX line at receiver 8.9 s fixes the offset) |
| `touch.txt`, event channel | the first drag was at receiver 14.1 s, **after** the link event (the owner saw the picture stop, then touched). The 26 drags kept "sending" into the socket buffer until it filled at ~115 s, then every `event send` timed out: **the "event channel died at 113 s" is the TCP send buffer of a dead link filling up**, not a phone-side stop |
| `FIFO write blocked 1214.8 ms` | one ~1.2 s stall of the decoder's reader, in the same few seconds as the late `/feedback` reply: the whole head unit (or its USB controller) hiccuped once |
| excursion 8 v2 `dmesg_new.txt` | no `MSVDX` lines, no second `suspend detect` or `config #1`; the link lived 130+ s. **The difference between the runs is the MIX hardware decoder (and the GTK window / pointer grab)** |

**Consequences**

- The decode card (§18) ran with the phone on the host bus (no USB device-mode gadget active). **MIX decode and the iPhone gadget link were never run together before excursion 14.** Open hypotheses `[I]`: (H1) starting the MSVDX decoder (firmware upload, power gating) disturbs the PCH USB device controller (`pch_udc`) or the shared PCI/IRQ path; (H2) a decode-start system stall of ~1 s makes the phone drop the link; (H3) a physical cable or power glitch (unlikely: a one-off at exactly the decoder's first seconds); (H4) the phone itself reset the USB link for a reason the receiver cannot see (the iAP2 serial link was not logged after 5 s).
- The card cannot tell that the link is dead. Its viewer kept showing `video` for 187 s. **A card must watch `carrier` and `/feedback`, show a lost link on screen, and leave on its own.**
- The "log only the first 12 frames" and "uncapped pcap" items of §19.4 stay useful but are not what hid the cause; the carrier sample and the dmesg diff were.
- First test for the next card: start the decoder **before** the role switch (a short black clip through the same FIFO) so the MSVDX start happens with the port in host mode, then compare. If the link still drops, fall back to the software decoder (22.8 frames/s at 62% CPU on the car, §18.6) and record `dmesg` the moment the carrier falls.
- Path correction for the exit requirement above: the udev rule links the buttons device as **`/dev/input/micom/buttons`** (tag `micom_buttons`), not `micom_buttons` (`rootfs/lib/udev/rules.d/10-micom.rules:4`).

The spec for the next card, built from this: [docs/31](31_carplay_card_v2_spec.md).

## 20. Excursion 15 card (as built, 2026-11-26; host- and emulator-tested, not yet run on the car)

Built to [docs/31](31_carplay_card_v2_spec.md) (deviations: docs/31 §11). Car card: `build/images/excursion15_sd` (no `SIMULATE`); `tools/excursion15/make_sd.sh` runs every host test before it copies anything.

### 20.1 Files (`tools/excursion15/`, copied flat into `g80x15/` on the card)

| File | Role |
|---|---|
| `AppUpgrade` | launcher: snapshot, native library, config whitelist (`config.txt`, `G80X15_*` test overrides), guided pre-session (intro, phone, key learning), decoder pre-warm, session supervisor (exit request → receiver RST-close → quiesce → `switch_back` → host mode), questionnaire, `SUMMARY.txt` |
| `x15_common.py` | `key=value` files, the first-writer-wins exit request, `Layout` (video 1280×672 + strip 48), `describe_status`, `swipe_points` |
| `x15_keys.py` | evdev watcher: `EVIOCGRAB` with key-up discipline, exit/media/swallow policy (unknown keys exit until a learned map says `strict 1`), `E`/`R` lines for the guide; `probe`, `wait` |
| `x15_live.py` | `Live15` = excursion 14's `Live` + status file (4 Hz), health (`health.csv`, carrier/`/feedback` policies, forensics), stall watch, media keys/jog, the guided script, `begin_exit`; `SimPhone15` (feedback heartbeat, dead phone) |
| `x15_view.py` | popup with video area (MIX `WID`) and a separate exit strip; `PointerRouter`, `DecoderManager` (mix → xv → x, SIGINT then SIGKILL), pre-warm feeder |
| `x15_guide.py`, `x15_osd.py`, `x15_preflight.py`, `x15_ask.py` | the card commands the owner (docs/31 §5.9): timed steps, big-text window, key learning, touch questions |
| `py26_lint.py`, `test_x15.py`, `config_check.sh`, `make_prewarm.py` | host checks; `make_prewarm.py` cuts the 33 black pictures that start the v2 capture into `prewarm.h264` (2289 bytes) |
| `fake_micom.py`, `e2e_guest.py`, `emulator_e2e.sh` | emulator only (SHIMS 5.5, 5.6) |
| hooks | `x8_receiver.py` `request_hook` + `X6.STOP_REQUESTED = lambda: rx.quit` in `run()`; `x6_carplay.py` `STOP_REQUESTED` in both main loops; `roleswitch.py --stop-file` (the code after the hold loop is unchanged) |

Effective defaults (`config.txt`): `HOLD=300 PREFLIGHT=1 PREWARM=1 PREWARM_SECS=4 PREWARM_SETTLE=8 DECODER=auto STRIP_H=48 VIDEO_MAP=scale JOG=none JOG_AXIS=v KEYS_GRAB=1 LINK_GRACE=6 PHONE_SILENT_WARN=8 PHONE_SILENT_EXIT=25 GUIDE=1 FREE_USE_SECS=20 EXIT_TEST=rotate ASK=1 TIME_SCALE=1.0`.

**Jog-spin fallback (added 2026-11-26 at the owner's request, from the Durak game's `DialReader`, the only hard input proven on the car).** `x15_keys.find_device` also finds a device by its evdev name when the udev link and the sysfs ids fail; `JOG_EXIT` (default `auto`) arms "spin the CCP jog 10 detents one way within 3 s = exit" whenever the key learning was not confirmed (safe mode), so the exit does not depend on the inferred key codes. While armed the guided script skips "Turn the JOG knob" and the strip says `BACK or spin JOG = exit`. Host-tested only (`test_x15.py` section `jogfb`); the emulator has no encoders device.

### 20.2 Tests (what ran)

- Host: `python3 tools/excursion15/test_x15.py` → `test_x15 PASS` (common, keys on pipes, guide, preflight, lint, hooks, view logic, live with the v2 capture and a faked `carrier`, make_sd). `py26_lint.py` green (13 files, `python2.7 -m py_compile` included). Existing suites still pass: `test_x14`, `test_cpchacha`, `x8_receiver.py selftest` (py3 and 2.7), `x6_carplay.py selftest` (py3 and 2.7; it needs `PYTHONPATH=tools/excursion2:carplay/hu` outside the card layout, as before).
- Emulator (instance 6, overlay `x15e2e`, `--simulate` card, guest Python 2.6.4): `tools/excursion15/emulator_e2e.sh` → `RESULT x15_e2e=OK`, 39 checks: E1 timeout end, no leftovers; E2 CCP Back (evdev 36 through `fake_micom.py`) → exit `key:ccp_back`, viewer window gone **0.88 s** after the press, `grab_buttons=ok` (EVIOCGRAB on the uinput device); E3 EXIT tapped through the web panel → exit `button`, nothing in `touch.txt`; E4 fake carrier 0 → `link=down` in ≤0.1 s, `forensics_1_*`, exit `link-lost`; a 2 s blip does not exit; E6 unattended guided run (TIME_SCALE 0.2) → safe mode, every step `timeout`, exit `guide-end`, every question `no-answer`, 130 s in all; E7 guided preflight with injected keys → learned 36/37/16/17/82, `strict 1`, no safe mode. Stretch E5 (`--reuse E5`, `RESULT x15_e2e=OK`, 9 checks): marker = UISM's `KEY P[l]` log line in `/log_data/log/log.log` (evdev 38 → keysym `l` = CCP Menu in the emulator's Xorg); with `KEYS_GRAB=0` the press reached UISM (1 line), with the grab on it did not (0 lines). In the emulator, so it says nothing yet about the car's `micom` driver.
- Not testable in the emulator: MIX (falls to the `x` rung), the role switch, iAP2, a real `ncm0`, the real key codes, the encoders device (this `base.img` has no `g80-jogd`).

### 20.3 Open car questions (the card measures them; nothing to note by hand)

1. Does the link still drop with MIX when the decoder was started before the role switch (H1)? `health.csv` carrier column, `forensics_*`, `dmesg_prewarm.txt`, `dmesg_new.txt`; after a `link-lost` under MIX the next run uses `xv` (`state/decoder_pref`).
2. The real `EV_KEY` codes (`key_events.txt`, `keymap_learned.txt`) and whether `EVIOCGRAB` works on the car's `micom` devices (`keys_status`) and really hides keys from UISM (H3; `answers.txt` `swallow`, `hmi_log_tail.txt`).
3. Is the strip visible over the MIX overlay, and does `MixVideoSink` scale into 1280×672 so the `y·720/672` mapping is right (H4; `answers.txt` `strip`, `picture`, `touch`, and the `tap_tl`/`tap_br` steps in `guide.txt`).
4. Do media buttons (uuid 2) reach the phone (`answers.txt` `seek`, `input.txt`), and how does each exit method bring the car's screen back (`answers.txt` `exit`, `exit_reasons.txt`)?
5. The micom `car_type` parameter read blocked in the emulator; on the car excursion 14 read it (its `01_system.txt`); the launcher now bounds it to 4 s either way.

### 20.4 Car run 2026-11-26 23:02: jog dial and hard keys (preliminary)

Results: `~/Downloads/NaU/x15_results_20261126/x15_20261126_230252/` (copied from the card, `diff -rq` clean). Files: `03_input.txt`, `preflight.txt`, `keymap_learned.txt`, `keys_status`, `keys_log.txt`, `key_events.txt`, `input.txt`, `answers.txt`. Run config: `JOG=none` (rotation was **not** forwarded to CarPlay), `KEYS_GRAB=1`, `EXIT_TEST=back`. The owner says they "didn't get to interact with the joystick much", so this is a small sample: 1 push, 1 tilt (probably), 13 rotation reports. The **[car]** rows below are measured; **[I]** rows are inferred.

| Fact | Evidence | Tag |
|---|---|---|
| Three MICOM evdev nodes: `event0` `LGE IVI MICOM Touchscreen` (001c:016e:0001), `event1` `LGE IVI MICOM Hard Keys` (…:0002, `EV_KEY`, key bits almost all set), `event2` `LGE IVI MICOM Dial Encoders` (…:0003, `EV_REL`). udev links `/dev/input/micom/{buttons,rotary_encoders,touchscreen}` | `03_input.txt`, `input.txt` | **[car]** |
| **`EVIOCGRAB` works on both `buttons` and `rotary_encoders`**, and ungrab works on exit | `keys_status` `grab_buttons=ok grab_enc=ok`; `keys_log.txt` 80.595/80.621 | **[car]** |
| **Jog push = `EV_KEY` 82 (`KEY_KP0`)**, press 150 ms. Under the grab the owner saw **no change on the car's own screen** (`swallow=no`). So with `EVIOCGRAB` the push no longer leaks to UISM (H3 holds for the push), unlike the Durak run without a grab (`games/gtkgamecontrols.md` §2) | `key_events.txt` 226.79/226.93, `answers.txt` | **[car]** |
| To the preflight prompt "Push the JOG knob down" the first code was **80 (`KEY_KP2`)**, not 82. 80 is the stock keypad-2 code = a **tilt down** of the CCP jog. So at least one tilt reaches the evdev node. The prompt text is ambiguous ("down" reads as tilt): the learned map stored `swallow 80`, and 82 was swallowed only because it is in the default swallow list | `preflight.txt` `k_push detected code=80 name=ccp_down after 1.7 s`; the session step with the same text got 82 | 80 seen **[car]**; "80 = tilt down" **[I]** |
| **Rotation = `EV_REL` code 1 (`REL_Y`) on `rotary_encoders`**, value ±1 per report and **±2 on a fast turn**. Reports come on a **60 ms grid** (237.82, 237.88, 237.94; 238.42 … 238.60). So the MICOM samples the encoder every 60 ms and sends the sum of detents in that tick: ≤ 16.7 reports/s. 13 reports, 16 detents, both signs | `key_events.txt` 229.06-239.50 | **[car]** |
| **Positive = clockwise.** Durak adds the raw value to the selected card (`games/durak/durak.py:460`); the owner confirms (2026-11-26) that turning moved the selection the right way on the car. Same as the emulator's `g80-jogd` | owner, from the Durak car runs | **[car]** (owner) |
| SEEK NEXT = 16 (`hu_seek_next`, press 260 ms), sent to the phone as media next (uuid 2); the owner had no music playing, so whether it acts is open | `keys_log.txt`, `input.txt`, `answers.txt seek=no-music-playing` | **[car]** |
| BACK = 36, HOME = 37, SEEK PREV = 17 learned in the preflight. BACK ended the session: key at 1795755917.924, receiver exit 0.74 s later, car screen back at once (`exit=yes`) | `preflight.txt`, `exit_reasons.txt`, `answers.txt` | **[car]** |

What this changes:

- **The jog can drive CarPlay.** CarPlay accepts a knob (HID knob: push, 4-way tilt, rotation; `inputDevices` in `/info`). With the grab, push, tilt and rotation are ours and do not reach UISM. Next card: `JOG=carplay` forwarding a knob HID report (to be built and emulator-tested), and guided steps for **each tilt direction**, so each code gets measured (the turn sign is known: positive = clockwise).
- **Preflight wording:** "Push the JOG knob down" was read as a tilt. Use "Press the JOG knob in" for 82, and separate "Tilt the JOG knob down/up/left/right" steps.
- **Games:** the "tilt dead" result (Durak, X keysyms) was the failed X keyboard grab. Read through evdev, a tilt arrives, and with `EVIOCGRAB` the push no longer leaks (`games/gtkgamecontrols.md` §2, §8). Caveat: a grab on `rotary_encoders` also takes rotation away from UISM until ungrab. That is right for a full-screen app, but the app must ungrab on every exit path.

### 20.5 Same run: touch and lag (preliminary; worked on next)

- **The strip was readable over the video** (owner, 2026-11-27: "yes, I could read it"; the questionnaire's `strip=no` was about the red EXIT box and is unreliable). So `MixVideoSink` keeps the picture inside its 1280×672 `WID` window, and the `y·720/672` touch map is right: **H4 holds**. The owner also navigated CarPlay to News: touch works.
- **"Bottom-right: nothing logged."** In the 16 s of the `tap_br` step, `touch.txt` has no touch at all, while the viewer counted **40 strip presses** (`view.txt` `'strip': 40`). The owner tapped the bottom-right of the *screen*, which is the strip's countdown box: no button there, so the presses were dropped and not logged. The fix is the wording ("the picture's corner"). The viewer does not log strip presses with coordinates; fix that.
- **Sluggishness, from `health.csv` and `ncm0.pcap`:** the phone sends up to ~60 frames/s in bursts (~4 MB/s; `/info` advertises `maxFPS 60`). The receiver's queue to the decoder reached **21 frames** (`max_queue`), so the picture lagged by up to ~0.4 s. One FIFO write blocked 2.36 s (`write_ms_max`). `load1` went from 0.98 to 1.97 on the 2-thread Atom during the session: the CPU was saturated. The phone answered a touch with new video in 1-300 ms (pcap: our HID send on the event port → the next data on the screen stream). So most of the lag is on our side. Python per-frame work (decrypt call, AVCC→Annex-B, queue, FIFO write) and `gst-launch -v` with `identity silent=false` printing every buffer both add to it.
- **Done in response (2026-11-26, docs/31 §11 addendum 2):** native C data plane `cpstream` (socket → decrypt → Annex-B → queue capped at 4 frames, then skip to the next key frame), `maxFPS` 30, native event-channel crypto, strip presses logged, clearer corner/jog texts and four tilt-measuring steps. Host-tested byte-identical to the Python path on this run's own capture. The card now starts with a choice of **[Run the test]** or **[Use CarPlay]** (normal use: no steps, no questions, no time limit, BACK leaves, only the first 10 min logged; docs/31 §11 addendum 3). Open car question it measures: **does the iPhone answer `forceKeyFrame`?** (`x15_native` `kf_probe answered|ignored`; until it answers, cpstream never drops frames).

### 20.6 Car day 2026-11-27 (16 runs): one perfect run, then the scid bug — root cause, proof, fixes

The card came back with 16 `x15_*` run folders (14:54–17:31). Owner summary: the first test
was great (video fine, screen responsive) but every later launch either showed no picture or a
starved one ("last image was X seconds ago"), with the screen "flashing the viewer (without
video) and the bar at the bottom". No phone reboot (not needed — the failure is fully ours).

**Run-by-run outcome (SUMMARY/facts + keys.txt):**

| run | mode | decoder | scid sign | video | end |
|---|---|---|---|---|---|
| 14:54 | trial | mix | + | **2,432 frames ≈29 fps, 90 s** | EXIT button (guide) |
| 14:58 | normal | mix | − | 0 frames, 212 BAD | **link-lost @20 s** |
| 15:00 | normal | xv | + | 7 frames/40 s, load1→5.3 | overlapped by 15:00:38 run |
| 15:01, 15:05 | normal | xv | − | 0 frames | BACK |
| 16:46 | normal | xv | + | 226 frames, written 72 | BACK @17 s |
| 16:47 | trial | xv | + | 294 frames, written 60 | BACK @18 s |
| 16:48 | normal | xv | — | none | "phone lost in prewarm" (overlap, below) |
| 16:50 | trial | xv | − | 0, 2,213 BAD | **link-lost @88 s** |
| 16:54 | normal | xv | + | 1,448 frames, written 328 | BACK @58 s |
| 17:26 | normal | xv | − | 0, 1,104 BAD | BACK @44 s |
| 17:28 | normal | xv | — | none | half-copied /tmp (overlap, below) |
| 17:31 | trial | xv | − | 0, 4,044 BAD | **link-lost @148 s** |

**Root cause — the scid sign (findings.md F18).** `streamConnectionID` is a random **u64**
the phone writes as an 8-byte two's-complement int; `bplist.py` (`>q`) hands us a **negative**
number for the ~50% of sessions with the top bit set, and `stream_keys()` put the minus sign
into the HKDF salt → wrong key → every frame AEAD-fails. Proven offline from the card's own
`--save` captures: the 14:58 stream decrypts **79/79** with the u64-masked salt, **0** with the
signed one (same for 16:50 and 17:31); in the good run itself, the negative-scid audio stream
failed 0/1,188 while both positive-scid ones decrypted 100%. Correlation across all 13 sessions
with a stream: perfect. All three link-lost exits are negative-scid runs — the phone tears the
USB link down when its stream goes nowhere (the `[pch_udc] suspend detect` + reconfig in
`forensics_1_link_carrier0.txt`); positive-scid runs never lost the link.

**The xv cascade.** The 14:58 link-lost (a scid failure) tripped the H1 auto-downgrade
(`state/decoder_pref=sw`), so every later run used the **software decoder, which cannot work
on the head unit**: `ffdec_h264` 1280×720 saturates the 2-thread Atom (load1 3.2→5.3, one FIFO
write 522 ms, queue resyncs/drops: 226 frames → 72 written etc.), and the xv sink window is
created **1280×720**, covering the 48-px exit strip while our popup re-raises itself every
250 ms — the owner's "flashing". Fixes: no auto-downgrade (manual, logged), no fallback from
MIX on the car (a failed MIX exits `no-decoder`; strip and BACK keep working; the emulator
guest, marked by `/etc/g80emu-shim`, keeps the mix→xv→x ladder — it has no MSVDX, SHIMS.md
R1/R6, and every e2e scenario lands on `x`), `make_sd.sh` clears a stale `decoder_pref`.

**H1 (prewarm) verdict: stands, twice proven.** Both prewarmed MIX runs kept the link up for
their whole session (79 s yesterday, 90 s today). The 16:48 "PREWARM: the iPhone left the bus"
was contamination: that run started 25 s before the previous run's role switch flipped the
front port to device mode (dmesg: `DEVICE MODE TEST START! ML7213 front USB mode: Device`) —
a concurrent-run artifact, not MSVDX.

**Overlapping runs (4 of 16).** Nothing stopped a second Update while a run lived: 15:00:38
started inside 15:00:06's session (two viewers, two receivers, CPU melted, the viewer even
adopted the next run's `x15_ask.py` window as a "sink window" and moved it to +0+0); 16:48:19
inside 16:47:44's session (false phone-lost); 17:28:49 during 17:26:41's 25 s finish screen —
the old run's `rm -rf /tmp/g80x15` landed **mid-copy** of the new run (x15_osd.py and
x15_live.py present, x15_ask.py/x15_keys.py/objects missing → a garbage session with no keys,
no prewarm, no cert; the `cp` errors were `2>/dev/null`'d); 17:29:27 during 17:28:49's finish.
Fixes: a `/tmp/g80x15.pid` one-run-at-a-time guard (waits ≤40 s for the previous run, then
tells the owner to press BACK), `$T` wiped only after the previous run is gone, and the copy
is verified with a loud on-screen "Card error" instead of silence.

**Jog "leak-through" (owner, unsure): unmeasured, bounded.** Every real session held both
grabs (`grab_buttons=ok grab_enc=ok`, key_events show tilts/push/seek/rotation arriving). The
plausible leak paths are (a) outside session windows — grabs are session-scoped, so rotation
during the ask/preflight/questionnaire/finish screens reaches UISM (but CarPlay is over then;
the car reacting to its own knob is normal), (b) the two broken overlap
runs (no keys process at all — now prevented by the one-run pid guard), or (c) below Linux input
(MICOM-side volume that no `EVIOCGRAB` can stop). The second card measures (c) directly
(docs/31 Addendum 5): the `jog_turn` step runs with the grabs held, whole-screen grabs and the
HMI-log window are taken around it, and the "did the volume bar show?" question follows. Only (c) would
be unfixable by us — and then the right move is `JOG=swipe` so the knob at least drives
CarPlay.

**What was proven good and stays:** MIX + prewarm + the native C data plane at 30 fps
(decrypt avg 2.5 ms, `write_ms_max` 42.5 ms, 4 drops in 90 s); touch mapping; the guide; both
exit paths; the questionnaire. The card flow itself worked every time it was not overlapped.
