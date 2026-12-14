/* The relay of AccountDeck's Linked Macs: a Cloudflare Worker the owner deploys once (README.md).
 *
 * It keeps the latest sealed note per sender, recipient and slot and hands each Mac the notes addressed to it. It
 * cannot read a note (they are encrypted from Mac to Mac), and it knows a Mac only by a random id and the SHA-256 of
 * that Mac's token.
 *
 * Two parts. The Worker checks the shape of a request, hashes its token and, when a Mac asks for its notes and there
 * are none yet, holds the request. One Durable Object per link (class Relay) has the notes and the members and
 * decides everything else. The object never waits: it sets no timer and no alarm, and it takes a socket only through
 * the hibernation API, so Cloudflare can drop it from memory, and stops counting its time, while the Macs wait. All
 * its work is synchronous, so nothing can come between two steps of one request.
 *
 * The API is §4.11 of the Linked Macs spec. tests/test_link_relay.py runs one list of checks against this file and
 * against its Python stand-in, accountdeck/link/fake_relay.py: change them together.
 * Nothing here may put a token, a note or an Authorization value into an answer, a header or a log line.
 */
import { DurableObject } from 'cloudflare:workers';

const NOTE_MAX = 262_144;
const JSON_MAX = 4_096;                     // the JSON bodies are a few hundred bytes
const WAIT_MAX = 25;                        // seconds
const INVITE_TTL_MAX = 3_600;               // seconds
const MINUTE = 60_000;
const CALLS_A_MINUTE = 240;                 // per member; a held GET counts once
const NOTE_AGE_MAX = 30 * 24 * 60 * MINUTE; // a note nobody replaced for this long is deleted
const LIMITS = { member: 9, invite: 2 };    // per link: the Main Mac with 8 Linked Macs, and open invites
const REFUSED = 4_000;                      // a waiting GET is refused by closing its socket with this + the status

const SHA256 = /^[0-9a-f]{64}$/;
const INVITE = /^invite-[0-9a-f]{16}$/;
const MAC = /^(?:[0-9a-f]{32}|invite-[0-9a-f]{16})$/;
const TOKEN = /^[A-Za-z0-9_-]{43}$/;        // every member's token: 32 bytes in base64url without padding
const IDS = { group: /^[0-9a-f]{32}$/, mac: MAC, recipient: MAC, slot: /^(?:ctl|deck|join|welcome)$/ };
const is = (pattern, value) => typeof value === 'string' && pattern.test(value);

const encoder = new TextEncoder();
const decoder = new TextDecoder();
const sha256 = async (bytes) => new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)).toHex();
/** Whether two SHA-256s in hex are the same, taking as long whichever character differs. */
const same = (a, b) => crypto.subtle.timingSafeEqual(encoder.encode(a), encoder.encode(b));

/** What a request comes to: plain data, so the object can hand it to the Worker. */
const reply = (status, body = null, headers = {}) => ({ status, body, headers });
const refuse = (status, error, headers) => reply(status, { error }, headers);
const json = (status, text, headers) => new Response(text, {
  status, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers },
});
const response = ({ status, body, headers }) => json(status, body && JSON.stringify(body), headers);

// ---- the Worker ----

const ROUTES = [
  [/^\/v1\/health$/, { GET: () => reply(200, { ok: true, api: 1 }) }],
  [/^\/v1\/groups$/, { POST: createGroup }],
  [/^\/v1\/g\/(?<group>[^/]+)$/, { DELETE: member((link, caller) => link.deleteGroup(caller)) }],
  [/^\/v1\/g\/(?<group>[^/]+)\/members$/, { GET: member((link, caller) => link.listMembers(caller)) }],
  [/^\/v1\/g\/(?<group>[^/]+)\/members\/(?<mac>[^/]+)$/, {
    PUT: member(setMember), DELETE: member((link, caller, { ids }) => link.removeMember(caller, ids.mac)),
  }],
  [/^\/v1\/g\/(?<group>[^/]+)\/slots\/(?<recipient>[^/]+)\/(?<slot>[^/]+)$/, { PUT: member(putNote) }],
  [/^\/v1\/g\/(?<group>[^/]+)\/inbox$/, { GET: member(inbox) }],
];

