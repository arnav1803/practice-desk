# Access checks

All checks run on the server, in `app/api/deps.py`. The UI hides what a user cannot open, but that is cosmetic.

## Roles

| Role | Firm admin | Clients visible | Upload / ask | Delete docs | Invite / assign |
|---|---|---|---|---|---|
| owner | yes | all clients in the firm | yes | yes | yes |
| admin | yes | all clients in the firm | yes | yes | yes |
| accountant | no | assigned clients only | yes | yes | no |
| client | no | exactly one assigned client | yes | no | no |

## Request pipeline

```mermaid
flowchart TD
  R["Request /api/clients/{client_id}/..."] --> S{"Session token valid?<br/>(cookie or bearer, sha256 lookup, not expired)"}
  S -- no --> E401["401"]
  S -- yes --> C{"Client row exists?"}
  C -- no --> E403a["403 Access denied"]
  C -- yes --> M{"User is a member of client.firm_id?"}
  M -- no --> E403b["403 Access denied"]
  M -- yes --> O{"Role is owner/admin?"}
  O -- yes --> OK["ClientAccess(firm_id, client_id, role)"]
  O -- no --> A{"Assignment (client_id, user_id) exists?"}
  A -- no --> E403c["403 Access denied"]
  A -- yes --> OK
  OK --> D{"Route takes a document_id?"}
  D -- yes --> DQ{"documents WHERE id=? AND client_id=? AND firm_id=?"}
  DQ -- none --> E404["404 Not found in this client workspace"]
  DQ -- found --> H["Handler"]
  D -- no --> H
  H --> Q["Every query filters client_id and firm_id from ClientAccess,<br/>never from the request body"]
```

## Design choices

- **Unknown and forbidden ids return the same 403.** A caller cannot tell "doesn't exist" from "not yours", so ids
  can't be enumerated across tenants.
- **Firm comes from the client row, not from the session's "active firm".** A user in two firms can't pair firm A's
  context with firm B's client.
- **Citations are not trusted capabilities.** Each `open_url` is an ordinary document route under
  `/api/clients/{client_id}/`, and it runs the same check again. Pasting a citation link into another user's session
  gives that user a 403.
- **Search scope is enforced twice.**
  - The FTS `MATCH` expression includes `scope : "c<client hex>"`, so the full-text engine only ever produces this
    client's rows.
  - The join then also requires `u.client_id = ? AND u.firm_id = ? AND d.status = 'ready'`.
- **Signup cannot join an existing firm.**
  - `firm_name` always inserts a new firm, even when the name matches an existing one.
  - Joining requires an invite whose `token_hash` matches, which has not been used, and whose `email` equals the
    signup email.
- **Chat isolation.**
  - History is keyed by `(client_id, user_id)`.
  - Answers never read history, so switching client cannot leak the previous client's context.
  - Cache keys contain `firm_id` and `client_id`.

## Covered by tests (`tests/test_access.py`)

- An unassigned accountant is refused on every route.
- An assigned accountant sees only their assigned clients.
- Another firm is refused for documents, export, page images and firm admin.
- A document id replayed through another client returns 404.
- Search returns nothing from another client.
- Signup with the same firm name creates a separate tenant.
- An invite used with a different email is rejected.
- An accountant cannot manage the firm.
- A client user is limited to their own workspace and cannot delete.
- Unauthenticated requests get 401.
- Chat history is kept per client.
