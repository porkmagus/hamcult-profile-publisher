# HamCult Profile Publisher 0.1.0 — Enhanced candidate

Independent Arcane Compose project, based on the v6.1 publisher and configurable-path patch. Initial target is the running Indifferent Broccoli Enhanced server. No browser extension changes. The Legacy profile is opt-in via PROFILE_ID=conan-legacy and requires the Broccoli-compatible mod layout. Enhanced remains the default and retains schema 1.

## Confirmed initial target

- Docker container: `conan-exiles-enhanced`
- Host mod directory: `/var/lib/docker/volumes/arcane-data/_data/projects/conanenhanced/server-files/ConanSandbox/Mods`
- Container query: published UDP 27015 on `192.168.6.10`
- FTPS: `ftp.hamcult.com:21`, explicit TLS with certificate verification, passive mode
- Production profile: `https://conan.hamcult.com/mods-profile.json`
- First deployment deliberately uses `publisher-test.json` so the existing extension profile is not modified.

## Build and release

Create an empty `porkmagus/hamcult-profile-publisher` GitHub repository (not created by this package), copy these files into its root, then commit and push. Tag `v0.1.0` to run the included GHCR workflow and produce `ghcr.io/porkmagus/hamcult-profile-publisher:0.1.0` for Linux AMD64. If the package is private, configure registry authentication in Arcane. No release has been published yet. Inspect/review code before granting the observer Docker socket access.

Alternatively build locally on HamCult after extracting the ZIP:

```sh
cd hamcult-profile-publisher
sudo docker build -t hamcult-profile-publisher:0.1.0 .
```

Set `PUBLISHER_IMAGE=hamcult-profile-publisher:0.1.0` in Arcane if using this local build. Do not request an image pull for the local-only tag.

## Deployment in Arcane

Create a separate project called `hamcult-profile-publisher` on HamCult and paste `compose.yaml`. Set `FTPS_PASSWORD` in the project's environment (not in Git). Defaults match the supplied container inspection. Adjust `FTPS_USERNAME` if the verified FTP login differs. The publisher also supports a mounted password file through `FTPS_PASSWORD_FILE` in code; the supplied template uses environment injection for simplicity. Docker administrators can inspect container environment values; do not share raw `docker inspect` output. If using a local `.env`, protect it with chmod 600 and use single-quoted values for literal `$` characters. Never commit it.

The source path must exist and the mods must be readable to UID 1000 inside the publisher. Do not recursively chmod the game installation; review ownership and permissions if denied. `create_host_path: false` prevents silently creating the wrong source directory. The publisher starts with a short root bootstrap limited to CHOWN, FOWNER, SETGID and SETUID, then permanently runs the publication process as UID/GID 1000 with no effective or permitted capabilities. Its game mod mount is read-only; it has no raw Docker socket or published ports. The observer has a raw Docker socket, effectively host-equivalent access even though mounted read-only. Its fixed-target API returns only startup state, configured mod IDs and query port; it has no published ports and is attached to a private internal network. This is a trusted, small companion service, not a security boundary against a compromised observer. Both services use the same image. No general Docker API proxy is exposed. Keep the observer isolated and audit the image before deployment.

If UFW prevents the publisher from accessing the host's published query port, diagnose the Docker-to-host route and use a narrowly scoped rule or a dedicated shared game network; do not expose more WAN ports. No GPU is needed.

## Fresh deploys and redeploys

Use the current Compose template, not just a newly pulled image. Only observer and publisher are required. The publisher startup command opens the dedicated /state directory without following a symlink, restores ownership to UID/GID 1000 and mode 0755, clears supplementary groups, drops all real/effective/saved root IDs, and execs the normal publisher process. The bootstrap does not delete or rewrite existing publication JSON or change game files. The container uses no-new-privileges. The observer health check verifies its snapshot endpoint; Compose waits for a healthy observer. Every publisher start, including a publisher-only restart, repeats the state repair. No Conan server restart is required.

When migrating from the three-service version, redeploy with orphan removal enabled. If Arcane leaves the obsolete stopped initializer behind, remove only that old container (for the Enhanced project: `sudo docker rm hamcult-profile-publisher-state-init-1`). Do not delete the state volume or remove the project. Arcane should then show only two running services.

Docker's configured startup user is now root; a plain docker exec therefore defaults to root. For publication permission diagnostics use `docker compose exec --user 1000:1000 publisher ...`, and inspect /proc/1/status to verify the real publisher process, not the diagnostic exec user. The Compose bootstrap is compatible with the existing publisher image; no new image is needed to remove the initializer.