export default {
  async fetch(request, env) {
    try {
      const answer = await handle(request, env);
      return answer instanceof Response ? answer : response(answer);
    } catch (err) {
      console.error(`relay: a request failed (${err?.name})`);      // never its message: that could quote the request
      return response(refuse(500, 'internal'));
    }
  },
};

async function handle(request, env) {
  const { pathname, searchParams: query } = new URL(request.url);
  if (pathname !== '/v1/health' && !request.headers.has('Authorization')) return refuse(401, 'auth');
  for (const [path, methods] of ROUTES) {
    const match = path.exec(pathname);
    if (!match) continue;
    if (!Object.hasOwn(methods, request.method)) return refuse(405, 'method');
    const ids = match.groups ?? {};
    if (Object.entries(ids).some(([name, id]) => !IDS[name].test(id))) return refuse(400, 'bad_request');
    return methods[request.method]({ request, env, ids, query });
  }
  return refuse(404, 'not_found');
}

/** The text after "Bearer ", or null. */
function bearer(request) {
  return /^Bearer ([\x21-\x7e]+)$/i.exec(request.headers.get('Authorization') ?? '')?.[1] ?? null;
}

/** A route for the members of a link. `ask` gets the link's object and who is calling: the Mac id and the SHA-256 of
 *  the token's bytes. Whether those two belong together is the object's to say.
 *  A token that hasn't the shape of one is refused here, before a link's object is reached and before a body is read,
 *  so it starts no object and holds no connection open. One of the right shape that nobody was given still reaches
 *  the object of the link it names, which refuses it and makes no table. */
function member(ask) {
  return async (call) => {
    const mac = call.request.headers.get('X-AD2-Mac');
    if (mac !== null && !MAC.test(mac)) return refuse(400, 'bad_request');
    const text = bearer(call.request) ?? '';
    let token = null;
    try {
      if (TOKEN.test(text)) token = Uint8Array.fromBase64(text, { alphabet: 'base64url' });
    } catch {
      // Not base64url after all: like no token at all.
    }
    if (mac === null || token?.byteLength !== 32) return refuse(401, 'auth');
    return ask(call.env.RELAY.getByName(call.ids.group), { mac, hash: await sha256(token) }, call);
  };
}

/** The request's body, or null when it is longer than `max`. */
async function read(request, max) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request.body ?? []) {
    size += chunk.byteLength;
    if (size > max) return null;
    chunks.push(chunk);
  }
  return new Uint8Array(await new Blob(chunks).arrayBuffer());
}

/** The fields of a JSON body; none when it is too long or not JSON, so every check on a field fails. */
async function readFields(request) {
  const body = await read(request, JSON_MAX);
  try {
    return JSON.parse(decoder.decode(body ?? new Uint8Array())) ?? {};
  } catch {
    return {};
  }
}

async function createGroup({ request, env }) {
  const setup = (env.SETUP_TOKEN_SHA256 ?? '').trim().toLowerCase();
  const ready = SHA256.test(setup);
  if (!ready) console.error('relay: the secret SETUP_TOKEN_SHA256 is missing or not 64 hex digits (README.md)');
  if (!ready || !same(setup, await sha256(encoder.encode(bearer(request) ?? '')))) return refuse(401, 'auth');
  const { group, admin, admin_token_sha256: hash } = await readFields(request);
  if (!is(IDS.group, group) || !is(MAC, admin) || INVITE.test(admin) || !is(SHA256, hash)) {
    return refuse(400, 'bad_request');
  }
  return env.RELAY.getByName(group).create(group, admin, hash);
}

async function setMember(link, caller, { request, ids }) {
  const { token_sha256: hash, kind, ttl = null } = await readFields(request);
  const sound = INVITE.test(ids.mac)
    ? kind === 'invite' && typeof ttl === 'number' && ttl > 0 && ttl <= INVITE_TTL_MAX
    : kind === 'member' && ttl === null;
  if (!sound || !is(SHA256, hash)) return refuse(400, 'bad_request');
  return link.setMember(caller, ids.mac, hash, kind, ttl);
}

