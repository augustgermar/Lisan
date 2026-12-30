# Durable identity claims

The optional journal `primer/identity-claims.json` is part of the identity
kernel, not the episodic vault or derived index. Its format records proposals
and ratification events separately. Each event has its own ID, a claim ID,
source reference, and (when known) actor, zoned timestamp, and predecessor.
The active set and its Voice Markdown can be rebuilt from these events.
Editing or parsing rendered Voice does not create a ratification.

Before integrating a verified owner's ceremony entry point, explicitly call
`initialize_claim_history(vault)` inside that ceremony. It imports current
top-level Voice bullets only once as **legacy**, with unknown actor and date.
Use `propose_identity_claim` for proposals and `ratify_identity_claim` only
from an owner-authorized ceremony. The in-process ceremony guard is not an
authenticator; the caller must establish who authorized the change. Existing
Voice extraction and prompt behavior are not switched over automatically.
Use `render_claim_voice` for the generated view; use `load_claim_events` for
the audit trail.

Back up both kernel files before integrating. Ordinary episodic wipe on a
marked clone and an explicit kernel-preserving purge retain the journal.
For rollback, stop writers and restore the original kernel and journal from
the same backup, or retain the journal offline for audit while reverting the
code. Do not reconstruct it by importing regenerated bullets. This is a
new opt-in file, not a migration of any resident vault.
