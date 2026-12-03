# Private player role sessions

A host can opt a private command with a declared WRITE effect into one fixed role-session POST on its existing authorized source. The enrolled issuer, same-origin material service, source identifier, module and capability must match the current grant. Installing a module does not enroll a publisher. A list-only policy retains its original scope fingerprint. Adding a session path changes the fingerprint and requires fresh consent.

~~~python
form = PlayerAccountForm(list_path, "gameId", ("3", "2"), publisher_user_agent,
                         "ios", session_path="/aki/roleBox/requestToken")
policy = PlayerReadPolicy(module_id, source_id, publisher_host, form.session_path,
                          capability_id, delivery=form)
~~~

In addition to the list grant, the issuer can sign up to eight distinct entries in the ticket's optional role_sessions array. Each entry has role_id, region and credential_sha256. The latter is the lowercase SHA-256 of the ASCII encoding of a compact JSON array containing the literal player-role-session-v1 followed by the enrolled token, device ID and client metadata (in that order, ensure_ascii=True). The client metadata consists of an IP literal, a comma and space, and the policy's exact public User-Agent. The issuer provides it. Core performs no address discovery. Without a matching signed entry the resource and material servers receive no role-session request.

~~~python
response = await scope.http.fetch_player(
    HttpRequest(source_id, policy_path, method="POST"),
    expected=PlayerReadExpectation(None, credential_sha256, role_id, region),
)
~~~

Core resolves the account from the active private grant. It constructs the ordered form serverId and roleId and verifies short-lived, nonce-bound material from the cooperating issuer. The fixed wire layout adds token, did, devCode and an empty b-at to the policy's static source, Content-Type and User-Agent. A command can attempt each authorized role and region once, including across scope rebinding. An unknown network result consumes the attempt. Revocation and cancellation discard a late response but cannot undo an already delivered request.

The private result exposes only the numeric business code and the target's derived accessToken on success. Extra headers and fields are discarded. Input credential echoes and malformed session values fail closed. The material grant's lifetime is separate from the lifetime of an issued role token. The publisher must impose its role, audience, scope and expiry in its own token service. Core cannot revoke an already returned publisher token. No public game publisher login or production deployment is part of this contract test.

Run the integration fixture with python -m unittest tests.integration.test_role_session_form. It uses the real Core login and grant store and temporary loopback TLS endpoints. The recorded observations contain hashes and equality checks.

## Protected publisher forms

A trusted host may add a tuple of `PlayerResourceForm(path, mode, value)` to the existing private write command's `PlayerAccountForm.resources`. The signed policy scope includes every path, mode and value. A prior list or role-session grant conveys no resource permission. Registration of a new route requires fresh enrollment. The source, TLS host, module, command and publisher are unchanged throughout one operation. Public capabilities, jobs and child calls cannot use it.

| Mode | Issuer consent entry | Host-constructed form and credentials |
| --- | --- | --- |
| account-status | path | Empty form, enrolled token and device, constant version |
| role-data | path, role_id, region | Fixed gameId, signed region and role, bound device, client metadata and publisher session |
| role-widget | path, role_id, region | Same role form with fixed type=2, sizeType=1 and the enrolled token |

The issuer's signed ticket grants those entries through `resource_forms`. Its authenticated material service resolves the actual account and its current role session. It must verify that the session came from its issuance registry and belongs to the confirmed subject, role, region and purpose. Core checks the subject's original enrolled token and device digest, the material's short expiry, and the exact nonce and target. It sends the account token on the two layouts that require it. The resource response omits upstream headers and checks both the wire JSON and its decoded business content for input credential echoes.

The module supplies only the empty POST and the existing `PlayerReadExpectation`. The expected digest hashes the compact ASCII JSON array `["player-resource-form-v1", path, headerTokenOrNull, enrolledDevice, devCode, sessionOrNull]`. Role and region are supplied separately for role resources. The status check uses the enrolled device for devCode and null for the session. On the role routes devCode is the attested address followed by comma, space and the policy user agent.

One invocation may perform a completed protected read again. A pending or indeterminate operation remains consumed until that invocation ends. For a second session issuance, a verified role response must explicitly report that the session this invocation previously obtained for that same role is invalid. Core compares the session fingerprints. A new issuance always requires a separate explicit module request. The same invocation is bounded to 32 operation keys and eight attempts per key. Revocation invalidates outstanding responses. The separate account login, ST exchange and game-vendor signing infrastructure are outside these form layouts.

Run `python -m unittest tests.integration.test_player_resource_forms tests.integration.test_role_session_form tests.integration.test_fixed_player_form tests.integration.test_player_core_ingress`. The fixtures generate their test identities and isolate issuer and resource calls on loopback TLS.
