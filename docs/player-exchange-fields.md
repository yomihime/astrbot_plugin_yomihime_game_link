# Confirmed player exchange fields

Modules that serve independently authorized sources can bind a login session to a specific issuer before confirming it. See [selecting a player issuer](player-issuer-selection.md).

A trusted deployment can register a cooperating HTTPS issuer to return several private references in one confirmed exchange. A module calls `scope.http.exchange_player_fields(source_id, *, account_id, kind, input_sha256)` from its bound private owner command with write access. The caller supplies the fingerprint of its current input. Core chooses the registered issuer and validates the private grant, account, authorized fingerprint and source. The operation does not return the stored issuer ticket, Cookie or signing material.

```python
from .services.player_delivery import PlayerDelivery, PlayerExchangeSchema

delivery = PlayerDelivery(
    account_path="/cards",
    exchange_path="/exchange",
    exchange_fields=PlayerExchangeSchema(
        territory="os",
        kind="cookie",
        required=("cookie",),
        optional=("session", "login"),
        account_alias=True,
    ),
)
```

The field schema, including territory, is part of the signed read contract. Enabling this schema requires a matching new grant. An issuer may bind a non-secret `exchange_account_alias` to the account during interactive login. Supported aliases contain 1 to 64 ASCII letters, digits, `_` or `-`. Regions and role IDs from the prior grant remain bound at rotation.

Core selects the result protocol before the first HTTP request. An existing scalar policy uses its existing exchange and projects a single version-1 field into the new result. A matching structured policy requires the new method. Calling the scalar method on that operation is refused before submission. An operation of a different kind keeps its original policy.

For a structured operation Core includes `result_format="fields-v1"` and the trusted `territory` in both `status` and `exchange` requests. The partner independently checks these along with the existing module, capability, account, purpose, input digest, parent, nonce and consent. Its signed successor carries `exchange_result` with exactly `operation`, `parent`, `territory`, `kind`, `code`, `fields` and `account_alias`. A successful `fields` array contains each required purpose once and any authorized optional purposes. The partner assigns a version and an opaque, purpose-specific reference to each field. Version one uses `ygls1_`, `ygll1_` or `yglc1_` and 64 lowercase hexadecimal digits for session, login or cookie. Version two includes an issuer-supplied `v2_` prefix on that same form. A returned alias must match the prior login assertion. Confirmed negative codes carry an empty array and null alias.

`PlayerExchangeFieldsResult` exposes `code`, the tuple of `PlayerReferenceField(purpose, version, reference)` and the optional `account_alias`. Missing optional fields remain absent. A new signed session may authorize its exact digest as an input to the next cookie operation. Existing HTTPS destinations, registered cookie names, and resource-side material checks apply independently to subsequent reads. A structured policy can declare up to ten exact cookie names. The enlarged case retains a maximum combined Cookie header of 8192 ASCII bytes. The signed exchange receipt is limited to 6000 ASCII bytes. Production use requires a partner implementing this protocol.

Core asks for status before submitting with a single-use permit. Its durable SQLite submission fence prevents another submission after an unknown outcome, even if the partner loses its own history. A matching signed receipt can be recovered. Core validates the entire result before committing the revision using the existing encrypted secret store and grant compare-and-swap. Unauthorized callers, confirmed business rejection, cancellation and `outcome_unknown` remain distinct outcomes.

Run `python -m unittest tests.integration.test_player_exchange_fields tests.integration.test_live_player_exchange`. The tests exercise the registered SDK via local test identities, a loopback TLS issuer and disposable SQLite stores.

## Opt-in session profiles

A deployment can register `PlayerDelivery.exchange_profile` separately from
`exchange_fields`. The default grants no access. Use a trusted
`PlayerExchangeProfile` from `services.player_profile` to select a profile name,
territory, subject and alias keys, permitted scalar names, and optionally one
bounded collection with exact item keys. This policy changes the signed read
contract. The deployment must obtain fresh consent. The issuer and deployment
remain responsible for deciding which private fields the module may see.

The initial signed grant includes `profile_consent` with exactly three members.

- `inputs` lists one to eight distinct authorized input digests. None may be a
  scalar session or cookie selector.
- `alias` identifies the consented account alias.
- `sha256` commits to the exact profile content. Hash the ASCII bytes of
  `json.dumps(profile, ensure_ascii=True, sort_keys=True, separators=(",", ":"))`.

A private owner invocation calls `exchange_player_fields` with `kind="session"`
and the registered `profile_id`. Requests for status and submission include the
name, territory and `result_format="profile-v1"`. The operation identity includes
the name. The issuer must enforce these independently of client routing.
The signed successor uses the fields receipt with two additional keys,
`profile_id` and `profile`. A success carries exactly one opaque session
reference and the approved alias. Negative results require a null profile,
null alias and no references. No changes to ordinary exchange inputs are allowed
during this operation. A profile cannot mint a cookie grant. Changing consent,
subject, alias, scope or profile content requires a new login grant.

Core verifies identity, consent, field names, the bounded collection and digest
before committing the encrypted receipt. The profile is limited to 2,048 ASCII
bytes after canonical encoding. The existing total receipt limit still applies.
The caller receives the canonical string in the private `profile_json` field.
No profile should appear in command output, diagnostics or logs. No production
issuer or profile is provisioned by this change.

The loopback tests cover simultaneous scalar and named operations, recovery
after a lost receipt, replay, denied owners, revocation, rejected operations,
unknown attributes and attempted consent replacement. Run
`python -m unittest tests.integration.test_player_exchange_fields`.
