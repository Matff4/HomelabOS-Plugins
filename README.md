# HomelabOS-Plugins

Official plugin catalog and packages for [HomelabOS](https://github.com/Matff4/HomelabOS).

HomelabOS kiosks fetch [`index.json`](index.json) from this repository and install plugins from the tarball URLs listed there.

See the [operator guide for the monitoring plugins](https://github.com/Matff4/HomelabOS/blob/master/docs/OPERATIONS.md#plugin-directory) and the [direct PVE and optional Agents guide](https://github.com/Matff4/HomelabOS/blob/master/docs/PVE.md).

**[vPro-KVM pilot](https://github.com/Matff4/HomelabOS/blob/master/docs/VPRO_PILOT.md)** is a web-only integration. The marketplace package enables the separately installed HTTPS gateway through a local activation check. It creates no LCD components. Install the private MeshCentral service and gateway as an administrator before using the package. Host credentials and accounts belong to MeshCentral.

## Layout

The [direct AMT pilot](https://github.com/Matff4/HomelabOS/blob/master/docs/DIRECT_AMT.md) is a separate package from vPro-KVM. It requires the core 1.7 gateway and pre-provisioned, pinned host credentials. PVE 2.2 adds opt-in local controls for individual guests and snapshot backups. The PVE and QDevice web pages include configuration instructions.

On core 1.6+ with the [HTTPS management portal](https://github.com/Matff4/HomelabOS/blob/master/docs/PORTAL.md), enabled plugins with a `web` declaration appear at the management root after sign-in. Proxmox VE 2.1 adds connection setup. QDevice 1.0 adds two-node witness monitoring and pairing instructions. It requires the separate QNetd service and read-only socket on the Pi. Removing QDevice leaves the witness running.

```
HomelabOS-Plugins/
├── index.json              # Store catalog (committed to git)
├── plugins/                # Plugin source trees
│   ├── uptime/
│   ├── gpio-core/
│   ├── cpu-fan/
│   ├── database-core/
│   ├── smart-pdu/
│   ├── agents/
│   ├── pve/
│   └── vpro-kvm/
├── releases/               # Versioned .tar.gz packages (committed for v0.1)
└── scripts/
    └── build-release.py    # Pack plugins → releases/
```

## Adding a plugin

1. Create `plugins/<id>/` with `manifest.json`, widget HTML, optional `main.py` backend.
2. Run `python scripts/build-release.py` (or `python scripts/build-release.py uptime`).
   This builds `releases/<id>-<version>.tar.gz` and updates that plugin’s `version` + `tarball_url` in `index.json`.
3. Commit `plugins/`, `releases/`, and `index.json`, then push to `master`.

See HomelabOS [PLUGIN_AUTHOR.md](https://github.com/Matff4/HomelabOS/blob/master/docs/PLUGIN_AUTHOR.md) for manifest and SDK details.

## Build a release tarball

```bash
python scripts/build-release.py
```

Output: `releases/<plugin-id>-<version>.tar.gz` (manifest at archive root).

## Catalog URL (HomelabOS default)

```
https://raw.githubusercontent.com/Matff4/HomelabOS-Plugins/master/index.json
```

After pushing, verify on a Pi: **Plugin store** (taskbar) → Browse → Install.

The store activates installed plugins immediately. To refresh the offline catalog, run `python scripts/sync-marketplace.py` from the adjacent HomelabOS checkout.

## Plugins

[SmartPDU and database setup](https://github.com/Matff4/HomelabOS/blob/master/docs/SMART_PDU.md) covers the serial interface, storage and controller requirements. The optional cycle shortcut cuts power to the entire rack for 20 seconds.


| Id | Name | Description |
|----|------|-------------|
| `uptime` | Uptime | Host uptime from live system stats |
| `gpio-core` | GPIO Core | Shared pin ownership and scoped GPIO devices on HomelabOS 1.1+ |
| `cpu-fan` | CPU Fan | Pi 4 PWM0 on BCM 18, tach on BCM 15, requires GPIO Core and board setup |
| `database-core` | Database Core | Persistent SQLite transaction service per plugin on HomelabOS 1.2+ |
| `smart-pdu` | SmartPDU | Live USB metering, history and confirmed controller-timed power cycle. Requires Database Core |
| `dhcp` | DHCP Server | Fullscreen wired DHCPv4 settings and active leases. Install the [Pi helper](https://github.com/Matff4/HomelabOS/blob/master/docs/DHCP.md) before use. Stop DHCP before removing the controls. |
