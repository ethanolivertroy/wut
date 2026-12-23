'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const REPOSITORY = 'ethanolivertroy/wut';
const VERSION = require('../package.json').version;
const DOWNLOAD_TIMEOUT_MS = 60_000;
const MAX_ARCHIVE_BYTES = 32 * 1024 * 1024;
const MAX_CHECKSUM_BYTES = 4096;

const INSTALL_HINT =
  `install the standalone binary instead:\n` +
  `       curl -fsSL https://raw.githubusercontent.com/${REPOSITORY}/main/install.sh | sh`;

const COMPATIBILITY = {
  'darwin arm64': 'wut-aarch64-apple-darwin.tar.gz',
  'darwin x64': 'wut-x86_64-apple-darwin.tar.gz',
  'linux arm64': 'wut-aarch64-unknown-linux-musl.tar.gz',
  'linux x64': 'wut-x86_64-unknown-linux-musl.tar.gz',
};

const ASSETS = {
  ...COMPATIBILITY,
  'darwin arm64': 'wut-aarch64-apple-darwin-blood.tar.gz',
  'linux arm64': 'wut-aarch64-unknown-linux-gnu.tar.gz',
  'linux x64': 'wut-x86_64-unknown-linux-gnu.tar.gz',
};

function supportsBlood(platform, glibc, kernel) {
  if (platform === 'darwin') return Number(kernel.split('.')[0]) >= 24;
  if (platform !== 'linux' || !glibc) return false;
  const [major, minor] = glibc.split('.').map(Number);
  return major > 2 || (major === 2 && minor >= 34);
}

function assetFor(platform = process.platform, arch = process.arch, blood = undefined) {
  if (blood === undefined) {
    blood = process.env.WUT_RUNTIME !== 'rust' && supportsBlood(
      platform, process.report?.getReport()?.header.glibcVersionRuntime, os.release(),
    );
  }
  const asset = (blood ? ASSETS : COMPATIBILITY)[`${platform} ${arch}`];
  if (!asset) {
    const error = new Error(`unsupported platform: ${platform}/${arch}`);
    error.hint = INSTALL_HINT;
    throw error;
  }
  return asset;
}

function releaseBase(version = VERSION) {
  return process.env.WUT_NPM_BASE_URL
    ? process.env.WUT_NPM_BASE_URL.replace(/\/+$/, '')
    : `https://github.com/${REPOSITORY}/releases/download/v${version}`;
}

function cacheRoot() {
  const base =
    process.env.WUT_NPM_CACHE_DIR ||
    path.join(process.env.XDG_CACHE_HOME || path.join(os.homedir(), '.cache'), 'wut-npm');
  return process.env.WUT_RUNTIME === 'rust' ? path.join(base, 'rust') : base;
}

function binaryPath(version = VERSION, target = cacheRoot()) {
  return path.join(target, version, process.platform === 'win32' ? 'wut.exe' : 'wut');
}

function sha256(buffer) {
  return crypto.createHash('sha256').update(buffer).digest('hex');
}

// Parse a release `.sha256` file: "<64 hex>  <filename>".
function expectedChecksum(text, asset) {
  const [hash, name] = String(text).trim().split(/\s+/);
  if (!/^[0-9a-f]{64}$/.test(hash || '')) {
    throw new Error(`malformed checksum file for ${asset}`);
  }
  if (name && name.replace(/^\*/, '') !== asset) {
    throw new Error(`checksum file names ${name}, expected ${asset}`);
  }
  return hash;
}

async function fetchBytes(url, limit, signal) {
  const response = await fetch(url, { redirect: 'follow', signal });
  if (!response.ok) {
    throw new Error(`could not download ${url} (HTTP ${response.status})`);
  }
  const tooLarge = () => new Error(`download exceeds ${limit} bytes: ${url}`);
  if (Number(response.headers.get('content-length')) > limit) {
    throw tooLarge();
  }
  if (!response.body) {
    throw new Error(`empty download response: ${url}`);
  }
  const reader = response.body.getReader();
  const chunks = [];
  let length = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value.byteLength > limit - length) throw tooLarge();
      chunks.push(Buffer.from(value));
      length += value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  return Buffer.concat(chunks, length);
}

