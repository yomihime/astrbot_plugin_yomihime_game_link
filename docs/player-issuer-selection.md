# Selecting a player issuer for an owner command

A module can serve players in more than one territory. Two cooperating issuers can use the same account subject. The subject identifies an account within an issuer's authority. A login session must bind that authority before it accepts the player's confirmation. Otherwise a generic session cannot tell which issuer is entitled to receive the one-time code.

## Trusted configuration

The host registers a player read policy and a matching issuer for each allowed module and source. It checks the declaration, private owner capability and exact source binding before starting a session. The calling module cannot provide a URL, verifier, signing key or an alternative authority. Duplicate issuer registrations for the same source are configuration errors.

## Login and later requests

A module with multiple registered issuers selects its approved source when calling `services.accounts.begin_login(invocation, source_id=...)`. A module with a single registered issuer can use its existing call. Only the selected issuer receives the confirmation for that session. Reads and exchanges identify their source through the existing HTTP SDK calls.

Player grants for two sources can share the same owner and account subject. Each remains tied to its source, current revision and private credential. Logout, expiry or reauthorization in one source must leave the other source's grant and stored credentials intact. A response whose submission status is unknown remains associated with its own issuer. The host must not send its confirmation or retry its exchange at another source.

Use `services.accounts.status(invocation, source_id=...)` to recover the exact current reference after a restart. A source-specific status check verifies the signed ticket under the currently registered issuer and resource audience. The unqualified status returns no reference when several grants are usable.

Pending confirmations are valid only in the runtime that opened them. If the host restarts with a different issuer for a previously registered source, it requires the player to start a new login. The old confirmation is never forwarded to the replacement endpoint. Existing grants must still pass the current issuer's signature, audience, contract and subject checks before private reads or exchanges.

Schema 330 preserves pre-existing grants and leaves their source unassigned. Their original references remain revocable. A source-specific status can recognize a historical ticket after the signature and ownership checks above. A live unassigned grant retains the previous module-wide exclusion for new logins. Revoke that exact grant before enrolling independent sources. The host checks for an unassigned live grant before opening a player login and again before sending its confirmation. The final database transaction also enforces the current source and account revision, including changes made by another process. Existing source-specific confirmation and revision-conflict compensation remain available. Expired and revoked history, outstanding exchange receipts and original subjects are retained.

After a player grant naturally expires, the player can start and confirm a fresh login at the same issuer. The host verifies the old signed ticket's origin, subject, audience and recorded expiry solely to identify the account row. A new unexpired confirmation and a revision check are required to replace it. The old reference stays unusable, its private credential is retired, and grants for other sources keep their own revisions.

Before permanently replacing an issuer's signing key, the owner can revoke its grant or retain the exact current grant reference. After a key change the old ticket fails verification, so a source-specific status query cannot recover its reference. The owner can still revoke the stored reference and authorize the new issuer. Tests exercised this with the other source kept active through revocation, reauthorization and restart.

## Observable differences from the native plugin

The pinned native ticket helper attempts overseas exchange after certain domestic errors, including an invalid response body. The host can safely distinguish a confirmed business rejection from an exchange that may already have committed. It permits the plugin's next independently authorized operation after a confirmed rejection. A transport error after submission cannot establish rejection.


Core v0.2.13 owns migration numbers 260 through 310. The player exchange and issuer migrations now use 320 and 330. An older player draft database can upgrade in place. The runner compares the original name and SQL checksum before moving either receipt in the same transaction as the upgrade. Existing receipts keep their timestamps and the SQL is applied only once. To run an older Core after upgrading, restore its matching pre-upgrade database backup and package together.
