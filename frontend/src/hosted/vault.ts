/** Device-local storage. Keys are never part of an API request or account export. */
const encoder = new TextEncoder();
const DECODER = new TextDecoder();
const prefix = "equity-lens:data-vault:v1:";
const ITERATIONS = 600_000;
export const VAULT_IDLE_MS = 5 * 60 * 1000;
export const SESSION_CHANGED = "equity-lens:session-changed";
const fixture = /^mock-fred-[a-zA-Z0-9_-]{4,48}$/;
type StorageAdapter = Pick<Storage, "getItem" | "setItem" | "removeItem">;
type Ciphertext = {v: 1; salt: string; iv: string; ciphertext: string};

const encode = (value: Uint8Array) => btoa(String.fromCharCode(...value));
const decode = (value: string, max: number) => {
  if (typeof value !== "string" || value.length > max) throw new Error("저장된 보관함의 형식을 확인하세요.");
  return Uint8Array.from(atob(value), char => char.charCodeAt(0));
};

async function derive(passphrase: string, salt: Uint8Array<ArrayBuffer>) {
  if (passphrase.length < 12 || passphrase.length > 256) throw new Error("암호 문구는 12~256자로 입력하세요.");
  const raw = encoder.encode(passphrase);
  try {
    const base = await crypto.subtle.importKey("raw", raw, "PBKDF2", false, ["deriveKey"]);
    return await crypto.subtle.deriveKey({name: "PBKDF2", hash: "SHA-256", salt, iterations: ITERATIONS},
      base, {name: "AES-GCM", length: 256}, false, ["encrypt", "decrypt"]);
  } finally {
    raw.fill(0);
  }
}

export class DeviceVault {
  readonly slot: string;
  private key: Uint8Array | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private expiry = 0;
  private version = 0;

  constructor(account: string, private storage: StorageAdapter, private changed: () => void = () => {},
              private idleMs = VAULT_IDLE_MS) {
    this.slot = prefix + account + ":fred";
  }

  get exists() { return Boolean(this.storage.getItem(this.slot)); }
  get unlocked() { return this.key !== null && Date.now() < this.expiry; }

  lock(notify = true) {
    ++this.version;
    if (this.timer !== null) clearTimeout(this.timer);
    this.timer = null;
    this.key?.fill(0);
    this.key = null;
    this.expiry = 0;
    if (notify) this.changed();
  }

  remove() {
    this.lock(false);
    this.storage.removeItem(this.slot);
    this.changed();
  }

  private open(bytes: Uint8Array) {
    this.key = bytes.slice();
    this.refreshIdleTimer();
    this.changed();
  }

  private refreshIdleTimer() {
    if (this.timer !== null) clearTimeout(this.timer);
    this.expiry = Date.now() + this.idleMs;
    this.timer = setTimeout(() => this.lock(), this.idleMs);
  }

  private parameters(iv: Uint8Array<ArrayBuffer>) {
    return {name: "AES-GCM", iv, additionalData: encoder.encode(this.slot), tagLength: 128};
  }

  async save(fakeKey: string, passphrase: string) {
    if (!fixture.test(fakeKey)) throw new Error("mock-fred-로 시작하는 모의 키를 입력하세요.");
    this.lock();
    const attempt = this.version;
    const bytes = encoder.encode(fakeKey);
    const salt = crypto.getRandomValues(new Uint8Array(16)), iv = crypto.getRandomValues(new Uint8Array(12));
    try {
      const secret = await derive(passphrase, salt);
      const encrypted = await crypto.subtle.encrypt(this.parameters(iv), secret, bytes);
      if (attempt !== this.version) return;
      const value: Ciphertext = {v: 1, salt: encode(salt), iv: encode(iv), ciphertext: encode(new Uint8Array(encrypted))};
      this.storage.setItem(this.slot, JSON.stringify(value));
      this.open(bytes);
    } finally {
      bytes.fill(0);
    }
  }

  async unlock(passphrase: string) {
    this.lock();
    const attempt = this.version;
    let bytes: Uint8Array | undefined;
    try {
      const raw = this.storage.getItem(this.slot);
      if (!raw || raw.length > 512) throw new Error("보관함 없음");
      const value = JSON.parse(raw) as Ciphertext;
      const salt = decode(value.salt, 24), iv = decode(value.iv, 16);
      if (value.v !== 1 || salt.length !== 16 || iv.length !== 12) throw new Error("잘못된 보관함");
      const secret = await derive(passphrase, salt);
      bytes = new Uint8Array(await crypto.subtle.decrypt(this.parameters(iv), secret, decode(value.ciphertext, 128)));
      if (!fixture.test(DECODER.decode(bytes))) throw new Error("모의 키 형식 오류");
      if (attempt === this.version) this.open(bytes);
    } catch {
      throw new Error("암호 문구 또는 이 기기의 보관함을 확인하세요.");
    } finally {
      bytes?.fill(0);
    }
  }

  checkFixture() {
    if (!this.unlocked || !this.key) {
      this.lock();
      throw new Error("보관함을 먼저 해제하세요.");
    }
    this.refreshIdleTimer();
    return fixture.test(DECODER.decode(this.key));
  }
}
