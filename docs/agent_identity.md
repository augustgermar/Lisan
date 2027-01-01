# Agent identity: names and signing keys

Every Lisan instance has three identity layers, all recorded in the identity
kernel (`primer/identity-core.md`):

| Layer | Example | Used for |
|---|---|---|
| Name | `Rishavo`, said *ree-SHAH-voh* | What people call the agent, out loud or in text |
| Hash | 64 hex characters | The instance's permanent ID |
| Signing key | `SHA256:DMIp…` and verify phrase `lalo-rufi-bobo` | Proving which agent wrote a message |

## Names are built to be spoken

People will call the agent by name: through a speech recognizer, tired or
excited, with an accent, possibly in a room where other agents also listen. The
name generator (`lisan/tools/callsign.py`) is designed for that:

- **Easy sounds.** Three consonant-vowel syllables, stress on the middle one,
  ending on *a*, *o* or *i*. Only letters whose sound readers agree on: no c, j,
  q, x, y, w or h, and no "ge" or "gi".
- **Sound-based distance.** Names are compared by how their sounds are made, so
  *b* and *p* count as near and *b* and *l* as far. The stressed vowel counts
  most, because it survives slurred speech best.
- **Chosen to stand apart.** Setup asks for your name first. The generator then
  picks, from many candidates the identity hash pays for, the one farthest from
  your name, from people and agents already in the vault, and from wake words
  like "Alexa" and "Siri".
- **Unlike everyday speech.** Names that sound like common words, or like two
  frequent words run together ("them over" sounds like "Temuva"), are rejected,
  so ordinary talk does not sound like a call to the agent.

The same seed and the same avoid list always give the same name. Choosing
"Generate a new identity" during setup also steers away from the name you just
rejected. A custom name is allowed, and setup warns if it is likely to be
misheard. Check any name with:

```
lisan identity check-name "Jake"
```

`callsign.match_addressee` decides which of several agents a transcript
addresses. It is deterministic, so every agent that hears the same transcript
against the same roster reaches the same answer. A close call returns
`ambiguous`, which means ask instead of guessing. In simulated tests with one to
three mishearings per utterance, an eight-agent team was recognized about 90%
of the time and never answered for the wrong agent; the remainder were misses.

## Signing keys

Setup gives the agent an ed25519 key made by OpenSSH's `ssh-keygen`. Lisan
installs that predate this feature keep their name and add a key with:

```
lisan identity keygen
```

The private key lives in the credentials store (`~/.lisan/credentials/agent-keys/`),
never in the vault, because the vault is backed up unencrypted and often syncs
to a cloud. Back the key up: an agent without its key cannot prove it is the
agent other installs have pinned. The public key, its fingerprint and the verify
phrase are recorded in the identity kernel through a ceremony.

### Signed messages

```
lisan identity sign --to Rishavo message.txt > signed.txt
lisan identity verify signed.txt
```

The agent can do the same with its `sign_message` and `verify_message` tools.
A signed message is plain text that survives Telegram, email or a file. The
signature covers the sender, recipient, date, a random nonce and the body, and
the sender's public key travels with it.

Verification reports one of:

| Status | Meaning |
|---|---|
| `trusted` | Signed by a pinned agent with its pinned key |
| `self` | Signed by this agent |
| `new-agent` | Valid signature from an agent this install has not pinned |
| `key-changed` | A pinned agent's identity with a different key. Treat as impersonation |
| `bad-signature` | Altered or forged |
| `stale` | Older than 7 days, or dated in the future |
| `not-for-me` | Addressed to a different agent |

A message verified twice is reported as a repeat, so a resent request is not
acted on twice.

### Trusting another agent

Trust is pinned on first contact, by the owner, never by the agent:

1. Your agent receives a message that verifies as `new-agent` and shows the
   sender's verify phrase.
2. You ask the other agent's owner to run `lisan identity show` and read you
   their verify phrase, by phone or in person.
3. If the phrases match, run `lisan identity trust signed.txt`.

From then on, that agent's messages verify as `trusted`, and anyone claiming to
be it with another key is flagged `key-changed`. `lisan identity known` lists
pinned agents.

## What a signature does not mean

A valid signature proves which agent wrote a message. It does not prove the
message is true or that its request is safe: an agent can be tricked into
writing and signing something. Authority checks still apply to whatever a
signed message asks for.