function requireTar() {
  const probe = spawnSync('tar', ['--version'], { stdio: 'ignore' });
  if (probe.error) {
    const error = new Error('the tar command is required to unpack wut');
    error.hint = INSTALL_HINT;
    throw error;
  }
}

async function downloadBinary({
  version = VERSION, asset = assetFor(),
  target = cacheRoot(),
  timeoutMs = DOWNLOAD_TIMEOUT_MS, maxArchiveBytes = MAX_ARCHIVE_BYTES,
} = {}) {
  const base = releaseBase(version);
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  let archive, checksum;
  try {
    [archive, checksum] = await Promise.all([
      fetchBytes(`${base}/${asset}`, maxArchiveBytes, controller.signal),
      fetchBytes(`${base}/${asset}.sha256`, MAX_CHECKSUM_BYTES, controller.signal),
    ]);
  } catch (error) {
    // Stop the companion request as well; no partial download enters the cache.
    controller.abort();
    if (timedOut) throw new Error(`download timed out after ${timeoutMs} ms`);
    throw error;
  } finally {
    clearTimeout(timer);
  }
  const published = expectedChecksum(checksum, asset);
  const actual = sha256(archive);

  if (actual !== published) {
    throw new Error(
      `checksum mismatch for ${asset} (expected ${published}, downloaded ${actual}); refusing to install`,
    );
  }

  requireTar();
  fs.mkdirSync(target, { recursive: true });
  const staging = fs.mkdtempSync(path.join(target, `.staging-${version}-`));
  const destination = path.join(target, version);

  try {
    const archivePath = path.join(staging, asset);
    fs.writeFileSync(archivePath, archive);
    const unpacked = path.join(staging, 'unpacked');
    fs.mkdirSync(unpacked);

    const extracted = spawnSync('tar', ['-xzf', archivePath, '-C', unpacked], { stdio: 'inherit' });
    if (extracted.status !== 0) {
      throw new Error(`could not unpack ${asset}`);
    }

    const binary = path.join(unpacked, 'wut');
    if (!fs.existsSync(binary)) {
      throw new Error(`${asset} does not contain a wut binary`);
    }

    // Stage only the binary, then move it into place atomically.
    const staged = path.join(staging, version);
    fs.mkdirSync(staged);
    fs.copyFileSync(binary, path.join(staged, 'wut'));
    fs.chmodSync(path.join(staged, 'wut'), 0o755);

    // Replace the file atomically on the same filesystem. Keep an existing
    // cache entry available until publication succeeds, including when two
    // launchers install the same version concurrently.
    fs.mkdirSync(destination, { recursive: true });
    fs.renameSync(path.join(staged, 'wut'), binaryPath(version, target));
  } finally {
    fs.rmSync(staging, { recursive: true, force: true });
  }

  if (process.env.WUT_NPM_VERBOSE) {
    process.stderr.write(`wut: installed ${version} to ${destination}\n`);
  }
  return destination;
}

// Download the binary once, then reuse it from the cache.
async function ensureBinary({ version = VERSION, force = false, target = cacheRoot() } = {}) {
  const binary = binaryPath(version, target);
  if (!force && fs.existsSync(binary)) {
    return binary;
  }
  await downloadBinary({ version, target });
  if (!fs.existsSync(binary)) {
    throw new Error(`wut ${version} was not installed to ${binary}`);
  }
  return binary;
}

module.exports = {
  ASSETS,
  VERSION,
  assetFor,
  supportsBlood,
  binaryPath,
  cacheRoot,
  downloadBinary,
  ensureBinary,
  expectedChecksum,
  releaseBase,
  sha256,
};