Retain the existing project's name, state volume, FTPS credentials, real game container, mod mount and production URL when updating. Do not remove volumes. Existing Enhanced production projects must explicitly retain `FTPS_REMOTE_FILE=mods-profile.json` and `PUBLIC_PROFILE_URL=https://conan.hamcult.com/mods-profile.json`. The generic template deliberately keeps nonproduction defaults for new installations. Legacy must use a separate project and its own matching destination.

Publication failures now name the failing stage (state write, observer snapshot, mod capture, FTPS upload or HTTPS verification) and include safe error codes without printing credentials or raw network exceptions.

## Acceptance

1. Confirm the actual modlist exists and matches the configured MODS order. Keep only one publisher instance for each remote filename.
2. Deploy with defaults `FTPS_REMOTE_FILE=publisher-test.json`, `PUBLIC_PROFILE_URL=https://conan.hamcult.com/publisher-test.json`. The game must be healthy, at least 180 seconds old, and answer A2S_INFO.
3. Inspect Arcane logs for `Published 46 verified mods for this startup` (or current count). Fetch the test JSON and confirm `schema=1`, `appId=440900`, exact mod ID order, and PAK/companion SHA-256 hashes. State is written only after the remote HTTPS bytes match the upload. If publication fails, check connectivity, query, permissions, and hosting logs. Temporary files may remain after interrupted uploads. The last published profile is not deleted before renaming the new file.
4. Restart only the publisher and verify the same startup is skipped. A fresh game startup should cause a fresh publication. No game restart is required for the first test. This is a functional smoke test, not a soak test.
5. After confirming the test profile, set `FTPS_REMOTE_FILE=mods-profile.json` and `PUBLIC_PROFILE_URL=https://conan.hamcult.com/mods-profile.json`, redeploy publisher only. Destination changes invalidate the saved publication scope. Disable any former Contabo publisher that could overwrite the same destination. Verify existing extension sync.
6. Prefer a directory-restricted FTPS account for production. The filename validation only limits this program, not what stolen FTP credentials can modify. If restricting to a separate directory, use hosting-side URL mapping to preserve the public profile URL and test it before cutover.

## Future custom image

Change `CONAN_MODS_HOST_PATH`, `CONAN_CONTAINER`, `QUERY_ADDRESS` and if needed `GAME_MODS_ENV`, `GAME_QUERY_ENV`, or `HAMCULT_MODLIST_PATH`. The adapter currently expects `*WORKSHOP_ID\\Name.pak` entries, one PAK per ID in Workshop ID subdirectories, and comma-separated configured IDs; an incompatible layout requires adapter work. A separate modlist outside the mounted tree requires an additional read-only mount. Multiple simultaneous servers can use separate project instances and distinct profile filenames; this version is not a multi-server daemon.

## Tests and limitations

`python -m unittest discover -s tests -v` passes 15 tests (8 inherited, 7 new), including publication retry, startup identity, sanitization and curl command construction. YAML syntax parsed. No Docker daemon, live Conan, FTPS account, registry publishing, or end-to-end network tests were available in the build environment. FTPS and HTTPS behavior must be verified on HamCult. The user's manual FTPS upload and public SHA-256 verification were successful. This is an integration candidate, not a production-validated release. The final rename publishes a snapshot verified immediately before upload; a restart during the network transfer itself cannot be excluded. A failed HTTPS verification triggers a retry but cannot undo an already completed rename.

## Legacy profile (HamCult Sync 7.0)

Create a separate Arcane project (e.g. `hamcult-profile-publisher-legacy`) using the same Compose and a separate state volume. Set `PROFILE_ID=conan-legacy`, `CONAN_CONTAINER` to the actual Legacy container name, `CONAN_MODS_HOST_PATH` to its real `server-files/ConanSandbox/Mods` directory, and `QUERY_ADDRESS` to its actual published query endpoint. Do not guess the ports or mount source. `GAME_MODS_ENV=MODS` is the new runtime contract; use `MOD_IDS` only if the source layout also satisfies the contract. This publisher does not infer a game's edition from app 440900; the operator must point it at the correct verified Legacy instance. Never reuse the Enhanced publisher state volume or remote filename. First publish to `publisher-legacy-test.json` with the corresponding HTTPS URL, inspect the exact ordered IDs and fingerprints, then change both remote filename and URL to `mods-profile-legacy.json` and `https://conan.hamcult.com/mods-profile-legacy.json`. The production extension has these fixed endpoints. Legacy emits schema 2 with `game=conan-exiles`, `edition=legacy`, `profileId=conan-legacy`, `adapter=conan-workshop`. Only an explicitly empty MODS plus an existing empty modlist qualifies for a vanilla snapshot. A missing file or MODS variable is rejected. Same single-PAK restriction applies. No live Legacy publication or Windows client join has been validated yet.
