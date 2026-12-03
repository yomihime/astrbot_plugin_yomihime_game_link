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
