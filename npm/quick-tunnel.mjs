#!/usr/bin/env node

import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { createWriteStream, existsSync, readFileSync } from "node:fs";
import { chmod, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";

const { name: packageName, version, installerVersion = version } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
const installers = JSON.parse(readFileSync(new URL("installers.json", import.meta.url), "utf8"));
const releases = "https://github.com/robit-man/quick-tunnel/releases";

function selectInstaller() {
  const platform = {
    linux: ["quick-tunnel", "deb"],
    darwin: ["quick-tunnel-macos", "pkg"],
    win32: ["quick-tunnel-windows", "exe"],
  }[process.platform];
  const architecture = { x64: "amd64", arm64: "arm64" }[process.arch];
  const name = platform && `${platform[0]}-${architecture}.${platform[1]}`;
  if (!name || !Object.hasOwn(installers, name)) {
    throw new Error(`There is no installer for ${process.platform}/${process.arch}. See ${releases}/tag/v${installerVersion}.`);
  }
  if (process.platform === "linux") {
    if (!existsSync("/usr/bin/apt")) {
      throw new Error("The npm installer requires apt on Linux. See the Linux setup instructions on GitHub.");
    }
    if (process.getuid() !== 0 && !existsSync("/usr/bin/sudo")) {
      throw new Error("Run the installer as root or install sudo.");
    }
  }
  return name;
}

async function downloadInstaller(name, destination) {
  const { size, sha256 } = installers[name];
  const response = await fetch(`${releases}/download/v${installerVersion}/${name}`, {
    signal: AbortSignal.timeout(10 * 60 * 1000),
  });
  if (!response.ok || !response.body) {
    throw new Error(`Downloading ${name} returned HTTP ${response.status}.`);
  }
  const hash = createHash("sha256");
  let bytes = 0;
  await pipeline(
    Readable.fromWeb(response.body),
    async function* (source) {
      for await (const chunk of source) {
        bytes += chunk.length;
        if (bytes > size) throw new Error(`The download exceeds the expected size for ${name}.`);
        hash.update(chunk);
        yield chunk;
      }
    },
    createWriteStream(destination, { flags: "wx", mode: 0o600 }),
  );
  if (bytes !== size || hash.digest("hex") !== sha256) {
    throw new Error(`The download failed SHA-256 verification for ${name}.`);
  }
}

async function install() {
  const name = selectInstaller();
  const directory = await mkdtemp(join(tmpdir(), "quick-tunnel-"));
  const path = join(directory, name);
  try {
    console.log(`Downloading Quick Tunnel v${installerVersion} for ${process.platform}/${process.arch}…`);
    await downloadInstaller(name, path);

    let command = path;
    let args = [];
    if (process.platform === "darwin") {
      command = "/usr/bin/open";
      args = ["-W", "-a", "Installer", path];
    } else if (process.platform === "linux") {
      // apt's _apt user needs read access to the verified package.
      await chmod(path, 0o644);
      await chmod(directory, 0o755);
      command = "/usr/bin/apt";
      args = ["install", path];
      if (process.getuid() !== 0) {
        args = ["--", command, ...args];
        command = "/usr/bin/sudo";
      }
    }
    console.log("Installer verified. Opening the system installer…");
    const result = spawnSync(command, args, { stdio: "inherit" });
    if (result.error) throw result.error;
    if (result.signal) throw new Error(`The installer stopped on ${result.signal}.`);
    return result.status;
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
}

const args = process.argv.slice(2);
if (args.length === 1 && ["--version", "-v"].includes(args[0])) {
  console.log(version);
} else if (args.length === 0 || (args.length === 1 && ["--help", "-h"].includes(args[0]))) {
  console.log(`Install Quick Tunnel with npx --yes ${packageName} install`);
  console.log("Supports Debian and Ubuntu, macOS, and Windows.");
} else if (args.length === 1 && args[0] === "install") {
  try {
    process.exitCode = await install();
  } catch (error) {
    console.error(`Quick Tunnel: ${error.message}`);
    process.exitCode = 1;
  }
} else {
  console.error("Usage: quick-tunnel install | --help | --version");
  process.exitCode = 2;
}
