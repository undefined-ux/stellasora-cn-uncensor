/**
 * AES-128-CBC + Protobuf decoder/encoder for Stella Sora `/meta/{and,win,ios}.html`.
 * Matches `AndroidCdnIndex.kt` and `stella_builder/cdn.py` wire format identically.
 */

export const CN_INDEX_KEY = "Xf&FRcsYm48cJ2A@";
export const INTL_INDEX_KEY = "owGYVDmfHrxi^4pm";

const FOLDER_HASH_RE = /^[0-9a-f]{32}$/;
const encoder = new TextEncoder();
const decoder = new TextDecoder();

export interface IndexedResource {
  filename: string;
  folder: string;
  checksum: string;
  version: number;
  folderHash: string;
}

function readVarint(buf: Uint8Array, pos: number): [number, number] {
  let result = 0n;
  let shift = 0n;
  while (pos < buf.length) {
    const b = buf[pos++];
    result |= BigInt(b & 0x7f) << shift;
    if ((b & 0x80) === 0) {
      return [Number(result), pos];
    }
    shift += 7n;
    if (shift > 63n) {
      throw new Error("Varint overflow in CDN index");
    }
  }
  throw new Error("Unexpected EOF while reading varint in CDN index");
}

function skipField(buf: Uint8Array, pos: number, wireType: number): number {
  if (wireType === 0) {
    return readVarint(buf, pos)[1];
  }
  if (wireType === 1) {
    return pos + 8;
  }
  if (wireType === 2) {
    const [len, nextPos] = readVarint(buf, pos);
    return nextPos + len;
  }
  if (wireType === 5) {
    return pos + 4;
  }
  throw new Error(`Unsupported protobuf wire type: ${wireType}`);
}

function writeVarint(out: number[], value: number): void {
  let v = BigInt(value);
  while (true) {
    if ((v & ~0x7fn) === 0n) {
      out.push(Number(v));
      return;
    }
    out.push(Number((v & 0x7fn) | 0x80n));
    v >>= 7n;
  }
}

function writeTagAndString(out: number[], tag: number, value: string): void {
  const bytes = encoder.encode(value);
  out.push(tag);
  writeVarint(out, bytes.length);
  for (let i = 0; i < bytes.length; i++) {
    out.push(bytes[i]);
  }
}

async function importAesKey(keyText: string, usage: "encrypt" | "decrypt"): Promise<CryptoKey> {
  return crypto.subtle.importKey(
    "raw",
    encoder.encode(keyText),
    { name: "AES-CBC" },
    false,
    [usage],
  );
}

export async function decodeCdnIndex(
  encrypted: Uint8Array,
  keyText: string = CN_INDEX_KEY,
): Promise<Map<string, IndexedResource>> {
  if (encrypted.length <= 16) {
    throw new Error("Encrypted CDN index is too short");
  }
  const iv = encrypted.slice(0, 16);
  const ciphertext = encrypted.slice(16);
  const key = await importAesKey(keyText, "decrypt");
  const plaintextBuf = await crypto.subtle.decrypt({ name: "AES-CBC", iv }, key, ciphertext);
  const plaintext = new Uint8Array(plaintextBuf);

  const out = new Map<string, IndexedResource>();
  let pos = 0;
  while (pos < plaintext.length) {
    const [tag, nextPos] = readVarint(plaintext, pos);
    pos = nextPos;
    if (tag !== 10) {
      pos = skipField(plaintext, pos, tag & 7);
      continue;
    }
    const [len, entryStart] = readVarint(plaintext, pos);
    pos = entryStart;
    const end = pos + len;
    let filename = "";
    let checksum = "";
    let version = 0;
    let folderHash = "";
    while (pos < end) {
      const [ftag, fNext] = readVarint(plaintext, pos);
      pos = fNext;
      if (ftag === 10) {
        const [l, s] = readVarint(plaintext, pos);
        filename = decoder.decode(plaintext.subarray(s, s + l));
        pos = s + l;
      } else if (ftag === 18) {
        const [l, s] = readVarint(plaintext, pos);
        checksum = decoder.decode(plaintext.subarray(s, s + l)).toLowerCase();
        pos = s + l;
      } else if (ftag === 24) {
        const [v, s] = readVarint(plaintext, pos);
        version = v;
        pos = s;
      } else if (ftag === 34) {
        const [l, s] = readVarint(plaintext, pos);
        folderHash = decoder.decode(plaintext.subarray(s, s + l)).toLowerCase();
        pos = s + l;
      } else {
        pos = skipField(plaintext, pos, ftag & 7);
      }
    }
    if (filename && !filename.includes("/") && version > 0 && FOLDER_HASH_RE.test(folderHash)) {
      out.set(filename, {
        filename,
        folder: `${version}/${folderHash}`,
        checksum,
        version,
        folderHash,
      });
    }
  }
  return out;
}

export async function encodeCdnIndex(
  entries: Map<string, IndexedResource>,
  keyText: string = CN_INDEX_KEY,
  customIv?: Uint8Array,
): Promise<Uint8Array> {
  const chunks: Uint8Array[] = [];
  let totalLen = 0;

  for (const [, resource] of entries) {
    if (resource.version <= 0 || !resource.folderHash) continue;
    const entryBytes: number[] = [];
    writeTagAndString(entryBytes, 10, resource.filename);
    writeTagAndString(entryBytes, 18, resource.checksum);
    entryBytes.push(24);
    writeVarint(entryBytes, resource.version);
    writeTagAndString(entryBytes, 34, resource.folderHash);

    const wrapper: number[] = [10];
    writeVarint(wrapper, entryBytes.length);
    const merged = new Uint8Array(wrapper.length + entryBytes.length);
    merged.set(wrapper, 0);
    merged.set(entryBytes, wrapper.length);
    chunks.push(merged);
    totalLen += merged.length;
  }

  const plaintext = new Uint8Array(totalLen);
  let offset = 0;
  for (const chunk of chunks) {
    plaintext.set(chunk, offset);
    offset += chunk.length;
  }

  const iv = customIv ? customIv.slice(0, 16) : crypto.getRandomValues(new Uint8Array(16));
  const key = await importAesKey(keyText, "encrypt");
  const encryptedBuf = await crypto.subtle.encrypt({ name: "AES-CBC", iv }, key, plaintext);
  const encrypted = new Uint8Array(encryptedBuf);

  const out = new Uint8Array(16 + encrypted.length);
  out.set(iv, 0);
  out.set(encrypted, 16);
  return out;
}