async function putNote(link, caller, { request, ids }) {
  const note = await read(request, NOTE_MAX);
  if (note === null) return refuse(413, 'too_large');
  if (!note.byteLength) return refuse(400, 'bad_request');
  return link.put(caller, ids.recipient, ids.slot, note);
}

/** A Mac's notes. With a `wait`, the object is asked for a socket too, which it gives only when it has nothing yet. */
async function inbox(link, { mac, hash }, { query }) {
  const after = query.get('after') ?? '0';
  const wait = query.get('wait') ?? '0';
  if (!/^\d{1,15}$/.test(after) || !/^-?\d{1,9}(\.\d{1,9})?$/.test(wait)) return refuse(400, 'bad_request');
  const seconds = Math.min(Math.max(Number(wait), 0), WAIT_MAX);
  const headers = { 'X-AD2-Mac': mac, 'X-AD2-Auth': hash, 'X-AD2-After': after };
  if (seconds > 0) headers.Upgrade = 'websocket';
  const answer = await link.fetch('https://relay/inbox', { headers });
  return answer.webSocket ? hold(answer.webSocket, seconds, Number(after)) : answer;
}

/** Waits for what the object sends on `socket`: the notes, or a refusal as the closing code. Nothing within `seconds`,
 *  and also a socket that broke, is an empty answer: the Mac asks again and misses nothing. */
function hold(socket, seconds, after) {
  return new Promise((resolve) => {
    const finish = (answer) => {
      clearTimeout(timer);
      socket.close();
      resolve(answer);
    };
    const nothing = () => finish(reply(200, { version: after, items: [] }));
    const timer = setTimeout(nothing, seconds * 1000);
    socket.addEventListener('message', ({ data }) => finish(json(200, data)));
    socket.addEventListener('close', ({ code, reason }) => {
      if (code > REFUSED) finish(refuse(code - REFUSED, reason));
      else nothing();
    });
    socket.addEventListener('error', nothing);
    socket.accept();
  });
}

// ---- the link's object ----

const TABLES = `
  CREATE TABLE meta (k TEXT PRIMARY KEY, v);
  CREATE TABLE members (mac TEXT PRIMARY KEY, token_sha256 TEXT NOT NULL, kind TEXT NOT NULL, expires REAL);
  CREATE TABLE slots (recipient TEXT, sender TEXT, slot TEXT, version INTEGER NOT NULL, at REAL NOT NULL,
                      note BLOB NOT NULL, PRIMARY KEY (recipient, sender, slot))`;

export class Relay extends DurableObject {
  #admin = null;            // the Main Mac's id, once the link was made
  #gone = false;            // the link was deleted: only its name is left, so it can never be made again
  #members = new Map();     // mac → { hash, kind, expires }, the Main Mac included; times are in ms
  #high = 0;                // the highest version ever given out
  #oldest = Infinity;       // no note is older than this
  #calls = new Map();       // mac → when it called within the last minute

  constructor(ctx, env) {
    super(ctx, env);
    // Anyone can ask for a link that nobody made. Its object must not get a table: that would be stored for good.
    if (this.#sql("SELECT 1 FROM sqlite_master WHERE name = 'meta'").length) this.#load();
  }

  #sql(query, ...values) {
    return this.ctx.storage.sql.exec(query, ...values).toArray();
  }

  #load() {
    const meta = new Map(this.#sql('SELECT k, v FROM meta').map(({ k, v }) => [k, v]));
    const [{ high, oldest }] = this.#sql('SELECT MAX(version) AS high, MIN(at) AS oldest FROM slots');
    this.#admin = meta.get('admin');
    this.#gone = meta.has('deleted');
    this.#high = Math.max(meta.get('high') ?? 0, high ?? 0);
    this.#oldest = oldest ?? Infinity;
    for (const { mac, token_sha256: hash, kind, expires } of this.#sql('SELECT * FROM members')) {
      this.#members.set(mac, { hash, kind, expires });
    }
  }

