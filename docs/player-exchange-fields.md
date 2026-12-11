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
