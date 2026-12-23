# Wizarr (Nogref fork)

Fork of [wizarrrr/wizarr](https://github.com/wizarrrr/wizarr). It adds:

- an Authentik integration: invite signups create Authentik logins, with one login per person;
- moving Plex members and existing Jellyfin accounts over to Jellyfin;
- Audiobookshelf and Aurral accounts that share the Authentik login;
- information-only invites.

User docs: `docs/using-wizarr/authentik.md`. Keep that file in step with any behaviour change.

## Branches and images

- `main`: upstream plus `.github/workflows/docker-image.yml`. A push builds `ghcr.io/nogref/wizarr:latest`.
- `feat/authentik`: all fork features, on top of `main`. A push builds `:authentik` (plus `:sha-<commit>`). Features are pushed straight to this branch.
- Upstream's `wizarr-ci` workflow also runs in the fork and fails: it pushes to `ghcr.io/Nogref/...`, and Docker refuses capital letters. Ignore those failures, or turn that workflow off.

### Syncing upstream

1. Merge `upstream/main` into `main`, then `main` into `feat/authentik`.
2. Check Alembic heads. Fork migrations chain from upstream's head at fork time: `20261206_authentik` → `20261214_info_only`; `20261223_merge_fork_upstream` joins them to upstream's head of the last sync. A newer upstream migration makes two heads. Add a merge revision (`flask db merge heads`), and never edit a shipped migration.
3. Keep fork edits to upstream files small. Put logic in fork-owned modules (`app/services/authentik/`, `app/services/media/aurral.py`) and call it from upstream code in one or two lines.
4. `AurralClient` inherits from upstream's Navidrome client. When upstream changes that client, check that nothing inherited calls Navidrome's native API or changes Aurral's rows (`_prepare_user_match`).

## Commands

```bash
uv sync --frozen --group dev
uv run pytest tests --ignore=tests/e2e -q          # full suite, under 2 min
uv run pytest tests/test_authentik_*.py tests/test_aurral.py tests/test_info_only_invites.py -q
(cd app/static && npm ci && npm run build)          # tests/test_static_assets.py needs the built CSS
uv run ruff format <files> && uv run ruff check <files>
uv run djlint --check <templates>                  # the pre-commit formatter; --reformat to fix
uv run ty check                                    # about 330 findings already exist: compare before/after, add none
```

Translatable strings go through `_()` / `_l()`. Upstream's workflow regenerates `messages.pot`, so don't edit it by hand.

## Where things live

| Area | Files |
|---|---|
| Authentik API client (users, groups, set_password, set_active) | `app/services/authentik/client.py` |
| Signup handler: create or reuse a login, `finish()`, Jellyfin LDAP switch, `set_authentik_active` | `app/services/authentik/signup.py` |
| One login per person: `LoginFinder`, `SignupPlan`, `signs_in_through_authentik` | `app/services/authentik/logins.py` |
| Member invites, bulk invites, `open_invite_clause`, `link_member_identity` | `app/services/authentik/linking.py` |
| Turning logins off when accounts are deleted (session events) | `app/services/authentik/lifecycle.py`, registered in `app/__init__.py` |
| Authentik settings (`/settings/authentik`, `/test`) | `app/blueprints/settings/routes.py`, `app/forms/authentik.py`, `app/templates/settings/authentik.html` |
| Migration tab: bulk invites for existing members (`/settings/migration`, `/linked-invites`, `/plex-member-invites`) | `app/blueprints/settings/routes.py`, `app/templates/settings/migration.html`, `app/static/js/pages/settings-migration.js` |
| Invite dialog ("Create Authentik login", "Existing member", "Information only") | `app/blueprints/admin/routes.py`, `app/templates/modals/invite_content.html`, `app/templates/partials/authentik_invite_fields.html` |
| Invite rules for existing members (`_linked_member`), `info_only` | `app/services/invites.py` |
| Signup page (locked username, hidden password fields) | `app/templates/invite.html` |
| Form signup flow | `app/services/invitation_flow/workflows.py` (`FormBasedWorkflow.process_submission`) |
| Information-only redirect | `app/services/invitation_flow/manager.py` (`process_invitation_display`) |
| Plex + other servers password step | `app/blueprints/public/routes.py` (`_create_remaining_accounts`) |
| Jellyfin account handover (rename) | `app/services/media/jellyfin.py` (`_join_linked_account`, `rename_user`) |
| Aurral client | `app/services/media/aurral.py`, `wizard_steps/aurral/` |
| Plex member names (plex.tv username) | `app/services/media/plex_names.py` |
| Own Jellyfin app on the wizard's done page (settings `jellyfin_app_url`, `jellyfin_app_name`) | `app/forms/general.py`, `app/templates/settings/general.html`, `app/blueprints/wizard/routes.py` (`_jellyfin_app`), `app/templates/wizard/done.html` |
| Models | `AuthentikConfiguration`; `Invitation.create_authentik_user`, `link_user_id`, `info_only`; `User.authentik_user_pk` |
| Migrations | `migrations/versions/20261206_add_authentik_integration.py`, `20261214_add_info_only_invites.py` |

## Rules that must keep holding

Each rule below is covered by tests. Change one only on purpose, and update the docs when you do.

### Authentik logins

- **Signup order.** For a signup with `create_authentik_user`:
  1. Check that Authentik doesn't already have the username.
  2. Create the user, with `attributes.wizarr_invite = <code>`.
  3. Set the password and add the configured groups.
  4. Create the media accounts.
  5. If no media account was made, delete the Authentik user again (`remove_created_user`), so the invitee can retry with the same name.
  6. `finish(username)` stores the pk on every new `User` row of that invite and switches Jellyfin accounts to LDAP.
- **One login per person.** An invite tied to an existing member reuses the member's login (`logins.py`). It never creates a second login, and it never deletes a reused login on failure (only `created_pk` is ever deleted).
- **The login's name wins.** New accounts take the existing login's username, even when it differs from the Plex name, because Jellyfin LDAP sign-in needs the names to match.
- **How a member's login is found.** Rules are tried in this order: the member's own account → accounts linked as the same person (identity) → same email (real address, not a placeholder) → same username, ignoring case. If a rule finds two different logins, the search stops with no match. Never guess between them.
- **A reused login's password is never changed.** The invite page hides the email and password fields only when every server in the invite signs in through Authentik:
  - Jellyfin, with the LDAP switch on;
  - Audiobookshelf, through OpenID.

  Then the new accounts get a random password, and anything the client posts is ignored. Any other server (Aurral, or Jellyfin with the switch off) makes the page ask for a password, which goes to the new accounts only.
- **Checks before reusing a login.** `use_existing()` fetches the login from Authentik first:
  - If it's gone (404), clear the stale pk on every row that has it, then fall back to creating a new login.
  - If it's inactive, `finish()` turns it back on.
  - If the invite includes Jellyfin with the LDAP switch on, the LDAP provider must be listed on that Jellyfin server.
- **Turn logins off; never delete them.** `lifecycle.py` turns a login off when the last enabled `User` row holding its pk is deleted. That covers `delete_user`, removing a server account, and any client's user sync.
  - `before_flush` notes the pks being deleted.
  - `after_flush_postexec` finds which of them are now orphaned, and reads the Authentik config and token while SQL is still allowed.
  - `after_commit` makes the network calls.
  - `after_rollback` forgets everything.

  Bulk `query.delete()` and database-level cascades (deleting a whole media server) bypass this.
- **Disable and enable follow Authentik.** `_set_user_enabled_state` calls `set_authentik_active(..., only_if_last=True)`.
- **No network calls inside a SQLite write transaction.** This is upstream's rule. Do remote calls before the writes, or after the commit.

### Jellyfin

- **Switch to LDAP only when the provider is listed.** Switching `AuthenticationProviderId` happens only if `GET /Auth/Providers` lists the provider. Jellyfin signs a user in only through the provider in their policy, so a missing provider locks them out. If it's missing, raise `MissingAuthProviderError`: the account keeps its password, and a warning is logged.
- **Test Connection warns** about any Jellyfin server without the provider.
- **Handover.** Handing over an existing Jellyfin account renames it (`POST /Users/{id}` with the full `UserDto`) and resets its password. Its watch history and library access stay.

### Member invites and bulk invites

- **An "open" invite** is one that is unused and not expired (`open_invite_clause()`). Expired, unused invites must never block a member or hide them from the lists.
- **Choosing an existing member (`_linked_member`):**
  - The invite may not include Plex.
  - The new name must be free on every selected server.
  - A member may have only one open invite.
  - An account that already has a login is never handed over again.
  - The invite becomes single-use.
- **Plex members.** "Existing member → Plex member" works for any non-Plex servers, Audiobookshelf-only included. The invitee **chooses their username** (unless a login already exists: then the login's name is locked); the new accounts are linked to the Plex member as one person. The stored Plex name is the plex.tv **username**, falling back to the title only for managed users without one (`plex_member_name` in `app/services/media/plex_names.py`). The owner's server builds JellyPlex-Watched user mappings from these links.
- **Bulk Plex Members invites** (Settings → Migration):
  - The invites are for Jellyfin, plus Audiobookshelf if you choose a server for it.
  - A member already on Audiobookshelf gets a Jellyfin-only invite, with a note in the result.
  - A wizard bundle is optional.
- **Linking accounts as one person.** After signup, `link_member_identity` links the member, the new rows and every row sharing the login.

### Information-only invites

- `info_only` invites send `/j/<code>` straight to `wizard.post_wizard`, or to `bundle_view` when the invite has a bundle. They set `wizard_access`.
- Viewing never marks them used. They stop working only when they expire or are deleted.
- They refuse every account path: `/invitation/process`, Plex `/join`, and the password step.
- Creating one drops the Authentik, LDAP and existing-member options.

### Aurral (`aurral` server type)

- `AurralClient` subclasses `NavidromeClient`. It uses Aurral's Subsonic API (`/rest`) for ping, music folders, now playing and statistics, and Aurral's REST API (`/api/users`) for users. The Subsonic API there has no user management.
- **Credentials.** The client uses an Aurral **admin** API key. Subsonic calls are POSTed with `apiKey` in the form body (OpenSubsonic formPost), so the key never appears in a URL that gets logged. REST calls send `X-Api-Key`.
- **Users.**
  - Aurral stores usernames in lower case, so the user sync hooks (`_fetch_remote_users` and the others; `list_users` itself is upstream's) match users by id (`User.token`), not by name.
  - Aurral keeps no email addresses.
  - `status` is `active` or `disabled`; expiry disables users.
  - New users get Aurral's default permissions.
- **Passwords.** Accounts are local, with the invitee's password, which Aurral also keeps for Subsonic apps. Aurral rejects passwords under 8 characters.
- **No OIDC username matching.** Aurral's OpenID sign-in doesn't match existing accounts by username: the first OIDC sign-in by someone who already has a local account creates `name-2`. The fix is for members to link their identity in Aurral first.

## Known limits (not bugs to "fix" without asking)

- **Re-inviting removed people.** A switched-off Authentik login keeps its username, so a plain invite can't reuse that name until the admin deletes the user in Authentik.
- **Combined invites that include Plex** (Plex + Jellyfin/ABS/Aurral) always create a new login. They're meant for new Plex users.
- **A plain invite** (no existing member chosen) always creates a new login.
- **Aurral passwords** are set once, at signup. Later Authentik password changes don't reach Aurral.
- **Deleting a whole media server** cascades in the database and doesn't switch logins off.

## Tests

- **Fakes:**
  - `FakeAuthentik`, `FakeJellyfin` (lists `providers`; `DEFAULT_PROVIDER`): `tests/test_authentik_integration.py`.
  - `FakeAbs`: `tests/test_authentik_audiobookshelf.py`.
  - `FakeAurral`: `tests/test_aurral.py`.

  Shared fixtures (`ak_config`, `authentik`, `jellyfin`, `jf_server`, `plex_server`, `abs_server`, `aurral_server`) are imported from those modules.
- **Helpers** in `test_authentik_integration.py`: `_invite(server, **form)`, `_sign_up(client, code, username, email=...)`, `_plex_member(...)` and `_existing_member(...)`.
- **New behaviour gets a test** with the matching fake. Write a failing test first for bugs.

## Commits

Use conventional commit titles (`feat:`, `fix:`, `docs:`) with a body explaining why. Run ruff, djlint, `ty` (no new findings) and the full suite before pushing to `feat/authentik`.
