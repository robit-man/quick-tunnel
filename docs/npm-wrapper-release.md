# npm wrapper release verification

The package version and native installer version are independent. `package.json` sets the native tag with `installerVersion`. The wrapper verifies the size and SHA-256 of the exact asset before invoking the platform installer.

After the approved native release is available, obtain its assets and `SHA256SUMS` from the release for the qualified commit. Run the metadata tool on that download directory.

```sh
python3 packaging/npm-installer-metadata.py /path/to/verified-release > /tmp/quick-tunnel-installers.json
```

The tool verifies every listed file, including compatibility aliases. Its output includes only the five canonical npm installer names. Review the output before placing it in `npm/installers.json` and setting the selected package and native versions in `package.json`.

```sh
python3 packaging/npm-installer-metadata.py /path/to/verified-release --check npm/installers.json
node --test tests/npm-installer.test.mjs
npm pack --dry-run
```

The mocked downloads verify acceptance of the expected bytes and rejection of size and digest mismatches before a native installer can run. Stage the reviewed tarball under the canary dist-tag once the native and browser acceptance gates pass.

The installer workflow accepts a nonempty `candidate_version` when dispatched against a reviewed branch. It runs the same native build and test matrix and checks the candidate artifacts and uploads their checksum manifest and npm metadata. GitHub release publication is reserved for the tag-triggered workflow with an empty candidate version.

## Rehearse the native Debian update

`tests/package-auto-update-live.py` exercises the updater installed by the current public Debian package with a local fixture feed. In an isolated Linux AMD64 Docker container, install the verified v2.12.24 Debian installer and create a disposable, non-root user. Mount the new AMD64 candidate and run the fixture inside that container.

```sh
python3 tests/package-auto-update-live.py /fixtures/quick-tunnel-amd64.deb 2.13.0 fixture
```

The updater checks the candidate size, SHA-256, version, package name and architecture before apt installs it. The fixture verifies that an existing QTTY process survives, appears in the candidate's inventory, and the gateway can advertise agent inventory. This exercises the packaged updater without promoting a public native tag.

The Debian and Ubuntu package timer selects the latest stable GitHub native release for its architecture. The timer respects the machine owner's existing enablement setting. The npm wrapper selects the native version for new installs.
