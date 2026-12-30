# Captured standing instructions

From an interactive local chat, or a private direct Telegram chat with exactly
one authorized user, write `Standing instruction: Always use metric units.`
A clear standing imperative after `/remember` also works. The capture pipeline
must get an approved Writer/Skeptic draft with a proposal that matches your
explicit words. A proposal resembling speech in a quote, tool result, or
scheduled prompt is not authority. Instructions without verified source or
approval remain in their drafts; they do not change the primer.

Use `/standing list` in the owner chat to see active captured instructions and
their IDs. Use `/standing revoke <id>` or
`/standing replace <id>: Always use metric units.` for immediate, explicit
owner corrections. Other owner-authored sections in `primer/operating-style.md`
remain editable. Avoid simultaneous direct file edits while an instruction
change is being saved; the capture writer serializes with other Lisan writers,
not with arbitrary editors.

The managed section remains Markdown. Comment metadata stores its turn/draft
source, scope, status and revision IDs but is excluded from rendered prompts.
The renderer fits whole active entries, newest first, and records only IDs
and counts for omissions. A superseded entry is removed from active text
before budget selection, even if its replacement is too large to fit.

This change does not migrate or verify historical captured bullets. Existing
ones stay active until you review or edit them. If reverting the application
code, back up the affected primer before doing so: older code did not parse
revision comments or use the complete-entry rendering policy.

This authority check is specific to standing instructions. Decision and
open-loop fanout still happen before the Skeptic gate. Their execution-step
and task-field checks validate shape and scope, not direct-owner provenance;
those paths need their own review rather than inheriting this claim.
