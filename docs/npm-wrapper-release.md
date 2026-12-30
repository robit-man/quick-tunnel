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