  // ---- what the Worker asks; `caller` is { mac, hash } ----

  create(group, admin, hash) {
    if (this.#admin) return refuse(409, 'conflict');
    this.ctx.storage.transactionSync(() => {
      this.#sql(TABLES);
      this.#sql("INSERT INTO meta VALUES ('admin', ?)", admin);
      this.#sql("INSERT INTO members VALUES (?, ?, 'member', NULL)", admin, hash);
    });
    this.#load();
    return reply(201, { group });
  }

  deleteGroup(caller) {
    const refused = this.#refuse(caller, { onlyAdmin: true });
    if (refused) return refused;
    this.ctx.storage.transactionSync(() => {
      this.#sql("INSERT INTO meta VALUES ('deleted', ?)", Date.now());
      this.#sql('DELETE FROM slots');
      this.#sql('DELETE FROM members');
    });
    this.#gone = true;
    this.#members.clear();
    this.#endWaits(410, 'gone');
    return reply(204);
  }

  listMembers(caller) {
    return this.#refuse(caller, { onlyAdmin: true }) ?? reply(200, {
      members: Array.from(this.#members, ([mac, { kind, expires }]) => ({
        mac, kind, expires: expires === null ? null : expires / 1000,       // seconds, as the rest of AccountDeck
      })),
    });
  }

  setMember(caller, mac, hash, kind, ttl) {
    const refused = this.#refuse(caller, { onlyAdmin: true });
    if (refused) return refused;
    if (mac === this.#admin) return refuse(403, 'forbidden');       // it came with the link and goes with it
    const known = this.#members.get(mac);
    const alike = Array.from(this.#members.values()).filter((one) => one.kind === kind).length;
    if (!known && alike >= LIMITS[kind]) return refuse(409, 'conflict');
    const expires = ttl === null ? null : Date.now() + ttl * 1000;
    this.#sql(`INSERT INTO members (mac, token_sha256, kind, expires) VALUES (?, ?, ?, ?)
      ON CONFLICT DO UPDATE SET token_sha256 = excluded.token_sha256, expires = excluded.expires`,
      mac, hash, kind, expires);
    this.#members.set(mac, { hash, kind, expires });
    if (known && known.hash !== hash) this.#endWaits(401, 'auth', mac);     // they were let in by the old token
    return reply(204);
  }

  removeMember(caller, mac) {
    const refused = this.#refuse(caller, { onlyAdmin: true });
    if (refused) return refused;
    if (mac === this.#admin) return refuse(403, 'forbidden');
    if (this.#members.has(mac)) this.#forget(mac);
    return reply(204);
  }

  put(caller, recipient, slot, note) {
    const refused = this.#refuse(caller);
    if (refused) return refused;
    // Notes go between the Main Mac and another Mac, never between two Linked Macs; an invite can only ask to join.
    const allowed = caller.mac === this.#admin ? recipient !== this.#admin
      : recipient === this.#admin && (slot === 'join' || this.#members.get(caller.mac).kind === 'member');
    if (!allowed) return refuse(403, 'forbidden');
    if (!this.#members.has(recipient)) return refuse(404, 'not_found');
    const now = Date.now();
    // The time, and not a count from 1: if the link is ever set up again on an empty relay, a Mac that remembers a
    // version from before must not wait for the count to catch up.
    const version = Math.max(this.#high + 1, now);
    this.#sql(`INSERT INTO slots (recipient, sender, slot, version, at, note) VALUES (?, ?, ?, ?, ?, ?)
      ON CONFLICT DO UPDATE SET version = excluded.version, at = excluded.at, note = excluded.note`,
      recipient, caller.mac, slot, version, now, note);
    this.#high = version;
    this.#oldest = Math.min(this.#oldest, now);
    this.#answerWaits(recipient);
    return reply(200, { version });
  }

  /** The inbox. Authenticating, looking and taking the socket happen in one go, so no note can land in between. */
  fetch(request) {
    const mac = request.headers.get('X-AD2-Mac');
    const after = Number(request.headers.get('X-AD2-After'));
    const refused = this.#refuse({ mac, hash: request.headers.get('X-AD2-Auth') });
    if (refused) return response(refused);
    const found = this.#notes(mac, after);
    if (found.items.length || request.headers.get('Upgrade') !== 'websocket') return response(reply(200, found));
    const { 0: theirs, 1: ours } = new WebSocketPair();
    this.ctx.acceptWebSocket(ours, [mac]);
    ours.serializeAttachment(after);
    return new Response(null, { status: 101, webSocket: theirs });
  }

  /** The Worker's wait is over. Cloudflare's docs disagree on whether a close has to be answered; it always may be. */
  webSocketClose(socket) {
    socket.close();
  }

  // ---- the parts ----

  /** The answer to a caller that gets no further, or null: a deleted link, a token that is not the one on file, a
   *  member that calls too often, or one that is not the Main Mac where only that may ask. */
  #refuse({ mac, hash }, { onlyAdmin = false } = {}) {
    if (this.#gone) return refuse(410, 'gone');
    const now = Date.now();
    this.#tidy(now);
    const member = this.#members.get(mac);
    if (!member || !same(member.hash, hash)) return refuse(401, 'auth');
    // Kept in memory only: a Mac that calls this often never lets the object go idle, so its count is not lost.
    const calls = (this.#calls.get(mac) ?? []).filter((at) => at > now - MINUTE);
    this.#calls.set(mac, calls);
    if (calls.length >= CALLS_A_MINUTE) {
      return refuse(429, 'rate_limited', { 'Retry-After': String(Math.ceil((calls[0] + MINUTE - now) / 1000)) });
    }
    calls.push(now);
    return onlyAdmin && mac !== this.#admin ? refuse(403, 'forbidden') : null;
  }

  /** Deletes the invites that ended and the notes nobody replaced for 30 days. Done as requests come, because an alarm
   *  would wake the object. */
  #tidy(now) {
    for (const [mac, { expires }] of this.#members) {
      if (expires !== null && expires <= now) this.#forget(mac);
    }
    if (this.#oldest > now - NOTE_AGE_MAX) return;
    this.ctx.storage.transactionSync(() => {
      this.#saveHigh();
      this.#sql('DELETE FROM slots WHERE at <= ?', now - NOTE_AGE_MAX);
    });
    this.#oldest = this.#sql('SELECT MIN(at) AS oldest FROM slots')[0].oldest ?? Infinity;
  }

  /** Takes a member out: its token, the notes it sent or was sent, and its waiting requests. */
  #forget(mac) {
    this.ctx.storage.transactionSync(() => {
      this.#saveHigh();
      this.#sql('DELETE FROM slots WHERE sender = ? OR recipient = ?', mac, mac);
      this.#sql('DELETE FROM members WHERE mac = ?', mac);
    });
    this.#members.delete(mac);
    this.#calls.delete(mac);
    this.#endWaits(401, 'auth', mac);
  }

  /** Written whenever notes are deleted: without them, a new start could not tell which versions were given out. */
  #saveHigh() {
    this.#sql("INSERT INTO meta VALUES ('high', ?) ON CONFLICT DO UPDATE SET v = excluded.v", this.#high);
  }

  #notes(mac, after) {
    const items = this.#sql(
      'SELECT sender, slot, version, note FROM slots WHERE recipient = ? AND version > ? ORDER BY version', mac, after,
    ).map(({ sender, slot, version, note }) => (
      { from: sender, slot, version, note: new Uint8Array(note).toBase64() }));
    return { version: items.at(-1)?.version ?? after, items };
  }

  #answerWaits(mac) {
    for (const socket of this.ctx.getWebSockets(mac)) {
      if (socket.readyState !== WebSocket.OPEN) continue;       // already answered, or its Worker gave up
      socket.send(JSON.stringify(this.#notes(mac, socket.deserializeAttachment())));
      socket.close(1000);
    }
  }

  /** Refuses the waiting requests of `mac`; without it, those of every Mac. */
  #endWaits(status, error, mac) {
    for (const socket of this.ctx.getWebSockets(mac)) socket.close(REFUSED + status, error);
  }
}
