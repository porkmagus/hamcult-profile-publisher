# HamCult Profile Publisher

Publish verified Conan Workshop profiles automatically from a selected game container. One independent two-service Compose project per game instance. No shell, host paths, manually configured query ports, or changes to the game Compose are needed for standard HamCult images.

## Arcane deployment

1. Deploy your Conan game container on the same Docker host. Copy its actual name from Arcane's Containers list.
2. Create a separate publisher project (e.g. `hamcult-profile-publisher` or `hamcult-profile-publisher-legacy`). Paste the root [compose.yaml](compose.yaml) and [.env.example](.env.example) into Arcane.
3. Set `CONAN_CONTAINER`, `PROFILE_ID`, the FTPS credentials, and the matching test filename/HTTPS URL. Deploy after the new publisher image has been published.
4. Wait for stable game readiness and a verified publication. Check the test JSON's ordered Workshop IDs and hashes before changing to the production endpoints below.

For a migration, retain the existing publisher project name, state volume, credentials and exact production destination. Update the **Compose and environment together** and pull the new image. Remove obsolete `CONAN_MODS_HOST_PATH` and `HAMCULT_MODLIST_PATH` values. The old Compose remains supported by the new image's local capture mode; the new Compose requires the new image. Do not delete the game project or its data.

| Edition | PROFILE_ID | Test filename | Production filename |
|---|---|---|---|
| Enhanced | conan-enhanced | publisher-test.json | mods-profile.json |
| Legacy | conan-legacy | publisher-legacy-test.json | mods-profile-legacy.json |

Public URLs use `https://conan.hamcult.com/` followed by the matching filename. Never point two publishers at the same remote filename. Enhanced retains schema 1; Legacy retains schema 2.

## Automatic discovery

The host-trusted observer reads the selected container's mod files through Docker's GET/HEAD archive API, using only fixed internal paths under `/home/steam/server-files/ConanSandbox/Mods`. No inherited mounts, host filesystem mount, temporary helper container, or Docker exec is required. Compose versions have been observed to discard the read-only suffix for external-container `volumes_from`, so that mechanism is deliberately not used. The observer still has a Docker socket, which is host-equivalent access even when mounted read-only. The observer exposes only sanitized metadata, fingerprints, and validation results, never file contents or arbitrary paths. It hashes content while streaming, then independently rehashes it before upload (once per new game startup). This costs an extra read of the mod files but catches changes even if timestamps are preserved; no full file copies are stored.

The publisher has no game volume or Docker socket. It gets the target's configured `SERVER_NAME` and published IPv4 UDP query port from the observer. Wildcard port mappings use Docker's host gateway; explicit non-loopback IPv4 bindings use their actual address. No guessing a LAN IP. The publisher still requires a valid A2S_INFO reply. Optional `QUERY_ADDRESS` and `SERVER_NAME` overrides are available for unusual networking or naming. IPv6-only and host-loopback-only mappings are not automatically reachable from the publisher. Firewall policy may require an override or narrowly scoped rule.

The selected game must run on the same Docker host. The observer resolves it by name on each snapshot and checks its actual container ID, startup time and server-files mount before and after capture and validation. Recreating or relocating the game does not require changing the publisher's mount configuration.

The publisher checks the game is healthy and has been running for at least 180 seconds by default, captures the configured modlist in its exact order, checks startup identity and file signatures again, uploads through explicit FTPS with certificate verification, verifies the public HTTPS bytes and only then saves publication state. Legacy can publish an explicitly empty MODS list even when the game removes its stale modlist file. A missing MODS variable is not a vanilla snapshot.

## Configuration

Required: target container name, profile ID, FTPS password, remote filename and matching HTTPS URL. FTPS host, port and username default to the HamCult settings in the example. Optional: image, server name, query override, minimum uptime, polling interval, and advanced environment-key overrides (`GAME_MODS_ENV`, `GAME_QUERY_ENV`).

Do not commit real credentials. The publisher retains its dedicated state volume, short state-permission bootstrap, non-root UID/GID 1000 runtime and no effective capabilities. Docker administrators can inspect container environments. No production endpoint should be overwritten during tests.

## Compatibility and verification

The existing local-capture Compose remains supported by the image for migrations and unusual layouts. It requires its explicit read-only mod mount and query override. Automatic mode supports the standard HamCult/IndifferentBroccoli server-files layout, one PAK per Workshop ID and optional .ucas/.utoc companions. No arbitrary file paths are accepted by the observer API.

Pull requests run unit tests and a disposable Docker Compose smoke test. Live Arcane deployments and FTPS/HTTPS publication must still be verified before declaring a new release production-ready. Main publishes the latest image via GitHub Actions; review CI before merging.
