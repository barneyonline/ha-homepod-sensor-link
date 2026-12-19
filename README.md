<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/readme-banner-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/readme-banner-light.png">
  <img src="docs/images/readme-banner-light.png" alt="HomePod Sensor Link — Temperature and humidity for Home Assistant, illustrated with a midnight HomePod linked to external sensor tiles" width="1200">
</picture>

<p align="center">
  <a href="https://github.com/barneyonline/ha-homepod-sensor-link/releases/latest"><img src="https://img.shields.io/github/v/release/barneyonline/ha-homepod-sensor-link" alt="Latest release"></a>
  <a href="https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Known-Limitations"><img src="https://img.shields.io/badge/status-active-brightgreen" alt="Active"></a>
  <a href="https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Getting-Started"><img src="https://img.shields.io/badge/Home_Assistant-2026.12%2B-41BDF5?logo=homeassistant&amp;logoColor=white" alt="Home Assistant 2026.12 or newer"></a>
  <a href="#get-started"><img src="https://img.shields.io/badge/install-HA_Marketplace-41BDF5" alt="Install through Home Assistant Marketplace"></a>
</p>

<p align="center">Monitor temperature and humidity. Keep your HomePod sensor connection healthy.</p>

<p align="center">
  <a href="#get-started">Install</a> ·
  <a href="#key-features">Features</a> ·
  <a href="#at-a-glance">Screenshots</a> ·
  <a href="https://github.com/barneyonline/ha-homepod-sensor-link/wiki">Documentation</a> ·
  <a href="https://github.com/barneyonline/ha-homepod-sensor-link/blob/main/CONTRIBUTING.md">Contribute</a>
</p>

> [!IMPORTANT]
> HomePod Sensor Link is an independent community project with no affiliation to Apple. Review the [known limitations](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Known-Limitations) before installing.

## Key features

- **Local climate sensors.** Read temperature and humidity from selected HomePods in Home Assistant.
- **AirPlay names.** Use names that uniquely match a HomePod and preserve names you set manually.
- **Guided setup.** Discover HomePods and import authorised controller credentials for dedicated sensor connections.
- **Connection monitoring.** Check authentication, sensor freshness and administrator access, with diagnostics for troubleshooting.
- **Optional pairing recovery.** Uses verified administrator credentials to restore the HomePod’s sensor pairing after repeated authentication failures.

## At a glance

Temperature, humidity and sensor connection health, alongside options to add, import and manage HomePods.

<!-- Inline images wrap onto separate rows on narrow screens. Keep their natural proportions. -->
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/homepod-sensors-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/homepod-sensors-light.png">
    <img src="docs/images/homepod-sensors-light.png" alt="HomePod sensors: humidity, temperature and a Healthy sensor access diagnostic" width="320" align="top">
  </picture>
  &nbsp;
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/homepod-management-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/homepod-management-light.png">
    <img src="docs/images/homepod-management-light.png" alt="HomePod Sensor Link configuration: add or import devices, import a pairing export to find missing devices, and manage existing devices" width="440" align="top">
  </picture>
</p>

## Get started

<!-- ha-marketplace:exclude-start -->
[![Open HomePod Sensor Link in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=barneyonline&repository=ha-homepod-sensor-link&category=integration)

1. Prepare your controller credentials using the [credential extraction guide](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Credential-Extraction). For irestore, [reduce the export locally](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Troubleshooting-and-Support#reduce-an-irestore-export) before pasting. The development version of the reducer offers optional `--validate` checks for new devices.
2. Install **HomePod Sensor Link** from **Settings → Marketplace**. Restart Home Assistant if prompted.
3. Continue setup or open **Settings → Devices & services → Add integration → HomePod Sensor Link**. Import your CSV or JSON export, or enter the credentials manually.
<!-- ha-marketplace:exclude-end -->

Requires **Home Assistant 2026.12.0+** (Python **3.14+**).

See the [setup guide](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Getting-Started), [integration guide](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Using-the-Integration), [automation examples](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Automation-Examples) and [troubleshooting guide](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Troubleshooting-and-Support).

Credential import requires a local HA administrator. Never share controller keys, exports or HA storage in issues. [Security guidance](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Security).

<details>
<summary>Setup, recovery and removal</summary>

- **Find a missing HomePod.** Choose **Search again** to retry with your current credentials, or **Import pairing export** to try an updated CSV or JSON export. A HomePod can appear in AirPlay before its sensor service is discoverable.
- **Connect sensors.** HomePod Sensor Link creates a dedicated HomeKit User pairing for sensor access, separate from any native HomeKit connection.
- **Manage recovery.** Open **Reconfigure → Manage existing devices** to enable or disable recovery for each HomePod. Recovery requires verified administrator credentials and repeated authentication failures.
- **Remove a HomePod.** Use the same menu and confirm removal. This clears the integration’s saved credentials and recovery history. Revoking a pairing on the HomePod is a separate action.

</details>

[![Checks](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-homepod-sensor-link/validate.yml?branch=main&label=checks)](https://github.com/barneyonline/ha-homepod-sensor-link/actions/workflows/validate.yml)
[![HACS validation](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-homepod-sensor-link/hacs.yml?branch=main&label=HACS)](https://github.com/barneyonline/ha-homepod-sensor-link/actions/workflows/hacs.yml)
[![Hassfest](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-homepod-sensor-link/hassfest.yml?branch=main&label=hassfest)](https://github.com/barneyonline/ha-homepod-sensor-link/actions/workflows/hassfest.yml)
[![Spelling and workflows](https://img.shields.io/github/actions/workflow/status/barneyonline/ha-homepod-sensor-link/codespell.yml?branch=main&label=spelling%20%26%20workflows)](https://github.com/barneyonline/ha-homepod-sensor-link/actions/workflows/codespell.yml)
[![Codecov — Python integration](https://codecov.io/gh/barneyonline/ha-homepod-sensor-link/branch/main/graph/badge.svg)](https://app.codecov.io/gh/barneyonline/ha-homepod-sensor-link)
[![Quality target](https://img.shields.io/badge/quality_target-Platinum-blue)](https://github.com/barneyonline/ha-homepod-sensor-link/blob/main/CONTRIBUTING.md#quality-checks)
[![Stars](https://img.shields.io/github/stars/barneyonline/ha-homepod-sensor-link)](https://github.com/barneyonline/ha-homepod-sensor-link/stargazers)
[![License](https://img.shields.io/github/license/barneyonline/ha-homepod-sensor-link)](LICENSE)
[![Open Issues](https://img.shields.io/github/issues/barneyonline/ha-homepod-sensor-link)](https://github.com/barneyonline/ha-homepod-sensor-link/issues)
